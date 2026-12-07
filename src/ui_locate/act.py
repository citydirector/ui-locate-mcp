"""把「找」和「做」缝成一次调用 —— P0 的核心。

**为什么要有这一层**

之前的用法是：模型调 ``locate_text`` 拿坐标 → 模型自己决定点哪儿 → 模型调
cua_driver 点击 → 模型再截图确认。每一步都是一次完整的模型往返（实测 8~12
秒）。真实跑一次「买 20 个助剂」花了 9 分半，其中 90% 的时间花在这些往返上，
而不是花在推理上 —— 检测 10ms、OCR 420ms，本来够快。

所以这一层的职责是：**让模型只发一道指令，中间所有步骤在本地跑完**。

    act({text: "确认购买", action: "click", verify: "screen"})

一次调用内部完成：定位 → 点击 → 等 settle → 截图比对 → 回报。

**为什么不在这里直接实现视觉和输入**

两个外部依赖都通过参数注入（``probe`` / ``capture`` / ``perform`` / ``compare``）。
理由是可测性：本模块全是编排逻辑 —— 重试、等待、短路、超时记账 —— 这些恰恰
是最容易写错、也最该被单测覆盖的部分。把 ``onnxruntime`` / ``cv2`` / ``ctypes``
挡在参数后面，测试就能用纯 Python 桩跑完所有分支，不必加载模型、不必开端口、
也不必有一块真屏幕。

**这里不猜，也不假装成功**

``ok: true`` 只表示「这条指令走完了」。动作有没有被目标程序吃下，由
``verify`` 字段独立回答：

  - ``verify: "screen"`` —— 点击点周围的像素变了没有（变了≠点对了，但没变一定有问题）
  - ``verify: {"text": "..."}`` —— 动作后在限定时间内有没有出现这段文字（更强的判据）

两者都给时先比对再等文字，两个都过才叫 ``verified: true``。

``dispatched`` 与 ``verified`` 是两件事，故意分开报：

  - ``dispatched`` —— 输入事件有没有送到目标进程（PostMessage 的返回值、或
    SendInput 实际送出的条数）。它证明"送出去了"，**不证明**程序受理了。
  - ``verified`` —— 屏幕/文字有没有按预期变化。``None`` 表示"这次没有判据"，
    不是"失败"，更不是"成功"。

``verified: false`` 的动作**不会自动重放**。输入是有副作用的：那一次点击可能
已经落下、只是反馈慢了一帧；重放就会点两次（"买 20 个"变成 40 个）。是否重试
由调用方决定 —— 它知道这一步幂不幂等，本模块不知道。
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from ui_locate import griddiff
from ui_locate.handoff import removed_channel_hint, removed_channel_message

# 一次动作结束后到「画面稳定」的默认等待。200ms 覆盖大多数界面切换动画的
# 首帧到可见变化；再长就是白等 —— 需要更久的场景由调用方显式给 settle_ms。
_DEFAULT_SETTLE_MS = 220

# 轮询间隔。太密会拖慢服务（每次 poll 都要跑一次检测+OCR），太疏会错过
# 一闪而过的中间态。实测 150ms 在「点完等界面」这类场景里够用。
_DEFAULT_POLL_MS = 150

# 判定「画面变了」的阈值（平均像素差，0~255）。
# 参考实测：游戏里静止画面连抓两张差 2.8（背景动画/粒子），敲 ESC 差 4.3。
# 所以阈值必须高于纯噪声，又不能高到把「按钮变灰」这种小变化漏掉。
_DEFAULT_CHANGE_THRESHOLD = 3.5

# 「等画面停下来」的上限。多数界面动画 100~400ms；过场 / 加载更久的由调用方给
# settle_timeout_ms，或者用 verify_text 等具体的字。
_DEFAULT_STABLE_TIMEOUT_MS = 1500

# action=wait 的上限。MCP 层的 HTTP 客户端超时是 180 秒，再长连接会先断；
# 超过就截到这里，结果里写明 clamped_from_ms。
_WAIT_MAX_MS = 170_000
# until=change 的抓帧间隔：要等的是「界面切换」，不是逐帧动画
_WAIT_CHANGE_POLL_MS = 1000
# until=change 的判据：任一变化区域的强度（格内平均差的最大值，0~255）达到它。
# 不用变化格占比：实测 1600x900 主界面空闲时，背景光效对基准帧的占比在
# 0.03~0.15 之间漂移，而切换一个按钮的占比只有 0.14，两者重叠。强度分得开：
# 空闲最大 34，界面切换最小 166（按钮）、217~226（换页）。取 64，两侧都有余量。
_WAIT_CHANGE_STRENGTH = 64.0
_STABLE_MIN_MS = 60
_STABLE_POLL_MS = 50

# 网格差分里「点击点附近有一块变化」算生效的强度下限（格内平均差，0~255）。
# 远高于粒子/水面的 3~6，按钮高亮、弹出面板一般 15 以上。
_REGION_STRENGTH = 16.0
# 整屏比对（纯键盘动作）时，变化格占比超过它也算生效：开关菜单、切换页签。
_SCREEN_FRAC = 0.05

# 动作前先量一下「什么都不做时画面自己变多少」：连抓三帧、间隔 40ms。
# 水面、粒子、视频背景下，静止画面相邻帧就有一半格子在变、平均差 8 以上，
# 绝对阈值 3.5 在这种画面上等于永远判「生效」（实测点空白水面 verified:true）。
_NOISE_GAP_MS = 40
# 噪声帧里变化格占比超过它就当「动态画面」：此后判据全部相对噪声来定。
_ANIMATED_FRAC = 0.01


class ActError(RuntimeError):
    """指令本身写错了（缺参数、动作名不认识）。"""


def _now(clock: Callable[[], float]) -> float:
    return clock()


def _ms(start: float, clock: Callable[[], float]) -> float:
    return round((clock() - start) * 1000, 1)


# ---------------------------------------------------------------------------
# 单步：定位
# ---------------------------------------------------------------------------

def resolve_target(
    spec: dict,
    *,
    probe: Callable[..., dict | None],
    timings: dict,
    clock: Callable[[], float],
) -> tuple[dict | None, dict]:
    """把 spec 变成「要点哪个像素」。

    三种来源，优先级从高到低：

      1. ``text``  —— 屏幕上按文字找（最常用；界面一变坐标就变，文字不变）
      2. ``x`` + ``y`` —— 直接给坐标（已知位置、或上一次调用返回的坐标）
      3. ``at``    —— 上一次结果里的元素引用（``steps`` 内部用）

    返回 ``(target, info)``；找不到时 target 为 None，info 里带原因与候选数。
    """
    t0 = _now(clock)
    text = spec.get("text")
    if text:
        hit = probe(text, spec)
        timings["find_ms"] = _ms(t0, clock)
        if hit is None:
            return None, {"reason": "not-found", "text": text}
        if hit.get("ambiguous"):
            return None, {
                "reason": "ambiguous",
                "text": text,
                "count": hit.get("count"),
                "candidates": hit.get("candidates"),
            }
        return {
            "text": hit.get("matched") or text,
            "cx": int(round(float(hit["cx"]))),
            "cy": int(round(float(hit["cy"]))),
            "w": int(round(float(hit.get("w") or 0))),
            "h": int(round(float(hit.get("h") or 0))),
            "conf": float(hit.get("conf") or 0),
            "score": hit.get("score"),
            "match_tier": hit.get("match_tier"),
        }, {"reason": "text", "match_tier": hit.get("match_tier")}

    if spec.get("x") is not None and spec.get("y") is not None:
        timings["find_ms"] = _ms(t0, clock)
        return {
            "text": None,
            "cx": int(round(float(spec["x"]))),
            "cy": int(round(float(spec["y"]))),
            "w": 0,
            "h": 0,
            "conf": 1.0,
            "score": None,
        }, {"reason": "coordinates"}

    at = spec.get("at")
    if isinstance(at, dict) and at.get("cx") is not None:
        timings["find_ms"] = _ms(t0, clock)
        return {
            "text": at.get("text"),
            "cx": int(round(float(at["cx"]))),
            "cy": int(round(float(at["cy"]))),
            "w": int(round(float(at.get("w") or 0))),
            "h": int(round(float(at.get("h") or 0))),
            "conf": float(at.get("conf") or 1.0),
            "score": None,
        }, {"reason": "reference"}

    timings["find_ms"] = _ms(t0, clock)
    raise ActError("需要 text（按文字找）或 x 与 y（直接给坐标）")


def _point_from(value: Any, *, probe: Callable[..., dict | None], spec: dict,
                timings: dict, clock: Callable[[], float],
                what: str) -> tuple[int, int] | None:
    """把「一个点」的三种写法解成坐标：``{cx, cy}`` / 数字 / 屏幕上的文字。"""
    if value is None:
        return None
    if isinstance(value, dict) and value.get("cx") is not None:
        return int(round(float(value["cx"]))), int(round(float(value["cy"])))
    if isinstance(value, (int, float)):
        # 只给了一个数，无法构成点 —— 报错比猜好
        raise ActError(f"{what} 只给了半个坐标：{value!r}")
    if isinstance(value, list) and len(value) == 2:
        return int(round(float(value[0]))), int(round(float(value[1])))
    if isinstance(value, str) and _XY.match(value):
        # "40,-540" 是坐标，不是要在屏幕上找的文字（MCP 文档里就这么写的）
        a, b = value.split(",")
        return int(round(float(a))), int(round(float(b)))
    if isinstance(value, str) and value.strip():
        t0 = _now(clock)
        hit = probe(value.strip(), spec)
        timings["find_ms"] = round(timings.get("find_ms", 0.0) + _ms(t0, clock), 1)
        if hit is None:
            raise ActError(f"{what} 在屏幕上找不到：{value!r}")
        return int(round(float(hit["cx"]))), int(round(float(hit["cy"])))
    return None


# ---------------------------------------------------------------------------
# 单步：动作
# ---------------------------------------------------------------------------

_XY = re.compile(r"^\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*$")


def _keys(value: Any) -> str:
    """键名可以是 "ctrl+a"，也可以是 ["ctrl", "a"]。以前列表被 str() 成 "['ctrl', 'a']"。"""
    if isinstance(value, (list, tuple)):
        return "+".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "")


_MOUSE_ACTIONS = {"click", "double_click", "right_click", "middle_click", "hover", "move"}
_TOUCH_ACTIONS = {"long_press", "touch_down", "touch_move", "touch_up"}
_KEYBOARD_ACTIONS = {"type", "write", "press", "key", "hold", "hold_key", "hotkey", "shortcut"}

# 有后台实现的动作：只有点击类。它们能靠 PostMessage 把带坐标的 WM_* 直接
# 投给目标窗口，不需要焦点、不动真实指针。
_CLICK_ACTIONS = {"click", "double_click", "right_click", "middle_click"}

_BG_ALIASES = ("background", "bg")
_FG_ALIASES = ("foreground", "fg", "send_input", "sendinput", "send", "input")
_MSG_ALIASES = ("message", "post", "postmessage", "msg")


def delivery_plan(action: str, spec: dict) -> tuple[str | None, str | None, str | None]:
    """决定这次动作走哪条通道。返回 ``(delivery, 拒绝原因, 拒绝码)``。

    ``background`` 是一个**声明式**选项：调用方说"别动我的前台"，那本模块就
    只能答应或者明确拒绝 —— 绝不能"后台不行就悄悄换成前台"。悄悄降级的表现
    是：用户正在打字，光标突然跳走、焦点被抢。比动作失败糟糕得多。

    后台目前只对点击类动作有实现。键盘要投 WM_KEYDOWN，得先解决"发给哪个
    窗口、焦点语义怎么算"，而 PostMessage 键盘在 Chromium / WPF 上普遍不认 ——
    与其猜一个不可靠的实现，不如明确说"不支持"。

    拒绝码分三种，因为调用方要做的事不一样：``BACKGROUND_UNAVAILABLE`` 是
    "这个动作没有后台实现"（可改用 foreground、交给 cua-windows 或放弃），
    ``CHANNEL_REMOVED`` 是"这条通道已经移除"（``message`` 一类，换 cua-windows /
    background / foreground），``BAD_DELIVERY`` 是拼错了（改单词即可）。
    """
    raw = str(spec.get("delivery") or "").strip().lower()
    if not raw or raw == "auto":
        return None, None, None  # 交给输入层的默认行为
    if raw in _FG_ALIASES:
        # 显式前台：点击类改走 send_input（会移动真实指针、必要时切前台），
        # 键盘/其它动作本来就只走 SendInput，不需要额外参数。
        return ("send_input" if action in _CLICK_ACTIONS else None), None, None
    if raw in _BG_ALIASES:
        if action in _CLICK_ACTIONS:
            return "background", None, None
        return None, (
            f"{action} 没有后台实现：ui-locate 的后台通道只做点击类动作。"
            "要执行这个动作请用 delivery=\"foreground\"（会移动真实指针并切换前台）；"
            "挂载了 cua-windows 时，普通桌面程序的后台移动 / 拖动 / 按键可以交给它"
            "（cua_run_code / computer-use bundle）。"
        ), "BACKGROUND_UNAVAILABLE"
    if raw in _MSG_ALIASES:
        # 0.8.0 起移除：裸 PostMessage 点击已被 cua-windows 的后台鼠标完整覆盖。
        # 仍然认得这个词，好在**动手之前**说清楚该去哪儿，而不是报"不认识"。
        return None, removed_channel_message(raw), "CHANNEL_REMOVED"
    return (None,
            f"不认识的 delivery {raw!r}；可用 foreground / background / message / auto",
            "BAD_DELIVERY")


def build_action(spec: dict, target: dict) -> tuple[str, dict]:
    """spec → (动作名, 传给输入层的一组参数)。

    单独拆出来是为了能在没有输入通道的机器上测：给定 spec 与 target，得到
    的那组参数是纯数据，可以逐字段断言。
    """
    action = str(spec.get("action") or "click").strip().lower()
    params: dict[str, Any] = {}
    action, params = _build(action, spec, target)
    # 输入方式随动作一起带下去（没给就由输入层按 环境变量 / runtime.json 决定）
    if spec.get("pointer") and action in _MOUSE_ACTIONS | {"drag", "scroll"}:
        params["pointer"] = str(spec["pointer"])
    if spec.get("keys_mode") and action in ("press", "hotkey", "hold"):
        params["keys_mode"] = str(spec["keys_mode"])
    # adb 设备：输入走 adb，不涉及前台窗口
    if action != "none" and _is_adb_spec(spec.get("window") or spec.get("monitor")):
        params["device"] = str(spec.get("window") or spec.get("monitor")).strip()
        return action, params
    # 前台：输入层发 SendInput 前把目标窗口切到前台（见 server._focus）
    if action != "none":
        if spec.get("hwnd") not in (None, "", 0):
            # 后台投递必须绑定窗口：坐标只说"点哪儿"，不说明"点进谁的窗口"。
            params["hwnd"] = int(spec["hwnd"])
        win = spec.get("window")
        if not win and _is_window_spec(spec.get("monitor")):
            win = spec.get("monitor")
        if win:
            params["window"] = win
        if spec.get("focus") not in (None, "", "auto"):
            params["focus"] = spec["focus"]
        if spec.get("activate") not in (None, ""):
            # 只在后台通道生效；非法值由 background 明确拒绝（bad_activate）。
            params["activate"] = str(spec["activate"])
    return action, params


def _is_adb_spec(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith("adb:")


def _is_window_spec(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    return low.startswith("window:") or low.startswith("hwnd:")


def scope_monitor(spec: dict) -> Any:
    """定位范围：显式 ``monitor`` 优先，其次是绑定的窗口。

    绑定窗口既决定「投递给谁」，也就该决定「在哪找」。之前只看 ``monitor``，
    于是 ``window=<句柄>`` + ``text`` 会拿**全屏** OCR 的坐标去换算该窗口的
    客户区坐标 —— 文字其实在别处时，点下去就落在目标窗口的随机位置。
    实测过一次：msinfo32 的「系统摘要」同时命中 DSH 正文，投递后点到了结果区
    标题而不是树项。

    这里只做「参数 → monitor 写法」的纯转换，不碰 Win32；真正的按窗抓图在
    ``window.py`` 里，``as_spec`` 复用本函数，避免两处各写一套规则。
    """
    monitor = spec.get("monitor")
    if monitor not in (None, ""):
        return monitor
    window = spec.get("window")
    if window in (None, "", 0):
        return None
    if isinstance(window, int):
        return f"hwnd:{window}"
    s = str(window).strip()
    low = s.lower()
    if low.startswith("window:") or low.startswith("hwnd:"):
        return s
    if s.isdecimal() or low.startswith("0x"):
        return f"hwnd:{s}"
    return f"window:{s}"


def _build(action: str, spec: dict, target: dict) -> tuple[str, dict]:
    params: dict[str, Any] = {}

    if action in _MOUSE_ACTIONS:
        params = {"x": target["cx"], "y": target["cy"]}
        if action in ("click", "double_click", "right_click", "middle_click"):
            params["button"] = {
                "click": "left",
                "double_click": "left",
                "right_click": "right",
                "middle_click": "middle",
            }[action]
            params["count"] = 2 if action == "double_click" else int(spec.get("count") or 1)
            params["delivery"] = str(spec.get("delivery") or "auto")
            params["delay_ms"] = int(spec.get("click_delay_ms") or 40)
        return action, params

    if action == "drag":
        # 起点：默认就是要找的那个元素；也允许 from / from_x+from_y 显式给。
        # 注意这里只认已经解成坐标的写法 —— 「from 写成一段文字」要跑检测，
        # 那件事在 act() 里做（build_action 是纯函数，不碰外部世界）。
        start = spec.get("from")
        if isinstance(start, dict) and start.get("cx") is not None:
            params["x1"] = int(round(float(start["cx"])))
            params["y1"] = int(round(float(start["cy"])))
        elif isinstance(start, (list, tuple)) and len(start) == 2:
            params["x1"] = int(round(float(start[0])))
            params["y1"] = int(round(float(start[1])))
        elif spec.get("from_x") is not None and spec.get("from_y") is not None:
            params["x1"] = int(round(float(spec["from_x"])))
            params["y1"] = int(round(float(spec["from_y"])))
        else:
            params["x1"], params["y1"] = target["cx"], target["cy"]
        params["x2"] = None   # 终点由 finish_drag 补，因为可能要按文字找
        params["y2"] = None
        params["button"] = str(spec.get("button") or "left")
        params["steps"] = int(spec.get("steps") or 12)
        params["duration_ms"] = int(spec.get("duration_ms") or 300)
        # 触屏拖动的两端停顿（只有 adb 目标用得上；见 ui_locate.adb.drag_commands）
        for key in ("hold_start_ms", "hold_end_ms"):
            if spec.get(key):
                params[key] = int(spec[key])
        return action, params

    if action == "scroll":
        params = {
            "x": target["cx"],
            "y": target["cy"],
            "delta": int(spec.get("delta") or -3),
            "horizontal": bool(spec.get("horizontal")),
        }
        return action, params

    if action in ("type", "write"):
        params = {"text": str(spec.get("value") or spec.get("input") or ""),
                  "delay_ms": int(spec.get("type_delay_ms") or 12)}
        return "type", params

    if action in ("press", "key"):
        params = {"key": _keys(spec.get("key") or spec.get("value") or "")}
        if spec.get("hold_ms"):
            params["hold_ms"] = int(spec["hold_ms"])
        return "press", params

    if action in ("hold", "hold_key"):
        params = {"keys": _keys(spec.get("keys") or spec.get("key") or spec.get("value") or ""),
                  "duration_ms": int(spec.get("duration_ms") or 500)}
        return "hold", params

    if action in ("hotkey", "shortcut"):
        params = {"keys": _keys(spec.get("keys") or spec.get("value") or "")}
        return "hotkey", params

    if action in _TOUCH_ACTIONS:
        # 只对 adb 目标有意义；分段触摸让「按下 → 抓图看落点 → 移过去 → 松手」可以拆开做
        params = {"x": target["cx"], "y": target["cy"]}
        if spec.get("hold_ms"):
            params["hold_ms"] = int(spec["hold_ms"])
        return action, params

    if action in ("wait", "none", "noop"):
        return "none", {}

    raise ActError(
        f"不认识的动作 {action!r}；可用：click / double_click / right_click / "
        "middle_click / hover / move / drag / scroll / type / press / hold / hotkey；"
        "adb 目标另有 long_press / touch_down / touch_move / touch_up"
    )


def finish_drag(params: dict, spec: dict, *, probe: Callable[..., dict | None],
                timings: dict, clock: Callable[[], float]) -> dict:
    """drag 的终点可以写成 ``to_x``/``to_y``、``to``（点或文字）、或 ``to: "某段文字"``。"""
    out = dict(params)
    if out.get("x2") is None or out.get("y2") is None:
        end = _point_from(spec.get("to"), probe=probe, spec=spec, timings=timings,
                          clock=clock, what="拖动终点 to")
        if end is not None:
            out["x2"], out["y2"] = end
        elif spec.get("to_x") is not None and spec.get("to_y") is not None:
            out["x2"] = int(round(float(spec["to_x"])))
            out["y2"] = int(round(float(spec["to_y"])))
        else:
            # 不猜：没给终点就是原地拖，几乎没有意义，早报错比默默点一下好
            raise ActError("drag 需要终点：to / to_x+to_y / 或 to 写成屏幕上的文字")
    return out


def _materialize_points(spec: dict, *, probe: Callable[..., dict | None],
                        timings: dict, clock: Callable[[], float]) -> dict:
    """把 drag 里写成文字的 ``from`` / ``to`` 换成坐标。

    放在 act() 里而不是 build_action 里，是为了让 build_action 保持纯函数 ——
    它只做「参数整形」，不该为了拿一个坐标去跑一次检测。
    """
    out = dict(spec)
    for key, name in (("from", "拖动起点 from"), ("to", "拖动终点 to")):
        value = out.get(key)
        if isinstance(value, str) and value.strip():
            pt = _point_from(value, probe=probe, spec=spec, timings=timings,
                             clock=clock, what=name)
            out[key] = {"cx": pt[0], "cy": pt[1]}
    return out


# ---------------------------------------------------------------------------
# 验证
# ---------------------------------------------------------------------------

def _frame_shape(frame: Any) -> Any:
    """截图帧 → 形状。帧一般是 ``(img, origin)``，也可能只是 img。"""
    try:
        img, _origin = frame
    except (TypeError, ValueError):
        return getattr(frame, "shape", None)
    return getattr(img, "shape", None)


def verify_screen(
    before: Any,
    after: Any,
    *,
    x: int,
    y: int,
    compare: Callable[..., float | None],
    radius: int = 90,
) -> dict:
    """比对动作前后点击点周围的像素。

    只看点击点附近而不是整屏，是因为整屏里有太多与本次动作无关的变化
    （时钟、光标闪烁、背景动画）。实测整屏平均差在游戏里静止时就有 2.8。
    x / y 为 None（纯键盘动作、没有目标点）时整屏比，结果里 ``scope: "screen"``。
    """
    diff = compare(before, after, x, y, radius)
    if diff is None:
        before_shape, after_shape = _frame_shape(before), _frame_shape(after)
        if before_shape is not None and after_shape is not None and before_shape != after_shape:
            # 尺寸变了就**不**比像素：两张图的坐标根本不是同一套。这既不能算
            # "变了"、也不能算"没变"，只能报"不可比"，并把尺寸单独说清楚 ——
            # 调用方据此知道是窗口改大小/换了显示器，而不是动作没生效。
            return {"kind": "screen", "changed": None, "changed_enough": None,
                    "size_changed": True,
                    "before_size": list(before_shape[:2]),
                    "after_size": list(after_shape[:2]),
                    "note": "两次截图尺寸不同：不比较像素，也不代表动作生效"}
        return {"kind": "screen", "changed": None, "changed_enough": None,
                "size_changed": False,
                "note": "无法比对（截图缺失或尺寸不一致）"}
    return {
        "kind": "screen",
        "changed": round(float(diff), 2),
        "changed_enough": float(diff) > _DEFAULT_CHANGE_THRESHOLD,
        "threshold": _DEFAULT_CHANGE_THRESHOLD,
        "size_changed": False,
        "radius": radius if x is not None else None,
        "scope": "point" if x is not None else "screen",
    }


def wait_for_text(
    text: str,
    spec: dict,
    *,
    probe: Callable[..., dict | None],
    timeout_ms: int,
    poll_ms: int,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict:
    """轮询等某段文字出现在屏幕上。返回命中元素或超时。

    这是 P2 里最值钱的一个动作：游戏/安装程序里大量时间花在「等某个界面出来」，
    以前只能由模型反复截图来判断，一次往返 8~12 秒。
    """
    start = _now(clock)
    deadline = start + max(timeout_ms, 0) / 1000.0
    polls = 0
    while True:
        polls += 1
        hit = probe(text, spec)
        if hit is not None:
            return {
                "found": True,
                "matched": hit.get("matched"),
                "cx": int(round(float(hit["cx"]))),
                "cy": int(round(float(hit["cy"]))),
                "w": int(round(float(hit.get("w") or 0))),
                "h": int(round(float(hit.get("h") or 0))),
                "conf": round(float(hit.get("conf") or 0), 3),
                "elapsed_ms": _ms(start, clock),
                "polls": polls,
                # 文字写成「A|B|C」时，命中的是哪一个
                **({"query": hit["query"]} if hit.get("query") else {}),
            }
        if _now(clock) >= deadline:
            return {
                "found": False,
                "text": text,
                "elapsed_ms": _ms(start, clock),
                "polls": polls,
                "timeout_ms": timeout_ms,
            }
        sleep(max(poll_ms, 10) / 1000.0)


def wait_change(
    grab: Callable[[], Any],
    differ: Callable[..., dict | None],
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    timeout_ms: int,
    poll_ms: int = _WAIT_CHANGE_POLL_MS,
    noise_ms: int = 300,
) -> dict:
    """从现在这一帧起，等画面变了再返回（弹窗出来、战斗结束、过场开始）。

    先隔 noise_ms 再抓一帧，这两帧之间就在变的格子（粒子、闪烁）记为噪声、
    之后不计。慢速漂移的背景（光效、渐变）在 300ms 里看不出来，但几秒后对
    基准帧的差会累积到 1 成格子 —— 所以判据不看变化格多少，看变化有多强
    （见 _WAIT_CHANGE_STRENGTH）：界面切换是硬边，漂移是缓变。
    """
    t0 = _now(clock)
    deadline = t0 + max(timeout_ms, 0) / 1000.0
    base = grab()
    sleep(max(noise_ms, 0) / 1000.0)
    second = grab()
    d0 = differ(base, second)
    ignore = d0.get("_mask") if d0 else None
    frames = 2
    noise = int(ignore.sum()) if ignore is not None else None
    while True:
        if _now(clock) >= deadline:
            return {"changed": False, "elapsed_ms": _ms(t0, clock), "frames": frames,
                    "timeout_ms": timeout_ms, "noise_cells": noise}
        sleep(max(poll_ms, 10) / 1000.0)
        cur = grab()
        frames += 1
        d = differ(base, cur, ignore=ignore) if ignore is not None else differ(base, cur)
        if d is None:
            return {"changed": True, "reason": "size", "elapsed_ms": _ms(t0, clock),
                    "frames": frames}
        strongest = max((float(r.get("strength") or 0) for r in d.get("regions") or []), default=0.0)
        if strongest >= _WAIT_CHANGE_STRENGTH:
            return {"changed": True, "elapsed_ms": _ms(t0, clock), "frames": frames,
                    "strength": strongest,
                    "changed_cells": d.get("changed_cells"),
                    "changed_frac": d.get("changed_frac"),
                    "regions": (d.get("regions") or [])[:5],
                    "noise_cells": noise}


def _wait_budget(spec: dict, default_ms: int) -> tuple[int, int | None]:
    """(实际等多久, 被截断前的值或 None)。"""
    want = int(spec.get("timeout_ms") or default_ms)
    if want > _WAIT_MAX_MS:
        return _WAIT_MAX_MS, want
    return want, None


# ---------------------------------------------------------------------------
# 组合：一次调用
# ---------------------------------------------------------------------------

def act(
    spec: dict,
    *,
    probe: Callable[..., dict | None],
    capture: Callable[[Any], Any],
    perform: Callable[[str, dict], dict],
    compare: Callable[..., float | None],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    differ: Callable[[Any, Any], dict | None] | None = None,
) -> dict:
    """定位 → 动作 → 验证，一次调用完成。

    参数说明见模块 docstring。``spec`` 里认识的键：

      action        动作名，默认 click
      text          按文字找目标（推荐）；或给 x / y
      verify        None（不验证）| "screen" | {"text": "...", "timeout_ms": n}
      settle        "auto"（默认）| "stable" | "fixed" | "none"
                    auto：verify="screen" 且有 differ 时等画面停下来（stable），
                    否则固定等 settle_ms。给了 settle_ms 而没给 settle 时按 fixed
      settle_ms     固定等待的毫秒数，默认 220
      settle_timeout_ms  stable 最多等多久，默认 1500
      focus         "auto"（默认）| 窗口写法 | false —— 见输入层，act 只是透传
      on_fail       "abort"（默认）| "continue"，只在 steps 里有意义

    返回的 ``ok`` 只表示流程走完；``verified`` 才表示「确实生效了」。
    """
    timings: dict[str, float] = {}
    t_all = _now(clock)
    monitor = spec.get("monitor")

    # wait 带文字：轮询到它出现为止。以前这里只查一次就走 resolve_target，
    # 「等某个界面出来」只有 steps 里能做。文字可写成「A|B|C」，任一出现就返回。
    if str(spec.get("action") or "").strip().lower() == "wait" and spec.get("text"):
        budget, clamped = _wait_budget(spec, 8000)
        res = wait_for_text(str(spec["text"]), spec, probe=probe, timeout_ms=budget,
                            poll_ms=int(spec.get("poll_ms") or _DEFAULT_POLL_MS),
                            sleep=sleep, clock=clock)
        if clamped:
            res["clamped_from_ms"] = clamped
        timings["wait_ms"] = res["elapsed_ms"]
        timings["total_ms"] = _ms(t_all, clock)
        found = bool(res["found"])
        out = {
            "ok": found,
            "stage": "done" if found else "wait",
            "action": "none",
            "target": {k: res[k] for k in ("cx", "cy", "w", "h", "conf")} | {
                "text": res.get("matched"), "query": res.get("query")} if found else None,
            "target_source": "text" if found else None,
            "performed": None,
            "verified": None,
            "wait": res,
            "timings": timings,
        }
        if not found:
            out["error"] = f"等 {spec['text']!r} 超时（{budget}ms）"
        return out

    # 纯等待 / 空动作没有目标可找 —— 必须在 resolve_target 之前截住。
    # 之前这里漏了，导致 steps 里的 {"action": "wait"} 直接抛「需要 text」，
    # 而它明明是合法的一步（"等界面加载完"）。
    if str(spec.get("action") or "").strip().lower() in ("wait", "none", "noop") \
            and not spec.get("text") and spec.get("x") is None:
        settle_info = None
        ok = True
        if str(spec.get("action")).strip().lower() == "wait" and differ is not None \
                and str(spec.get("until") or "").lower() == "change":
            budget, clamped = _wait_budget(spec, 30000)
            change = wait_change(lambda: capture(monitor), differ, sleep=sleep, clock=clock,
                                 timeout_ms=budget,
                                 poll_ms=int(spec.get("poll_ms") or _WAIT_CHANGE_POLL_MS))
            if clamped:
                change["clamped_from_ms"] = clamped
            timings["wait_ms"] = change["elapsed_ms"]
            timings["total_ms"] = _ms(t_all, clock)
            out = {"ok": bool(change["changed"]), "stage": "done" if change["changed"] else "wait",
                   "action": "none", "target": None, "target_source": None,
                   "performed": None, "verified": None, "change": change, "timings": timings}
            if not change["changed"]:
                out["error"] = f"{budget}ms 内画面没有变化"
            return out
        if str(spec.get("action")).strip().lower() == "wait" and differ is not None \
                and str(spec.get("until") or "stable").lower() == "stable":
            # 不给文字的 wait = 等画面停下来（加载完、动画放完）
            try:
                settle_info, _ = wait_stable(
                    lambda: capture(monitor), differ, sleep=sleep, clock=clock,
                    timeout_ms=int(spec.get("timeout_ms") or spec.get("settle_timeout_ms") or 3000),
                    min_ms=0)
                ok = bool(settle_info["stable"])
            except Exception as exc:  # noqa: BLE001
                settle_info = {"stable": None, "error": f"{type(exc).__name__}: {exc}"}
                ok = False
            timings["settle_ms"] = settle_info.get("elapsed_ms", 0.0)
        timings["total_ms"] = _ms(t_all, clock)
        out = {
            "ok": ok,
            "stage": "done" if ok else "wait",
            "action": "none",
            "target": None,
            "target_source": None,
            "performed": None,
            "dispatched": None,
            "verified": None,
            "timings": timings,
        }
        if settle_info is not None:
            out["settle"] = {"mode": "stable", **settle_info}
            if not ok:
                out["error"] = "画面在时限内一直在变（动画 / 过场 / 视频），没等到静止"
        return out

    act_name = str(spec.get("action") or "click").strip().lower()
    has_target = bool(spec.get("text")) or spec.get("x") is not None or isinstance(spec.get("at"), dict)
    if act_name == "drag" and not has_target:
        # drag 只给了起点（from / from_x+from_y）：起点就是目标
        start = None
        if spec.get("from_x") is not None and spec.get("from_y") is not None:
            start = (int(round(float(spec["from_x"]))), int(round(float(spec["from_y"]))))
        elif spec.get("from") not in (None, ""):
            start = _point_from(spec["from"], probe=probe, spec=spec, timings=timings,
                                clock=clock, what="拖动起点 from")
        if start is not None:
            spec = {**spec, "at": {"text": None, "cx": start[0], "cy": start[1]}}
            has_target = True
    if act_name in _KEYBOARD_ACTIONS and not has_target:
        # 纯键盘动作不需要目标：游戏里「按 ESC」「按住 W」「Ctrl+S」本来就没有
        # 可点的东西。以前这里要求 text 或 x/y，调用方只好随便编一个坐标。
        timings["find_ms"] = 0.0
        target = {"text": None, "cx": None, "cy": None, "w": 0, "h": 0, "conf": 1.0, "score": None}
        info = {"reason": "keyboard"}
    else:
        target, info = resolve_target(spec, probe=probe, timings=timings, clock=clock)
    if target is None:
        timings["total_ms"] = _ms(t_all, clock)
        if info.get("reason") == "ambiguous":
            # 不点。同名多目标时「取第一个」等于替调用方掷骰子，而它点错的
            # 代价可能不可逆（删除、发送、购买）。把候选原样交回去。
            return {
                "ok": False,
                "stage": "find",
                "code": "AMBIGUOUS_TARGET",
                "error": f"同一范围内有 {info.get('count')} 处 {info.get('text')!r}，没有唯一目标",
                "hint": "改用坐标、ui_locate_marks 的编号，或更长的唯一文本",
                "target": None,
                "candidates": info.get("candidates"),
                "dispatched": None,
                "verified": None,
                "timings": timings,
            }
        return {
            "ok": False,
            "stage": "find",
            "error": f"屏幕上没找到 {info.get('text')!r}",
            "target": None,
            "dispatched": None,
            "verified": None,
            "timings": timings,
        }

    action, params = build_action(spec, target)
    result: dict[str, Any] = {
        "ok": True,
        "target": target,
        "target_source": info.get("reason"),
        "action": action,
    }

    # 命中靠哪一档。exact 最可靠，starts 次之（通常就是图标被 OCR 读成了
    # 一个字符，剥掉之后才相等）；contains 在动手路径上已经被 probe 拦掉，
    # 真出现在这里说明调用方自己绕过了 _probe_hit，值得在结果里留痕。
    # 不把它做成"是否成功"的判据 —— 成没成看 verified，那是另一件事。
    if info.get("match_tier"):
        result["match_tier"] = info["match_tier"]

    if action == "none":
        timings["total_ms"] = _ms(t_all, clock)
        result.update({"performed": None, "dispatched": None, "verified": None,
                       "timings": timings})
        return result

    # 通道在这里定，然后才轮到"抓 before 图"。后台不支持的组合要在
    # **动手之前**拒绝：先抓一张图再报错，等于为了报错多付一次抓屏代价，
    # 还会让调用方误以为"已经开始执行了"。
    plan, refusal, plan_code = delivery_plan(action, spec)
    if refusal:
        timings["total_ms"] = _ms(t_all, clock)
        result.update({
            "ok": False,
            "stage": "act",
            "code": plan_code or "BACKGROUND_UNAVAILABLE",
            "error": refusal,
            "performed": None,
            "dispatched": False,
            "verified": None,
            "delivery": str(spec.get("delivery") or "").strip().lower(),
            "timings": timings,
        })
        if plan_code == "CHANNEL_REMOVED":
            result["hint"] = removed_channel_hint()
        return result
    if plan:
        params["delivery"] = plan
    result["delivery"] = plan or params.get("delivery") or "auto"

    if action == "drag":
        spec = _materialize_points(spec, probe=probe, timings=timings, clock=clock)
        params = finish_drag(params, spec, probe=probe, timings=timings, clock=clock)

    verify = spec.get("verify")
    before = None
    noise: dict | None = None
    capture_error = None
    if verify == "screen":
        # 抓 before 图失败**不能**中断整次调用。抓屏和输入是两条独立的能力：
        # 在本机的受限进程里，抓屏会被拦（OSError: screen grab failed）而键盘
        # 注入照样可用。以前这里直接抛，结果连"动作到底有没有执行"都报不出去 ——
        # 调用方只看到 500，完全不知道该重试还是该换通道。
        try:
            before = capture(monitor)
            if differ is not None and spec.get("noise_ms", _NOISE_GAP_MS):
                before, noise = sample_noise(
                    before, lambda: capture(monitor), differ, compare,
                    x=target["cx"], y=target["cy"],
                    radius=int(spec.get("verify_radius") or 90),
                    gap_ms=int(spec.get("noise_ms") or _NOISE_GAP_MS), sleep=sleep)
        except Exception as exc:  # noqa: BLE001
            capture_error = f"{type(exc).__name__}: {exc}"

    t0 = _now(clock)
    try:
        performed = perform(action, params)
    except Exception as exc:  # noqa: BLE001 - 输入层抛什么都得变成结构化失败
        timings["act_ms"] = _ms(t0, clock)
        timings["total_ms"] = _ms(t_all, clock)
        result.update({
            "ok": False,
            "stage": "act",
            "error": f"{type(exc).__name__}: {exc}",
            "performed": None,
            # 走到这里说明输入层根本没把事件送出去（或明确拒绝送），
            # 所以 dispatched 是 False 而不是 None：这不是"没验证"。
            "dispatched": False,
            "verified": None,
            "timings": timings,
        })
        # 输入层可以给自己的失败一个稳定 code（如 BACKGROUND_UNAVAILABLE）。
        # 用 attr 而不是 import 它：act 是纯编排层，不依赖 ctypes / Win32。
        code = getattr(exc, "code", None)
        if code:
            result["code"] = code
            body = getattr(exc, "body", None)
            if callable(body):
                try:
                    hint = body().get("hint")
                except Exception:  # noqa: BLE001
                    hint = None
                if hint:
                    result["hint"] = hint
        # 这条路径也必须带上 capture_error。抓屏失败与动作失败同时发生时，
        # 只说「动作失败」等于把另一半真相扔掉：调用方会去查目标窗口，
        # 而真正的问题可能是本进程根本没有抓屏/注入权限 —— 两件事该查的
        # 方向完全相反。曾经就是这里早退，e2e 里只看到 stage:act 而不知道
        # 连 before 图都没拿到。
        if capture_error:
            result["verify_unavailable"] = capture_error
        return result
    timings["act_ms"] = _ms(t0, clock)
    result["performed"] = performed
    # 「送出去了」与「程序受理了」分开报：前者的证据在输入层的返回值里，
    # 后者只能靠 verified 的像素/文字判据。
    result["dispatched"] = _dispatched(performed)

    mode = settle_mode(spec, verify, can_diff=differ is not None and before is not None)
    after = None
    if mode == "stable":
        t1 = _now(clock)
        try:
            report, after = wait_stable(
                lambda: capture(monitor), differ, sleep=sleep, clock=clock,
                timeout_ms=int(spec.get("settle_timeout_ms") or _DEFAULT_STABLE_TIMEOUT_MS),
                ignore=noise.get("_mask") if noise else None)
            result["settle"] = {"mode": "stable", **report}
        except Exception as exc:  # noqa: BLE001
            capture_error = capture_error or f"{type(exc).__name__}: {exc}"
            result["settle"] = {"mode": "stable", "stable": None}
        timings["settle_ms"] = _ms(t1, clock)
    elif mode == "fixed":
        settle = int(spec.get("settle_ms") or _DEFAULT_SETTLE_MS)
        if settle > 0:
            sleep(settle / 1000.0)

    checks: list[dict] = []
    if verify == "screen" and before is not None:
        t1 = _now(clock)
        if after is None:
            try:
                after = capture(monitor)
            except Exception as exc:  # noqa: BLE001
                capture_error = capture_error or f"{type(exc).__name__}: {exc}"
                after = None
        if after is not None:
            check = verify_screen(
                before, after, x=target["cx"], y=target["cy"], compare=compare,
                radius=int(spec.get("verify_radius") or 90),
            )
            if noise is not None:
                _relative_to_noise(check, noise)
            if differ is not None:
                _add_regions(check, before, after, differ, target,
                             radius=int(spec.get("verify_radius") or 90), noise=noise)
            if noise is not None:
                check["noise"] = {k: v for k, v in noise.items() if not k.startswith("_")}
            checks.append(check)
        timings["verify_ms"] = _ms(t1, clock)

    elif isinstance(verify, dict) and verify.get("text"):
        t1 = _now(clock)
        wait = wait_for_text(
            str(verify["text"]), spec,
            probe=probe,
            timeout_ms=int(verify.get("timeout_ms") or 3000),
            poll_ms=int(verify.get("poll_ms") or _DEFAULT_POLL_MS),
            sleep=sleep, clock=clock,
        )
        checks.append({"kind": "text", **wait})
        timings["verify_ms"] = _ms(t1, clock)

    result["timings"] = timings
    if checks:
        result["verify"] = checks[0]
        result["verified"] = _checks_pass(checks)
    else:
        result["verify"] = None
        result["verified"] = None
    if capture_error:
        # 把原因说清楚：不是"没生效"，是"没法判断"。这两个对调用方的含义完全不同。
        result["verify_unavailable"] = capture_error

    timings["total_ms"] = _ms(t_all, clock)
    return result


def settle_mode(spec: dict, verify: Any, *, can_diff: bool) -> str:
    """动作之后怎么等：stable（等画面停）/ fixed（固定毫秒）/ none。"""
    raw = str(spec.get("settle") or "").strip().lower()
    if raw in ("none", "no", "off", "0"):
        return "none"
    if raw == "fixed":
        return "fixed"
    if raw == "stable":
        return "stable" if can_diff else "fixed"
    if spec.get("settle_ms") not in (None, "", 0):
        return "fixed"       # 老写法：显式给了毫秒数就照办
    if verify == "screen" and can_diff:
        return "stable"
    return "fixed"


def wait_stable(
    grab: Callable[[], Any],
    differ: Callable[[Any, Any], dict | None],
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    timeout_ms: int = _DEFAULT_STABLE_TIMEOUT_MS,
    min_ms: int = _STABLE_MIN_MS,
    poll_ms: int = _STABLE_POLL_MS,
    quiet_frames: int = 2,
    ignore: Any = None,
) -> tuple[dict, Any]:
    """反复抓帧直到连续 ``quiet_frames`` 次相邻两帧几乎不变。返回 (报告, 最后一帧)。

    最后一帧直接当「动作之后」那张用，不必再抓。一直在动就到时限为止，
    ``stable: false`` —— 这不算失败，验证照常做，只是调用方该知道画面还在动。
    """
    t0 = _now(clock)
    if min_ms > 0:
        sleep(min_ms / 1000.0)
    prev = grab()
    frames, quiet, last_cells = 1, 0, None
    deadline = t0 + max(timeout_ms, 0) / 1000.0
    while quiet < quiet_frames and _now(clock) < deadline:
        sleep(max(poll_ms, 5) / 1000.0)
        cur = grab()
        frames += 1
        d = differ(prev, cur, ignore=ignore) if ignore is not None else differ(prev, cur)
        if d is None:                 # 尺寸变了（切全屏 / 改分辨率）：重新数
            quiet = 0
        else:
            last_cells = d.get("changed_cells")
            quiet = quiet + 1 if griddiff.is_quiet(d) else 0
        prev = cur
    return {
        "stable": quiet >= quiet_frames,
        "elapsed_ms": _ms(t0, clock),
        "frames": frames,
        "last_changed_cells": last_cells,
    }, prev


def _add_regions(check: dict, before: Any, after: Any,
                 differ: Callable[..., dict | None], target: dict, *, radius: int,
                 noise: dict | None = None) -> None:
    """给 screen 验证补上网格差分：哪些区域变了，以及据此能不能判定生效。

    平均差只看点击点周围 180px 的方块：小按钮变色被方块里不变的部分稀释，
    常常过不了阈值。网格差分按 32px 格子算，按钮那一格的变化不会被摊薄。
    """
    mask = noise.get("_mask") if noise else None
    animated = bool(noise and noise.get("animated"))
    try:
        d = differ(before, after, ignore=mask) if mask is not None else differ(before, after)
    except Exception:  # noqa: BLE001 - 差分只是补充信息，失败不影响原判定
        return
    if not d:
        return
    check["changed_cells"] = d.get("changed_cells")
    check["changed_frac"] = d.get("changed_frac")
    check["regions"] = d.get("regions", [])[:5]
    if check.get("changed_enough"):
        check["by"] = "mean"
        return
    cx, cy = target.get("cx"), target.get("cy")
    if cx is not None and cy is not None:
        hit = griddiff.near(d, cx, cy, radius)
        # 动态画面里一格大小的变化多半是飘过的粒子，至少要两格
        if hit is not None and hit["strength"] >= _REGION_STRENGTH \
                and (not animated or hit["cells"] >= 2):
            check["changed_enough"] = True
            check["by"] = "region"
            check["region"] = hit
    elif (d.get("changed_frac") or 0) >= _SCREEN_FRAC:
        check["changed_enough"] = True
        check["by"] = "region"


def sample_noise(first: Any, grab: Callable[[], Any], differ: Callable[..., dict | None],
                 compare: Callable[..., float | None], *, x: Any, y: Any, radius: int,
                 gap_ms: int, sleep: Callable[[float], None]) -> tuple[Any, dict]:
    """动作前再抓两帧，量出画面自己在变的程度。返回 (最新一帧, 噪声)。

    最新一帧当「动作之前」用（离动作最近）。噪声里：
      changed_frac  静止时变化格占比（两次里取大）
      mean          静止时点击点附近（或整屏）的平均差（两次里取大）
      animated      是不是动态画面
      _mask         静止时就在变的格子，外扩一格（粒子会漂）—— 之后的比对忽略它们
    """
    frames = [first]
    for _ in range(2):
        sleep(max(gap_ms, 1) / 1000.0)
        frames.append(grab())
    mask = None
    frac = 0.0
    mean = 0.0
    for a, b in zip(frames, frames[1:]):
        d = differ(a, b)
        if d is None:
            continue
        frac = max(frac, float(d.get("changed_frac") or 0.0))
        m = d.get("_mask")
        if m is not None:
            mask = m.copy() if mask is None else (mask | m)
        v = compare(a, b, x, y, radius)
        if v is not None:
            mean = max(mean, float(v))
    noise = {"changed_frac": round(frac, 4), "mean": round(mean, 2),
             "animated": frac > _ANIMATED_FRAC}
    if mask is not None:
        noise["_mask"] = griddiff.dilate(mask)
    return frames[-1], noise


def _relative_to_noise(check: dict, noise: dict) -> None:
    """平均差的阈值随噪声抬高：变化必须明显超过「什么都不做时」的水平。"""
    if check.get("changed") is None:
        return
    threshold = max(_DEFAULT_CHANGE_THRESHOLD, noise["mean"] * 2 + 1.5)
    check["threshold"] = round(threshold, 2)
    check["changed_enough"] = float(check["changed"]) > threshold


def _dispatched(performed: Any) -> bool | None:
    """从输入层返回值里读出「事件送出去了没有」。

    三种形态，按可靠性排：

      1. ``message`` 字典 —— PostMessage 的 ``accepted == total``（后台通道）
      2. ``send_input`` 字典 —— SendInput 实际送出的条数 > 0
      3. 顶层的 ``sent``（键盘/滚轮等）

    读不出来就回 ``None``：不知道 ≠ 失败。把它写成 False 会让调用方以为
    "完全没送出去"而去重试，而实际上可能已经送出去了。
    """
    if not isinstance(performed, dict):
        return None
    msg = performed.get("message")
    if isinstance(msg, dict) and "sent" in msg:
        return bool(msg["sent"])
    si = performed.get("send_input")
    if isinstance(si, dict) and si.get("sent") is not None:
        try:
            return int(si["sent"]) > 0
        except (TypeError, ValueError):
            return None
    if performed.get("sent") is not None:
        try:
            return int(performed["sent"]) > 0
        except (TypeError, ValueError):
            return bool(performed["sent"])
    return None


def _checks_pass(checks: list[dict]) -> bool:
    """所有检查都通过才算 verified。无法判定（None）一律算不通过 —— 宁可多说一句
    「没验证上」，也不要让调用方以为已经生效。
    """
    for c in checks:
        if c.get("kind") == "screen" and c.get("changed_enough") is not True:
            return False
        if c.get("kind") == "text" and c.get("found") is not True:
            return False
    return True


# ---------------------------------------------------------------------------
# 组合：多步
# ---------------------------------------------------------------------------

def run_steps(
    steps: list[dict],
    *,
    probe: Callable[..., dict | None],
    capture: Callable[[Any], Any],
    perform: Callable[[str, dict], dict],
    compare: Callable[..., float | None],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    differ: Callable[[Any, Any], dict | None] | None = None,
) -> dict:
    """按顺序跑一串 ``act``，任一步失败即停（除非该步写了 ``on_fail: "continue"``）。

    为什么要有这个：像「打开背包 → 切到材料页 → 找到助剂 → 拉到 20 → 确认」
    这种流程，拆成五次模型往返就是五倍延迟。合成一条指令，中间一旦哪步失败，
    返回里直接指出是第几步、卡在哪个动作上 —— 模型据此重规划一次即可。

    每步可额外带：

      ``wait_before``  —— 动作前先等某段文字出现（等界面加载完，比 sleep 靠谱）
                          写成 ``"确认购买"`` 或 ``{"text": "...", "timeout_ms": 8000}``
      ``on_fail``      —— ``"abort"``（默认）| ``"continue"``
    """
    if not isinstance(steps, list) or not steps:
        raise ActError("steps 需要一个非空数组")
    if len(steps) > 40:
        raise ActError("steps 一次最多 40 步；更长的流程请分两次调用")

    t_all = _now(clock)
    done: list[dict] = []
    for i, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise ActError(f"第 {i + 1} 步不是对象")
        step = dict(raw)

        pre = step.get("wait_before")
        pre_result = None
        if pre:
            wait_spec = dict(step)
            if isinstance(pre, str):
                text, timeout = pre, int(step.get("wait_timeout_ms") or 8000)
            else:
                text = str(pre.get("text") or "")
                timeout = int(pre.get("timeout_ms") or step.get("wait_timeout_ms") or 8000)
            if text:
                wait_spec["text"] = text
                pre_result = wait_for_text(
                    text, wait_spec,
                    probe=probe, timeout_ms=timeout,
                    poll_ms=int(step.get("poll_ms") or _DEFAULT_POLL_MS),
                    sleep=sleep, clock=clock,
                )
                if not pre_result["found"]:
                    entry = {
                        "index": i,
                        "ok": False,
                        "stage": "wait_before",
                        "error": f"等 {text!r} 超时（{timeout}ms）",
                        "wait": pre_result,
                    }
                    done.append(entry)
                    if step.get("on_fail") == "continue":
                        continue
                    return _steps_failure(done, i, t_all, clock, "wait_before")

        if str(step.get("action") or "").lower() == "wait" and (step.get("text") or pre_result):
            # 纯等待步骤：不动作，只等某段文字出现。
            # 这是「等界面加载完」最靠谱的写法 —— 比 sleep 固定秒数准得多。
            wait = pre_result
            if wait is None:
                wait = wait_for_text(
                    str(step["text"]), step,
                    probe=probe, timeout_ms=int(step.get("timeout_ms") or 8000),
                    poll_ms=int(step.get("poll_ms") or _DEFAULT_POLL_MS),
                    sleep=sleep, clock=clock,
                )
            entry = {"index": i, "ok": bool(wait["found"]), "stage": "wait", "wait": wait}
            if not entry["ok"]:
                entry["error"] = f"等 {step.get('text')!r} 超时"
            done.append(entry)
            if not entry["ok"] and step.get("on_fail") != "continue":
                return _steps_failure(done, i, t_all, clock, "wait")
            continue

        if str(step.get("action") or "").lower() == "wait" and differ is None:
            raise ActError(f"第 {i + 1} 步是 wait，但没给 text（等画面静止需要抓屏比对）")
        out = act(step, probe=probe, capture=capture, perform=perform,
                  compare=compare, sleep=sleep, clock=clock, differ=differ)
        entry = {"index": i, **out}
        if pre_result is not None:
            entry["wait_before"] = pre_result
        done.append(entry)

        if not out["ok"]:
            if step.get("on_fail") == "continue":
                continue
            return _steps_failure(done, i, t_all, clock, out.get("stage") or "act")

    return {
        "ok": True,
        "stage": "done",
        "steps": done,
        "completed": len(done),
        "timings": {"total_ms": _ms(t_all, clock)},
    }


def _steps_failure(done: list[dict], index: int, t_all: float,
                   clock: Callable[[], float], stage: str) -> dict:
    return {
        "ok": False,
        "stage": stage,
        "failed_index": index,
        "error": f"第 {index + 1} 步失败（{stage}）",
        "steps": done,
        "completed": len([d for d in done if d.get("ok")]),
        "timings": {"total_ms": _ms(t_all, clock)},
    }
