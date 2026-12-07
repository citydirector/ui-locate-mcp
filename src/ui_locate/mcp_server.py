"""ui-locate MCP：把本机视觉定位引擎包装成 MCP 工具。

**架构：MCP 进程是薄客户端，不做推理。**

为什么不在这里直接跑模型：
  实测每个新进程的首次 CUDA 卷积都要 ~35 秒（cuDNN 要为 113 个卷积层逐一
  枚举算法，8GB 卡上绕不过去；DirectML 约 2 秒，但常驻的结构照旧）。MCP
  进程会被宿主反复拉起，如果它自己加载模型，每次握手都要等半分钟——工具
  调用的超时都撑不到。
  所以推理在常驻 HTTP 服务里做一次、一直活着；MCP 进程只管转发，启动是毫秒级。

  服务没起来时，本进程会自动在后台拉起它（首次预热较慢），
  之后的调用就都是几十到几百毫秒。

**边界：能动手，但不保证动手生效。**
  想只拿坐标，用 `locate_text` / `detect_elements` / `find_all`，再自己调
  `cua_driver_native__click(scope="desktop", x=, y=)`，或者交给 cua-windows
  （DSH computer-use bundle 的 `cua_run_code`；它的坐标相对所选窗口，要减去窗口
  原点）。挂载了 cua-windows 时，普通桌面程序的后台点击归它；ui-locate 管定位、
  白名单 / UIA / 弹窗改投（delivery="background"）、游戏与 adb。两条后台通道
  不共享按住的键位，不要在同一个窗口上交替使用。
  想让一次调用把「找 → 做 → 验」走完，用 `ui_locate_act` / `ui_locate_steps`。
  后者会回带独立的 `verified`：`true` 才算看到效果，`false` 是确实没变化，
  `null` 是**没法判断**（抓屏被拦）。判成败看 `verified`，不要只看 `ok`。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from ui_locate import config, managed, owner_watch

ROOT = config.state_dir()


DEFAULT_BASE = config.base_url()
SERVER_MODULE = "ui_locate.server"

mcp = FastMCP("ui-locate")

_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        # 超时给足：全屏 full 模式 OCR 要两秒多，首次拉起还要等预热
        #
        # `trust_env=False` 不是可选项。默认 httpx 会读 `HTTP_PROXY` /
        # `ALL_PROXY` 这些环境变量，于是访问 `127.0.0.1:7788` 的请求会被送去
        # 本机代理——探活永远看不到自己的服务，而且代理可能回 503 或干脆挂住。
        # 本机服务不该走代理，这一条与「系统设了代理」无关。
        _client = httpx.Client(base_url=DEFAULT_BASE, timeout=180.0, trust_env=False)
    return _client


def _probe() -> dict[str, Any] | None:
    """服务活着就返回 /health，否则 None。短超时，不要卡住。"""
    try:
        with httpx.Client(timeout=3.0, trust_env=False) as client:
            r = client.get(f"{DEFAULT_BASE}/health")
            if r.status_code == 200:
                return r.json()
    except Exception:
        pass
    return None


def _console_free_python() -> str:
    """挑一个不会弹控制台的解释器。

    为什么必须换：`python.exe` 是 **Console 子系统**程序，Windows 启动它时
    一定会分配一个控制台（哪怕 `CREATE_NO_WINDOW`，也只是把窗口藏起来，
    conhost.exe 照样挂上去，进程列表里能看见）。要真正不碰控制台，只能用
    `pythonw.exe` —— 它是 **Windows 子系统**，压根不分配控制台。

    实测本机 venv 里有 pythonw.exe；万一没有（某些精简安装），退回 python.exe，
    此时至少 `CREATE_NO_WINDOW` 能保证窗口不可见，只是会留一个 conhost。
    """
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


# 最近一次拉起失败的原因；ensure_ready 据此立刻报错，而不是空等到超时
_SPAWN_ERROR = ""


def _spawn_server() -> subprocess.Popen | None:
    """在后台拉起常驻服务（独立进程，跟着 Host 走，不跟着本进程走）。

    用 DETACHED_PROCESS 让它脱离 MCP 进程的生命周期：插件重载、MCP 重连时
    不该把预热好的服务一起杀掉，否则下次又要等一轮预热（CUDA 约 35 秒）。
    代价是它也失去了父进程的死亡通知 —— 所以寿命改由 `owner_watch` 盯着
    Host（pid 来自环境变量 `UI_LOCATE_OWNER_PID`，子进程直接继承）：Host
    在，服务就在；Host 退出，服务自己收工。没有这一层，DSH 关掉之后
    pythonw 会一直留在进程列表里，只能手动结束。

    三件事一起做，才能做到「不弹窗、不留 conhost」：
      1. 用 pythonw.exe（Windows 子系统，不分配控制台）；
      2. CREATE_NO_WINDOW（双保险，也给退回 python.exe 时兜底）；
      3. 三路 stdio 一律 DEVNULL —— 只要有可继承的句柄，就还有可能挂上控制台。

    日志写不进去时**不能因此拉不起服务**。曾经就是这里直接 `open()`，在只读
    的运行目录里抛 `PermissionError`，而错误信息只提了一个日志文件名，看起来
    像权限问题而不是「服务没起来」。现在失败就退回 DEVNULL：没有日志总比没有
    定位能力强。
    """
    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
            | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
            | 0x08000000  # CREATE_NO_WINDOW
        )

    log_dir = Path(ROOT)
    out = err = subprocess.DEVNULL
    opened: list[Any] = []
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        out = open(log_dir / "server.log", "ab")
        opened.append(out)
        err = open(log_dir / "server.err.log", "ab")
        opened.append(err)
    except OSError:
        for handle in opened:
            try:
                handle.close()
            except OSError:
                pass
        out = err = subprocess.DEVNULL

    cmd = [_console_free_python(), "-m", SERVER_MODULE]
    try:
        return subprocess.Popen(  # noqa: S603
            cmd,
            cwd=str(ROOT),
            stdout=out,
            stderr=err,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    except OSError as exc:
        global _SPAWN_ERROR
        _SPAWN_ERROR = f"{type(exc).__name__}: {exc}（命令 {cmd}，工作目录 {ROOT}）"
        return None
    finally:
        for handle in opened:
            try:
                handle.close()
            except OSError:
                pass


def _log_tail(name: str, limit: int = 800) -> str:
    """读日志尾部；读不到就返回空串。"""
    try:
        text = (Path(ROOT) / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


def _check_contract(h: dict[str, Any]) -> dict[str, Any]:
    """托管模式下的握手校验。返回 h（便于链式使用）。

    为什么必须显式比较而不是"试试看"：MCP 进程与 HTTP 服务是**两个进程**，
    各自读自己的环境变量。常见错配是"Host 设了变量，但连上的是上一次留下
    的 legacy 服务"。这时桌面工具会被服务端 403 挡住——模型看到的却是一条
    含混的失败，而真实原因是两个进程的托管状态不一致。

    这类错误必须一次说清楚，因为它的修法只有一个：重启服务，让它继承新
    环境。版本不一致同理：旧服务对 /locate-image 只会回 404。
    """
    if not managed.enabled():
        return h
    if h.get("managed") is not True:
        raise RuntimeError(
            "托管状态不一致：本 MCP 进程是托管的（UI_LOCATE_CUA_MANAGED=1），"
            f"但 {DEFAULT_BASE} 上的服务不是（health.managed={h.get('managed')!r}）。"
            "那多半是一个旧的 legacy 实例还占着端口——它对桌面能力的限制不生效，"
            "所以不能用。请结束该进程后重启服务（新进程会继承托管变量）。"
        )
    version = h.get("contractVersion")
    if version != managed.CONTRACT_VERSION:
        raise RuntimeError(
            f"契约版本不一致：MCP 需要 contractVersion={managed.CONTRACT_VERSION}，"
            f"服务返回 {version!r}。旧服务不理解 /locate-image v1，请重启服务。"
        )
    return h


# 拉起服务这一段只能有一个人在做：后台预热还没完、第一个工具调用就来了的话，
# 两边都看到「没就绪」，会各拉一个服务进程。
_READY_LOCK = threading.Lock()

# 等预热的探测间隔。试过 0.25 秒，冷启动总耗时没有可测差别（7.1s 对 7.2s），维持 1 秒。
_POLL_S = 1.0


def ensure_ready(wait_s: float = 120.0) -> dict[str, Any]:
    """确保服务可用。必要时拉起并等待预热完成。"""
    h = _probe()
    if h and h.get("ready"):
        return _check_contract(h)
    with _READY_LOCK:
        return _start_and_wait(wait_s)


def _start_and_wait(wait_s: float) -> dict[str, Any]:
    h = _probe()  # 拿到锁之前，可能已经有人把它拉起来了
    if h and h.get("ready"):
        return _check_contract(h)

    child = _spawn_server()
    if child is None:
        # 进程根本没起来（解释器不在、工作目录不存在……）。以前这里照样等满
        # wait_s，两分钟后只报「没就绪」，真正的原因被吞掉了。
        raise RuntimeError(f"拉不起 ui-locate 服务：{_SPAWN_ERROR or '未知原因'}")

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(_POLL_S)
        h = _probe()
        if h and h.get("ready"):
            return _check_contract(h)

        # 进程已经退出就别再等到超时了——多等 120 秒只会让人以为在预热。
        # 典型死因：端口被占、模型路径不对、venv 里缺包。
        if child is not None and child.poll() is not None:
            tail = _log_tail("server.err.log") or _log_tail("server.log")
            raise RuntimeError(
                f"ui-locate 服务启动后退出了（exit={child.returncode}）。"
                + (f"日志尾部：{tail}" if tail else f"日志在 {ROOT / 'server.err.log'}。")
            )

    raise RuntimeError(
        f"ui-locate 服务在 {wait_s:.0f}s 内没有就绪（{DEFAULT_BASE}）。"
        "首次启动要预热模型（CUDA 约 35 秒，DirectML 约 2 秒）；若持续失败，看 "
        f"{ROOT / 'server.err.log'}。"
    )


def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    ensure_ready()
    r = _http().post(path, json=payload)
    if r.status_code != 200:
        raise RuntimeError(f"{path} 返回 {r.status_code}: {r.text[:400]}")
    return r.json()


def _post_any(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST 并解析 JSON，不看状态码。

    /act 与 /steps 把「指令写错了」报成 400，那是**有效回答**不是故障：
    里面带着「第几步、什么原因」这些模型必须看到的信息。用 _post 会把它
    变成一条 RuntimeError 字符串，结构化信息全丢。
    """
    ensure_ready()
    r = _http().post(path, json=payload)
    try:
        body = r.json()
    except ValueError:
        return {"ok": False, "error": f"/act 返回 {r.status_code}，且不是 JSON：{r.text[:300]}"}
    if not isinstance(body, dict):
        return {"ok": False, "error": f"/act 返回了 {type(body).__name__}，期望对象"}
    body.setdefault("status", r.status_code)
    return body


