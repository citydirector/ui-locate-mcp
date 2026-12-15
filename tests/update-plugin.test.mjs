/**
 * 更新插件的测试。
 *
 * 跑法：`node --test tests/`（在包根目录下）。
 *
 * 覆盖两层：
 *  - `plugin/core.mjs`：纯逻辑，外部世界（fetch / exec / 时钟）全部注入，
 *    所以这里能测到失败路径、超时、以及「uv 不存在时退回 pip」这类分支。
 *  - `plugin/index.mjs`：接线层。只用最小桩顶替 `@deepseek-ai/schemastery`
 *    （见 `node_modules/` 下那个桩），然后拿一个假 ctx 去跑 `apply()`，确认
 *    工具真的注册了、inject 声明对了、开关真的会停掉 timer。
 *  - `plugin/tool.mjs`：本仓库自己的 `defineTool`。它把宿主那几条硬规则
 *    （`additionalProperties` 必须显式、实参要校验）搬了进来，所以这里直接
 *    测——不需要桩，也就不存在「桩抄漏一条」的风险。
 *
 * 一条纪律：**任何测试都不许打真实网络**。本插件现在不读任何远程版本列表
 * （插件的新版本由 DSH 插件页管），所以这条纪律靠「代码里没有 fetch」维持，
 * 而不是靠把地址挡到 127.0.0.1。
 */

import assert from "node:assert/strict"
import { createHash } from "node:crypto"
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"

const ROOT = fileURLToPath(new URL("..", import.meta.url))

// 两个 DSH 内置包由 Host 提供，本仓库不安装它们；先把桩装好，index.mjs 才
// import 得动。桩不进版本控制（node_modules/ 在 .gitignore 里）。
const { ensureStubs } = await import("./stubs.mjs")
ensureStubs(ROOT)

const {
  bundledPythonVersion,
  installIntoVenv,
  installedPythonVersion,
  packageVersion,
  stateDir,
  syncPythonToBundle,
  venvPython,
} = await import("../plugin/core.mjs")

// ── 工具 ───────────────────────────────────────────────────────────────────

let passed = 0
let failed = 0

