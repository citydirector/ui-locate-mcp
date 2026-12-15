/**
 * ui-locate —— 浏览器半身。
 *
 * 只做一件事：在设置里放一页「运行环境」，让用户能看见 Python 侧装到哪一步、
 * 装在哪、还缺什么，并且能一键补齐。
 *
 * ## 为什么这件事必须在界面上做
 *
 * Python 的 venv 与 80 MB 的检测模型都不在 npm 包里。以前要靠用户自己在终端
 * 跑 `scripts/bootstrap.ps1`，但那条路对普通用户是断的：机器上未必有 uv，
 * 有 uv 也可能被权限拦住，Windows 上直接敲 `python` 还会跳到应用商店。
 *
 * 现在 Host 半身会用 DSH 自带的 Python 自己把环境搭好。界面负责的是「让它
 * 可见、可重试、可搬家」——装到什么程度、装在哪里、换台机器后模型要不要重下。
 *
 * ## 数据从哪来
 *
 * 走本插件自己的同源 `/api/ui-locate/*` 路由，不接 Remote 绑定：那几个路由
 * 由同一个 Host 进程提供，跨内核版本都在。四条：`/status`、`/defaults`、
 * `/setup`、`/progress`。
 *
 * 手写 ModuleLoader 包，不需要构建步骤，除 shell 已提供的 `react` 之外没有依赖。
 * 所有颜色取自主题变量，换配色方案时这页跟着变；字号取自宿主的对话字号变量，
 * 界面语言切换时整页文字随之切换。
 */