# ── 工具 ────────────────────────────────────────────────────────────────────


def _managed_refusal(tool: str) -> str | None:
    """托管模式下桌面工具的直接回包；独立模式返回 None。

    这是**提前告知**，不是防线：真正作数的是 HTTP 服务进程自己的环境变量
    （见 managed.py 的说明）。多做这一层，是为了让模型拿到结构化的 code 与
    hint，而不是一条 ``/locate 返回 403`` 的字符串——后者看起来像服务坏了。
    """
    if not managed.enabled():
        return None
    return json.dumps(managed.refusal(tool, method="MCP"), ensure_ascii=False)


# ── 入参校验 ────────────────────────────────────────────────────────────────
#
# MCP 客户端把布尔序列化成字符串是常见行为（经 JSON-RPC 中转时尤其如此）：
# 传到达里的是 `"false"`，而不是 `False`。**`bool("false")` 是 True**，所以
# 只要有一处裸 `bool(...)` 或者 `if not value`，开关就会反向——真机上表现为
# 「text=false 却强制 OCR」「cells=false 却照样补格子」，而且不报错。
#
# 三个函数的口径一致：能确定就转换，确定不了就抛 ValueError（带字段名），
# 绝不猜。`"maybe"`、空串、未知类型都不是「大概算开」。

_BOOL_WORDS = {
    "true": True,
    "1": True,
    "yes": True,
    "on": True,
    "false": False,
    "0": False,
    "no": False,
    "off": False,
}