/** 一个临时目录，用完删掉。 */
function sandbox(fn) {
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-test-"))
  try {
    return fn(dir)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}

/** 等一个 Promise 走完微任务链（tracker 的 finally 要两跳）。 */
const settle = () => new Promise((resolve) => setImmediate(resolve))

/** 一个假的 fetch：按序返回给定响应。 */
function mockFetch(...answers) {
  const calls = []
  const fn = async (url, init) => {
    calls.push({ url, init })
    const next = answers.shift()
    if (next instanceof Error) throw next
    if (typeof next === "function") return next(url, init)
    return {
      ok: next.status === undefined || (next.status >= 200 && next.status < 300),
      status: next.status ?? 200,
      json: async () => next.body,
    }
  }
  fn.calls = calls
  return fn
}

/** 一个假的 exec：记下调用，按给定行为回话。 */
function mockExec(behavior) {
  const calls = []
  const fn = (command, args, options, callback) => {
    calls.push({ command, args, options })
    const answer = behavior(command, args)
    setImmediate(() => {
      if (answer?.error) callback(Object.assign(new Error(answer.error), { code: answer.code }), "", answer.stderr ?? "")
      else callback(null, answer?.stdout ?? "", "")
    })
  }
  fn.calls = calls
  return fn
}

/** 跑一个用例并记账，顺便在失败时打印名字（node --test 也会打，但这样更清楚）。 */
function check(name, fn) {
  test(name, async () => {
    try {
      await fn()
      passed += 1
    } catch (error) {
      failed += 1
      throw error
    }
  })
}

// ── 读元数据 ───────────────────────────────────────────────────────────────

check("packageVersion 与 pyproject 的版本一致", () => {
  const npm = packageVersion()
  const py = bundledPythonVersion()
  assert.match(npm, /^\d+\.\d+\.\d+$/)
  assert.equal(py, npm, "两个版本必须同步，否则每次启动都会重装 Python 侧")
})

check("bundledPythonVersion 只在 [project] 段里找", () => {
  sandbox((dir) => {
    writeFileSync(
      join(dir, "pyproject.toml"),
      [
        "[build-system]",
        'requires = ["setuptools>=68"]',
        "",
        "[tool.something]",
        'version = "9.9.9"',
        "",
        "[project]",
        'name = "x"',
        'version = "1.2.3"',
        "",
        "[tool.other]",
        'version = "8.8.8"',
      ].join("\n"),
    )
    assert.equal(bundledPythonVersion(dir), "1.2.3")
  })
})

check("bundledPythonVersion 读不到时返回 undefined", () => {
  sandbox((dir) => {
    assert.equal(bundledPythonVersion(dir), undefined)
    writeFileSync(join(dir, "pyproject.toml"), "[project]\nname = 'x'\n")
    assert.equal(bundledPythonVersion(dir), undefined)
  })
})

// ── 运行环境位置 ───────────────────────────────────────────────────────────

check("stateDir 的优先级与 cordis.patch.yml 一致", () => {
  assert.equal(stateDir({ UI_LOCATE_HOME: "E:/a", DSH_HOME: "D:/data" }), "E:/a")
  assert.equal(stateDir({ DSH_HOME: "D:/data" }), "D:/data/ui-locate")
  assert.equal(stateDir({ LOCALAPPDATA: "C:/Local" }), "C:/Local/ui-locate")
  assert.equal(stateDir({ HOME: "/home/x" }), "/home/x/.local/share/ui-locate")
  const fallback = stateDir({})
  assert.ok(fallback.endsWith("/ui-locate"), fallback)
})

check("venvPython 按平台分叉", () => {
  assert.equal(venvPython("D:/h", "win32"), "D:/h/venv/Scripts/python.exe")
  assert.equal(venvPython("/h", "linux"), "/h/venv/bin/python")
})

// ── Python 侧 ──────────────────────────────────────────────────────────────

check("installedPythonVersion：venv 不存在就不跑子进程", async () => {
  const exec = mockExec(() => ({ stdout: "1.0.0" }))
  const answer = await installedPythonVersion("D:/nope/python.exe", { exec, exists: () => false })
  assert.equal(answer, undefined)
  assert.equal(exec.calls.length, 0, "不该白起一个进程")
})

check("installedPythonVersion：读回版本", async () => {
  const exec = mockExec((command, args) => {
    assert.match(command, /python\.exe$/)
    assert.match(args.join(" "), /importlib\.metadata/)
    return { stdout: "0.2.0\n" }
  })
  assert.equal(await installedPythonVersion("D:/h/venv/Scripts/python.exe", { exec, exists: () => true }), "0.2.0")
})

check("installedPythonVersion：包没装好时返回 undefined，不抛", async () => {
  const exec = mockExec(() => ({ error: "Command failed: No package metadata was found", code: 1 }))
  assert.equal(await installedPythonVersion("D:/h/venv/Scripts/python.exe", { exec, exists: () => true }), undefined)
})

// ── 子进程「同步抛」这条坑 ────────────────────────────────────────────────
// execFile 有两种失败姿势：进回调（进程起来了、退出码非零），以及**根本没起来**
// 时同步 throw（spawn EPERM / ENOENT）。后者在 new Promise 里抛会直接冒出
// Promise 构造器，调用方拿到的是同步异常而不是 rejected Promise —— 于是
// `void syncPython()` 接不住，一路炸到 apply()，插件加载失败。
// 实测过一次：Host 半身整个不出现，而 MCP 那半身照常工作，很容易误判。

/** 造一个「一被调用就同步 throw」的 exec，模拟 spawn EPERM。 */
function throwingExec(message = "spawn EPERM") {
  const calls = []
  const exec = (command, args, options, callback) => {
    calls.push({ command, args })
    throw Object.assign(new Error(message), { code: "EPERM", syscall: "spawn" })
  }
  exec.calls = calls
  return exec
}

check("installedPythonVersion：exec 同步抛也不许把异常漏出去", async () => {
  const exec = throwingExec()
  // 关键是这里没有 try/catch —— 调用方拿到的必须是一个能 await 的 Promise
  const answer = await installedPythonVersion("D:/h/venv/Scripts/python.exe", {
    exec,
    exists: () => true,
  })
  assert.equal(answer, undefined)
})

// 这条守的是那次事故本身：spawn 全军覆没时，apply 必须照样跑完。
// 当时的表现是 Host 半身整个消失、MCP 半身照常工作 —— 极难判断。
// 根因不是「同步抛」（Promise 构造器会接住它），而是 `void syncPython()`
// 没人接 rejection，于是 unhandledRejection 把进程带走。
check("index：venv 存在但解释器起不来时，apply 照样跑完并注册工具", async () => {
  // 这条守的是那次事故的现场：Host 半身整个不出现，而 MCP 半身照常工作，
  // 从外面看完全看不出问题。根因是 apply 里那个后台的 Python 同步把整个
  // 宿主带走了。
  //
  // 说明白一点：真正拦住它的是 core.mjs 里 installedPythonVersion 的
  // onRejected（那条有独立测试守着，拆掉会红）。apply 这层只是顺带验一遍
  // 「整条装配在这个输入下能跑完」—— 所以这里不断言 unhandledRejection，
  // 因为正常路径下压根不会有 rejection 冒出来，断言等于永远为真。
  const { apply } = await import("../plugin/index.mjs")

  const home = mkdtempSync(join(tmpdir(), "ui-locate-apply-"))
  const binDir = process.platform === "win32"
    ? join(home, "venv", "Scripts")
    : join(home, "venv", "bin")
  mkdirSync(binDir, { recursive: true })
  // 文件"在"，但里面不是可执行的东西 —— 和「venv 建坏了」是一个样子
  writeFileSync(join(binDir, process.platform === "win32" ? "python.exe" : "python"),
                "not a real executable")

  const savedHome = process.env.UI_LOCATE_HOME
  process.env.UI_LOCATE_HOME = home

  const tools = []
  const ctx = {
    tools: { register(definition) { tools.push(definition.name); return () => {} } },
    inject() { return { dispose() {} } },
    effect(fn) { return fn() },
    get() { return undefined },
    on() { return () => {} },
    logger: { info() {}, warn() {}, error() {}, debug() {} },
  }

  try {
    const answer = apply(ctx, {})
    if (answer && typeof answer.then === "function") await answer
    await new Promise((resolve) => setTimeout(resolve, 300))
  } finally {
    if (savedHome === undefined) delete process.env.UI_LOCATE_HOME
    else process.env.UI_LOCATE_HOME = savedHome
    rmSync(home, { recursive: true, force: true })
  }

  assert.deepEqual(tools.sort(), ["ui_locate_setup"], "工具要注册上")
})

check("inspectRuntime：exec 同步抛也不许把异常漏出去", async () => {
  // runtime.mjs 的 run() 也走 execFile。它被 inspectRuntime / ensureRuntime
  // 共用，设置页的「看状态」按钮就会触发 —— 在那里炸掉同样是整个 Host 半身
  // 消失。这条与 core.mjs 那条配对，两边都要守住。
  const { inspectRuntime } = await import("../plugin/runtime.mjs")
  const facts = await inspectRuntime({
    home: "D:/nope",
    modelDir: "D:/nope",
    packageName: "ui-locate-mcp",
    exec: throwingExec(),
    exists: () => true,          // 文件"在"，逼它真的去 spawn
    statSize: () => 0,
  })
  assert.equal(facts.venv, true)
  assert.equal(facts.installedVersion, undefined, "起不来就报 undefined，不抛")
  assert.equal(facts.backend, undefined)
})

check("installIntoVenv：优先 uv", async () => {
  const exec = mockExec((command) => (command === "uv" ? { stdout: "ok" } : { error: "unexpected" }))
  await installIntoVenv("D:/h/py.exe", "D:/pkg", { exec })
  assert.equal(exec.calls.length, 1)
  assert.equal(exec.calls[0].command, "uv")
  assert.deepEqual(exec.calls[0].args, ["pip", "install", "--python", "D:/h/py.exe", "D:/pkg"])
})

check("installIntoVenv：noDeps 时两个分支都要带上 --no-deps", async () => {
  const withUv = mockExec((command) => (command === "uv" ? { stdout: "ok" } : { error: "unexpected" }))
  await installIntoVenv("D:/h/py.exe", "D:/pkg", { exec: withUv, noDeps: true })
  assert.deepEqual(withUv.calls[0].args, ["pip", "install", "--python", "D:/h/py.exe", "--no-deps", "D:/pkg"])

  const noUv = mockExec((command) =>
    command === "uv" ? { error: "spawn uv ENOENT", code: "ENOENT" } : { stdout: "ok" },
  )
  await installIntoVenv("D:/h/py.exe", "D:/pkg", { exec: noUv, noDeps: true })
  assert.deepEqual(noUv.calls[1].args, ["-m", "pip", "install", "--upgrade", "--no-deps", "D:/pkg"])
})

check("installIntoVenv：没有 uv 时退回 venv 自己的 pip", async () => {
  const exec = mockExec((command) => {
    if (command === "uv") return { error: "spawn uv ENOENT", code: "ENOENT" }
    return { stdout: "ok" }
  })
  await installIntoVenv("D:/h/py.exe", "D:/pkg", { exec })
  assert.equal(exec.calls.length, 2)
  assert.equal(exec.calls[1].command, "D:/h/py.exe")
  assert.deepEqual(exec.calls[1].args, ["-m", "pip", "install", "--upgrade", "D:/pkg"])
})

check("installIntoVenv：uv 真的装失败时不许悄悄退回 pip", async () => {
  const exec = mockExec(() => ({ error: "ERROR: Could not find a version that satisfies the requirement", code: 1 }))
  await assert.rejects(() => installIntoVenv("D:/h/py.exe", "D:/pkg", { exec }))
  assert.equal(exec.calls.length, 1, "装失败就停，别用 pip 再赌一次")
})

check("syncPythonToBundle：venv 不存在时只说 missing，不动手", async () => {
  const exec = mockExec(() => ({ stdout: "" }))
  const answer = await syncPythonToBundle({
    root: ROOT,
    home: "D:/h",
    platform: "win32",
    exec,
    exists: () => false,
  })
  assert.equal(answer.state, "missing")
  assert.equal(exec.calls.length, 0)
})

check("syncPythonToBundle：版本相同就什么都不做", async () => {
  const exec = mockExec(() => ({ stdout: `${packageVersion()}\n` }))
  const answer = await syncPythonToBundle({
    root: ROOT,
    home: "D:/h",
    platform: "win32",
    exec,
    exists: () => true,
  })
  assert.deepEqual(answer, { state: "current", version: packageVersion() })
  assert.equal(exec.calls.length, 1, "只问一次版本，不该有安装")
})

check("syncPythonToBundle：版本不同就重装并复查", async () => {
  const want = packageVersion()
  let installed = false
  const exec = mockExec((command, args) => {
    // 只有 uv 那一步会「装上」，之后复查就能读到新版本。
    if (command === "uv") {
      installed = true
      return { stdout: "ok" }
    }
    assert.match(args.join(" "), /importlib\.metadata/)
    return { stdout: `${installed ? want : "0.0.1"}\n` }
  })
  const answer = await syncPythonToBundle({
    root: ROOT,
    home: "D:/h",
    platform: "win32",
    exec,
    exists: () => true,
  })
  // 版本同步之后会补装 SYNC_EXTRA_DEPS（dxcam、windows-capture），旧环境里没有它们。
  assert.deepEqual(answer, {
    state: "updated",
    version: want,
    extras: [{ spec: "dxcam>=0.3,<0.4", ok: true }, { spec: "windows-capture>=2.0,<3", ok: true }],
  })
  const install = exec.calls.find((call) => call.command === "uv")
  assert.ok(install, "应当用 uv 装")
  const extra = exec.calls.filter((call) => call.command === "uv")[1]
  assert.ok(extra && extra.args.includes("dxcam>=0.3,<0.4"), "应当补装 dxcam")
  assert.ok(!extra.args.includes("--no-deps"), "补装的包要带上它自己的依赖")
  // windows-capture 的元数据要 opencv-python，和 headless 冲突：只装它自己
  const wc = exec.calls.filter((call) => call.command === "uv")[2]
  assert.ok(wc && wc.args.includes("windows-capture>=2.0,<3"), "应当补装 windows-capture")
  assert.ok(wc.args.includes("--no-deps"), "windows-capture 必须 --no-deps")
  // ROOT 是目录 URL 转来的，末尾带斜杠；target 是去掉斜杠之后拼的。
  assert.equal(install.args.at(-1), ROOT.replace(/[\\/]+$/, ""), "只装代码目录，不带任何 extras")
})

check("syncPythonToBundle：同步版本时不碰运行时依赖，免得把用户选的后端换掉", async () => {
  const want = packageVersion()
  let installed = false
  const exec = mockExec((command, args) => {
    if (command === "uv") {
      installed = true
      return { stdout: "ok" }
    }
    assert.match(args.join(" "), /importlib\.metadata/)
    return { stdout: `${installed ? want : "0.0.1"}\n` }
  })
  await syncPythonToBundle({ root: ROOT, home: "D:/h", platform: "win32", exec, exists: () => true })
  const install = exec.calls.find((call) => call.command === "uv")
  assert.ok(install, "应当用 uv 装")
  // 三个 ORT wheel（cuda / directml / cpu）都提供同一个 onnxruntime 顶层包，
  // 重装依赖就可能把用户 bootstrap 时选的 backend 悄悄换掉，所以必须 --no-deps。
  assert.ok(install.args.includes("--no-deps"), install.args.join(" "))
  assert.ok(!install.args.join(" ").includes("["), "不该带任何 extras")
})

check("syncPythonToBundle：补装依赖失败不拖累同步结果", async () => {
  const want = packageVersion()
  let installed = false
  const exec = mockExec((command, args) => {
    if (command === "uv") {
      if (args.some((a) => a.startsWith("dxcam"))) throw new Error("network down")
      installed = true
      return { stdout: "ok" }
    }
    return { stdout: `${installed ? want : "0.0.1"}\n` }
  })
  const answer = await syncPythonToBundle({ root: ROOT, home: "D:/h", platform: "win32", exec, exists: () => true })
  assert.equal(answer.state, "updated")
  assert.equal(answer.extras[0].ok, false)
})

check("syncPythonToBundle：非 Windows 不补装 dxcam", async () => {
  const want = packageVersion()
  let installed = false
  const exec = mockExec((command) => {
    if (command === "uv") {
      installed = true
      return { stdout: "ok" }
    }
    return { stdout: `${installed ? want : "0.0.1"}\n` }
  })
  const answer = await syncPythonToBundle({ root: ROOT, home: "/h", platform: "linux", exec, exists: () => true })
  assert.deepEqual(answer, { state: "updated", version: want })
})

check("syncPythonToBundle：装完版本还是不对要如实说", async () => {
  const exec = mockExec(() => ({ stdout: "0.0.1\n" }))
  const answer = await syncPythonToBundle({
    root: ROOT,
    home: "D:/h",
    platform: "win32",
    exec,
    exists: () => true,
  })
  assert.equal(answer.state, "mismatch")
  assert.equal(answer.have, "0.0.1")
})

check("syncPythonToBundle：安装失败要带错误信息，不抛", async () => {
  const exec = mockExec((command, args) => {
    if (args?.[1]?.includes?.("importlib")) return { stdout: "0.0.1\n" }
    if (command === "uv") return { error: "spawn uv ENOENT", code: "ENOENT" }
    return { error: "ERROR: network unreachable", code: 1 }
  })
  const answer = await syncPythonToBundle({
    root: ROOT,
    home: "D:/h",
    platform: "win32",
    exec,
    exists: () => true,
  })
  assert.equal(answer.state, "failed")
  assert.match(answer.error, /network unreachable/)
})

// ── 接线层 ─────────────────────────────────────────────────────────────────

/** 一个够用的假 ctx：记下注册的工具、inject、effect 与事件监听。 */
function fakeCtx() {
  const tools = []
  const injected = []
  const handlers = new Map()
  const disposers = []
  const effects = []
  const ctx = {
    logger: { info: () => {} },
    tools: { register: (tool) => tools.push(tool) },
    inject(deps, callback) {
      injected.push([...deps])
      // 模拟「服务在」：立刻把子上下文交给回调。
      // 现在按需注入的只有 webServer（自研更新器删掉之后不再要 pluginManager）。
      if (deps.includes("webServer")) {
        callback({
          webServer: { register: () => () => {} },
          get: () => undefined,
          effect: (fn, label) => {
            effects.push(label)
            const dispose = fn()
            if (typeof dispose === "function") disposers.push(dispose)
          },
        })
      }
    },
    on(event, fn) {
      const list = handlers.get(event) ?? []
      list.push(fn)
      handlers.set(event, list)
    },
    effect(fn, label) {
      effects.push(label)
      const dispose = fn()
      if (typeof dispose === "function") disposers.push(dispose)
    },
    _tools: tools,
    _injected: injected,
    _handlers: handlers,
    _effects: effects,
    _disposeAll() {
      for (const dispose of disposers.splice(0)) dispose()
    },
    _manager: undefined,
  }
  return ctx
}

check("index：只 inject tools，webServer 按需注入", async () => {
  const plugin = await import("../plugin/index.mjs")
  assert.equal(plugin.name, "ui-locate-update")
  assert.deepEqual(plugin.inject, ["tools"], "webServer 不能写死，否则没它的部署起不来")
})

check("index：Config 的字段都是 volatile，能热改", async () => {
  const plugin = await import("../plugin/index.mjs")
  const parsed = plugin.Config({})
  assert.equal(parsed.pythonSync.get(), true)
  assert.equal(parsed.runtimeDir.get(), "")
  assert.equal(parsed.modelDir.get(), "")
  assert.equal(parsed.backend.get(), "")
  // updateCheck 随自研更新器一起删掉了：插件版本由 DSH 插件页管。
  assert.equal(parsed.updateCheck, undefined)
  // 热改：改完再读就是新值
  parsed.pythonSync.set(false)
  assert.equal(parsed.pythonSync.get(), false)
})

check("index：apply 挂了 webServer 的按需注入与 volatile-update 监听", async () => {
  const plugin = await import("../plugin/index.mjs")
  const ctx = fakeCtx()
  plugin.apply(ctx, plugin.Config({}))
  try {
    const wanted = ctx._injected.map((row) => row.join(","))
    assert.ok(wanted.includes("webServer"), `webServer 要按需注入，实际 ${JSON.stringify(wanted)}`)
    assert.ok(!wanted.includes("pluginManager"), "自研更新器删了之后就不该再要插件管理器")
    assert.ok(ctx._handlers.get("loader/volatile-update")?.length, "配置热改要能被接住")
    assert.ok(ctx._effects.includes("ui-locate: settings routes"))
    assert.ok(!ctx._effects.includes("ui-locate: update timers"), "定时检查已经删了")
  } finally {
    ctx._disposeAll()
  }
})

check("index：apply 在没有 webServer 时也能起来，工具照样注册", async () => {
  const plugin = await import("../plugin/index.mjs")
  const ctx = fakeCtx()
  // 让 inject 回调永远不来，模拟没有 web 服务的部署（比如纯 CLI）
  ctx.inject = (deps) => {
    ctx._injected.push([...deps])
  }
  plugin.apply(ctx, plugin.Config({}))
  try {
    assert.deepEqual(
      ctx._tools.map((item) => item.name),
      ["ui_locate_setup"],
      "设置页没挂上不该影响工具",
    )
    assert.ok(!ctx._effects.includes("ui-locate: settings routes"), "回调没来就不该有路由")
  } finally {
    ctx._disposeAll()
  }
})

check("index：ui_locate_setup 的参数按类型校验，且工具定义能被宿主接受", async () => {
  const plugin = await import("../plugin/index.mjs")
  const ctx = fakeCtx()
  plugin.apply(ctx, plugin.Config({ pythonSync: false }))
  try {
    const tool = ctx._tools.find((item) => item.name === "ui_locate_setup")
    assert.ok(tool, "工具必须注册")
    // 长任务：超时给足，否则下 200MB 的时候会被判死。
    assert.ok(tool.timeoutMs >= 600_000, `timeoutMs 太小：${tool.timeoutMs}`)
    // 准备的是本机运行环境，与一次调用选中的执行环境无关：不声明的话，
    // DSH 0.2.3 选了远端环境时会把它拒成 ENVIRONMENT_UNSUPPORTED。
    assert.equal(tool.environment, "independent")

    // force 声明成 boolean，给字符串就必须当场拒——这是 defineTool 包的
    // 那一层校验，裸 ctx.tools.register 没有。这里走的是真 apply 路径，
    // 所以断言的是「用户传错参数不会静默变成一次错误的安装」。
    await assert.rejects(
      () => tool.execute({ force: "yes" }),
      (error) => {
        assert.equal(error.name, "ToolArgsError")
        assert.ok(error.violations.some((line) => line.includes('"force"')), JSON.stringify(error.violations))
        return true
      },
    )
    await assert.rejects(
      () => tool.execute({ backend: 1 }),
      (error) => {
        assert.equal(error.name, "ToolArgsError")
        assert.ok(error.violations.some((line) => line.includes('"backend"')), JSON.stringify(error.violations))
        return true
      },
    )
    // 多出来的键不拒（JSON Schema 默认如此），但也不该把它当参数用。
    assert.equal(tool.parameters.additionalProperties, false)
    // 输出里每个 object 节点都要显式 additionalProperties，否则宿主拒整份。
    for (const [field, spec] of Object.entries(tool.output.schema.properties)) {
      if (spec.type === "object") {
        assert.equal(typeof spec.additionalProperties, "boolean", `${field} 缺 additionalProperties`)
      }
    }
    assert.deepEqual(tool.output.schema.required, ["ok", "home", "modelDir", "backend"])
    ctx._disposeAll()
  } finally {
    ctx._disposeAll()
  }
})

check("index：准备环境失败时返回 ok:false 而不是抛异常", async () => {
  const plugin = await import("../plugin/index.mjs")
  const ctx = fakeCtx()
  plugin.apply(ctx, plugin.Config({ pythonSync: false }))
  const realPython = process.env.UI_LOCATE_PYTHON
  // 指到一个不存在的解释器，逼 pickPython 回落到自动探测；若自动探测也
  // 找不到，就应该给一句人话，而不是把栈甩出去。
  process.env.UI_LOCATE_PYTHON = "/nonexistent/python"
  try {
    const tool = ctx._tools.find((item) => item.name === "ui_locate_setup")
    const value = await tool.execute({ home: "/tmp/ui-locate-test-home", modelDir: "/tmp/ui-locate-test-models" })
    // 两种结局都合法：找到宿主自带的 Python 就真去建（这边会失败但也是
    // ok:false），找不到就直接报错。共同点是**一定有 ok 与一句交代**。
    assert.equal(typeof value.ok, "boolean")
    assert.equal(typeof value.home, "string")
    assert.equal(typeof value.modelDir, "string")
    assert.equal(typeof value.backend, "string")
    if (value.ok === false) assert.equal(typeof value.error, "string")
    ctx._disposeAll()
  } finally {
    if (realPython === undefined) delete process.env.UI_LOCATE_PYTHON
    else process.env.UI_LOCATE_PYTHON = realPython
    ctx._disposeAll()
  }
})

// ── runtime.json：Host 与 Python 之间那一条唯一的路 ─────────────────────────
//
// 设置页是 Host 画的，模型目录却要交给 MCP 子进程里的 Python 用。中间只有
// MCP 客户端的 `config.env`，而那段 `!!js` **只在启动时求值一次**——改了设置
// 不重启子进程就读不到。所以插件把选择写进 `<状态目录>/runtime.json`，Python
// 每次解析路径时现读。

test("runtime：writeRuntimeSettings 写出的键与 Python 侧读的键一致", async () => {
  const { writeRuntimeSettings } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    const ok = await writeRuntimeSettings(dir, { modelDir: "E:/models/x", backend: "directml" })
    assert.equal(ok, true)
    const parsed = JSON.parse(readFileSync(join(dir, "runtime.json"), "utf8"))
    assert.deepEqual(parsed, { modelDir: "E:/models/x", backend: "directml" })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("runtime：空值不写进文件，免得 Python 把空串当成有效目录", async () => {
  const { writeRuntimeSettings } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    await writeRuntimeSettings(dir, { modelDir: "", backend: "cpu" })
    const parsed = JSON.parse(readFileSync(join(dir, "runtime.json"), "utf8"))
    assert.deepEqual(parsed, { backend: "cpu" })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("runtime：目录建不出来时返回 false，不抛", async () => {
  const { writeRuntimeSettings } = await import("../plugin/runtime.mjs")
  // 拿一个已存在的**文件**当目录用，mkdir 必然失败。
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  const file = join(dir, "blocker")
  writeFileSync(file, "x")
  try {
    assert.equal(await writeRuntimeSettings(file, { backend: "cpu" }), false)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

// 自定义运行目录只决定 venv 建在哪；Python 只读默认状态目录下的 runtime.json。
// 写到自定义目录里，modelDir / backend 就永远传不过去。

test("runtime：runtimeSettingsHome 取默认目录，缺省时退回 home", async () => {
  const { runtimeSettingsHome } = await import("../plugin/runtime.mjs")
  assert.equal(runtimeSettingsHome({ home: "E:/custom", defaultHome: "D:/data/ui-locate" }), "D:/data/ui-locate")
  // 默认目录与 home 相同：行为与改动前一致。
  assert.equal(runtimeSettingsHome({ home: "D:/data/ui-locate", defaultHome: "D:/data/ui-locate" }), "D:/data/ui-locate")
  assert.equal(runtimeSettingsHome({ home: "E:/custom" }), "E:/custom")
  assert.equal(runtimeSettingsHome({ home: "E:/custom", defaultHome: "" }), "E:/custom")
})

test("runtime：自定义运行目录下 runtime.json 落在默认目录，不落在自定义目录", async () => {
  const { runtimeSettingsHome, writeRuntimeSettings } = await import("../plugin/runtime.mjs")
  const base = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  const defaultHome = join(base, "default")
  const custom = join(base, "custom")
  try {
    const target = { home: custom, defaultHome, modelDir: "E:/models/x", backend: "cpu" }
    assert.equal(await writeRuntimeSettings(runtimeSettingsHome(target), target), true)
    assert.deepEqual(JSON.parse(readFileSync(join(defaultHome, "runtime.json"), "utf8")), {
      modelDir: "E:/models/x",
      backend: "cpu",
    })
    assert.equal(existsSync(join(custom, "runtime.json")), false)
  } finally {
    rmSync(base, { recursive: true, force: true })
  }
})

// 写出去却读不回来，是这条通路最容易漏的一半：界面按默认值渲染、Python 按
// 文件里的值找模型，两边各说一套——用户明明把模型指到现成的那一份，界面却
// 说「模型缺失」，点一下又重新下载 77MB。

test("runtime：readRuntimeSettings 读回写出去的键", async () => {
  const { readRuntimeSettings, writeRuntimeSettings } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    await writeRuntimeSettings(dir, { modelDir: "C:/models/ui-locate", backend: "directml" })
    assert.deepEqual(readRuntimeSettings(dir), {
      modelDir: "C:/models/ui-locate",
      backend: "directml",
    })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("runtime：readRuntimeSettings 对缺失 / 坏文件 / 错类型一律当没设过", async () => {
  const { readRuntimeSettings } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    assert.deepEqual(readRuntimeSettings(dir), {})
    assert.deepEqual(readRuntimeSettings(""), {})

    writeFileSync(join(dir, "runtime.json"), "{ 不是 json")
    assert.deepEqual(readRuntimeSettings(dir), {})

    writeFileSync(join(dir, "runtime.json"), "[1,2,3]")
    assert.deepEqual(readRuntimeSettings(dir), {})

    writeFileSync(join(dir, "runtime.json"), JSON.stringify({ modelDir: 42, backend: "cpu" }))
    assert.deepEqual(readRuntimeSettings(dir), { backend: "cpu" })

    writeFileSync(join(dir, "runtime.json"), JSON.stringify({ modelDir: "", backend: "" }))
    assert.deepEqual(readRuntimeSettings(dir), {})
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("runtime：ensureRuntime 在 pip 已可用时扫掉遗留的 pip wheel", async () => {
  // 老版本会在状态目录里留下 pip-<版本>.whl，已经装好环境的人不会重走
  // bootstrapPip，所以清理必须挂在「pip 已可用」这条分支上。这里用注入的
  // exec 造一个「venv 与 pip 都在」的假环境，只为验证那个文件被删掉。
  const { ensureRuntime, venvPython } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    const home = join(dir, "home")
    // 用包自己那套路径规则，测试在哪跑都成立。
    const python = venvPython(home)
    mkdirSync(join(python, ".."), { recursive: true })
    writeFileSync(python, "")
    writeFileSync(join(home, "pip-26.2.2.whl"), "fake")
    writeFileSync(join(home, "keep-me.txt"), "user file")

    // 假 exec：三件事要回话——版本号（建完 venv 后问一次）、pip 版本、
    // 其余一律成功。execFile 的回调是 (error, stdout, stderr)，给的是字符串
    // 不是对象。venv 已存在，所以不会真的去跑 `python -m venv`。
    const exec = (file, args, options, callback) => {
      const done = typeof options === "function" ? options : callback
      let text = ""
      if (args.includes("--version")) text = "pip 26.2.2\n"
      else if (args.join(" ").includes("sys.version")) text = "3.12.13\n"
      setTimeout(() => done(null, text, ""), 0)
    }
    const result = await ensureRuntime({
      home,
      modelDir: join(dir, "models"),
      pythonExe: python,
      packageRoot: dir,
      backend: "cpu",
      exec,
      // venv 的解释器和模型都当作已存在：前者跳过建 venv，后者跳过下载。
      exists: (path) => path === python || path.endsWith(".onnx"),
    })
    assert.equal(result.ok, true, JSON.stringify(result))
    assert.equal(existsSync(join(home, "pip-26.2.2.whl")), false, "遗留的 wheel 应该被删掉")
    assert.equal(existsSync(join(home, "keep-me.txt")), true, "别的文件不能碰")
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("runtime：Windows 上 windows-capture 用 --no-deps 单独装，失败也不中断", async () => {
  const { ensureRuntime, venvPython } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    const home = join(dir, "home")
    const python = venvPython(home)   // runtimePlan 按宿主平台算路径
    mkdirSync(join(python, ".."), { recursive: true })
    writeFileSync(python, "")
    const calls = []
    const exec = (file, args, options, callback) => {
      const done = typeof options === "function" ? options : callback
      calls.push(args)
      let text = ""
      if (args.includes("--version")) text = "pip 26.2.2\n"
      else if (args.join(" ").includes("sys.version")) text = "3.12.13\n"
      if (args.some((a) => String(a).startsWith("windows-capture"))) {
        setTimeout(() => done(Object.assign(new Error("no wheel"), { code: 1 }), "", "no wheel"), 0)
        return
      }
      setTimeout(() => done(null, text, ""), 0)
    }
    const result = await ensureRuntime({
      home, modelDir: join(dir, "models"), pythonExe: python, packageRoot: dir,
      backend: "cpu", exec, platform: "win32",
      exists: (path) => path === python || path.endsWith(".onnx"),
    })
    assert.equal(result.ok, true, JSON.stringify(result))
    const wc = calls.find((a) => a.some((x) => String(x).startsWith("windows-capture")))
    assert.ok(wc, "应当装 windows-capture")
    assert.ok(wc.includes("--no-deps"), wc.join(" "))
    const deps = calls.find((a) => a.includes("opencv-python-headless"))
    assert.ok(deps && !deps.some((x) => String(x).startsWith("windows-capture")), "不能混进主依赖那一步")
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("runtime：两档依赖与 pyproject 的 dependencies 对得上", async () => {
  // runtime.mjs 里那两档是手写的，pyproject 里那份也是手写的，两边迟早会漂。
  // 漂了以后本地 `pip install -e .` 装得齐、插件安装器却少装一个——正是最难
  // 查的那种 bug。这里只比「包名」：版本号与 marker 由各自那一份负责。
  const { ESSENTIAL_DEPS, OPTIONAL_DEPS, COMMON_DEPS } = await import("../plugin/runtime.mjs")
  const name = (spec) => spec.split(";")[0].trim().match(/^[A-Za-z0-9_.\-]+/)[0].toLowerCase()

  assert.equal(new Set(COMMON_DEPS).size, COMMON_DEPS.length, "同一条不许出现在两档里")
  assert.deepEqual(COMMON_DEPS, [...ESSENTIAL_DEPS, ...OPTIONAL_DEPS])

  // pyproject.toml 是 CRLF，先归一化，否则下面的切片标记找不到、会切到文件尾
  const toml = readFileSync(join(ROOT, "pyproject.toml"), "utf8").replace(/\r\n/g, "\n")
  const blockText = toml.slice(toml.indexOf("dependencies = ["), toml.indexOf("]\n\n[project.optional-dependencies]"))
  // 这一段里带引号的只有依赖声明本身，注释是纯文本
  const declared = new Set([...blockText.matchAll(/"([^"]+)"/g)].map((m) => name(m[1])))
  // ORT 与 CUDA 那几行由 `backendPackages()` 另外加，不属于这两档
  const elsewhere = new Set(["onnxruntime", "onnxruntime-directml"].map(name))

  for (const spec of COMMON_DEPS) {
    assert.ok(declared.has(name(spec)), `pyproject 里没有 ${spec}`)
  }
  for (const dep of declared) {
    if (elsewhere.has(dep)) continue
    assert.ok(COMMON_DEPS.some((spec) => name(spec) === dep), `runtime.mjs 里没有 ${dep}`)
  }
})

// ── 设置页那条链：degraded 要真的走到界面上 ────────────────────────────────
//
// 上一版把 `degraded` 只放在 `ui_locate_setup` 的返回里，设置页压根没有这条
// 数据通路，而文档却写着「设置页会写明少了什么」。所以这里从 HTTP 路由往下锁：
// `/setup` 之后 `/progress` 必须带着可选依赖的失败名单。

/** 造一个够用的 req：`readJson` 只用到 async iterator。 */
function fakeReq(method, url, body) {
  const text = body === undefined ? "" : JSON.stringify(body)
  const chunks = text === "" ? [] : [Buffer.from(text)]
  return {
    method,
    url,
    headers: { host: "127.0.0.1:7788" },
    socket: { destroyed: false },
    async *[Symbol.asyncIterator]() {
      for (const chunk of chunks) yield chunk
    },
  }
}

/** 造一个够用的 res：只记下状态码与 JSON。 */
function fakeRes() {
  return {
    status: 0,
    payload: undefined,
    writeHead(status) {
      this.status = status
    },
    end(body) {
      this.payload = JSON.parse(body)
    },
  }
}

test("api：可选依赖的降级名单会进 job，设置页才看得到", async () => {
  const { createApi } = await import("../plugin/api.mjs")
  const api = createApi({
    plan: () => ({ home: "H", modelDir: "M" }),
    inspect: async () => ({ venv: true, model: true }),
    setup: async () => ({ ok: true, steps: [], degraded: ["rapidocr>=3.0"] }),
  })

  const startRes = fakeRes()
  await api(fakeReq("POST", "/api/ui-locate/setup", {}), startRes, undefined)
  assert.equal(startRes.status, 200, JSON.stringify(startRes.payload))
  assert.equal(startRes.payload.job.state, "running")

  // 任务在后台跑；让它把微任务走完，再去问进度。
  let progress = startRes.payload.job
  for (let i = 0; i < 20 && progress.state === "running"; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 5))
    const res = fakeRes()
    await api(fakeReq("GET", "/api/ui-locate/progress"), res, undefined)
    progress = res.payload
  }

  assert.equal(progress.state, "done", JSON.stringify(progress))
  assert.deepEqual(progress.degraded, ["rapidocr>=3.0"], "降级名单没走到设置页")
})

test("api：一直是空的 job 也不能缺 degraded 这个键", async () => {
  const { createApi } = await import("../plugin/api.mjs")
  const api = createApi({
    plan: () => ({ home: "H", modelDir: "M" }),
    inspect: async () => ({ venv: false, model: false }),
  })
  const res = fakeRes()
  await api(fakeReq("GET", "/api/ui-locate/status"), res, undefined)
  assert.equal(res.status, 200)
  // 界面按 `Array.isArray(job.degraded)` 判断，缺键与空数组在 React 那边一样，
  // 但 `/status` 是外部也能读的接口，形状要稳定。
  assert.deepEqual(res.payload.job.degraded, [])
})

// ── 下载韧性：多源、断点续传、校验 ──────────────────────────────────────────
//
// 坏网络下首装失败是真实反馈里最常见的一条。旧实现只有一个地址、失败就把
// `.part` 删掉从头再来、也不校验内容，所以用户看到的只是同一句「下载中断」
// 反复出现。下面锁定四件事：换源、续传、服务器不认 Range 时别拼坏文件、
// 校验不符要重来。全部用注入的 fetch，不打真实网络。

/** 造一个空目录，返回目标文件路径。 */
function downloadTarget() {
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-dl-"))
  return { dir, file: join(dir, "model.onnx") }
}

/**
 * 造一个真 `Response`。
 *
 * `download` 里走的是 `Readable.fromWeb(response.body)`，所以要给真的 web
 * stream；`{ status, ok, headers }` 也必须是真对象，手搓一个是不够的。
 */
function streamResponse(bytes, { status = 200, headers = {} } = {}) {
  return new Response(new Uint8Array(bytes), { status, headers: new Headers(headers) })
}

test("download：第一个源挂了会用第二个源，且报错里点得出域名", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  const seen = []
  const fetch = async (url) => {
    seen.push(url)
    if (url.includes("primary")) throw new Error("ECONNREFUSED")
    return streamResponse([1, 2, 3])
  }
  try {
    const got = await download(["https://primary.test/a.onnx", "https://mirror.test/a.onnx"], file, {
      fetch,
      sleep: async () => {},
    })
    assert.equal(got.ok, true, JSON.stringify(got))
    assert.equal(got.url, "https://mirror.test/a.onnx")
    assert.equal(seen.filter((u) => u.includes("primary")).length, 2, "每个源默认试两次")
    assert.deepEqual([...readFileSync(file)], [1, 2, 3])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("download：全都不通时报错要点出试过几个源、分别挂在哪", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  const fetch = async () => {
    throw new Error("ECONNREFUSED")
  }
  try {
    const got = await download(["https://a.test/x", "https://b.test/x"], file, { fetch, sleep: async () => {} })
    assert.equal(got.ok, false)
    assert.match(got.error, /已试 2 个源/)
    assert.match(got.error, /a\.test/)
    assert.match(got.error, /b\.test/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("download：404 不重试同一个源，直接换下一个", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  let primary = 0
  const fetch = async (url) => {
    if (url.includes("primary")) {
      primary += 1
      return streamResponse([], { status: 404 })
    }
    return streamResponse([5])
  }
  try {
    const got = await download(["https://primary.test/x", "https://mirror.test/x"], file, { fetch, sleep: async () => {} })
    assert.equal(got.ok, true, JSON.stringify(got))
    assert.equal(primary, 1, "404 换几次都一样，不该耗掉整轮重试")
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("download：残留的 .part 会带 Range 续传，服务器认了就追加", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  writeFileSync(`${file}.part`, Buffer.from([1, 2, 3]))
  let range
  const fetch = async (url, init) => {
    range = init?.headers?.range
    return streamResponse([4, 5], { status: 206, headers: { "content-length": "2" } })
  }
  try {
    const got = await download("https://mirror.test/a.onnx", file, { fetch })
    assert.equal(range, "bytes=3-", "断点位置要从 .part 的真实大小来")
    assert.equal(got.ok, true, JSON.stringify(got))
    assert.deepEqual([...readFileSync(file)], [1, 2, 3, 4, 5])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("download：服务器不认 Range（回 200）就从头覆盖写", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  writeFileSync(`${file}.part`, Buffer.from([9, 9, 9]))
  const fetch = async () => streamResponse([1, 2], { status: 200 })
  try {
    const got = await download("https://mirror.test/a.onnx", file, { fetch })
    assert.equal(got.ok, true, JSON.stringify(got))
    // 追加写会得到 [9,9,9,1,2]——尺寸看着还挺对，内容全错。
    assert.deepEqual([...readFileSync(file)], [1, 2])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("download：sha256 不符就丢掉这份、换下一个源重下", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  const wanted = createHash("sha256").update(Buffer.from([1, 2, 3])).digest("hex")
  const fetch = async (url) =>
    url.includes("bad") ? streamResponse([7, 7, 7]) : streamResponse([1, 2, 3])
  try {
    const got = await download(["https://bad.test/a", "https://good.test/a"], file, { fetch, sha256: wanted })
    assert.equal(got.ok, true, JSON.stringify(got))
    assert.equal(got.url, "https://good.test/a")
    assert.deepEqual([...readFileSync(file)], [1, 2, 3])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("download：已经下完的 .part 不必重下一遍", async () => {
  const { download } = await import("../plugin/runtime.mjs")
  const { dir, file } = downloadTarget()
  const bytes = [1, 2, 3]
  const wanted = createHash("sha256").update(Buffer.from(bytes)).digest("hex")
  writeFileSync(`${file}.part`, Buffer.from(bytes))
  let calls = 0
  const fetch = async () => {
    calls += 1
    return streamResponse(bytes)
  }
  try {
    const got = await download("https://mirror.test/a.onnx", file, {
      fetch,
      sha256: wanted,
      expectedBytes: bytes.length,
    })
    assert.equal(got.ok, true, JSON.stringify(got))
    assert.equal(got.reused, true)
    assert.equal(calls, 0, "内容已经对了就别再下一遍")
    assert.deepEqual([...readFileSync(file)], bytes)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("integrity：Low 给出警告，High / medium+ 不给，读不到就不猜", async () => {
  const { integrityFacts } = await import("../plugin/runtime.mjs")
  const low = integrityFacts(0x1000, false)
  assert.equal(low.level, "low")
  assert.equal(low.warnings.length, 1, "Low 必须有一句人话")
  assert.ok(!low.ui_access)

  assert.deepEqual(integrityFacts(0x3000, false).warnings, [])
  assert.equal(integrityFacts(0x3000, false).level, "high")
  assert.equal(integrityFacts(0x2000, false).level, "medium")
  assert.equal(integrityFacts(0x2100, false).level, "medium+", "0x2100 与 0x2000 只差一档")

  const unknown = integrityFacts(null, false)
  assert.equal(unknown.level, undefined)
  assert.deepEqual(unknown.warnings, [], "读不到就别编一个级别出来")
})

test("runtime：可选依赖失败只降级，不把整次安装判死", async () => {
  // rapidocr / dxcam 都是函数内部现 import 的（locate.py:86、capture.py:164），
  // 缺了服务照样起得来。坏网络下它们恰恰最容易失败，让它们挡住整个安装，
  // 用户就一个功能都用不上。
  const { ensureRuntime, venvPython } = await import("../plugin/runtime.mjs")
  const dir = mkdtempSync(join(tmpdir(), "ui-locate-rt-"))
  try {
    const home = join(dir, "home")
    // 不加 platform：`runtimePlan` 按**宿主**算解释器路径，这里必须跟它一致，
    // 否则 exists() 认不出 venv，会白白去建一个。
    const python = venvPython(home)
    mkdirSync(join(python, ".."), { recursive: true })
    writeFileSync(python, "")
    const calls = []
    const exec = (file, args, options, callback) => {
      calls.push(args)
      const done = typeof options === "function" ? options : callback
      let text = ""
      if (args.includes("--version")) text = "pip 26.2.2\n"
      else if (args.join(" ").includes("sys.version")) text = "3.12.13\n"
      if (args.some((a) => String(a).startsWith("rapidocr"))) {
        setTimeout(() => done(Object.assign(new Error("no rapidocr"), { code: 1 }), "", "no rapidocr"), 0)
        return
      }
      setTimeout(() => done(null, text, ""), 0)
    }
    const result = await ensureRuntime({
      home,
      modelDir: join(dir, "models"),
      pythonExe: python,
      packageRoot: dir,
      backend: "cpu",
      exec,
      platform: "linux",
      exists: (path) => path === python || path.endsWith(".onnx"),
    })
    // 逐个安装：一个可选包装不上不该连累另一个
    const dxcamAlone = calls.some(
      (a) => a.some((x) => String(x).startsWith("dxcam")) && !a.some((x) => String(x).startsWith("rapidocr")),
    )
    assert.ok(dxcamAlone, `dxcam 应该单独一次安装：${JSON.stringify(calls)}`)
    assert.equal(result.ok, true, JSON.stringify(result))
    assert.deepEqual(result.degraded, ["rapidocr>=3.0"], "只记失败的那条")
    // 必需依赖不能混进降级名单
    assert.ok(!result.degraded.some((spec) => spec.includes("opencv")), JSON.stringify(result.degraded))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

// ── 收尾 ───────────────────────────────────────────────────────────────────

test("全部用例已跑完", () => {
  assert.equal(failed, 0, `失败 ${failed} 条`)
  assert.ok(passed > 0, "一条都没跑起来")
})

// ── 自带的 defineTool ───────────────────────────────────────────────────────
//
// 这组测试的对象是 `plugin/tool.mjs`，不是 DSH 的实现。它存在的理由：官方
// `defineTool` 在 `@deepseek-ai/dsh-tools` 里，而那个包**不在插件能解析到的
// 位置**（profile 的 `node_modules/@deepseek-ai/` 下只有 cosmokit 与
// schemastery），插件里 import 它会在装上那一刻 ERR_MODULE_NOT_FOUND。所以
// 本仓库自己实现一份，并把宿主那几条会让插件起不来的硬规则一起搬进来。

test("tool：漏写 additionalProperties 的 object 当场报错", async () => {
  const { defineTool } = await import("../plugin/tool.mjs")
  assert.throws(
    () =>
      defineTool({
        name: "x",
        parameters: { type: "object", additionalProperties: false, properties: {} },
        // 顶层写全、只有嵌套那个漏写，这样报错里只会出现一个位置。
        output: {
          schema: {
            type: "object",
            additionalProperties: true,
            properties: { a: { type: "object" } },
          },
          render: () => [],
        },
        execute: async () => ({}),
      }),
    /^TypeError: unsupported JSON schema: schema\.properties\.a\.additionalProperties must be explicitly true or false$/,
  )
})

test("tool：嵌套 object 也要求 additionalProperties", async () => {
  const { defineTool } = await import("../plugin/tool.mjs")
  assert.throws(
    () =>
      defineTool({
        name: "x",
        parameters: { type: "object", additionalProperties: false, properties: {} },
        output: {
          schema: {
            type: "object",
            additionalProperties: true,
            properties: { outer: { type: "object", additionalProperties: true, properties: { inner: { type: "object" } } } },
          },
          render: () => [],
        },
        execute: async () => ({}),
      }),
    /schema\.properties\.outer\.properties\.inner\.additionalProperties/,
  )
})

test("tool：output 缺 render 报错", async () => {
  const { defineTool } = await import("../plugin/tool.mjs")
  assert.throws(
    () =>
      defineTool({
        name: "x",
        parameters: { type: "object", additionalProperties: false, properties: {} },
        output: { schema: { type: "object", additionalProperties: true } },
        execute: async () => ({}),
      }),
    /must declare output \{ schema, render \}/,
  )
})

test("tool：timeoutMs 必须是正有限数", async () => {
  const { defineTool } = await import("../plugin/tool.mjs")
  const make = (timeoutMs) =>
    defineTool({
      name: "x",
      parameters: { type: "object", additionalProperties: false, properties: {} },
      output: { schema: { type: "object", additionalProperties: true }, render: () => [] },
      timeoutMs,
      execute: async () => ({}),
    })
  assert.throws(() => make(0), /timeoutMs must be a positive finite number/)
  assert.throws(() => make(-1), /timeoutMs must be a positive finite number/)
  assert.throws(() => make(Number.NaN), /timeoutMs must be a positive finite number/)
  assert.equal(make(1000).timeoutMs, 1000)
})

test("tool：execute 之前按 parameters 校验实参", async () => {
  const { defineTool, ToolArgsError } = await import("../plugin/tool.mjs")
  const tool = defineTool({
    name: "x",
    description: "d",
    parameters: {
      type: "object",
      additionalProperties: false,
      properties: { action: { type: "string" } },
      required: ["action"],
    },
    output: { schema: { type: "object", additionalProperties: true }, render: () => [] },
    async execute(args) {
      return { got: args.action }
    },
  })
  // 正常路径
  assert.deepEqual(await tool.execute({ action: "check" }), { got: "check" })
  // 类型错
  await assert.rejects(() => tool.execute({ action: 1 }), (error) => {
    assert.ok(error instanceof ToolArgsError)
    assert.match(error.message, /"action" must be a string/)
    return true
  })
  // 必填缺失
  await assert.rejects(() => tool.execute({}), /"action" is required/)
  // 传了非对象
  await assert.rejects(() => tool.execute("nope"), /arguments must be an object/)
})

test("tool：environment 原样透传，不给就不带这个键，乱写当场拒", async () => {
  const { defineTool } = await import("../plugin/tool.mjs")
  const base = {
    name: "x",
    parameters: { type: "object", additionalProperties: false, properties: {} },
    output: { schema: { type: "object", additionalProperties: true }, render: () => [] },
    execute: async () => ({}),
  }
  for (const environment of ["bound", "explicit", "independent"]) {
    assert.equal(defineTool({ ...base, environment }).environment, environment)
  }
  assert.ok(!("environment" in defineTool(base)), "没声明就别替宿主假设")
  assert.throws(() => defineTool({ ...base, environment: "remote" }), /environment must be one of/)
})

test("tool：返回的定义只有宿主认得的字段", async () => {
  const { defineTool } = await import("../plugin/tool.mjs")
  const tool = defineTool({
    name: "x",
    description: "d",
    parameters: { type: "object", additionalProperties: false, properties: {} },
    output: { schema: { type: "object", additionalProperties: true }, render: () => [] },
    presentCall: () => ({ card: "generic" }),
    execute: async () => ({}),
  })
  // 多一个 __tool 之类的字段宿主不管，但这里刻意不带——带了就说明是桩的残留。
  assert.deepEqual(
    Object.keys(tool).sort(),
    ["description", "execute", "name", "output", "parameters", "presentCall"],
  )
})
