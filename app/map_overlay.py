# -*- coding: utf-8 -*-
"""悬浮小地图窗口辅助（map_overlay.py）。

对工具自己启动的 Gucia Library 浏览器窗口做 Win32 处理：
  · 无边框、去掉任务栏图标、置顶、半透明，贴在工作区一角；
  · 浏览器自绘的标题栏与边框用窗口区域（SetWindowRgn）裁掉，页面内容填满整个可见区域；
  · 支持鼠标可操作（默认，可直接点击缩放、看详情）与鼠标穿透（不挡游戏操作）两种模式，可临时隐藏；
  · 关闭悬浮时恢复原窗口样式、位置与区域。
另提供全局快捷键线程（RegisterHotKey + 消息循环）。
只操作本工具自己的窗口，不注入游戏、不发送键鼠。
"""
import ctypes
import ctypes.wintypes as wt
import os
import threading

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000
WS_POPUP = 0x80000000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
LWA_ALPHA = 0x2
SPI_GETWORKAREA = 0x0030
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MSG(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
                ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", wt.POINT)]


def _user32():
    return ctypes.windll.user32


def is_window(hwnd):
    try:
        return bool(hwnd and ctypes.windll.user32.IsWindow(wt.HWND(int(hwnd))))
    except Exception:
        return False


def is_visible(hwnd):
    try:
        u = ctypes.windll.user32
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsWindowVisible.restype = wt.BOOL
        return bool(hwnd and u.IsWindowVisible(wt.HWND(int(hwnd))))
    except Exception:
        return False


def get_foreground():
    try:
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = wt.HWND
        return u.GetForegroundWindow()
    except Exception:
        return None


def set_foreground(hwnd):
    try:
        if hwnd and is_window(hwnd):
            u = ctypes.windll.user32
            u.SetForegroundWindow.argtypes = [wt.HWND]
            u.SetForegroundWindow.restype = wt.BOOL
            return bool(u.SetForegroundWindow(wt.HWND(int(hwnd))))
    except Exception:
        pass
    return False


def window_process_id(hwnd):
    try:
        u = ctypes.windll.user32
        pid = wt.DWORD(0)
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.GetWindowThreadProcessId(wt.HWND(int(hwnd)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def game_window_for_pid(pid):
    """按进程 PID 找可见的主窗口（把焦点还给游戏用）。"""
    out = []
    if os.name != "nt" or not pid:
        return None
    try:
        u = _user32()
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
        u.EnumWindows.restype = wt.BOOL
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsWindowVisible.restype = wt.BOOL
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD

        def cb(hwnd, lparam):
            try:
                if not u.IsWindowVisible(hwnd):
                    return True
                p = wt.DWORD(0)
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
                if int(p.value) == int(pid):
                    r = _get_rect(hwnd)
                    if r and (r[2] - r[0]) >= 200 and (r[3] - r[1]) >= 150:
                        out.append((int((r[2] - r[0]) * (r[3] - r[1])), int(hwnd)))
            except Exception:
                pass
            return True

        u.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        pass
    if not out:
        return None
    out.sort(reverse=True)
    return out[0][1]


def _class_name(hwnd):
    try:
        u = _user32()
        buf = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(wt.HWND(int(hwnd)), buf, 256)
        return buf.value
    except Exception:
        return ""


def window_title(hwnd):
    try:
        u = _user32()
        u.GetWindowTextLengthW.argtypes = [wt.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        n = u.GetWindowTextLengthW(wt.HWND(int(hwnd)))
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetWindowTextW(wt.HWND(int(hwnd)), buf, n + 1)
        return buf.value
    except Exception:
        return ""


def chrome_windows():
    """返回当前所有可见的 Chrome/Edge 顶层窗口（class = Chrome_WidgetWin_1）。"""
    out = set()
    if os.name != "nt":
        return out
    try:
        u = _user32()
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
        u.EnumWindows.restype = wt.BOOL
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsWindowVisible.restype = wt.BOOL

        def cb(hwnd, lparam):
            try:
                if u.IsWindowVisible(hwnd) and _class_name(hwnd) == "Chrome_WidgetWin_1":
                    r = _get_rect(hwnd)
                    if r and (r[2] - r[0]) >= 120 and (r[3] - r[1]) >= 80:
                        out.add(int(hwnd))
            except Exception:
                pass
            return True

        u.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        pass
    return out


def _get_rect(hwnd):
    try:
        r = wt.RECT()
        if ctypes.windll.user32.GetWindowRect(wt.HWND(int(hwnd)), ctypes.byref(r)):
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass
    return None


def work_area():
    try:
        r = wt.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0):
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass
    try:
        w = ctypes.windll.user32.GetSystemMetrics(0)
        h = ctypes.windll.user32.GetSystemMetrics(1)
        return (0, 0, int(w), int(h))
    except Exception:
        return (0, 0, 1280, 720)


def _get_long(hwnd, idx):
    try:
        u = _user32()
        u.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        return int(u.GetWindowLongPtrW(wt.HWND(int(hwnd)), idx)) & 0xFFFFFFFF
    except Exception:
        return 0


def _set_long(hwnd, idx, val):
    try:
        u = _user32()
        u.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
        u.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.SetWindowLongPtrW(wt.HWND(int(hwnd)), idx, ctypes.c_ssize_t(int(val) & 0xFFFFFFFF))
        return True
    except Exception:
        return False


def _set_pos(hwnd, after, x, y, w, h, flags):
    try:
        u = _user32()
        u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wt.UINT]
        u.SetWindowPos.restype = wt.BOOL
        return bool(u.SetWindowPos(wt.HWND(int(hwnd)), wt.HWND(int(after)), int(x), int(y),
                                   int(w), int(h), int(flags)))
    except Exception:
        return False


def _set_alpha(hwnd, alpha):
    try:
        u = _user32()
        u.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.COLORREF, wt.BYTE, wt.DWORD]
        u.SetLayeredWindowAttributes.restype = wt.BOOL
        u.SetLayeredWindowAttributes(wt.HWND(int(hwnd)), 0, max(40, min(255, int(alpha))), LWA_ALPHA)
    except Exception:
        pass


def set_alpha(hwnd, alpha):
    """设置悬浮窗不透明度（需要窗口已有 WS_EX_LAYERED）。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    _set_alpha(hwnd, alpha)
    return True


def set_region(hwnd, left, top, right, bottom):
    """用窗口区域裁掉浏览器自绘的标题栏与边框，只保留 (left,top)-(right,bottom) 可见。"""
    try:
        u = _user32()
        u.SetWindowRgn.argtypes = [wt.HWND, wt.HANDLE, wt.BOOL]
        u.SetWindowRgn.restype = ctypes.c_int
        g = ctypes.windll.gdi32
        g.CreateRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        g.CreateRectRgn.restype = wt.HANDLE
        hrgn = g.CreateRectRgn(int(left), int(top), int(right), int(bottom))
        if not hrgn:
            return False
        if not u.SetWindowRgn(wt.HWND(int(hwnd)), hrgn, True):
            try:
                g.DeleteObject(wt.HANDLE(hrgn))
            except Exception:
                pass
            return False
        return True
    except Exception:
        return False


def clear_region(hwnd):
    try:
        u = _user32()
        u.SetWindowRgn.argtypes = [wt.HWND, wt.HANDLE, wt.BOOL]
        u.SetWindowRgn.restype = ctypes.c_int
        u.SetWindowRgn(wt.HWND(int(hwnd)), None, True)
        return True
    except Exception:
        return False


def find_gucia_window(pids=None):
    """按标题找可见的 Edge/Chrome 窗口（页面标题含 Gucia 或 白银之城）。
    pids 不为 None 时只匹配这些进程的窗口（工具绑定自家地图窗口时传入独立配置的浏览器进程 PID，
    避免误把用户自己打开的浏览器页面当成地图窗口处理）。"""
    for hwnd in chrome_windows():
        if pids is not None and window_process_id(hwnd) not in pids:
            continue
        t = window_title(hwnd)
        if t and ("Gucia" in t or "白银之城" in t or "gucia" in t.lower()):
            return hwnd
    return None


def apply_overlay(hwnd, alpha=232, margin=16, width=None, height=None):
    """兼容旧接口：把窗口改成右上角置顶半透明悬浮小窗（click_through 指定是否鼠标穿透）。返回原状态 dict。"""
    if os.name != "nt" or not is_window(hwnd):
        return None
    wa = work_area()
    wa_w, wa_h = wa[2] - wa[0], wa[3] - wa[1]
    w = int(width) if width else min(480, max(340, int(wa_w * 0.30)))
    h = int(height) if height else min(380, max(240, int(w * 0.72)))
    w = min(w, max(240, wa_w - 2 * margin))
    h = min(h, max(180, wa_h - 2 * margin))
    x = wa[2] - margin - w
    y = wa[1] + margin
    return enter_overlay(hwnd, (x, y, w, h), (0, 0, 0, 0), alpha=alpha, click_through=True)


def enter_overlay(hwnd, rect, insets=(0, 0, 0, 0), alpha=240, click_through=True):
    """把窗口变成悬浮小窗。

    rect=(x, y, w, h) 为希望显示的页面区域（屏幕物理像素）；insets=(左, 上, 右, 下)
    为浏览器自绘标题栏/边框占用的像素，用窗口区域裁掉。返回进入前的状态，供 restore_window 复原。
    """
    if os.name != "nt" or not is_window(hwnd):
        return None
    x, y, w, h = [int(v) for v in rect]
    l, t, r, b = [max(0, int(v)) for v in insets]
    w = max(160, w)
    h = max(120, h)
    saved = {
        "rect": _get_rect(hwnd),
        "style": _get_long(hwnd, GWL_STYLE),
        "exstyle": _get_long(hwnd, GWL_EXSTYLE),
    }
    new_style = (saved["style"] & ~(WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU)) | WS_POPUP
    # 保留 TOPMOST 位并在 _set_pos 里用 HWND_TOPMOST 重新置顶；部分 Chromium 窗口首次显示后会把 TOPMOST 清掉，
    # 后续由控制条 tick / 玩家推送线程定时 reassert_topmost 兜底
    ex = (saved["exstyle"] | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TOPMOST) & ~WS_EX_APPWINDOW
    if click_through:
        ex |= WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
    else:
        ex &= ~WS_EX_TRANSPARENT
    _set_long(hwnd, GWL_STYLE, new_style)
    _set_long(hwnd, GWL_EXSTYLE, ex)
    _set_alpha(hwnd, alpha)
    _set_pos(hwnd, HWND_TOPMOST, x - l, y - t, w + l + r, h + t + b,
             SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW)
    set_region(hwnd, l, t, l + w, t + h)
    return saved


def move_overlay(hwnd, rect, insets):
    """只移动悬浮窗（保持大小与裁剪区域不变）。rect 为可见区域新的左上角 (x, y)。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    x, y = int(rect[0]), int(rect[1])
    l, t = int(insets[0]), int(insets[1])
    return _set_pos(hwnd, HWND_TOPMOST, x - l, y - t, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)


def resize_overlay(hwnd, rect, insets):
    """调整悬浮窗大小与位置（可见区域 rect=(x,y,w,h)），同时更新裁剪区域。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    x, y, w, h = [int(v) for v in rect]
    l, t, r, b = [max(0, int(v)) for v in insets]
    ok = _set_pos(hwnd, HWND_TOPMOST, x - l, y - t, w + l + r, h + t + b, SWP_NOACTIVATE)
    set_region(hwnd, l, t, l + w, t + h)
    return ok


def restore_window(hwnd, saved):
    if not saved or os.name != "nt" or not is_window(hwnd):
        return False
    try:
        clear_region(hwnd)
        _set_long(hwnd, GWL_STYLE, saved.get("style", _get_long(hwnd, GWL_STYLE)))
        _set_long(hwnd, GWL_EXSTYLE, saved.get("exstyle", _get_long(hwnd, GWL_EXSTYLE)))
        r = saved.get("rect")
        if r:
            _set_pos(hwnd, HWND_NOTOPMOST, r[0], r[1], r[2] - r[0], r[3] - r[1],
                     SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW)
        else:
            _set_pos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_FRAMECHANGED | SWP_NOACTIVATE | SWP_SHOWWINDOW)
        return True
    except Exception:
        return False


def set_click_through(hwnd, click_through, alpha=240, activate=None):
    """切换鼠标穿透（True=点击透过悬浮窗落到游戏；False=可用鼠标操作地图）。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    try:
        ex = _get_long(hwnd, GWL_EXSTYLE)
        ex = (ex | WS_EX_LAYERED | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if click_through:
            ex = ex | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        else:
            ex = (ex & ~WS_EX_TRANSPARENT) & ~WS_EX_NOACTIVATE
        _set_long(hwnd, GWL_EXSTYLE, ex)
        _set_alpha(hwnd, alpha)
        _set_pos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                 SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        if (not click_through) if activate is None else bool(activate):
            set_foreground(hwnd)
        return True
    except Exception:
        return False


def reassert_topmost(hwnd):
    """把窗口重新置顶：既补回 WS_EX_TOPMOST 样式位，也用 HWND_TOPMOST 调一次 SetWindowPos。
    某些窗口（Chromium 应用窗口首次显示 / 加载完页面时）会自己清掉 TOPMOST，仅调 SetWindowPos 偶尔
    不生效，所以这里同时写 exstyle 并用 FRAMECHANGED + SHOWWINDOW 再确认一次。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    try:
        ex = _get_long(hwnd, GWL_EXSTYLE)
        if not (ex & WS_EX_TOPMOST):
            _set_long(hwnd, GWL_EXSTYLE, ex | WS_EX_TOPMOST | WS_EX_LAYERED | WS_EX_TOOLWINDOW)
        ok = _set_pos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                      SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW)
        return bool(ok)
    except Exception:
        return False


GW_HWNDPREV = 3


def is_topmost_front(hwnd):
    """窗口是否已经在最顶层的最前面：带 WS_EX_TOPMOST，且排在它之上的可见置顶窗口里没有别的进程的窗口明显遮挡它。
    置顶看门狗用：已经正常置顶时跳过 SetWindowPos，避免每秒一次 SWP_FRAMECHANGED 让 Chromium 窗口无谓重绘。
    排在置顶窗口带最上面的常是 1×1 的系统辅助窗（如 explorer 的 ThumbnailDeviceHelperWnd）或输入法候选窗，
    它们不算遮挡，只有与自身区域重叠超过 15% 的别进程置顶窗口才算。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    try:
        u = _user32()
        if not (_get_long(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST):
            return False
        me = os.getpid()
        ro = _get_rect(hwnd)
        if not ro:
            return True
        area = max(1, (ro[2] - ro[0]) * (ro[3] - ro[1]))
        u.GetWindow.argtypes = [wt.HWND, wt.UINT]
        u.GetWindow.restype = wt.HWND
        h = u.GetWindow(wt.HWND(int(hwnd)), GW_HWNDPREV)
        n = 0
        while h and n < 128:
            n += 1
            try:
                if is_visible(h) and (_get_long(h, GWL_EXSTYLE) & WS_EX_TOPMOST):
                    pid = window_process_id(h)
                    if pid and pid != me:
                        rh = _get_rect(h)
                        if rh:
                            ix = min(ro[2], rh[2]) - max(ro[0], rh[0])
                            iy = min(ro[3], rh[3]) - max(ro[1], rh[1])
                            if ix > 0 and iy > 0 and (ix * iy) > area * 0.15:
                                return False
            except Exception:
                pass
            h = u.GetWindow(wt.HWND(int(h)), GW_HWNDPREV)
        return True
    except Exception:
        return False


def is_iconic(hwnd):
    """窗口是否被最小化 / 图标化。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    try:
        return bool(_user32().IsIconic(wt.HWND(int(hwnd))))
    except Exception:
        return False


def show_overlay(hwnd, rect=None, insets=None):
    """恢复并显示悬浮窗（被隐藏、被最小化/图标化时统一恢复）：恢复最小化状态、位置尺寸、裁剪区域与置顶。"""
    if os.name != "nt" or not is_window(hwnd):
        return False
    try:
        u = _user32()
        u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u.ShowWindow.restype = wt.BOOL
        if u.IsIconic(wt.HWND(int(hwnd))):
            u.ShowWindow(wt.HWND(int(hwnd)), 9)   # SW_RESTORE
        if rect:
            x, y, w, h = [int(v) for v in rect]
            l, t, r, b = [max(0, int(v)) for v in (insets or (0, 0, 0, 0))]
            _set_pos(hwnd, HWND_TOPMOST, x - l, y - t, w + l + r, h + t + b,
                     SWP_NOACTIVATE | SWP_SHOWWINDOW)
            set_region(hwnd, l, t, l + w, t + h)
        else:
            u.ShowWindow(wt.HWND(int(hwnd)), SW_SHOWNOACTIVATE)
            _set_pos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
        return True
    except Exception:
        return False


def toggle_visible(hwnd):
    """显示/隐藏悬浮窗；返回切换后的可见状态（无法操作时返回 None）。"""
    if os.name != "nt" or not is_window(hwnd):
        return None
    try:
        u = _user32()
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsWindowVisible.restype = wt.BOOL
        u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u.ShowWindow.restype = wt.BOOL
        if u.IsWindowVisible(wt.HWND(int(hwnd))):
            u.ShowWindow(wt.HWND(int(hwnd)), SW_HIDE)
            return False
        u.ShowWindow(wt.HWND(int(hwnd)), SW_SHOWNOACTIVATE)
        _set_pos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                 SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        return True
    except Exception:
        return None


class GlobalHotkeys(object):
    """全局快捷键线程：bindings=[(id, mods, vk, label, callback)]；start() 返回注册失败的 label 列表。"""

    def __init__(self, bindings, log=None):
        self.bindings = list(bindings or [])
        self.log = log or (lambda m: None)
        self.failed = []
        self._ready = threading.Event()
        self._tid = None
        self._thread = None

    def start(self):
        if os.name != "nt":
            return [b[3] for b in self.bindings]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return list(self.failed)

    def _run(self):
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        u.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        u.RegisterHotKey.restype = wt.BOOL
        u.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
        u.UnregisterHotKey.restype = wt.BOOL
        u.GetMessageW.argtypes = [ctypes.POINTER(_MSG), wt.HWND, wt.UINT, wt.UINT]
        u.GetMessageW.restype = ctypes.c_int
        u.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.PostThreadMessageW.restype = wt.BOOL
        k.GetCurrentThreadId.restype = wt.DWORD
        self._tid = int(k.GetCurrentThreadId())
        ok_ids = []
        for bid, mods, vk, label, cb in self.bindings:
            if u.RegisterHotKey(None, int(bid), int(mods), int(vk)):
                ok_ids.append(int(bid))
            else:
                self.failed.append(label)
        self._ready.set()
        try:
            msg = _MSG()
            while True:
                r = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    bid = int(msg.wParam)
                    for b in self.bindings:
                        if int(b[0]) == bid:
                            try:
                                b[4](bid)
                            except Exception as e:
                                try:
                                    self.log("快捷键回调异常：%r" % (e,))
                                except Exception:
                                    pass
                            break
        finally:
            for bid in ok_ids:
                try:
                    u.UnregisterHotKey(None, bid)
                except Exception:
                    pass

    def stop(self):
        tid = self._tid
        if tid:
            try:
                u = ctypes.windll.user32
                u.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
                u.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=0.6)
        self._thread = None
        self._tid = None