def _as_bool(value: object, field: str) -> bool:
    """把入参判成布尔；判不了就抛 ValueError（带字段名）。

    接受 `bool`、白名单内的字符串（大小写与首尾空白容错）、以及数字 0/1。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _BOOL_WORDS:
            return _BOOL_WORDS[token]
    raise ValueError(
        f"{field} 需要布尔值（true/false/1/0/yes/no/on/off），收到 {value!r}"
    )


def _as_int(value: object, field: str) -> int:
    """把入参判成整数；判不了就抛 ValueError（带字段名）。"""
    if isinstance(value, bool):
        raise ValueError(f"{field} 需要整数，收到的却是布尔 {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError(f"{field} 需要整数，收到小数 {value!r}")
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            raise ValueError(f"{field} 需要整数，收到 {value!r}") from None
    raise ValueError(f"{field} 需要整数，收到 {value!r}")


def _as_float(value: object, field: str) -> float:
    """把入参判成数字（float）；判不了就抛 ValueError（带字段名）。"""
    if isinstance(value, bool):
        raise ValueError(f"{field} 需要数字，收到的却是布尔 {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            raise ValueError(f"{field} 需要数字，收到 {value!r}") from None
    raise ValueError(f"{field} 需要数字，收到 {value!r}")


@mcp.tool()
def locate_text(
    text: str,
    conf: float = 0.25,
    text_mode: str = "",
    monitor: str = "",
    smart: bool = True,
) -> str:
    """按屏幕上的文字找到它的精确像素坐标。

    这是最常用的工具：给一段界面文字（按钮名、菜单项、标题），返回它的中心坐标，
    调用方拿坐标去点。坐标是算出来的，不是估的。

    参数：
      text       要查找的文字，如 "保存"、"编辑"、"插件"
      conf       检测置信度下限，默认 0.25；找不到时降到 0.15 再试
      text_mode  不给（默认）：先 mosaic（只认控件区域，快 2~4 倍），没找到再整页 OCR 找一次；
                 "mosaic" / "full"：只用这一种，不回退
      monitor    找哪块屏：""（默认，整个虚拟桌面）/ "primary" / "0" / "1" /
                 设备名如 "\\\\.\\DISPLAY2"
      smart      内容感知切块（对齐切缝、跳过空白块），默认 True

    返回 JSON：{ok, matched, score, x, y, w, h, elements, origin}
      x / y 已经是**屏幕绝对坐标**，可直接交给
      `cua_driver_native__click(scope="desktop", x=x, y=y)`；交给 cua-windows
      （`cua_run_code`）时它要的是相对所选窗口的坐标，先减去窗口左上角。
      副屏原点为负时也已算进去，调用方不必再换算。

    排序规则：完全相等 > 以查询词开头/结尾 > 包含；同档内「文字长度越接近
    查询词」越优先，然后才看置信度。控件名天然短，长度比 conf 可靠。
    """
    _refused = _managed_refusal("locate_text")
    if _refused:
        return _refused
    payload: dict[str, Any] = {
        "text": text,
        "conf": _as_float(conf, "conf"),
        "smart": _as_bool(smart, "smart"),
    }
    # 只在调用方真的给了才传：服务端把「带了 text_mode」当成显式指定、不做整页回退
    if text_mode:
        payload["text_mode"] = text_mode
    if monitor:
        payload["monitor"] = monitor
    res = _post("/locate", payload)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def detect_elements(
    conf: float = 0.3,
    text_mode: str = "mosaic",
    tiled: bool = True,
    monitor: str = "",
    smart: bool = True,
) -> str:
    """抓当前屏幕，列出所有可点元素的坐标与文字。

    用于「我不知道目标叫什么」的场合：先看一眼屏幕上有什么。
    结果里带文字的排在前面。

    参数：
      conf       置信度下限，默认 0.3
      text_mode  "mosaic"（默认，快）或 "full"（认得更全，慢）
      tiled      分块检测，能找回小图标，默认 True
      monitor    ""（整个虚拟桌面）/ "primary" / "0" / "1" / 设备名
      smart      内容感知切块，默认 True

    返回 JSON：{size, origin, elements:[{cx, cy, w, h, conf, text}],
              detect_ms, ocr_ms, tiles}
      cx / cy 是屏幕绝对坐标，origin 是这张图左上角的屏幕坐标。
    """
    _refused = _managed_refusal("detect_elements")
    if _refused:
        return _refused
    payload: dict[str, Any] = {
        "conf": _as_float(conf, "conf"),
        "text_mode": text_mode,
        "tiled": _as_bool(tiled, "tiled"),
        "smart": _as_bool(smart, "smart"),
    }
    if monitor:
        payload["monitor"] = monitor
    res = _post("/detect", payload)
    for it in res.get("elements", []):
        for k in ("cx", "cy", "w", "h", "conf"):
            if k in it:
                it[k] = round(float(it[k]), 1)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def list_monitors() -> str:
    """列出所有显示器及其坐标几何。

    多显示器场景下先调这个，确认要操作的是哪一块、坐标原点在哪。
    副屏原点可能是负数（主屏在右、副屏在左时的典型布局），这直接影响
    坐标换算 —— 返回的 x/y 已把 origin 算进去，是屏幕绝对坐标。

    返回 JSON：{dpi_awareness, virtual:{x,y,w,h}, monitors:[{index,device,
              primary,x,y,w,h}]}
      index 可直接作为其它工具的 monitor 参数（"0"、"1"）。
    """
    _refused = _managed_refusal("list_monitors")
    if _refused:
        return _refused
    # 必须显式 ensure_ready：`health` 之外，这里是唯一走 GET 的工具，以前
    # 直接 `_http().get(...)`，于是成了唯一不会自动拉起服务的工具。表现很
    # 像「服务坏了」——第一次调用它的人（包括我自己）看到的是
    # `[WinError 10061] 连接被拒`，而紧接着别的工具却都正常。
    # 看状态不该有副作用，所以 `health` 仍然只用 _probe()。
    ensure_ready()
    r = _http().get("/monitors")
    if r.status_code != 200:
        raise RuntimeError(f"/monitors 返回 {r.status_code}: {r.text[:300]}")
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool()
def find_all(
    text: str,
    img_path: str = "",
    conf: float = 0.25,
    text_mode: str = "mosaic",
    monitor: str = "",
    smart: bool = True,
) -> str:
    """找出所有匹配该文字的元素，按匹配度排序（不止第一个）。

    当一个词在屏幕上出现多次（比如侧栏和正文都有「插件」），用这个看全部候选，
    自己挑一个。`locate_text` 只给最匹配的那一个。

    参数：
      text       要查找的文字
      img_path   可选，指定图片路径；留空则抓当前屏幕
      conf       置信度下限
      text_mode  "mosaic" 或 "full"
      monitor    找哪块屏（img_path 给了就忽略）
      smart      内容感知切块

    返回 JSON：{query, matches:[{text, cx, cy, w, h, conf}], origin}
    """
    _refused = _managed_refusal("find_all")
    if _refused:
        return _refused
    payload: dict[str, Any] = {
        "conf": _as_float(conf, "conf"),
        "text_mode": text_mode,
        "text": True,
        "tiled": True,
        "smart": _as_bool(smart, "smart"),
    }
    if img_path:
        payload["path"] = img_path
    elif monitor:
        payload["monitor"] = monitor
    res = _post("/detect", payload)

    q = text.strip().lower()
    hits: list[dict[str, Any]] = []
    for it in res.get("elements", []):
        t = (it.get("text") or "").strip().lower()
        if not t:
            continue
        if t == q:
            tier = 0
        elif t.startswith(q) or t.endswith(q):
            tier = 1
        elif q in t or t in q:
            tier = 2
        else:
            continue
        hits.append(
            {
                "text": it.get("text"),
                "cx": round(float(it["cx"]), 1),
                "cy": round(float(it["cy"]), 1),
                "w": round(float(it["w"]), 1),
                "h": round(float(it["h"]), 1),
                "conf": round(float(it.get("conf", 0)), 2),
                "_rank": (tier, abs(len(t) - len(q)), -float(it.get("conf", 0))),
            }
        )
    hits.sort(key=lambda d: d["_rank"])
    for h in hits:
        h.pop("_rank", None)
    return json.dumps({"query": text, "matches": hits}, ensure_ascii=False)


@mcp.tool()
def ui_locate_marks(
    monitor: str = "primary",
    window: str = "",
    box: str = "",
    conf: float = 0.2,
    text: bool = True,
    max_marks: int = 200,
    max_side: int = 1600,
    grid: int = 0,
    cells: bool = True,
    incremental: bool = True,
):
    """截一张屏，把每个可点的东西都标上编号 —— **直接返回图片**。看图选号，再用
    `ui_locate_act(mark=编号)` 去点。不用自己估坐标。

    什么时候用它：目标没有稳定文字（游戏图标、地图上的单位、工具栏小图标），
    或者你看得出「是哪个」却说不准「在哪个像素」。坐标由检测器算，像素级；
    你只负责认。

    小按钮看不清、编号挤成一团时，用 `box` 只看一块：那块会先放大再检测、
    标注图也跟着放大（最多 4 倍），16px 的按钮也能一个个分开编号。

    **要的东西没有框**（游戏物品格、地图单位、自绘控件常见）：给 `grid`，
    图上会再叠一层带名字的网格（列 A、B…，行 1、2…）。两轮到像素级：
      1. `ui_locate_marks(grid=8)` → 看出目标在 "D3"
      2. `ui_locate_marks(box="D3", grid=4)` → 那一格放大重标；有编号就用编号，
         没有就再选一格
      3. `ui_locate_act(mark=…)` 或 `ui_locate_act(cell="B2")`（点格子中心）

    参数：
      monitor    哪块屏："primary"（默认）/ "0" / "1" / 设备名 / "all"
      window     只看一个窗口：标题（或其中一段）/ 句柄。**游戏被别的窗口挡住也能抓**
                 （WGC → PrintWindow → 按屏裁，抓不到或全黑就往下退）。给了就忽略 monitor；之后用这张图
                 的编号去点时，会自动先把这个窗口切到前台。窗口列表见 `ui_locate_windows`
      box        只看这块："x1,y1,x2,y2"（**屏幕绝对坐标**），或上一张图的网格
                 名如 "D3"。留空 = 整块屏。
      conf       检测置信度下限，默认 0.2（偏低，宁可多标几个）
      text       顺带 OCR 认字，默认 True；只关心图标时关掉能快 0.5 秒左右
      max_marks  最多标多少个，默认 200
      max_side   标注图长边像素，默认 1600
      incremental 默认 True：和上一次标注同一块屏 / 窗口时先做差分，没变就直接复用、
                 只变了一小块就只对那一块重新检测 + OCR（返回里 incremental.mode =
                 reuse / partial / full）。编号仍然重新分配，旧 mark_set 照样作废
      cells      补「成排成列的同尺寸格子」（物品栏、标签页、技能栏、棋盘、表格），
                 不靠模型，跨游戏通用；默认 True。返回里这类编号 kind="cell"
      grid       叠加网格，长边切几格（短边按比例），0 = 不画（默认）。8 左右合适

    返回：一段 JSON + 一张标注图。
      JSON：{mark_set, count, truncated, candidates, kinds, marks:[{id, text?, cx, cy, w, h}],
             origin, box, scale, timings}
             truncated=true 表示候选比 max_marks 多、被截掉了（candidates 是截前总数）：
             要的东西可能没标上，用 box 只看那一块
      图上每个框左上角（放不下时在右上 / 下方 / 框内）有编号标签，颜色与
      框一致。

    编号只对**这一张图**有效。之后点的时候可以带上 `mark_set`：画面已经被
    重新标注过时会拒绝执行，而不是点到新画面上的另一个同号元素。
    要的东西没被框出来：换 `box` 放大那一块再标一次；还是没有，就说明检测器
    认不出它，改用坐标。
    """
    _refused = _managed_refusal("ui_locate_marks")
    if _refused:
        return _refused
    payload: dict[str, Any] = {
        "monitor": _window_spec(window) or monitor or "primary",
        "conf": _as_float(conf, "conf"),
        "text": _as_bool(text, "text"),
        "max_marks": _as_int(max_marks, "max_marks"),
        "max_side": _as_int(max_side, "max_side"),
    }
    if box:
        payload["box"] = box
    grid_value = _as_int(grid, "grid")
    if grid_value:
        payload["grid"] = grid_value
    if not _as_bool(cells, "cells"):
        payload["cells"] = False
    if not _as_bool(incremental, "incremental"):
        payload["incremental"] = False
    res = _post_any("/marks", payload)
    if not res.get("ok"):
        return json.dumps(res, ensure_ascii=False)

    import base64

    from mcp.server.fastmcp.utilities.types import Image

    data = base64.b64decode(res.pop("image_b64"))
    fmt = res.pop("image_format", "jpeg")
    res.pop("status", None)
    return [json.dumps(res, ensure_ascii=False), Image(data=data, format=fmt)]


@mcp.tool()
def ui_locate_act(
    text: str = "",
    mark: int = 0,
    cell: str = "",
    mark_set: int = 0,
    action: str = "click",
    x: int | None = None,
    y: int | None = None,
    verify: str = "screen",
    monitor: str = "",
    window: str = "",
    focus: str = "auto",
    settle_ms: int = 0,
    count: int = 1,
    button: str = "left",
    delivery: str = "auto",
    to: str = "",
    delta: int = -3,
    value: str = "",
    key: str = "",
    keys: str = "",
    verify_text: str = "",
    verify_timeout_ms: int = 3000,
    pointer: str = "",
    keys_mode: str = "",
    duration_ms: int = 0,
    watch_ms: int = 0,
    watch_mode: str = "regions",
    watch_max_keyframes: int = 6,
    hwnd: int = 0,
    activate: str = "auto",
    hold_start_ms: int = 0,
    hold_end_ms: int = 0,
    until: str = "",
):
    """定位 → 动作 → 验证，**一次调用走完**。

    这是「快」的关键：以前是「找坐标」一次往返、「点击」一次往返、「截图确认」
    又一次往返，每次 8~12 秒。现在中间这些步骤都在服务进程里跑，只把结论
    带回来。

    参数：
      text        要操作的**目标**文字（推荐）。界面一变坐标就变，文字不变。
                  ⚠ text 永远是「点哪儿」，不是「输入什么」：action=type 要输入的内容
                  写在 value。{"action":"type","text":"abc"} 的意思是「找到屏幕上叫 abc
                  的东西，再往里打 value」
                  也可以不给 text，改用 mark（编号）或 x + y（坐标）。
                  纯键盘动作（press / hold / hotkey / type）可以什么目标都不给，
                  此时 verify="screen" 改为整屏比对
      mark        `ui_locate_marks` 标注图上的编号。没有稳定文字的目标用它，
                  比自己估坐标准得多。
      cell        标注图上的网格名（如 "B2"），点那一格的中心。格子越小越准：
                  先用 box=格子名 放大重标，再选更小的格子或编号
      mark_set    可选，标注时返回的集合号；画面已被重新标注过就拒绝执行
      action      click（默认）/ double_click / right_click / middle_click /
                  hover / drag / scroll / type / press / hold / hotkey / wait
                  wait 给 text = 轮询到这段字出现为止；写成 "准备就绪|确认|模拟完成"
                    表示任一出现就返回，结果 target.query 是命中的那一个（先写的优先）
                  wait 不给 text = 等画面静止（加载完、动画放完）；until="change" 则从
                    现在这一帧起等画面变了再返回（弹窗、战斗结束、过场）。
                    以上时限都是 verify_timeout_ms，最长 170000（超过会截断并注明）
                  click 等动作的 text 也接受 "A|B"（如 "确认|确定"）
                  hold = 按住 key/keys 一段时间（游戏里走路、蓄力），时长见 duration_ms
                  adb 目标另有 long_press / touch_down / touch_move / touch_up：
                  分段触摸，手指在两次调用之间一直按着，可以「按下 → 抓图看落点 →
                  移过去 → 松手」；duration_ms 是这一步之后再停多久
      verify      动作后怎么确认生效：
                    "screen"（默认）—— 点击点周围像素变了没有
                    "text"          —— 指定时间内有没有出现 verify_text
                    "none"          —— 不验证，快，但也就不知道成没成
      monitor     ""（整个虚拟桌面）/ "primary" / "0" / "1" / 设备名 /
                  "adb:序列号"（Android 设备或模拟器，如 "adb:127.0.0.1:16384"）：
                  截图和输入都走 adb，坐标是设备截图坐标，不切前台、不动本机鼠标。
                  adb 路径取环境变量 UI_LOCATE_ADB，没有就找 PATH
      window      目标窗口：标题（或其中一段）/ 句柄。动手前先把它**切到前台**
                  （SendInput 只送给前台窗口；模型所在的聊天窗口在前台时，按键会打进
                  聊天框），验证时也只抓这个窗口（被挡住也能抓）。纯键盘动作强烈建议给
      focus       "auto"（默认：有 window 用它，否则切到点击点下面的那个窗口）/
                  "off"（不碰前台）。结果里 performed.focus 报告切没切成功
      settle_ms   0（默认）= 自动：verify="screen" 时**等画面停下来**再比对（最多 1.5 秒，
                  结果里 settle.stable / elapsed_ms），其它情况固定等 220ms。
                  给正数 = 固定等这么多毫秒
      count       连点次数（action=click 时）
      button      鼠标键 left / right / middle
      delivery    输入通道：
                    "auto"（默认）—— 先 SendInput；**只有明确观察到光标没动**才
                    再投一次窗口消息（会移动真实指针）
                    "foreground" —— 只走 SendInput，必要时切前台
                    "background" —— 只做事后台投递：不切前台、不动真实指针、
                    不发 SendInput。**必须给 hwnd**（只给坐标会明确报错）；
                    先试 UIA（InvokePattern），失败落目标窗口的 PostMessage；
                    Chromium / WinUI3 / UWP / 游戏这类自绘框架直接
                    BACKGROUND_UNAVAILABLE，**绝不回落前台**
                    "message" —— 0.8.0 已移除，回 CHANNEL_REMOVED：普通桌面程序
                    的后台点击请用 cua-windows（cua_run_code）
      hwnd        目标窗口句柄。delivery="background" 时**必填**：由
                  ui_locate_windows 取得。坐标只说"点哪儿"，不说明"点进谁的窗口"
      activate    后台通道投递前要不要先让目标"看起来是活的"：
                    "auto"（默认）—— 目标本来不是前台才发一条 WM_ACTIVATE
                    "never" —— 一条都不发
                    "always" —— 每次投递前都发
                  它**不调用 SetForegroundWindow**；但极少数应用收到 WM_ACTIVATE
                  后会自己去抢前台，看到就改回 "never"。只对 delivery="background" 有意义
      to          action=drag 的终点：文字、"x,y" 或编号 "#17"
      delta       action=scroll 的幅度，负数向下
      value       action=type 要输入的文字（不是 text！）
      key / keys  action=press 的单键，或 action=hotkey 的组合键（"ctrl+s"）
      verify_text verify="text" 时要等的文字
      verify_timeout_ms  等文字 / 等 wait 的时限，默认 3000
      until       action=wait 且不给 text 时："stable"（默认，等静止）| "change"（等变化）
      pointer     鼠标怎么动：absolute（默认，一步到位）/ relative（像真鼠标那样推过去）。
                  **全屏游戏点了没反应、光标不动时换 relative** —— 用 Raw Input 的游戏
                  只认相对位移。结果里 relative.tracking=false 表示游戏锁住了系统光标，
                  位置是按 1:1 估算的，务必看 verify 或重新截图确认
      结果里出现 performed.uipi.blocked=true / warning：目标窗口以管理员运行而本服务
                  不是，键鼠会被系统**静默丢弃**（SendInput 照样回「送出了」）。以管理员
                  身份启动 DSH 再试
      keys_mode   按键怎么送：vk（默认）/ scancode（DirectInput 游戏按键没反应时用）
      duration_ms action=hold 按住多久（毫秒，默认 500）；action=press 时表示按住多久再松
      watch_ms    同时**录一小段**（毫秒，0=不录）：动作发出前开录，录满 watch_ms 且
                  动作和 settle 都结束才停，所以拖动、弹窗、角色移动的过程都在里面。
                  返回里多一个 watch 和一张关键帧拼图（同 ui_locate_watch）。录哪块屏：
                  window > monitor > x,y 所在屏 > primary（目标在副屏时请给 monitor）
      watch_mode  "regions"（默认）| "full"，同 ui_locate_watch 的 mode
      watch_max_keyframes  最多几个关键帧，默认 6
      hold_start_ms  action=drag 时按下后先停多久再移动（触屏游戏常要按住才拿得起来）
      hold_end_ms    action=drag 时到终点后停多久再松手（带阻尼的列表不回弹）。
                  这两个只对 adb 目标生效

    返回 JSON：
      ok        流程是否走完（**不代表动作生效了**）
      verified  动作是否被确认生效（true / false / null=没验证）
      target    实际点的位置 {text, cx, cy, w, h, conf}
      verify    验证细节 {kind, changed, changed_enough, by, regions} 或 {kind, found, ...}
                regions = 动作前后变了的区域（屏幕坐标，按大小排序）；by="region" 表示
                平均差不够但点击点旁边有一块明显变化（小按钮变色常见）。
                动作前会先静置量一下噪声（约 80ms）：noise.animated=true 表示画面自己
                就在动（水面、粒子、视频），此时阈值按噪声抬高、一直在动的格子不计
      timings   find_ms / act_ms / verify_ms / total_ms
      stage     失败时在哪一步：find / act / verify

    判读要点：`ok: true, verified: false` 表示「点了但屏幕上没看出变化」——
    目标可能没吃到这次点击，也可能界面本来就不会变（比如点空白处）。
    这种情况换 delivery="background" + hwnd 再试一次（不抢前台；目标不在
    白名单时回 BACKGROUND_UNAVAILABLE，普通桌面程序就交给 cua-windows 的
    cua_run_code），或者换一个更稳定的目标。`verify.size_changed=true` 表示两次截图尺寸不同
    （窗口改了大小/换了显示器）：那不算动作生效，也不算没生效。
    """
    _refused = _managed_refusal("ui_locate_act")
    if _refused:
        return _refused
    payload: dict[str, Any] = {"action": action, "verify": verify}
    settle_value = _as_int(settle_ms, "settle_ms")
    if settle_value > 0:
        payload["settle_ms"] = settle_value
    if window:
        payload["window"] = window
    hwnd_value = _as_int(hwnd, "hwnd")
    if hwnd_value:
        payload["hwnd"] = hwnd_value
    activate_value = str(activate or "").strip().lower()
    if activate_value and activate_value != "auto":
        payload["activate"] = activate_value
    if focus and focus != "auto":
        payload["focus"] = False if focus in ("off", "false", "no", "none") else focus
    timeout_value = _as_int(verify_timeout_ms, "verify_timeout_ms")
    if action == "wait":
        # 带不带文字都要传：带文字时服务端轮询到文字出现，同样需要时限
        payload["timeout_ms"] = timeout_value
        if until:
            payload["until"] = until
    if text:
        payload["text"] = text
    mark_value = _as_int(mark, "mark")
    mark_set_value = _as_int(mark_set, "mark_set")
    if mark_value:
        payload["mark"] = mark_value
    elif cell:
        payload["cell"] = cell
    if (mark_value or cell) and mark_set_value:
        payload["mark_set"] = mark_set_value
    if x is not None and y is not None:
        payload["x"] = _as_float(x, "x")
        payload["y"] = _as_float(y, "y")
    if monitor:
        payload["monitor"] = monitor
    count_value = _as_int(count, "count")
    if count_value != 1:
        payload["count"] = count_value
    if button:
        payload["button"] = button
    if delivery:
        payload["delivery"] = delivery
    if to:
        payload["to"] = to
    delta_value = _as_int(delta, "delta")
    if delta_value != -3:
        payload["delta"] = delta_value
    if value:
        payload["value"] = value
    if key:
        payload["key"] = key
    if keys:
        payload["keys"] = keys
    if pointer:
        payload["pointer"] = pointer
    if keys_mode:
        payload["keys_mode"] = keys_mode
    duration_value = _as_int(duration_ms, "duration_ms")
    if duration_value:
        payload["duration_ms" if action in ("hold", "hold_key", "drag") else "hold_ms"] = duration_value

    if verify == "text":
        payload["verify"] = {"text": verify_text, "timeout_ms": timeout_value}
    elif verify in ("none", ""):
        payload["verify"] = None

    hold_start_value = _as_int(hold_start_ms, "hold_start_ms")
    if hold_start_value:
        payload["hold_start_ms"] = hold_start_value
    hold_end_value = _as_int(hold_end_ms, "hold_end_ms")
    if hold_end_value:
        payload["hold_end_ms"] = hold_end_value
    watch_value = _as_int(watch_ms, "watch_ms")
    if watch_value:
        payload["watch_ms"] = watch_value
        payload["watch_mode"] = watch_mode or "regions"
        keyframes = _as_int(watch_max_keyframes, "watch_max_keyframes") or 6
        payload["watch_max_keyframes"] = keyframes
    res = _post_any("/act", payload)
    watch = res.get("watch") if isinstance(res, dict) else None
    if isinstance(watch, dict) and watch.get("image_b64"):
        import base64

        from mcp.server.fastmcp.utilities.types import Image

        data = base64.b64decode(watch.pop("image_b64"))
        fmt = watch.pop("image_format", "jpeg")
        return [json.dumps(res, ensure_ascii=False), Image(data=data, format=fmt)]
    return json.dumps(res, ensure_ascii=False)


def _window_spec(window: str) -> str:
    if not window:
        return ""
    w = str(window).strip()
    low = w.lower()
    if low.startswith(("window:", "hwnd:", "adb:")):
        return w
    if w.isdecimal() or low.startswith("0x"):
        return f"hwnd:{w}"
    return f"window:{w}"


@mcp.tool()
def ui_locate_windows(title: str = "") -> str:
    """列出可见的顶层窗口（标题、句柄、客户区位置、是否在前台）。

    拿到的标题或句柄可以给 `ui_locate_marks(window=…)` / `ui_locate_act(window=…)` /
    `ui_locate_diff(window=…)`；其它工具的 monitor 参数也接受 "window:标题" / "hwnd:句柄"。

    参数：title  只列标题里含这段文字的窗口（不分大小写），留空 = 全部
    返回 JSON：{count, windows:[{hwnd, title, class, pid, x, y, w, h, foreground, minimized}]}
    """
    _refused = _managed_refusal("ui_locate_windows")
    if _refused:
        return _refused
    ensure_ready()
    params = {"title": title} if title else {}
    r = _http().get("/windows", params=params)
    return json.dumps(r.json(), ensure_ascii=False)


@mcp.tool()
def ui_locate_diff(monitor: str = "primary", window: str = "", cell: int = 32,
                   reset: bool = False) -> str:
    """上次调用之后，屏幕**哪里变了** —— 回几个矩形，不回图，不花视觉 token（几十毫秒）。

    用法：做完一件事（或等了一会儿）后调一次，看变化落在哪：弹窗出现在哪、哪个格子
    亮了、角色走到哪。只在有变化、而且需要看清是什么时，再用 `ui_locate_marks(box=…)`
    放大那一块。第一次调用（或 reset=true）只建立基准帧。

    参数：
      monitor  哪块屏，默认 "primary"；也可 "window:标题"
      window   只看一个窗口（标题或句柄），给了就忽略 monitor
      cell     网格边长（像素），默认 32；越小越细，噪声也越多
      reset    true = 丢掉旧基准，从现在重新开始
    返回 JSON：{first, since_ms, changed_cells, total_cells, changed_frac,
               regions:[{x, y, w, h, cx, cy, cells, strength}], grab_ms, diff_ms}
      regions 是屏幕绝对坐标，按大小排序；strength 是格内平均像素差（0~255，>15 是明显变化）
    """
    _refused = _managed_refusal("ui_locate_diff")
    if _refused:
        return _refused
    payload: dict[str, Any] = {"monitor": _window_spec(window) or monitor or "primary",
                               "cell": _as_int(cell, "cell")}
    if _as_bool(reset, "reset"):
        payload["reset"] = True
    return json.dumps(_post_any("/diff", payload), ensure_ascii=False)


def _with_image(res: dict) -> list:
    """把服务返回里的 image_b64 拆成一张 MCP 图片，其余留在 JSON 里。"""
    import base64

    from mcp.server.fastmcp.utilities.types import Image

    data = base64.b64decode(res.pop("image_b64", "") or b"")
    fmt = res.pop("image_format", "jpeg")
    out: list = [json.dumps(res, ensure_ascii=False)]
    if data:
        out.append(Image(data=data, format=fmt))
    return out


@mcp.tool()
def ui_locate_watch(monitor: str = "primary", window: str = "", duration_ms: int = 3000,
                    fps: float = 5.0, mode: str = "regions", max_keyframes: int = 6):
    """**录几秒看一看**：连抓一小段，挑出关键帧，只把「变了的地方」拼成一张图返回。

    不知道一个操作会引起什么（地图会不会动、怪往哪走、动画什么时候结束、按钮
    是不是在冷却）时，先看几秒再决定；动手之后也可以再看几秒确认结果。比连发
    十几张截图便宜得多：静止画面只回一帧，变化只回裁片。

    水面、粒子、时钟这类**一直在动**的格子会被识别成环境噪声（返回里的 ambient），
    不算关键帧。

    参数：
      monitor       哪块屏，默认 "primary"
      window        只看一个窗口（标题或句柄），被挡住也能抓；给了就忽略 monitor
      duration_ms   录多久，默认 3000，最多 15000
      fps           每秒几帧，默认 5，最多 15
      mode          "regions"（默认）= 第一帧全景 + 之后每个关键帧只贴变化区域裁片，
                    首帧和末帧全景并排放（末帧上各关键帧的变化区域用 K 号框出）；
                    "full" = 每个关键帧整帧缩略图
      max_keyframes 最多几个关键帧（含第一帧），默认 6；多了按变化量挑，保留最后一帧

    返回：JSON + 一张拼图。
      JSON：{static, frames, fps, keyframes:[{index, t_ms, changed_frac,
             regions:[{x, y, w, h, cx, cy, cells, strength}]}], ambient,
             timings:{record_ms, analyze_ms, render_ms, encode_ms, total_ms}}
      拼图里每块标着 K<序号> t=<秒>，裁片还标着屏幕坐标 @x,y 和尺寸。
      static=true 表示这段时间画面没变（只有第一帧）。
    """
    _refused = _managed_refusal("ui_locate_watch")
    if _refused:
        return _refused
    payload: dict[str, Any] = {"monitor": _window_spec(window) or monitor or "primary",
                               "duration_ms": _as_int(duration_ms, "duration_ms"),
                               "fps": _as_float(fps, "fps"),
                               "mode": mode,
                               "max_keyframes": _as_int(max_keyframes, "max_keyframes")}
    res = _post_any("/watch", payload)
    if not res.get("ok"):
        return json.dumps(res, ensure_ascii=False)
    return _with_image(res)


@mcp.tool()
def ui_locate_steps(steps: str) -> str:
    """顺序执行一串动作，任一步失败即停。

    用来把「打开背包 → 切到材料页 → 找到助剂 → 数量拉到 20 → 确认购买」这种
    流程压成一次工具调用。五步就是五次模型往返，合成一条只剩一次。

    steps 是一个 JSON 数组字符串，每项是一个 `ui_locate_act` 的参数对象，另外
    支持两个额外字段：

      wait_before  动作前先等某段文字出现（比固定 sleep 靠谱）
                   写成 "确认购买" 或 {"text": "...", "timeout_ms": 8000}
      on_fail      "abort"（默认，失败即停）| "continue"（失败继续下一步）
      action:"wait" 时是纯等待步骤：不动手，只等 text 出现；不给 text 就等画面静止
      mark         标注图上的编号（同 ui_locate_act 的 mark）。整串步骤里的编号都
                   指**调用时**最新那张标注图；中途画面变了，后面的编号可能已不准，
                   这种流程请拆开调用、每次重新标注。

    示例：
      [{"text": "背包", "action": "click", "verify": "text",
        "verify_text": "材料"},
       {"wait_before": "材料", "text": "精锻助剂", "action": "double_click"},
       {"text": "确认购买", "action": "click", "verify": "screen"}]

    返回 JSON：{ok, stage, steps:[每步的结果], completed, failed_index?, timings}
      失败时 failed_index 是**从 0 开始**的序号，对照你传进来的数组即可。
    """
    _refused = _managed_refusal("ui_locate_steps")
    if _refused:
        return _refused
    try:
        parsed = json.loads(steps) if isinstance(steps, str) else steps
    except json.JSONDecodeError as exc:
        return json.dumps({"ok": False, "error": f"steps 不是合法 JSON：{exc}"},
                          ensure_ascii=False)
    if not isinstance(parsed, list) or not parsed:
        return json.dumps({"ok": False, "error": "steps 需要一个非空数组"},
                          ensure_ascii=False)
    return json.dumps(_post_any("/steps", {"steps": parsed}), ensure_ascii=False)


@mcp.tool()
def ui_locate_image(
    image_b64: str,
    width: int,
    height: int,
    text: str = "",
    mode: str = "locate",
    limit: int = 0,
    conf: float = 0.3,
    tiled: bool = False,
) -> str:
    """只分析**你给的那张图**：返回图片像素坐标，不碰屏幕。

    和 `locate_text` / `ui_locate_act` 的分工：
      · `locate_text` 问的是"现在屏幕上有什么"——它有隐式抓屏、隐式显示器选择；
      · 本工具问的是"这张图里这个字在哪"——图片是你给的，坐标系就是这张图。

    因此：不抓屏、不列窗口、不切前台、不读本地路径、不注入输入。同一张图 +
    同一段文字，在任何机器上给出同样的坐标。托管模式下这是**唯一**可用的
    分析入口（桌面能力归 Host）。

    参数：
      image_b64  完整图片的纯 base64（PNG / JPEG；不要带 data: 前缀）
      width     图片像素宽（必须等于图片本身，用来解释坐标）
      height    图片像素高
      text      mode=locate 时必填，要查找的文字
      mode      "locate"（默认，按文字找）| "detect"（列出元素，不需要 text）
      limit     最多回几个匹配；0 = 用服务默认（locate 5 / detect 20），上限 500
      conf      检测置信度下限，默认 0.3
      tiled     分块检测（小图标更全，慢），默认 False

    返回 JSON：
      {ok: true, contractVersion: 1, coordinateSpace: "image-pixels",
       image: {width, height},
       matches: [{text, confidence,
                  box: {x, y, width, height},
                  center: {x, y}}]}

    坐标基于**整张图片的左上角**，不加任何屏幕 origin、不归一化；所有框都在
    图片范围内。`matches: []` 是成功（没找到），不是错误。

    locate 的匹配档和动作同级：完全相同，或查询词出现在识别文本的开头/结尾；
    只出现在中间的文本不算（拿到匹配的人通常会直接去点）。检测框裁片的 OCR
    没读出字时，会整图再读一遍才回答"没找到"；命中只读一遍。

    出错时回 {ok: false, code, error, field?, hint?}，code 分成几类：
      bad_json / bad_request / unsupported_field / bad_base64 / bad_image /
      unsupported_format / too_large / dimension_mismatch / missing_text /
      bad_mode      → 改请求，重试没用
      busy          → 服务正忙，稍后重试
      engine_error  → 服务侧问题
    """
    payload: dict[str, Any] = {
        "image_b64": image_b64,
        "width": _as_int(width, "width"),
        "height": _as_int(height, "height"),
        "text": text,
        "mode": mode,
        "conf": _as_float(conf, "conf"),
        "tiled": _as_bool(tiled, "tiled"),
    }
    limit_value = _as_int(limit, "limit")
    if limit_value > 0:
        payload["limit"] = limit_value
    # _post_any：400/413/415 里带着 field / hint，是调用方必须看到的结构化信息，
    # 用 _post 会把它压成一条 RuntimeError 字符串。
    return json.dumps(_post_any("/locate-image", payload), ensure_ascii=False)


@mcp.tool()
def health() -> str:
    """查看定位服务状态：是否就绪、用的哪个推理后端、预热花了多久。

    托管模式下同一份回包还会带 contractVersion / managed / capabilities，
    并且**不列屏幕信息** —— 那本身就是一次桌面发现。
    """
    h = _probe()
    if not h:
        return json.dumps(
            {
                "ok": False,
                "ready": False,
                **managed.health_fields(),
                "hint": "服务未运行。调用任意其它工具会自动拉起（CUDA 首次约 35 秒，DirectML 约 2 秒）。",
            },
            ensure_ascii=False,
        )
    return json.dumps(h, ensure_ascii=False)


@mcp.tool()
def ui_locate_pause(reason: str = "") -> str:
    """立刻暂停本服务的一切输入动作（点击 / 输入 / 拖动 / 切前台）。

    这是给人用的刹车：说了"别动我的桌面"之后，任何通道都不该再动手 ——
    包括前台 SendInput。暂停期间输入类请求返回 `code:"PAUSED"`、
    `paused:true`，不会悄悄执行，也不会静默失败。

    状态在服务进程内，重启服务即复位；设置环境变量 `UI_LOCATE_PAUSE_FILE`
    可以把它落盘到指定文件（默认不落盘）。

    返回 JSON：{ok, paused, reason, since}
    """
    return json.dumps(_post_any("/pause", {"reason": reason or ""}), ensure_ascii=False)


@mcp.tool()
def ui_locate_resume() -> str:
    """解除 `ui_locate_pause` 的暂停。返回 {ok, paused:false, was_paused}。"""
    return json.dumps(_post_any("/resume", {}), ensure_ascii=False)


@mcp.tool()
def ui_locate_frames(limit: int = 10) -> str:
    """列出帧记忆里还剩哪些回合，供 `ui_locate_frame` 取用。

    每次 `ui_locate_act` / `ui_locate_steps` 算一个回合，回合里第 0 帧是
    「动作之前」、第 1 帧是「动作之后」（再往后是 steps 中途多抓的）。
    回合号单调递增、永不复用，所以「第 7 回合」永远指同一段画面。

    为什么要先列一遍：服务只保留最近的若干回合（默认约 256MB，约 16 帧
    2880x1800），更老的会被淘汰。拿一个已经被淘汰的回合号去取只会得到
    「没有这一帧」，所以先看清楚有什么。

    这里**只报摘要不报像素** —— 摘要本身不该变成新的上下文负担。

    参数：
      limit  最多列几个回合（从最新往回数），默认 10。

    返回 {ok, turns: [{turn, frames: [{turn, frame, label, size, origin, age_s}], age_s, bytes}], stats}。
    """
    _refused = _managed_refusal("ui_locate_frames")
    if _refused:
        return _refused
    # 参数先解析再发请求：坏值不该真的打到服务上。
    try:
        limit_value = _as_int(limit, "limit")
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
    try:
        r = _http().get("/frames", params={"limit": limit_value})
    except TypeError:
        return json.dumps({"ok": False, "error": "limit 必须是整数"}, ensure_ascii=False)
    if r.status_code != 200:
        return json.dumps(
            {"ok": False, "error": f"/frames 返回 {r.status_code}: {r.text[:300]}"},
            ensure_ascii=False,
        )
    body = r.json()
    return json.dumps({"ok": True, **body}, ensure_ascii=False)


@mcp.tool()
def ui_locate_frame(
    turn: int = -1,
    frame: int = -1,
    box: str = "",
    scale: float = 0.0,
):
    """从帧记忆里取一帧，或它的一块放大图 —— **直接返回图片**。

    这是 VISTA 那套「无损视觉记忆 + 主动检查」在本地版的落地：
      · **跨时间**：`turn` 指回任意一个还留着的回合，看那一刻的画面。
        典型用法是「刚才点下去以后到底变成什么样了」，或者「三回合前那个
        按钮在不在」。
      · **跨空间**：`box` 指定一块矩形放大看细节。整屏缩略图里 10px 的字
        根本认不出，放大 4 倍就清楚了 —— 但只在需要时才付这份 token。

    为什么值得单独存在：检测/OCR 给的是**结论**（「按钮在 147,170」），
    而结论在生成的那一刻就已经替未来的你判断过「哪些像素以后有用」了。
    这里存的是**原始像素**，什么时候看、看哪一块，由你决定。

    `box` 用**屏幕绝对坐标** x1,y1,x2,y2（副屏原点可能是负数，照样给绝
    对值）。不给 box 就是整帧。自动缩放会把长边拉到 1600px 左右，最多放大
    6 倍（再大只是插值出的糊图）。

    参数：
      turn   回合号。默认 -1 = 最新回合。
      frame  回合内序号。默认 -1 = 该回合最后一帧。
      box    "x1,y1,x2,y2"，屏幕绝对坐标。留空 = 整帧。
      scale  放大倍数。0 = 自动（长边拉到 1600，最多 6 倍）。

    返回：一张 PNG 图片 + 一段 JSON 元信息（含 `box`：这块裁剪在屏幕上的
    位置，据此把图里的坐标换算回屏幕坐标）。
    """
    _refused = _managed_refusal("ui_locate_frame")
    if _refused:
        return _refused
    params: dict[str, Any] = {
        "turn": _as_int(turn, "turn"),
        "frame": _as_int(frame, "frame"),
    }
    if box:
        params["box"] = box
    scale_value = _as_float(scale, "scale")
    if scale_value > 0:
        params["scale"] = scale_value

    ensure_ready()
    r = _http().get("/frame", params=params)
    if r.status_code != 200:
        try:
            return json.dumps({"ok": False, **r.json()}, ensure_ascii=False)
        except ValueError:
            return json.dumps(
                {"ok": False, "error": f"/frame 返回 {r.status_code}: {r.text[:300]}"},
                ensure_ascii=False,
            )

    from mcp.server.fastmcp.utilities.types import Image

    raw_box = r.headers.get("X-Frame-Box") or ""
    meta = {
        "ok": True,
        "turn": r.headers.get("X-Frame-Turn"),
        "frame": r.headers.get("X-Frame-Index"),
        # 这块裁剪对应的屏幕范围。图里看到的相对位置必须加上它才能变成
        # 能交给点击的绝对坐标。
        "box": [int(float(v)) for v in raw_box.split(",") if v] if raw_box else [],
        "scale": r.headers.get("X-Frame-Scale"),
        "bytes": len(r.content),
    }
    return [
        json.dumps(meta, ensure_ascii=False),
        Image(data=r.content, format="png"),
    ]


def _prewarm() -> None:
    """后台预热。失败只记日志：这是提速，不是前提，工具调用时会再试一次。"""
    try:
        ensure_ready()
    except Exception as exc:  # noqa: BLE001
        print(f"[ui-locate] 预热失败，首次调用时再试：{exc}", file=sys.stderr, flush=True)


def main() -> None:
    """stdio 传输入口。`python -m ui_locate.mcp_server` 与 console script 都走这里。

    本进程同样跟着 Host 走：Host 退出时 DSH 未必来得及关掉这条 stdio 管道，
    而 `mcp.run()` 只会在读到 EOF 时才返回。挂一个 owner 监控，Host 一走就
    收工 —— 否则 `python -m ui_locate.mcp_server` 会和它拉起的 pythonw 一起
    留在进程列表里。
    """
    owner_pid = owner_watch.parse_owner(os.environ.get(owner_watch.ENV))
    if owner_pid is None:
        # 没有显式配置时退到父进程：MCP 由 Host 通过 stdio 直接拉起，父进程就是
        # Host。这样已经安装的用户升级到这一版立刻就正确，不必等 profile 里的
        # 配置跟着更新；手动跑 `python -m ui_locate.mcp_server` 时父进程是 shell，
        # 同样按「父在就在、父走就走」的直觉工作。
        owner_pid = owner_watch.parse_owner(os.getppid())
    if owner_pid is not None:
        # 写回环境变量，让 `_spawn_server()` 拉起的 pythonw 继承同一个裁判。
        os.environ[owner_watch.ENV] = str(owner_pid)
        print(f"[ui-locate] 跟随 Host 进程 {owner_pid} 的生命周期", file=sys.stderr)
        owner_watch.start(owner_pid, lambda: os._exit(0))
    # 预热放在 owner 设置之后：拉起的服务要继承同一个 owner 变量
    if config.prewarm():
        threading.Thread(target=_prewarm, name="ui-locate-prewarm", daemon=True).start()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
