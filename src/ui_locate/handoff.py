"""ui-locate 与 cua-windows 的分工文案 —— 只用标准库，act / actions / managed 共用。

DSH 0.2.3 起官方 cua-windows（computer-use bundle，模型侧入口是 ``cua_run_code``）
默认就用窗口消息做后台鼠标：按授权窗口用 ``ChildWindowFromPointEx`` 下探子窗口、
``PostMessage`` WM_*、``AttachThreadInput`` + ``SetKeyboardState`` 带修饰键、按窗口
记住按下的键位、识别双击。ui-locate 里与之**完全重叠**的那条裸 PostMessage 点击
（``delivery="message"``）因此在 0.8.0 移除；ui-locate 自己独有的部分保留：

  * 定位（OCR / 检测 / 标注 / 帧记忆 / 截图验证）；
  * ``delivery="background"``：白名单（#32770 对话框、WinForms）、UIA Invoke 优先、
    投递前 WM_ACTIVATE、自动改投当前模态弹窗；
  * 游戏的相对指针、扫描码按键；adb 设备。

文案集中在这里，是为了让 MCP 文档、HTTP 回包、托管模式拒绝体说的是同一句话。
"""

from __future__ import annotations

REMOVED_IN = "0.8.0"

CUA_WINDOWS_HINT = (
    "挂载了 cua-windows（DSH computer-use bundle）时，普通桌面程序的后台点击 / 移动 / "
    "拖动 / 按键请交给它（cua_run_code：先选应用、观察窗口，坐标是相对该窗口的，"
    "不是屏幕绝对坐标），是否生效同样要截图确认。不要在同一个窗口上和 ui-locate 的"
    "后台通道交替投递：两条通道各记各的按住状态（修饰键 / 鼠标键），互相看不见。"
)


def removed_channel_hint() -> str:
    """已移除通道的去向：cua-windows / background / foreground 各管什么。"""
    return ("普通桌面程序的后台点击请用 cua-windows（cua_run_code / computer-use bundle）；"
            "#32770 对话框、WinForms 这类需要白名单 / UIA Invoke / 弹窗重定向的，用 "
            "ui-locate 的 delivery=\"background\" + hwnd；要走前台就用 "
            "delivery=\"foreground\"。")


def removed_channel_message(raw: object) -> str:
    return (f"delivery={raw!r} 已在 ui-locate {REMOVED_IN} 移除：它是不带白名单 / UIA / "
            "弹窗重定向的裸 PostMessage 点击，cua-windows 的后台鼠标已完整覆盖。"
            + removed_channel_hint())