window.__ModuleLoader__.load({
  // 必须是包名，不是插件的短名。client-modules 的 `arrive()` 拿着包名去查
  // 已经注册的 factory（`if (this.factories.has(id))`），名字对不上就一路
  // 抛 `loaded without registering "ui-locate-mcp"`，而那条错误只进浏览器
  // 控制台——宿主那头毫无异样，设置页里就是干脆没有这一栏。
  id: 'ui-locate-mcp',
  factory: require => {
    const module = { exports: {} }
    const exports = module.exports
    const React = require('react')
    const { createElement: h, Fragment, useState, useEffect, useRef, useCallback } = React

    const NS = 'settings.uiLocate'
    /** 路由前缀；与 Host 半身注册的路径必须一致。 */
    const API = '/api/ui-locate'
    const inject = ['slots', 'locale']
    const BACKENDS = ['directml', 'cuda', 'cpu']

    // ── 文案 ──────────────────────────────────────────────────────────────────
    const DICT = {
      zh: {
        nav: 'ui-locate',
        title: 'ui-locate 运行环境',
        sub: '本插件用一个本地检测模型把屏幕上的元素找出来。Python 侧与模型不在插件包里，由 DSH 自带的运行时按需安装。',
        'state.ready': '就绪',
        'state.missing': '未安装',
        'state.partial': '不完整',
        'state.running': '准备中',
        'state.failed': '失败',
        'sec.locations': '存放位置',
        'sec.locations.hint': '留空使用默认值。模型单独放是因为它可能很大，也可能早就有一份了。',
        'field.home': '运行目录',
        'field.model': '模型目录',
        'field.backend': '推理后端',
        'backend.directml': 'DirectML（推荐，NVIDIA / AMD / Intel 通用）',
        'backend.cuda': 'CUDA（仅 NVIDIA，快一点但多 1.7GB）',
        'backend.cpu': '纯 CPU（最慢，没显卡时用）',
        'btn.prepare': '准备环境',
        'btn.repair': '重新安装',
        'hint.first': '首次准备要下载约 130 MB 的依赖与 80 MB 的模型，视网速需要几分钟。',
        'degraded.title': '以下可选功能没装上，其他功能不受影响：',
        'degraded.rapidocr': 'OCR 文字识别 —— 只剩图标检测，纯文字按钮可能找不到',
        'degraded.dxcam': '屏幕抓屏（DXGI / WGC 都靠它）—— 只剩 GDI，慢，独占全屏的游戏会全黑',
        'degraded.pillow': 'GDI 截屏兜底 —— 只剩 DXGI / WGC 两条路',
        'degraded.windows-capture': 'Windows Graphics Capture —— 窗口捕获退回 PrintWindow，GPU 渲染的窗口会全黑',
        'hint.ready': '环境已就绪，工具可以直接使用。',
        'hint.job': '装好之后需要重启 DSH，MCP 客户端才会连上新解释器。',
        'status.venv': 'Python 环境',
        'status.model': '检测模型',
        'status.python': 'Python 版本',
        'status.pkg': '插件版本',
        'status.backend': '可用后端',
        'status.integrity': '进程完整性',
        'warn.integrity': '运行环境在低完整性级别：窗口捕获会被 Windows 拒绝，被遮挡的窗口会抓成全黑；向更高完整性的窗口发送输入也会被静默丢弃。多半是运行目录落在工作区里（那里会写持久的 Low 标签）——把运行目录挪到工作区之外，或以管理员身份启动 DSH。',
        'step.of': '当前步骤',
        'err.title': '准备失败',
        'err.retry': '可以再试一次；如果反复失败，看下面这段输出。',
        'help.more': '说明与建议',
        'hint.home': '放 Python 环境和日志的目录；留空用默认。',
        'hint.model': '放检测模型文件的目录；已有模型可指过来，省一次下载。',
        'hint.backend.directml': '当前：DirectML，各品牌显卡通用（默认）。',
        'hint.backend.cuda': '当前：CUDA，仅 NVIDIA，略快，多装约 1.7 GB。',
        'hint.backend.cpu': '当前：纯 CPU，最慢，没有可用显卡时用。',
        yes: '已就绪',
        no: '缺失',
        unknown: '未知',
      },
      en: {
        nav: 'ui-locate',
        title: 'ui-locate runtime',
        sub: 'This plugin uses a local detection model to find on-screen elements. The Python side and the model are not in the npm package; DSH installs them on demand from its own runtime.',
        'state.ready': 'Ready',
        'state.missing': 'Not installed',
        'state.partial': 'Incomplete',
        'state.running': 'Preparing',
        'state.failed': 'Failed',
        'sec.locations': 'Locations',
        'sec.locations.hint': 'Leave blank for the default. The model lives apart because it can be large, and you may already have one.',
        'field.home': 'Runtime directory',
        'field.model': 'Model directory',
        'field.backend': 'Inference backend',
        'backend.directml': 'DirectML (recommended; NVIDIA, AMD and Intel)',
        'backend.cuda': 'CUDA (NVIDIA only; slightly faster, 1.7GB heavier)',
        'backend.cpu': 'CPU only (slowest; for machines without a GPU)',
        'btn.prepare': 'Prepare runtime',
        'btn.repair': 'Reinstall',
        'hint.first': 'The first run downloads about 130 MB of dependencies and an 80 MB model; give it a few minutes.',
        'degraded.title': 'These optional pieces did not install; everything else still works:',
        'degraded.rapidocr': 'OCR — icon detection only, so plain text buttons may be missed',
        'degraded.dxcam': 'screen capture (both DXGI and WGC go through it) — GDI only, slower, exclusive-fullscreen games come back black',
        'degraded.pillow': 'GDI capture fallback — DXGI and WGC remain',
        'degraded.windows-capture': 'Windows Graphics Capture — window capture falls back to PrintWindow, GPU-rendered windows come back black',
        'hint.ready': 'The runtime is ready; the tools work as they are.',
        'hint.job': 'After it finishes, restart DSH so the MCP client picks up the new interpreter.',
        'status.venv': 'Python environment',
        'status.model': 'Detection model',
        'status.python': 'Python version',
        'status.pkg': 'Plugin version',
        'status.backend': 'Available backends',
        'status.integrity': 'Process integrity',
        'warn.integrity': 'The runtime sits at a low integrity level: Windows refuses window capture (occluded windows come back black), and input to higher-integrity windows is silently dropped. This usually means the runtime directory is inside a workspace, which stamps a persistent Low label — move it out of the workspace, or start DSH as administrator.',
        'step.of': 'Current step',
        'err.title': 'Preparation failed',
        'err.retry': 'Trying again is safe. If it keeps failing, the output below says where.',
        'help.more': 'Details and advice',
        'hint.home': 'Directory for the Python environment and logs; blank uses the default.',
        'hint.model': 'Directory for the detection model; point it at an existing model to skip a download.',
        'hint.backend.directml': 'Now: DirectML, works on GPUs of every brand (default).',
        'hint.backend.cuda': 'Now: CUDA, NVIDIA only, slightly faster, about 1.7 GB more to install.',
        'hint.backend.cpu': 'Now: CPU only, slowest; for machines without a usable GPU.',
        yes: 'Present',
        no: 'Missing',
        unknown: 'Unknown',
      },
    }

    // ── 字号 ──────────────────────────────────────────────────────────────────
    // 字号跟随宿主「对话字号」：宿主在 <body> 上设置 --dsh-content-font-size，并派生
    // 次级字号与代码字号。回退值是宿主默认值，变量缺失时页面仍是常规大小。
    // 只管本插件自己画的元素；宿主组件按宿主自己的尺寸。
    const F = {
      body: 'var(--dsh-content-font-size, 14px)',
      small: 'var(--dsh-content-font-size-secondary, 13px)',
      tiny: 'calc(var(--dsh-content-font-size-secondary, 13px) - 1px)',
      title: 'calc(var(--dsh-content-font-size, 14px) + 1px)',
      h1: 'calc(var(--dsh-content-font-size, 14px) + 6px)',
      code: 'var(--dsh-code-font-size, 12px)',
    }

    // ── 折叠说明（树）─────────────────────────────────────────────────────────
    // 节点是一行文字，或 [标题, 子节点]。分支顺序：作用 / 取值 / 术语解释 / 关联 / 例外 / 建议，
    // 只写用得上的，「建议」必有且在最后；最多两层。每一条对照 plugin/ 下的实现写成。
    const TREE_CLASS = 'ui-locate-tree'
    const TREE_BORDER = 'var(--dsw-alias-border-l2, color-mix(in srgb, CanvasText 20%, transparent))'
    // 竖线与横线是伪元素，写不进行内样式，所以放进随页面渲染的样式表。
    const TREE_CSS = [
      `.${TREE_CLASS}{list-style:none;margin:6px 0 2px;padding:0;line-height:1.6}`,
      `.${TREE_CLASS} .${TREE_CLASS}{margin:0}`,
      `.${TREE_CLASS} li{position:relative;padding-left:1.3em}`,
      `.${TREE_CLASS} li::before{content:'';position:absolute;left:.35em;top:0;bottom:0;border-left:1px solid ${TREE_BORDER}}`,
      `.${TREE_CLASS} li:last-child::before{bottom:auto;height:.8em}`,
      `.${TREE_CLASS} li::after{content:'';position:absolute;left:.35em;top:.8em;width:.65em;border-top:1px solid ${TREE_BORDER}}`,
      `.${TREE_CLASS} [data-branch]{color:var(--dsw-alias-label-primary, CanvasText);font-weight:600}`,
    ].join('')

    const HELP = {
      home: {
        zh: [
          ['作用', [
            '决定 Python 环境（venv）建在哪个目录。runtime.json 始终写在默认运行目录，不随这里变。',
            '准备环境时，venv 建在「运行目录/venv」。',
          ]],
          ['取值', [
            '留空：用默认目录。按顺序取 UI_LOCATE_HOME、$DSH_HOME/ui-locate、%LOCALAPPDATA%/ui-locate、当前目录下的 ui-locate；输入框里的灰色占位字就是当前默认值。',
            '填路径：原样使用，不改写斜杠。',
          ]],
          ['关联', [
            '模型目录留空时，模型放在默认运行目录下的 models 子目录。',
            '只改输入框不会生效，点「准备环境」时这个值才随请求提交。',
          ]],
          ['例外', [
            'MCP 客户端启动 Python 的路径由环境变量 UI_LOCATE_HOME 或 DSH 数据目录决定，不读这个输入框。',
            '这个值只决定本次准备环境把 venv 建在哪里，不会被记住。模型目录和后端的选择仍写进默认运行目录下的 runtime.json（Python 侧只读那一份），不会跟着写到这里填的目录。',
          ]],
          ['建议', [
            '一般留空。',
            '不要放在工作区里：那里多半会让运行环境落到低完整性级别，窗口捕获被拒、被遮挡的窗口抓成全黑。',
          ]],
        ],
        en: [
          ['What it does', [
            'Sets the directory where the Python environment (venv) is built. runtime.json is always written to the default runtime directory, not to this one.',
            'Preparing the runtime builds the venv under "runtime directory/venv".',
          ]],
          ['Values', [
            'Blank: the default directory. In order: UI_LOCATE_HOME, $DSH_HOME/ui-locate, %LOCALAPPDATA%/ui-locate, then ui-locate under the current directory. The grey placeholder in the box shows the current default.',
            'A path: used as typed; slashes are not rewritten.',
          ]],
          ['Related', [
            'When the model directory is blank, the model goes to the models subfolder of the default runtime directory.',
            'Editing the box changes nothing by itself; the value is sent when you press Prepare runtime.',
          ]],
          ['Not affected', [
            'The path the MCP client uses to start Python comes from UI_LOCATE_HOME or the DSH data directory, not from this box.',
            'The value only decides where this run builds the venv and is not remembered. The model directory and backend choices are still written to runtime.json under the default runtime directory, the only one the Python side reads; they are not written to the directory typed here.',
          ]],
          ['Advice', [
            'Leave it blank.',
            'Keep it out of a workspace: there it usually ends up at a low integrity level, so window capture is refused and occluded windows come back black.',
          ]],
        ],
      },
      model: {
        zh: [
          ['作用', [
            '决定检测模型文件 omniparser_icon_detect_yolo11m.onnx（约 80 MB）放在哪个目录。',
            '准备环境时，文件已在且大小对得上就直接复用；不在或大小不对就重新下载。',
          ]],
          ['取值', [
            '留空：用默认，即默认运行目录下的 models。',
            '填路径：原样使用。已有模型的话指到那个目录，可省一次下载。',
          ]],
          ['关联', [
            '这个选择会写进「默认运行目录/runtime.json」，Python 侧每次解析路径时现读；MCP 子进程启动后读不到设置页的值，只能靠这个文件传话。',
          ]],
          ['例外', [
            '只管模型文件，不影响 venv 的位置。',
            '点「重新安装」会连模型一起重新下载。',
          ]],
          ['建议', [
            '机器上已有同名模型时，把这里指过去。',
            '模型较大，想省系统盘空间可以放到别的盘；改完点「准备环境」。',
          ]],
        ],
        en: [
          ['What it does', [
            'Sets the directory of the detection model file, omniparser_icon_detect_yolo11m.onnx (about 80 MB).',
            'Preparing the runtime reuses the file when it exists at the expected size; otherwise it downloads it again.',
          ]],
          ['Values', [
            'Blank: the default, the models folder under the default runtime directory.',
            'A path: used as typed. Point it at a folder that already holds the model to skip one download.',
          ]],
          ['Related', [
            'The choice is written to "default runtime directory/runtime.json", which the Python side reads each time it resolves paths; the MCP process cannot see the value from this page after it has started, so the file carries it.',
          ]],
          ['Not affected', [
            'It only moves the model file; the venv location is unchanged.',
            'Reinstall downloads the model again as well.',
          ]],
          ['Advice', [
            'If the same model already exists on this machine, point here at it.',
            'The model is large; put it on another drive to spare the system drive, then press Prepare runtime.',
          ]],
        ],
      },
      backend: {
        zh: [
          ['作用', [
            '选择检测模型用哪种方式在本机运行（ONNX Runtime 的后端）。',
            '准备环境时按所选后端安装对应的 onnxruntime 包。',
          ]],
          ['取值', [
            'DirectML（默认）：走 D3D12，NVIDIA、AMD、Intel 显卡都能用，包约 24 MB。',
            'CUDA：只有 NVIDIA 能用，比 DirectML 快几个百分点，代价是多装约 1.7 GB。',
            '纯 CPU：没有可用显卡时的兜底，最慢。',
          ]],
          ['术语解释', [
            'ONNX Runtime：运行 .onnx 模型文件的推理引擎。',
            'DirectML：基于 D3D12 的显卡加速接口。',
            'CUDA：NVIDIA 的显卡计算平台。',
          ]],
          ['关联', [
            '三个后端的包顶层名字都是 onnxruntime，互斥，装哪个就是哪个。',
            '选择会写进「默认运行目录/runtime.json」。插件配置里也有 backend 字段，留空则沿用这里选过的。',
          ]],
          ['例外', [
            '非 Windows 上选 DirectML 会退成 CPU 版。',
            '任务运行期间这个下拉框不可改。',
          ]],
          ['建议', [
            '一般用默认的 DirectML。',
            '确定是 NVIDIA 显卡又想再快一点，才选 CUDA。',
            '换后端后建议点「重新安装」让 venv 重建；模型也会一起重新下载（约 80 MB）。',
          ]],
        ],
        en: [
          ['What it does', [
            'Chooses how the detection model runs on this machine (the ONNX Runtime backend).',
            'Preparing the runtime installs the onnxruntime package for the chosen backend.',
          ]],
          ['Values', [
            'DirectML (default): runs on D3D12; NVIDIA, AMD and Intel GPUs all work; the package is about 24 MB.',
            'CUDA: NVIDIA only; a few percent faster than DirectML, at the cost of about 1.7 GB more.',
            'CPU only: the fallback for machines without a usable GPU; the slowest.',
          ]],
          ['Terms', [
            'ONNX Runtime: the inference engine that runs .onnx model files.',
            'DirectML: a GPU acceleration interface built on D3D12.',
            "CUDA: NVIDIA's GPU computing platform.",
          ]],
          ['Related', [
            'All three backend packages share the top-level name onnxruntime, so they exclude each other: whichever is installed is the one in use.',
            'The choice is written to "default runtime directory/runtime.json". The plugin config also has a backend field; leave it blank to follow the choice made here.',
          ]],
          ['Not affected', [
            'On non-Windows systems, DirectML falls back to the CPU package.',
            'The dropdown is locked while a job is running.',
          ]],
          ['Advice', [
            'Use the default, DirectML.',
            'Pick CUDA only if you are sure the GPU is NVIDIA and want a little more speed.',
            'After switching backends, press Reinstall so the venv is rebuilt; the model is downloaded again too (about 80 MB).',
          ]],
        ],
      },
    }

    /** 画成 `tree` 命令的样子：嵌套 ul，竖线与横线由 TREE_CSS 的伪元素画出。 */
    function helpTree(nodes, key) {
      return h('ul', { className: TREE_CLASS },
        nodes.map((node, i) => typeof node === 'string'
          ? h('li', { key: `${key}-${i}` }, node)
          : h('li', { key: `${key}-${i}` }, [
              h('span', { 'data-branch': '', key: 'b' }, node[0]),
              helpTree(node[1], `${key}-${i}`),
            ])))
    }

    /** 默认折叠：常显的一行提示是扫读线，结构化说明按需展开。 */
    function helpDetails(key, lang, t) {
      const help = HELP[key]?.[lang]
      if (!help || help.length === 0) return null
      return h('details', { className: 'ul_more', key: 'more', 'data-setting-help': key }, [
        h('summary', { key: 's' }, t('help.more')),
        helpTree(help, key),
      ])
    }

    // ── 样式 ──────────────────────────────────────────────────────────────────
    // 全部走主题变量：深浅配色、强调色切换时这一页不用改。
    const CSS = `
.ul_root{display:flex;flex-direction:column;gap:16px;padding:2px 0 8px}
.ul_hero{position:relative;display:flex;flex-direction:column;gap:10px;padding:20px 22px;border-radius:18px;
  border:1px solid color-mix(in srgb,var(--dsw-alias-border-l2) 78%,transparent);
  background:linear-gradient(165deg,color-mix(in srgb,var(--dsw-alias-bg-layer-3) 88%,transparent),color-mix(in srgb,var(--dsw-alias-bg-layer-1) 82%,transparent));
  overflow:hidden}
.ul_hero::before{content:"";position:absolute;inset:0;pointer-events:none;
  background:radial-gradient(120% 150% at 12% -20%,color-mix(in srgb,var(--dsw-alias-state-business-primary) 12%,transparent),transparent 58%)}
.ul_hero>*{position:relative}
.ul_head{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.ul_title{margin:0;font-size:${F.h1};font-weight:740;letter-spacing:-.4px;color:var(--dsw-alias-label-primary)}
.ul_sub{margin:0;font-size:${F.small};line-height:1.6;color:var(--dsw-alias-label-secondary);max-width:76ch}
.ul_pill{margin-left:auto;font-size:${F.tiny};font-weight:650;padding:3px 10px;border-radius:999px;
  border:1px solid var(--dsw-alias-border-l1);color:var(--dsw-alias-label-secondary);
  background:color-mix(in srgb,var(--dsw-alias-bg-layer-1) 60%,transparent);white-space:nowrap}
.ul_pill.ok{color:var(--dsw-alias-state-success-primary);border-color:color-mix(in srgb,var(--dsw-alias-state-success-primary) 45%,transparent);
  background:color-mix(in srgb,var(--dsw-alias-state-success-primary) 10%,transparent)}
.ul_pill.warn{color:var(--dsw-alias-state-warning-primary,#f0a441);border-color:color-mix(in srgb,var(--dsw-alias-state-warning-primary,#f0a441) 45%,transparent);
  background:color-mix(in srgb,var(--dsw-alias-state-warning-primary,#f0a441) 10%,transparent)}
.ul_pill.bad{color:var(--dsw-alias-state-error-primary);border-color:color-mix(in srgb,var(--dsw-alias-state-error-primary) 45%,transparent);
  background:color-mix(in srgb,var(--dsw-alias-state-error-primary) 10%,transparent)}
.ul_card{display:flex;flex-direction:column;gap:12px;padding:16px 18px;border-radius:14px;
  border:1px solid var(--dsw-alias-border-l1);background:color-mix(in srgb,var(--dsw-alias-bg-layer-1) 55%,transparent)}
.ul_cardhd{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.ul_cardname{font-size:${F.title};font-weight:660;color:var(--dsw-alias-label-primary)}
.ul_cardhint{font-size:${F.small};color:var(--dsw-alias-label-tertiary)}
.ul_grid{display:flex;flex-direction:column;gap:16px}
.ul_field{display:flex;flex-direction:column;gap:5px;min-width:0}
.ul_label{font-size:${F.body};font-weight:620;color:var(--dsw-alias-label-secondary)}
.ul_input{min-height:32px;padding:0 10px;border-radius:8px;font-size:${F.code};
  border:1px solid var(--dsw-alias-border-l1);background:var(--dsw-alias-bg-layer-1);
  color:var(--dsw-alias-label-primary);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
  transition:border-color .16s var(--ease-settle,ease),box-shadow .16s var(--ease-settle,ease)}
.ul_input:focus-visible{outline:none;border-color:color-mix(in srgb,var(--dsw-alias-state-business-primary) 70%,transparent);
  box-shadow:0 0 0 3px color-mix(in srgb,var(--dsw-alias-state-business-primary) 14%,transparent)}
.ul_select{min-height:32px;padding:0 8px;border-radius:8px;font-size:${F.body};
  border:1px solid var(--dsw-alias-border-l1);background:var(--dsw-alias-bg-layer-1);color:var(--dsw-alias-label-primary)}
.ul_facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px 18px}
.ul_fact{display:flex;flex-direction:column;gap:3px;min-width:0}
.ul_factk{font-size:${F.small};color:var(--dsw-alias-label-tertiary)}
.ul_factv{font-size:${F.body};color:var(--dsw-alias-label-primary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ul_factv.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:${F.code}}
.ul_factv.ok{color:var(--dsw-alias-state-success-primary)}
.ul_factv.bad{color:var(--dsw-alias-state-error-primary)}
.ul_row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.ul_btn{min-height:30px;padding:0 14px;border-radius:8px;font-size:${F.body};font-weight:620;cursor:pointer;
  border:1px solid var(--dsw-alias-border-l1);background:color-mix(in srgb,var(--dsw-alias-bg-layer-2) 80%,transparent);
  color:var(--dsw-alias-label-primary);transition:background .16s var(--ease-settle,ease),border-color .16s var(--ease-settle,ease)}
.ul_btn:hover:not(:disabled){background:var(--dsw-alias-bg-layer-3);border-color:var(--dsw-alias-border-l2)}
.ul_btn.primary{border-color:transparent;color:#fff;background:var(--dsw-alias-state-business-primary)}
.ul_btn.primary:hover:not(:disabled){background:color-mix(in srgb,var(--dsw-alias-state-business-primary) 86%,#fff)}
.ul_btn:disabled{opacity:.5;cursor:not-allowed}
.ul_bar{position:relative;height:6px;border-radius:999px;overflow:hidden;background:var(--dsw-alias-bg-layer-2);margin-top:2px}
.ul_barfill{position:absolute;inset:0 auto 0 0;border-radius:999px;background:var(--dsw-alias-state-business-primary);
  animation:ul_slide 1.6s var(--ease-instrument,cubic-bezier(.4,0,.2,1)) infinite}
@keyframes ul_slide{0%{left:0;right:100%}50%{left:0;right:0}100%{left:100%;right:0}}
.ul_step{font-size:${F.small};color:var(--dsw-alias-label-secondary)}
.ul_step b{font-weight:660;color:var(--dsw-alias-label-primary)}
.ul_note{font-size:${F.small};line-height:1.6;color:var(--dsw-alias-label-tertiary)}
.ul_degraded{margin:6px 0 0;padding-left:18px;list-style:disc}
.ul_degraded li{margin-top:2px}
.ul_warn{padding:10px 12px;border-radius:10px;font-size:${F.small};line-height:1.6;
  border:1px solid color-mix(in srgb,var(--dsw-alias-state-warning-primary,var(--dsw-alias-state-business-primary)) 45%,transparent);
  background:color-mix(in srgb,var(--dsw-alias-state-warning-primary,var(--dsw-alias-state-business-primary)) 10%,transparent);
  color:var(--dsw-alias-label-primary)}
.ul_err{padding:10px 12px;border-radius:10px;font-size:${F.small};line-height:1.55;word-break:break-word;
  border:1px solid color-mix(in srgb,var(--dsw-alias-state-error-primary) 40%,transparent);
  background:color-mix(in srgb,var(--dsw-alias-state-error-primary) 8%,transparent);color:var(--dsw-alias-state-error-primary)}
.ul_err pre{margin:6px 0 0;font-size:${F.code};white-space:pre-wrap;word-break:break-all;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;opacity:.9}
.ul_hint{font-size:${F.small};line-height:1.5;color:var(--dsw-alias-label-tertiary)}
.ul_more{font-size:${F.small};color:var(--dsw-alias-label-secondary)}
.ul_more>summary{cursor:pointer;width:fit-content;color:var(--dsw-alias-link,LinkText)}
${TREE_CSS}
`

    /**
     * 一个带超时的 JSON 请求。
     *
     * 设置页可能在 Host 正忙时打开，没有超时的话一次挂起的 fetch 会让整页
     * 永远停在加载态。长任务不走这里——`/setup` 立刻返回，结果靠轮询。
     */
    async function api(path, options) {
      const { timeout = 15000, ...rest } = options ?? {}
      const controller = new AbortController()
      const timer = setTimeout(() => controller.abort(), timeout)
      try {
        const response = await fetch(`${API}${path}`, { ...rest, redirect: 'error', signal: controller.signal })
        const text = await response.text()
        let payload
        try {
          payload = text === '' ? {} : JSON.parse(text)
        } catch {
          payload = { error: text.slice(0, 300) }
        }
        if (!response.ok) throw new Error(payload?.error ?? `HTTP ${response.status}`)
        return payload
      } finally {
        clearTimeout(timer)
      }
    }

    /** 把字节数说成人话。 */
    function human(bytes) {
      if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return ''
      const units = ['B', 'KB', 'MB', 'GB']
      let value = bytes
      let index = 0
      while (value >= 1024 && index < units.length - 1) {
        value /= 1024
        index += 1
      }
      return `${value.toFixed(value >= 100 || index === 0 ? 0 : 1)} ${units[index]}`
    }

    function SettingsPage(props) {
      const lang = useLang()
      const t = makeT(lang)
      const [status, setStatus] = useState(undefined)
      const [job, setJob] = useState(undefined)
      const [error, setError] = useState('')
      const [home, setHome] = useState('')
      const [modelDir, setModelDir] = useState('')
      const [backend, setBackend] = useState('directml')
      const [loading, setLoading] = useState(true)
      // 用户改过输入框之后就别再被轮询结果覆盖回去：那会让人打字打到一半跳字。
      const edited = useRef(false)

      const apply = useCallback(payload => {
        setStatus(payload)
        if (!edited.current) {
          setHome(payload?.home ?? '')
          setModelDir(payload?.modelDir ?? '')
        }
        if (typeof payload?.backend === 'string') setBackend(payload.backend)
        if (payload?.job !== undefined) setJob(payload.job)
      }, [])

      useEffect(() => {
        let alive = true
        api('/status')
          .then(payload => {
            if (alive) apply(payload)
          })
          .catch(err => {
            if (alive) setError(String(err?.message ?? err))
          })
          .finally(() => {
            if (alive) setLoading(false)
          })
        return () => {
          alive = false
        }
      }, [apply])

      // 任务在跑时每秒问一次进度。装依赖可能要几分钟，长轮询不如短查询稳。
      const running = job?.state === 'running'
      useEffect(() => {
        if (!running) return undefined
        let alive = true
        const timer = setInterval(() => {
          api('/progress')
            .then(next => {
              if (!alive) return
              setJob(next)
              if (next?.state !== 'running') {
                // 刚跑完，把最新事实拉一遍，标签页才会从「准备中」跳到「就绪」。
                api('/status').then(payload => {
                  if (alive) apply(payload)
                }).catch(() => {})
              }
            })
            .catch(() => {})
        }, 1000)
        return () => {
          alive = false
          clearInterval(timer)
        }
      }, [running, apply])

      const start = useCallback(async force => {
        setError('')
        try {
          const payload = await api('/setup', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ home, modelDir, backend, force }),
          })
          setJob(payload.job)
        } catch (err) {
          setError(String(err?.message ?? err))
        }
      }, [home, modelDir, backend])

      const venv = status?.venv === true
      const model = status?.model === true
      const ready = venv && model
      const stateLabel = running
        ? t('state.running')
        : ready
          ? t('state.ready')
          : venv || model
            ? t('state.partial')
            : loading
              ? t('unknown')
              : t('state.missing')
      const pillClass = running ? 'warn' : ready ? 'ok' : venv || model ? 'warn' : 'bad'
      // 完整性不是「装没装好」那一档，但它会让装好的环境**部分失效**：WGC 读不到
      // 窗口、输入被 UIPI 吞掉，而且两者都不报错。所以单独标出来，别混进
      // ready/missing 的判断里。
      const integrityLevel = status?.integrity?.level
      const lowIntegrity = integrityLevel === 'low' || integrityLevel === 'untrusted'
      // 装成功也可能少东西：可选依赖（OCR / 快速抓屏 / GDI 兜底）失败只降级。
      // 只在跑完之后说，跑的过程中列表还是半成品，说了也没用。
      const degraded = !running && Array.isArray(job?.degraded) ? job.degraded : []
      // 把 `rapidocr>=3.0` 这种写法翻成人话；认不出的就原样给，总比藏起来好。
      const degradedLabel = spec => {
        const pkg = String(spec).split(';')[0].trim().toLowerCase().match(/^[a-z0-9_.\-]+/)?.[0] ?? ''
        const key = `degraded.${pkg}`
        const text = t(key)
        return text === key ? String(spec) : text
      }

      const fact = (label, value, tone) =>
        h('div', { className: 'ul_fact' }, [
          h('div', { className: 'ul_factk', key: 'k' }, label),
          h('div', { className: `ul_factv${tone ? ` ${tone}` : ''}`, key: 'v', title: typeof value === 'string' ? value : undefined }, value),
        ])

      // 每个设置项：标签 + 控件 + 常显的一行提示 + 默认折叠的说明树。
      const hintFor = key =>
        key === 'backend'
          ? (BACKENDS.includes(backend) ? t(`hint.backend.${backend}`) : '')
          : t(`hint.${key}`)
      const field = (key, control) =>
        h('div', { className: 'ul_field', key }, [
          h('label', { className: 'ul_label', htmlFor: `ui-locate-${key}`, key: 'l' }, t(`field.${key}`)),
          control,
          h('div', { className: 'ul_hint', id: `ui-locate-${key}-hint`, key: 'h' }, hintFor(key)),
          helpDetails(key, lang, t),
        ])

      return h('div', { className: 'ul_root' }, [
        h('div', { className: 'ul_hero', key: 'hero' }, [
          h('div', { className: 'ul_head', key: 'head' }, [
            h('h2', { className: 'ul_title', key: 't' }, t('title')),
            h('span', { className: `ul_pill ${pillClass}`, key: 'p' }, stateLabel),
          ]),
          h('p', { className: 'ul_sub', key: 'sub' }, t('sub')),
        ]),

        h('div', { className: 'ul_card', key: 'where' }, [
          h('div', { className: 'ul_cardhd', key: 'hd' }, [
            h('div', { className: 'ul_cardname', key: 'n' }, t('sec.locations')),
            h('div', { className: 'ul_cardhint', key: 'h' }, t('sec.locations.hint')),
          ]),
          h('div', { className: 'ul_grid', key: 'g' }, [
            field('home', h('input', {
              className: 'ul_input',
              key: 'c',
              id: 'ui-locate-home',
              'aria-describedby': 'ui-locate-home-hint',
              value: home,
              spellCheck: false,
              placeholder: status?.defaults?.home ?? '',
              onChange: event => {
                edited.current = true
                setHome(event.target.value)
              },
            })),
            field('model', h('input', {
              className: 'ul_input',
              key: 'c',
              id: 'ui-locate-model',
              'aria-describedby': 'ui-locate-model-hint',
              value: modelDir,
              spellCheck: false,
              placeholder: status?.defaults?.modelDir ?? '',
              onChange: event => {
                edited.current = true
                setModelDir(event.target.value)
              },
            })),
            field('backend', h('select', {
              className: 'ul_select',
              key: 'c',
              id: 'ui-locate-backend',
              'aria-describedby': 'ui-locate-backend-hint',
              value: backend,
              disabled: running,
              onChange: event => setBackend(event.target.value),
            }, BACKENDS.map(value =>
              h('option', { value, key: value }, t(`backend.${value}`))))),
          ]),
        ]),

        h('div', { className: 'ul_card', key: 'facts' }, [
          h('div', { className: 'ul_cardhd', key: 'hd' }, [
            h('div', { className: 'ul_cardname', key: 'n' }, t('nav')),
          ]),
          h('div', { className: 'ul_facts', key: 'f' }, [
            fact(t('status.venv'), status ? (venv ? t('yes') : t('no')) : t('unknown'), status ? (venv ? 'ok' : 'bad') : ''),
            fact(t('status.model'), status ? (model ? (human(status.modelBytes) || t('yes')) : t('no')) : t('unknown'), status ? (model ? 'ok' : 'bad') : ''),
            fact(t('status.python'), status?.pythonVersion ?? t('unknown'), 'mono'),
            fact(t('status.pkg'), status?.installedVersion ?? t('unknown'), 'mono'),
            fact(t('status.backend'), status?.backend ?? t('unknown'), 'mono'),
            fact(t('status.integrity'), integrityLevel ?? t('unknown'), lowIntegrity ? 'bad' : ''),
          ]),
          h('div', { className: 'ul_row', key: 'row' }, [
            h('button', {
              className: 'ul_btn primary',
              key: 'go',
              disabled: running,
              onClick: () => void start(false),
            }, t('btn.prepare')),
            ready
              ? h('button', {
                  className: 'ul_btn',
                  key: 'again',
                  disabled: running,
                  onClick: () => void start(true),
                }, t('btn.repair'))
              : null,
          ]),
          running
            ? h(Fragment, { key: 'run' }, [
                h('div', { className: 'ul_step', key: 's' }, [
                  t('step.of'),
                  ' ',
                  h('b', { key: 'b' }, `${job?.step ?? ''}${job?.detail ? ` · ${job.detail}` : ''}`),
                ]),
                h('div', { className: 'ul_bar', key: 'bar' }, h('div', { className: 'ul_barfill' })),
              ])
            : null,
          !running && job?.state === 'failed'
            ? h('div', { className: 'ul_err', key: 'e' }, [
                h('div', { key: 't' }, t('err.title')),
                h('div', { key: 'r' }, t('err.retry')),
                h('pre', { key: 'p' }, String(job.error ?? '')),
              ])
            : null,
          lowIntegrity
            ? h('div', { className: 'ul_warn', key: 'w' }, t('warn.integrity'))
            : null,
          degraded.length > 0
            ? h('div', { className: 'ul_warn', key: 'deg' }, [
                h('div', { key: 't' }, t('degraded.title')),
                h('ul', { className: 'ul_degraded', key: 'l' },
                  degraded.map(spec => h('li', { key: String(spec) }, degradedLabel(spec)))),
              ])
            : null,
          error !== ''
            ? h('div', { className: 'ul_err', key: 'err' }, h('pre', {}, error))
            : null,
          h('div', { className: 'ul_note', key: 'note' }, running ? t('hint.job') : ready ? t('hint.ready') : t('hint.first')),
        ]),
      ])
    }

    // ── 接进 shell ────────────────────────────────────────────────────────────
    function apply(ctx) {
      ctx.effect(() => {
        const style = document.createElement('style')
        style.setAttribute('data-plugin', 'ui-locate-mcp')
        style.textContent = CSS
        document.head.appendChild(style)
        return () => style.remove()
      }, 'ui-locate: styles')

      // 导航名由条目持有，界面语言变化时要重新登记；页面内的文字由 useLang 自己跟。
      ctx.effect(() => {
        let dispose = () => {}
        const register = () => {
          dispose()
          const off = ctx.slots.inject('settings.section', () => ctx.slots.register({
            name: 'settings.section',
            id: 'ui-locate',
            order: 42,
            label: () => (DICT[activeLocale()] ?? DICT.en).nav,
            locale: NS,
          }, SettingsPage))
          dispose = typeof off === 'function' ? off : () => {}
        }
        register()
        const observer = typeof MutationObserver === 'function' && document.documentElement
          ? new MutationObserver(register)
          : undefined
        observer?.observe(document.documentElement, { attributes: true, attributeFilter: ['lang'] })
        return () => {
          observer?.disconnect()
          dispose()
        }
      }, 'ui-locate: settings-page')
    }

    /** 当前界面语言：<html lang> 以 zh 开头为中文，其余（含取不到）为英文。 */
    function activeLocale() {
      try {
        const lang = document.documentElement.lang
        return typeof lang === 'string' && lang.toLowerCase().startsWith('zh') ? 'zh' : 'en'
      } catch {
        return 'en'
      }
    }

    /** 某一语言的取词函数；缺的词退回英文，再缺就原样返回键。 */
    function makeT(lang) {
      const dict = DICT[lang] ?? DICT.en
      return Object.assign(key => dict[key] ?? DICT.en[key] ?? key, { locale: lang })
    }

    /** 跟着 <html lang> 走：属性一变就重渲，不用刷新页面。 */
    function useLang() {
      const [lang, setLang] = useState(activeLocale)
      useEffect(() => {
        if (typeof MutationObserver !== 'function' || !document.documentElement) return undefined
        const observer = new MutationObserver(() => setLang(activeLocale()))
        observer.observe(document.documentElement, { attributes: true, attributeFilter: ['lang'] })
        setLang(activeLocale())
        return () => observer.disconnect()
      }, [])
      return lang
    }

    exports.apply = apply
    exports.inject = inject
    exports.name = 'ui-locate-mcp'
    exports.__test = { human, DICT, HELP, F, CSS, TREE_CSS, TREE_CLASS, activeLocale, makeT }
    return module.exports
  },
})
