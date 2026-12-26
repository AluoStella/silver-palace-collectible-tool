# -*- coding: utf-8 -*-
"""白银之城 · 收集状态工具（图形界面，无控制台窗口）。

一个窗口、一个启动入口（白银之城收集状态工具.exe）：
  · 首页：同步状态、收集进度、打开 Gucia 地图 / 立即读取并同步 / 导出记录 / 手动导入
  · 设置：地图来源（官方在线 / 本地离线）、选择本地地图目录、暂停自动读取、高级工具、版本信息
  · 导出记录：按导出时间命名的进度文件，可复制路径 / 打开文件夹，供手动导入Gucia Library 地图
  · 运行日志 / 点位查询：放在「设置 → 高级工具」里，普通玩家不用关心
"""
import ctypes
import json
import os
import queue
import sys
import threading
import time
import traceback
import webbrowser


def _enable_dpi_awareness():
    """让界面在高 DPI（125% / 150% / 200%）下由系统按真实像素渲染，避免被位图拉伸变模糊。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_dpi_awareness()

import tkinter as tk  # noqa: E402
from tkinter import filedialog, messagebox, scrolledtext, ttk  # noqa: E402

UI_SCALE = 1.0


def PX(v):
    """把 96dpi 下的像素尺寸换算成当前屏幕缩放后的像素（字体用 pt，由 Tk 自动缩放）。"""
    if isinstance(v, (tuple, list)):
        return tuple(int(round(x * UI_SCALE)) for x in v)
    return int(round(v * UI_SCALE))


def _zoom_factor(scale):
    """给引导截图用的近似缩放分数 (zoom, subsample)，如 1.5 → 3/2。"""
    for target, z, s in ((1.25, 5, 4), (1.5, 3, 2), (1.75, 7, 4), (2.0, 2, 1), (2.25, 9, 4), (2.5, 5, 2), (3.0, 3, 1)):
        if abs(scale - target) < 0.13:
            return z, s
    return max(1, int(round(scale))), 1


HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import sync_core as SC  # noqa: E402
import lookup  # noqa: E402
import version as V  # noqa: E402
import paths as P  # noqa: E402
import map_deploy as MD  # noqa: E402
import map_overlay as MO  # noqa: E402

APP_TITLE = V.APP_NAME
FONT = "Microsoft YaHei UI"
_TOGGLE_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5)  # 开关位图预渲染档位（app/toggle/）

# 主题（深色 + 蓝色）
BG = "#0a101d"
PANEL = "#101a2c"
PANEL2 = "#16233a"
HOVER_BG = "#22344f"
LINE = "#253653"
TEXT = "#eef3fb"
MUTED = "#8d9cb6"
FAINT = "#5f7090"
ACCENT = "#3d7ff2"       # 主按钮底色 / 进度条
ACCENT_H = "#5a94f6"     # 主按钮悬停
ACCENT_TXT = "#ffffff"   # 主按钮文字
BLUE = "#6aa5ff"         # 大数字 / 百分比 / 品牌字 / 链接等强调文字
BLUE_H = "#93beff"       # 强调文字悬停
GREEN = "#56cf92"
AMBER = "#f0b45a"
RED = "#f07a7a"

LOG_FILE = os.path.join(SC.CACHE_DIR, "ui.log")
SETTINGS_FILE = os.path.join(SC.CACHE_DIR, "gui_settings.json")
# 新手引导只自动弹出一次：除 cache/gui_settings.json 外，再在用户目录留一个标记，
# 即使 cache/ 被清空或工具换目录，也不会再次自动弹出（之后仍可点「新手引导」手动查看）。
GUIDE_MARKER = os.path.join(os.environ.get("LOCALAPPDATA") or SC.CACHE_DIR, "GuciaExporter", "guide_seen")


def _write_guide_marker():
    try:
        os.makedirs(os.path.dirname(GUIDE_MARKER), exist_ok=True)
        with open(GUIDE_MARKER, "w", encoding="utf-8") as f:
            f.write("seen\n")
    except Exception:
        pass

# 内置新手引导（8 步）
GUIDE_STEPS = [
    {"key": "about", "title": "关于这个工具",
     "lines": ["白银之城这款游戏在我眼中是一款很适合静下心来游玩、代入剧情体验世界观和思考的游戏，可收集党和强迫症患者往往会因此烦恼。跟视频收集固然效率高，但有几个能忍住过剧情时或突然发现宝箱不开呢？（查漏简直是地狱）这样也破坏了本该有的惊喜感，为了解决这些问题，加之地图工具的成熟（十分感谢）就干脆补上这个功能吧，希望各位玩家也能不焦虑地体验收集元素，慢下来体验游戏本身和探索本该有的快感，等想全收集了随便就能补上。",
               "工具读取当前游戏世界的收集状态，按 Gucia Library 的点位编号判定 %d 个可判定点位的已收集 / 未收集状态，并生成可导入的进度文件。" % V.COVERED_MARKERS,
               "地图和点位数据来自 Gucia Library（作者：五号，GitHub @Mercynuonuo），在此致谢。",
               "统计不含采集物：403 个采集点（游戏内会定时刷新）和 8 个下水道阅读物不写入进度文件，所以重扫时进度不会因为采集物刷新而忽高忽低。"],
     "image": None},
    {"key": "why", "title": "原理与风险",
     "lines": ["原理：游戏逻辑运行在 UnLua（Lua 5.4）里，收集状态保存在几张 Lua 表中。角色位置与朝向用纯视觉定位（只截取游戏画面做图像匹配，不读内存坐标、不注入、不修改）；收集进度只读读取游戏内存——启动或点「立即读取并同步」时定位数据表，之后只按需增量读取少量状态槽位。工具不修改游戏内存、不读写游戏文件、不模拟键鼠，也不向游戏发送任何数据。",
               "风险：读取其他进程内存属于第三方工具行为，游戏反作弊策略可能随版本调整，理论上存在被判定异常的可能。就目前测试（%s）暂时没有触发反作弊，也没有封号案例。" % V.GAME_VERSION_FULL,
               "请自行判断是否使用。"],
     "image": None},
    {"key": "enter", "title": "进入游戏世界",
     "lines": ["先启动游戏并进入城内，确认角色可以正常走动。角色还停在标题界面或加载中时，工具不会读取，也不会覆盖已有进度。",
               "首次使用，或重开游戏后上次定位提示失效时：开启「自动同步」后会自动扫描定位（显示「扫描 xx%」进度，约 15~40 秒，视机器负载而定），不需要手动点击；未开启自动同步时，点一次首页「立即读取并同步」完成定位。",
               "只要定位过一次且游戏没关闭，之后读取一般在几秒内完成；停在标题界面或加载中时不会反复扫描，进入城内后会自动继续。"],
     "image": None},
    {"key": "read", "title": "读取游戏进度",
     "lines": ["读取完成后，首页显示已收集数量和进度条。地图窗口没有打开时，状态行显示「已导出 · Gucia Library 地图未打开」，属于正常状态。",
               "默认只在启动时读取一次，不常驻后台。想在游戏中持续更新，打开首页「自动同步」（需先配置本地站点，见第 8 步）。",
               "自动同步开启时，打开工具或重开游戏若需要重新定位会自动扫描，无需点击；之后为事件驱动：视觉靠近未收集点位、每 30~60 秒兜底、从后台切回时各增量读取一次（约 2~3 毫秒），不固定高频轮询，游戏不在前台时不读内存。",
               "需要重新读取时，点击「立即读取并同步」。"],
     "image": "guide_home.png"},
    {"key": "map", "title": "打开 Gucia Library 地图",
     "lines": ["「打开 Gucia 地图」：用工具自带的窗口打开地图，并自动写入当前进度。",
               "「打开网页版」：用系统默认浏览器打开官方在线地图，不需要本地站点。",
               "单屏或没有副屏时，用下一步的「悬浮地图」边玩边看；地图窗口随时可以打开或关闭，不影响读取和导出。"],
     "image": None},
    {"key": "overlay", "title": "悬浮地图（边玩边看）",
     "lines": ["点首页「悬浮地图」：地图变成贴边置顶小窗，可以直接点击缩放、点点位看详情和解谜攻略。",
               "默认跟随人物居中，并显示位置与朝向：蓝色光标跟着角色移动和转身；滚轮或按钮缩放仍保持跟随并以人物为中心；拖动、点开点位详情或路线时自动暂停跟随，点「定位」马上回到人物位置。",
               "「放大」进入规划模式做路线规划；「刷新」重载地图并保留纯净模式、跟随状态和进行中的路线（本地离线/自动部署站点；官方在线刷新后路线会结束）；「分类」选显示的点位；「更多」调大小、透明度、轨迹、Gucia 界面或校准位置。",
               "要一边跑一边点游戏时切「穿透中」；点「隐藏」后地图收成「显示地图」小胶囊，点一下恢复。游戏请用窗口化或无边框全屏模式。"],
     "image": "guide_overlay.png"},
    {"key": "import", "title": "手动导入（可选）",
     "lines": ["如果还没有配置本地站点，或者想在网页版、其他浏览器里查看进度，可以手动导入：",
               "在首页「导出文件」卡片点击「复制文件路径」，打开 Gucia Library 地图，依次进入 设置 → 进度管理 → 导入进度，选择工具目录 exports 文件夹里对应时间的文件。",
               "已配置本地部署并开启自动同步时，不需要手动导入；通过「打开 Gucia 地图」打开时也会自动写入。"],
     "image": "guide_exports.png"},
    {"key": "local", "title": "本地离线（可选）",
     "lines": ["没有本地站点时默认使用「官方在线」，不需要额外设置；若检测到本工具部署过的本地地图，会自动选用「本地离线」。",
               "需要离线使用或开启自动同步：在设置页点「从 GitHub 自动部署」（约 180MB），完成后会自动选用并切到「本地离线」，回首页打开「自动同步」即可。",
               "地图会在工具启动时及每6小时自动检查更新并在后台更新，也可点「检查地图更新」手动检查或关闭「地图自动更新」；只更新自动部署的目录，不会覆盖手动放置的目录。",
               "自动部署的是 Gucia Library 原版站点；本工具的修改（不自动播放音乐、「全部显示」不含采集物、悬浮地图等）在打开地图时自动生效，更新后不会丢失。也可手动下载站点，用「选择目录…」选中使用。",
               "遇到问题时，可以在「设置 → 高级工具 → 运行日志」里查看记录。"],
     "image": "guide_settings.png"},
]
GUIDE_OVERLAY_STEP = next(i for i, s in enumerate(GUIDE_STEPS) if s.get("key") == "overlay")



def font(sz=10, bold=False):
    return (FONT, sz, "bold" if bold else "normal")


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def trim_path(p, n=58):
    p = str(p or "")
    if len(p) <= n:
        return p
    head = max(12, (n - 3) // 2)
    tail = n - 3 - head
    return p[:head] + "…" + p[-tail:]


def _apply_window_icons(win, ico_path):
    """按当前 DPI 给窗口设置清晰的小图标（标题栏）与大图标（任务栏 / Alt+Tab）。

    Tk 的 wm iconbitmap 在 Windows 上只加载 ico 的 16 与 32 像素版本；在 125% / 150% /
    200% 缩放下，标题栏需要 20/24/32 像素、任务栏需要 40/48/64 像素，系统会把小图放大导致发糊。
    这里用 LoadImageW 从 ico 里取与系统小/大图标同像素的帧，再通过 WM_SETICON 设给窗口。
    返回 HICON 句柄列表（调用方需保存引用，避免被释放）。
    """
    if os.name != "nt":
        return []
    try:
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        u.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        u.GetAncestor.restype = wt.HWND
        u.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.SendMessageW.restype = ctypes.c_ssize_t
        u.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
        u.LoadImageW.restype = wt.HANDLE
        small = max(16, int(u.GetSystemMetrics(49)))  # SM_CXSMICON：标题栏
        big = max(16, int(u.GetSystemMetrics(11)))    # SM_CXICON：任务栏 / Alt+Tab
        win.update_idletasks()
        hwnd = u.GetAncestor(win.winfo_id(), 2)       # GA_ROOT
        if not hwnd:
            return []
    except Exception:
        return []
    handles = []
    for which, size in ((0, small), (1, big)):        # ICON_SMALL, ICON_BIG
        try:
            h = u.LoadImageW(None, str(ico_path), 2, size, size, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
            if h:
                u.SendMessageW(hwnd, 0x0080, which, h)  # WM_SETICON
                handles.append(h)
        except Exception:
            pass
    return handles


def _apply_dark_titlebar(win):
    """把窗口标题栏设成系统深色主题的样子（Win10 2004+ 用属性 20，旧版 1903/1909 用 19）。"""
    if os.name != "nt":
        return False
    try:
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        u.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        u.GetAncestor.restype = wt.HWND
        win.update_idletasks()
        hwnd = u.GetAncestor(win.winfo_id(), 2)       # GA_ROOT：真正的顶层窗口
        if not hwnd:
            return False
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        val = ctypes.c_int(1)
        for attr in (20, 19):   # DWMWA_USE_IMMERSIVE_DARK_MODE
            try:
                hr = dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
                if hr == 0:
                    return True
            except Exception:
                pass
        return False
    except Exception:
        return False


def _set_tool_window(win, noactivate=True):
    """把 Tk 无边框小窗设成工具窗口（不占任务栏、置顶）；可选不抢焦点。"""
    if os.name != "nt":
        return
    try:
        u = ctypes.windll.user32
        win.update_idletasks()
        hwnd = u.GetAncestor(win.winfo_id(), 2)
        if not hwnd:
            return
        u.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        u.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        ex = int(u.GetWindowLongPtrW(ctypes.c_void_p(hwnd), -20)) & 0xFFFFFFFF
        ex = (ex | 0x00000080 | 0x00000008) & ~0x00040000   # TOOLWINDOW | TOPMOST，去掉 APPWINDOW
        if noactivate:
            ex |= 0x08000000
        else:
            ex &= ~0x08000000
        u.SetWindowLongPtrW(ctypes.c_void_p(hwnd), -20, ex)
    except Exception:
        pass


class OverlayBar(object):
    """悬浮地图下方的控制条：拖动 / 可操作-穿透 / 分类 / 放大 / 定位 / 刷新 / 更多（大小·透明度·轨迹·界面）/ 隐藏 / 关闭。"""

    def __init__(self, app):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#0c1526")
        self.bg = "#0c1526"
        self.bg2 = "#172844"
        self.border = "#2c4268"
        self._visible = False
        self._styled = False
        self._drag = None
        self._prev_fg = None
        self._info = None
        outer = tk.Frame(self.win, bg=self.border)
        outer.pack(fill="both", expand=True)
        inner = tk.Frame(outer, bg=self.bg)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        self.inner = inner
        self.lbl_drag = self._mk(inner, "拖动", None, fg=TEXT, bold=True, padx=(10, 6))
        sep1 = self._sep(inner)
        self.lbl_click = self._mk(inner, "可操作", self._on_click, fg=AMBER, padx=(8, 6))
        self.lbl_sidebar = self._mk(inner, "分类", self._on_sidebar, fg=TEXT)
        self.lbl_big = self._mk(inner, "放大", self._on_big, fg=TEXT)
        self.lbl_locate = self._mk(inner, "定位", self._on_locate, fg=TEXT)
        self.lbl_refresh = self._mk(inner, "刷新", self._on_refresh, fg=TEXT)
        self.lbl_more = self._mk(inner, "更多 ▾", self._on_more, fg=TEXT)
        sep2 = self._sep(inner)
        self.lbl_hide = self._mk(inner, "隐藏", self._on_hide, fg=MUTED)
        self.lbl_close = self._mk(inner, "关闭", self._on_close, fg=RED, padx=(8, 10))
        self._full_items = [self.lbl_drag, sep1, self.lbl_click, self.lbl_sidebar, self.lbl_big,
                            self.lbl_locate, self.lbl_refresh, self.lbl_more, sep2, self.lbl_hide, self.lbl_close]
        self.menu = tk.Menu(self.win, tearoff=0, bg=self.bg, fg=TEXT, activebackground=self.bg2,
                            activeforeground=TEXT, bd=1, relief="flat", font=font(9))
        # 地图隐藏后控制条收成一个「显示地图」小胶囊，随时能用鼠标恢复，不用记快捷键
        self.lbl_show = tk.Label(inner, text="显示地图", bg=self.bg, fg=GREEN, font=font(9, True),
                                 cursor="hand2", padx=PX(16), pady=PX(6))
        self.lbl_show._pack_kw = dict(side="left")
        self.lbl_show._cmd = self._on_show
        self.lbl_show.bind("<Button-1>", self._on_click_btn)
        self.lbl_show.bind("<Enter>", lambda e, w=self.lbl_show: w.configure(bg=self.bg2))
        self.lbl_show.bind("<Leave>", lambda e, w=self.lbl_show: w.configure(bg=self.bg))
        self._hidden_mode = None
        for w in (self.lbl_drag, inner):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)
        self.win.bind("<Enter>", self._on_enter)
        self.win.bind("<Map>", lambda e: self._ensure_style())

    def _sep(self, parent):
        f = tk.Frame(parent, bg=self.border, width=1, height=PX(14))
        f._pack_kw = dict(side="left", padx=PX(3), pady=PX(6))
        f.pack(**f._pack_kw)
        return f

    def _mk(self, parent, text, cmd, fg=TEXT, bold=False, padx=(6, 6)):
        lab = tk.Label(parent, text=text, bg=self.bg, fg=fg, font=font(9, bold),
                       cursor=("hand2" if cmd else "fleur"), padx=PX(padx[0]), pady=PX(5))
        lab._pack_kw = dict(side="left")
        lab.pack(**lab._pack_kw)
        if cmd is not None:
            lab._cmd = cmd
            lab._base = fg
            lab.bind("<Button-1>", self._on_click_btn)
            lab.bind("<Enter>", lambda e, w=lab: w.configure(bg=self.bg2))
            lab.bind("<Leave>", lambda e, w=lab: w.configure(bg=self.bg))
        return lab

    def _ensure_style(self):
        if not self._styled:
            self._styled = True
            try:
                self.win.update_idletasks()
                _set_tool_window(self.win, noactivate=True)
            except Exception:
                pass

    def _on_enter(self, _e=None):
        try:
            fg = MO.get_foreground()
            if fg and MO.window_process_id(fg) != os.getpid():
                self._prev_fg = fg
        except Exception:
            pass

    def _restore_prev_focus(self):
        fg = self._prev_fg
        if fg and MO.is_window(fg):
            try:
                MO.set_foreground(fg)
            except Exception:
                pass

    def _on_click_btn(self, e):
        w = e.widget
        cmd = getattr(w, "_cmd", None)
        if cmd is None:
            return
        try:
            cmd()
        except Exception:
            pass
        if cmd is not self._on_click and cmd is not self._on_more:
            try:
                self.app.root.after(120, self._restore_prev_focus)
            except Exception:
                pass

    def _on_click(self):
        self.app._overlay_toggle_click()

    def _build_more_menu(self):
        """「更多 ▾」下拉菜单：大小 / 透明度 / 显示或隐藏 Gucia 界面 / 行走轨迹（当前项打 ●）。"""
        try:
            info = self._info or {}
            m = self.menu
            m.delete(0, "end")
            c = self.app.controller
            size = str(info.get("size") or c.overlay_size or "mid")
            for key, lab in (("small", "小"), ("mid", "中"), ("large", "大")):
                m.add_command(label=(("● 大小：%s" if key == size else "　 大小：%s") % lab),
                              command=(lambda k=key: self.app._overlay_set_size(k)))
            m.add_separator()
            try:
                cur_a = int(info.get("alpha") if info.get("alpha") is not None else c.overlay_alpha)
            except Exception:
                cur_a = 0
            for i, (val, lab) in enumerate(zip(SC.OVERLAY_ALPHAS, ("高", "中", "低"))):
                m.add_command(label=(("● 透明度：%s" if int(val) == cur_a else "　 透明度：%s") % lab),
                              command=(lambda idx=i: self.app._overlay_set_alpha(idx)))
            m.add_separator()
            clean = bool(info.get("clean"))
            m.add_command(label=("显示 Gucia 界面" if clean else "隐藏 Gucia 界面"), command=self._on_ui)
            trail = bool(info.get("trail"))
            m.add_command(label=("● 行走轨迹：开" if trail else "　 行走轨迹：关"), command=self._on_trail)
            m.add_separator()
            m.add_command(label="校准玩家位置（重新定位当前位置与朝向）", command=self._on_calib)
        except Exception:
            pass

    def _on_more(self):
        self._build_more_menu()
        try:
            x = self.lbl_more.winfo_rootx()
            y = self.lbl_more.winfo_rooty() + self.lbl_more.winfo_height()
            self.menu.tk_popup(x, y)
        except Exception:
            pass

    def _on_size(self):
        self.app._overlay_cycle_size()

    def _on_alpha(self):
        self.app._overlay_cycle_alpha()

    def _on_sidebar(self):
        self.app._overlay_toggle_sidebar()

    def _on_ui(self):
        self.app._overlay_toggle_ui()

    def _on_trail(self):
        self.app._overlay_toggle_trail()

    def _on_calib(self):
        self.app._overlay_recalibrate_player()

    def _on_big(self):
        self.app._overlay_toggle_big()

    def _on_locate(self):
        self.app._overlay_locate_player()

    def _on_refresh(self):
        self.app._overlay_refresh()

    def _on_hide(self):
        self.app._overlay_set_visible(False)

    def _on_show(self):
        self.app._overlay_set_visible(True)

    def _on_close(self):
        self.app._toggle_overlay()

    def _drag_start(self, e):
        info = self._info
        if not info or not info.get("rect"):
            return
        self._drag = (e.x_root - info["rect"][0], e.y_root - info["rect"][1])
        try:
            self.win.configure(cursor="fleur")
        except Exception:
            pass

    def _drag_move(self, e):
        if not self._drag:
            return
        info = self._info
        if not info or not info.get("rect"):
            return
        nx = int(e.x_root - self._drag[0])
        ny = int(e.y_root - self._drag[1])
        if self.app.controller.move_overlay(nx, ny):
            info = self.app.controller.overlay_info()
            self._info = info
            self.place(info)

    def _drag_end(self, e):
        if self._drag:
            self._drag = None
            try:
                self.win.configure(cursor="")
            except Exception:
                pass
            try:
                self.app._overlay_after_move()
            except Exception:
                pass
            try:
                self.app.root.after(140, self._restore_prev_focus)
            except Exception:
                pass

    def _set_mode(self, hidden):
        hidden = bool(hidden)
        if self._hidden_mode == hidden:
            return
        self._hidden_mode = hidden
        for w in self._full_items:
            w.pack_forget()
        self.lbl_show.pack_forget()
        if hidden:
            self.lbl_show.pack(**self.lbl_show._pack_kw)
        else:
            for w in self._full_items:
                w.pack(**getattr(w, "_pack_kw", dict(side="left")))

    def show(self, info):
        self._info = info
        try:
            if info.get("hidden"):
                self._set_mode(True)
            else:
                self._set_mode(False)
                click_txt = "穿透中" if info.get("click_through") else "可操作"
                click_col = GREEN if info.get("click_through") else AMBER
                self.lbl_click.configure(text=click_txt, fg=click_col)
                self.lbl_big.configure(text=("还原" if info.get("big") else "放大"),
                                       fg=(BLUE if info.get("big") else TEXT))
                if info.get("player_scanning") and not info.get("player_ok"):
                    self.lbl_locate.configure(text="定位…", fg=BLUE)
                elif info.get("player_ok") and info.get("follow") and not info.get("refreshing"):
                    self.lbl_locate.configure(text="跟随中", fg=BLUE)
                else:
                    self.lbl_locate.configure(text="定位", fg=(GREEN if info.get("player_ok") else TEXT))
                if info.get("refreshing"):
                    self.lbl_refresh.configure(text="刷新中…", fg=BLUE)
                else:
                    self.lbl_refresh.configure(text="刷新", fg=TEXT)
        except Exception:
            pass
        # 先显示窗口再定位：隐藏状态下先 place 再 deiconify 在部分 Windows / Tk 组合下会丢失几何
        was = self._visible
        if not was:
            self._visible = True
            try:
                self.win.deiconify()
                self.win.attributes("-topmost", True)
                self.win.lift()
            except Exception:
                pass
        self.place(info)
        if not was:
            self._ensure_style()
            try:
                self.win.after_idle(lambda: self.place(self._info or info))
            except Exception:
                pass

    def place(self, info):
        rect = info.get("rect")
        if not rect:
            return
        try:
            self.win.update_idletasks()
            bw = max(PX(200), self.win.winfo_reqwidth()) if not info.get("hidden") else self.win.winfo_reqwidth()
            bh = max(PX(24), self.win.winfo_reqheight())
            wa = MO.work_area()
            if info.get("hidden"):
                # 地图隐藏后：小胶囊停在原小窗的右上角
                x = int(rect[0] + rect[2] - bw)
                y = int(rect[1])
            else:
                gap = max(2, int(round(4 * float(info.get("dpr") or 1.0))))
                x = int(rect[0])
                y = int(rect[1] + rect[3] + gap)
                if y + bh > wa[3]:
                    y = int(rect[1]) - bh - gap
                if y < wa[1]:
                    y = int(rect[1] + rect[3] + gap)
            x = max(wa[0], min(x, wa[2] - bw))
            y = max(wa[1], min(y, wa[3] - bh))
            # 先设置顶再设几何：Windows 下 wm attributes 会同步 SetWindowPos 并触发 Configure，
            # 若此时几何更新还在空闲队列里，会把刚请求的位置冲回旧值；最后再刷一次空闲队列让几何立即生效
            if self._visible:
                self.win.attributes("-topmost", True)
            self.win.geometry("%dx%d+%d+%d" % (bw, bh, x, y))
            self.win.update_idletasks()
        except Exception:
            pass

    def raise_top(self):
        if self._visible:
            try:
                # 已经在最顶层最前面时不再重复 SetWindowPos / lift，避免没必要的窗口重绘与 Z 序扰动
                try:
                    if MO.is_topmost_front(int(self.win.winfo_id())):
                        return
                except Exception:
                    pass
                self.win.attributes("-topmost", True)
                self.win.lift()
            except Exception:
                pass

    def hide(self):
        if self._visible:
            self._visible = False
            try:
                self.win.withdraw()
            except Exception:
                pass

    def destroy(self):
        try:
            self.win.destroy()
        except Exception:
            pass


class App(object):
    def __init__(self, root, auto_start=True, smoke=False):
        global UI_SCALE
        self.root = root
        try:
            dpi = float(root.winfo_fpixels("1i"))
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            sc = dpi / 96.0
            sc = min(sc, max(1.0, (sh - 80) / 690.0), max(1.0, (sw - 40) / 860.0))
            UI_SCALE = max(1.0, round(sc, 3))
        except Exception:
            UI_SCALE = 1.0
        self.smoke = smoke
        self.admin = is_admin()
        self._log_lock = threading.Lock()
        self._export_paths = []
        self._exp_rows = []
        self._exp_sel = 0
        self._load_warn = None
        self._last_export_file = None
        self._progress = (0, V.COVERED_MARKERS)
        self._scan_frac = None  # 定位/扫描阶段进度（0~1）；None 时进度条显示收集进度
        self._toggle_imgs = {}
        self._pages = {}
        self._current = None
        self._logs = []
        self._guide_seen = False
        self._pending_auto_start = False
        self._guide_idx = 0
        self._guide_imgs = {}
        self._auto_scan_saved = False
        self._push_lock = threading.Lock()
        self._deploying = False
        self.map_auto_update = True      # 地图自动更新（默认开）：启动后与每 6 小时检查本地离线地图，有新版则后台替换
        self._map_update_info = None     # 最近一次 check_update 的结果
        self._map_update_checking = False
        self._map_update_busy = False
        self._map_update_next = 0.0      # 下次允许自动检查的时间戳
        self._map_update_last_err = ""
        self._tool_update_info = None    # 工具自身新版本提示（仅当 version.UPDATE_REPO 已配置）
        self._tool_update_checking = False
        self._tool_update_next = 0.0
        self._hk = None
        self._hk_q = queue.Queue()
        self._hk_failed = []
        self._overlay_tip_shown = False
        self._overlay_bar = None
        self._overlay_btn_on = False
        self._overlay_was_active = False
        self._overlay_bar_sig = None
        self._overlay_cfg_saved = None
        self._tv_last = 0.0
        self._toast_win = None

        root.title(APP_TITLE)
        ico_path = P.resource("app", "app.ico")
        try:
            root.iconbitmap(default=ico_path)
        except Exception:
            pass
        # 关键：Tk 的 iconbitmap 只会取 ico 里的 16/32 像素，在 125%/150%/200% 缩放下
        # 标题栏小图标和任务栏大图标会被系统放大发糊。这里按系统实际的小/大图标像素
        # （如 150% 下为 24/48）重新取清晰尺寸并设给窗口，并等窗口映射后再设一次。
        self._icon_handles = _apply_window_icons(self.root, ico_path)
        root.after(250, lambda: setattr(self, "_icon_handles", _apply_window_icons(self.root, ico_path) or self._icon_handles))
        # 标题栏跟随系统深色主题（避免顶端出现一条白色标题栏）；窗口映射后再设一次确保生效
        _apply_dark_titlebar(self.root)
        root.after(120, lambda: _apply_dark_titlebar(self.root))
        root.configure(bg=BG)
        try:
            root.option_add("*Font", font(10))
        except Exception:
            pass
        self._center()

        self.controller = SC.Controller(log=self._log_async, state=self._state_async)
        self.controller.auto_open_browser = False   # 不自动弹出地图窗口，由用户点「打开 Gucia 地图」打开
        self._load_settings()
        self._build_ui()
        self._refresh_exports()
        self._set_page("home")
        try:
            self._map_update_ui()
        except Exception:
            pass
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._append_log("[%s] %s v%s 已启动（%s · 最后测试 %s · 适配游戏 %s）" % (
            SC.ts(), V.APP_NAME_SHORT, V.APP_VERSION, "管理员权限" if self.admin else "普通权限",
            V.RELEASE_DATE, V.GAME_VERSION))
        if self._load_warn:
            self._append_log("[%s] %s" % (SC.ts(), self._load_warn))
        if not self.admin:
            self._append_log("[%s] 提示：读取游戏进度需要管理员权限，请点右上角「以管理员身份启动」" % SC.ts())
        if auto_start and not smoke:
            if self._guide_seen:
                root.after(350, self._auto_start)
            else:
                self._pending_auto_start = True
                root.after(450, lambda: self._open_guide(first_run=True))
        if not smoke:
            root.after(80, self._poll_hotkeys)
            root.after(500, self._overlay_tick)
            root.after(2500, self._prewarm_vision_async)
            root.after(12000, self._map_update_tick)
        try:
            root.after(5, self._build_deferred_pages)
        except Exception:
            pass

    def _prewarm_vision_async(self):
        """后台预热纯视觉定位（加载底图 + SIFT 索引），让首次打开悬浮地图不再等加载。"""
        def work():
            try:
                import vision_track as VT
                VT.prewarm(os.path.join(SC.CACHE_DIR, "vision_sift.npz"))
            except Exception:
                pass
        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception:
            pass

    def _center(self):
        try:
            self.root.update_idletasks()
            w, h = PX(860), PX(690)
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            self.root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 2 - PX(20))))
            self.root.minsize(PX(820), PX(660))
        except Exception:
            self.root.geometry("%dx%d" % (PX(860), PX(690)))

    # ------------------------------------------------------------ layout helpers
    def _btn(self, parent, text, cmd, kind="ghost", size=10, padx=16, pady=8):
        if kind == "primary":
            bg, fg, abg, afg, bd = ACCENT, ACCENT_TXT, ACCENT_H, ACCENT_TXT, 0
        elif kind == "outline":
            bg, fg, abg, afg, bd = PANEL2, TEXT, HOVER_BG, TEXT, 1
        else:
            bg, fg, abg, afg, bd = PANEL2, MUTED, HOVER_BG, TEXT, 0
        b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg, activebackground=abg, activeforeground=afg,
                      relief="flat", bd=bd, highlightthickness=0, padx=PX(padx), pady=PX(pady),
                      font=font(size, kind == "primary"), cursor="hand2")
        if kind in ("ghost", "primary"):
            b.bind("<Enter>", lambda e: b.configure(bg=abg))
            b.bind("<Leave>", lambda e: b.configure(bg=bg))
        return b

    def _card(self, parent, **kw):
        return tk.Frame(parent, bg=PANEL, highlightbackground=LINE, highlightthickness=1, **kw)

    def _build_ui(self):
        # ---------- header
        self.header = tk.Frame(self.root, bg=BG)
        self.header.pack(fill="x", padx=PX(26), pady=PX((13, 7)))

        self.head_brand = tk.Frame(self.header, bg=BG)
        tk.Label(self.head_brand, text="SILVER PALACE  ·  %s  ·  v%s" % (V.APP_NAME_SHORT, V.APP_VERSION),
                 bg=BG, fg=BLUE, font=font(9, True)).pack(anchor="w")
        tk.Label(self.head_brand, text=V.GAME_NAME, bg=BG, fg=TEXT, font=font(20, True)).pack(anchor="w")

        self.head_sub = tk.Frame(self.header, bg=BG)
        self.btn_back = tk.Button(self.head_sub, text="←  返回", command=self._go_back,
                                  bg=BG, fg=MUTED, activebackground=BG, activeforeground=TEXT, relief="flat", bd=0,
                                  highlightthickness=0, font=font(10), cursor="hand2", padx=PX(0), pady=PX(2))
        self.btn_back.pack(side="left", padx=PX((0, 14)))
        self.lbl_page_title = tk.Label(self.head_sub, text="", bg=BG, fg=TEXT, font=font(16, True))
        self.lbl_page_title.pack(side="left")

        self.head_right = tk.Frame(self.header, bg=BG)
        self.head_right.pack(side="right")
        if not self.admin:
            self.btn_admin = tk.Button(self.head_right, text="以管理员身份启动", command=self._elevate,
                                       bg="#15294a", fg="#93beff", activebackground="#1d3a66", activeforeground="#b9d4ff",
                                       relief="flat", bd=0, highlightthickness=0, padx=PX(12), pady=PX(6),
                                       font=font(9, True), cursor="hand2")
            self.btn_admin.pack(side="right", padx=PX((8, 0)))
        self.btn_settings = self._btn(self.head_right, "⚙  设置", lambda: self._set_page("settings"), kind="ghost", size=10, padx=PX(12), pady=PX(6))
        self.btn_settings.pack(side="right")
        self.btn_tutorial = self._btn(self.head_right, "新手引导", self._open_guide, kind="ghost", size=10, padx=PX(10), pady=PX(6))
        self.btn_tutorial.pack(side="right")

        # ---------- footer 先贴底占位（窗口较矮或 DPI 较大时也不会被内容区挤出窗口）
        footer = tk.Frame(self.root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=PX(26), pady=PX((0, 5)))
        tk.Label(footer, text="只读读取游戏数据 · 不修改游戏 · 不注入 · 导出 Gucia Library 进度文件，可自动写入地图",
                 bg=BG, fg=FAINT, font=font(8)).pack(anchor="center")
        tk.Label(footer, text="%s v%s ｜ 最后测试 %s ｜ 适配游戏 %s（%s · %s）" % (
            V.APP_NAME_SHORT, V.APP_VERSION, V.RELEASE_DATE, V.GAME_VERSION, V.GAME_PATCH, V.GAME_PLATFORM),
            bg=BG, fg="#61718e", font=font(8)).pack(anchor="center", pady=PX((1, 0)))

        # ---------- page container
        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(side="top", fill="both", expand=True, padx=PX(26), pady=PX((0, 6)))

        self._build_home()
        # 其余页面（设置 / 导出记录 / 日志 / 点位查询 / 引导）在窗口首帧出现后再构建（~70ms），缩短启动到可见的时间
        self._page_builders = {
            "exports": self._build_exports,
            "settings": self._build_settings,
            "logs": self._build_logs,
            "lookup": self._build_lookup,
            "guide": self._build_guide,
        }
        # 作者署名：右下角低调标注
        tk.Label(self.root, text="作者：%s" % V.AUTHOR, bg=BG, fg="#3b4a64", font=font(7)).place(
            relx=1.0, rely=1.0, x=PX(-10), y=PX(-6), anchor="se")

    # ------------------------------------------------------------ pages: navigation
    def _build_page(self, name):
        if name in self._pages:
            return
        fn = getattr(self, "_page_builders", {}).pop(name, None)
        if fn is None:
            return
        fn()
        try:
            if name == "exports":
                self._refresh_exports()
            elif name == "settings":
                self._refresh_auto_ui()
            self._map_update_ui()
        except Exception:
            pass

    def _build_deferred_pages(self):
        """窗口首帧出现后再构建其余页面，缩短「启动到可见」的关键路径。"""
        for name in list(getattr(self, "_page_builders", {}).keys()):
            try:
                self._build_page(name)
            except Exception:
                pass

    def _set_page(self, name):
        if name not in self._pages:
            self._build_page(name)
        for key, f in self._pages.items():
            if key == name:
                f.pack(fill="both", expand=True)
            else:
                f.pack_forget()
        self._current = name
        if name == "home":
            self.head_sub.pack_forget()
            self.head_brand.pack(side="left")
            self.btn_settings.pack(side="right")
            self.btn_tutorial.pack(side="right")
        else:
            self.head_brand.pack_forget()
            self.head_sub.pack(side="left")
            titles = {"exports": "导出记录", "settings": "设置", "logs": "运行日志", "lookup": "点位查询", "guide": "新手引导"}
            self.lbl_page_title.configure(text=titles.get(name, ""))
            self.btn_settings.pack_forget()
            self.btn_tutorial.pack_forget()
        if name == "home":
            try:
                self.home_canvas.yview_moveto(0)
                self.root.after_idle(self._home_sync_scroll)
            except Exception:
                pass
        elif name == "exports":
            self._refresh_exports()
        elif name == "logs":
            self._paint_logs()
        elif name == "lookup":
            try:
                self.ent_q.focus_set()
            except Exception:
                pass
        elif name == "settings":
            try:
                self.set_canvas.yview_moveto(0)
                self._refresh_auto_ui()
            except Exception:
                pass

    # ------------------------------------------------------------ page: home
    def _build_home(self):
        outer = tk.Frame(self.body, bg=BG)
        self._pages["home"] = outer
        outer.grid_rowconfigure(0, weight=1)
        outer.grid_columnconfigure(0, weight=1)
        self.home_canvas = tk.Canvas(outer, bg=BG, highlightthickness=0, bd=0)
        self.home_sb = tk.Scrollbar(outer, orient="vertical", command=self.home_canvas.yview)
        self.home_canvas.grid(row=0, column=0, sticky="nsew")
        self.home_sb.grid(row=0, column=1, sticky="ns")
        self.home_sb.grid_remove()
        page = tk.Frame(self.home_canvas, bg=BG)
        self._home_inner = page
        self._home_win = self.home_canvas.create_window((0, 0), window=page, anchor="nw")
        page.bind("<Configure>", lambda e: self._home_sync_scroll())
        self.home_canvas.bind("<Configure>", self._home_canvas_cfg)
        self.home_canvas.bind("<Enter>", lambda e: self.home_canvas.bind_all("<MouseWheel>", self._home_wheel))
        self.home_canvas.bind("<Leave>", lambda e: self.home_canvas.unbind_all("<MouseWheel>"))

        hero = self._card(page)
        hero.pack(fill="x")
        inner = tk.Frame(hero, bg=PANEL)
        inner.pack(fill="x", padx=PX(24), pady=PX((8, 6)))

        top = tk.Frame(inner, bg=PANEL)
        top.pack(fill="x")
        self.lbl_status = tk.Label(top, text="●  正在启动…", bg=PANEL, fg=MUTED, font=font(11, True), anchor="w")
        self.lbl_status.pack(side="left")
        self.lbl_updated = tk.Label(top, text="", bg=PANEL, fg=FAINT, font=font(9), anchor="e")
        self.lbl_updated.pack(side="right")

        numrow = tk.Frame(inner, bg=PANEL)
        numrow.pack(fill="x", pady=PX((2, 0)))
        self.lbl_big = tk.Label(numrow, text="—", bg=PANEL, fg=BLUE, font=("Microsoft YaHei UI", 36, "bold"))
        self.lbl_big.pack(side="left")
        self.lbl_total = tk.Label(numrow, text="/ %d  个可判定点位（不含采集物）" % V.COVERED_MARKERS, bg=PANEL, fg=MUTED, font=font(11))
        self.lbl_total.pack(side="left", padx=PX((10, 0)), pady=PX((12, 0)))
        self.lbl_pct = tk.Label(numrow, text="", bg=PANEL, fg=BLUE, font=font(12, True))
        self.lbl_pct.pack(side="right", pady=PX((12, 0)))

        self.cv_bar = tk.Canvas(inner, height=PX(8), bg=PANEL, highlightthickness=0)
        self.cv_bar.pack(fill="x", pady=PX((2, 3)))
        self.cv_bar.bind("<Configure>", lambda e: self._draw_bar())
        self.lbl_hint = tk.Label(inner, text="启动时自动读取一次（需已在城内）；之后点「立即读取并同步」重读，或开启「自动同步」边玩边更新；默认不自动打开地图窗口。",
                                 bg=PANEL, fg=FAINT, font=font(9), anchor="w")
        self.lbl_hint.pack(fill="x")

        row = tk.Frame(inner, bg=PANEL)
        row.pack(fill="x", pady=PX((6, 2)))
        self.btn_open_map = self._btn(row, "打开 Gucia 地图", self._open_map, kind="primary", size=11, padx=PX(22), pady=PX(6))
        self.btn_open_map.pack(side="left")
        self.btn_open_web = self._btn(row, "打开网页版", self._open_web_map, kind="outline", size=10, padx=PX(16), pady=PX(6))
        self.btn_open_web.pack(side="left", padx=PX((10, 0)))
        self.btn_sync = self._btn(row, "立即读取并同步", self._manual_scan, kind="outline", size=10, padx=PX(14), pady=PX(6))
        self.btn_sync.pack(side="left", padx=PX((10, 0)))
        self.btn_exports = self._btn(row, "查看导出文件", lambda: self._set_page("exports"), kind="outline", size=10, padx=PX(14), pady=PX(6))
        self.btn_exports.pack(side="left", padx=PX((10, 0)))
        self.btn_overlay = self._btn(row, "悬浮地图：关", self._toggle_overlay, kind="outline", size=10, padx=PX(12), pady=PX(6))
        self.btn_overlay.pack(side="left", padx=PX((10, 0)))
        maprow = tk.Frame(inner, bg=PANEL)
        maprow.pack(fill="x", pady=PX((6, 0)))
        self.lbl_mapinfo = tk.Label(maprow, text="地图工具：Gucia Library（https://gucia-library.pages.dev）",
                                    bg=PANEL, fg=FAINT, font=font(9), anchor="w")
        self.lbl_mapinfo.pack(side="left")
        self.lnk_map_update = tk.Button(maprow, text="", command=self._map_update_link_clicked,
                                        bg=PANEL, fg=BLUE, activebackground=PANEL, activeforeground=BLUE_H,
                                        relief="flat", bd=0, highlightthickness=0, font=font(8), cursor="hand2",
                                        padx=0, pady=0)
        self.lnk_tool_update = tk.Button(maprow, text="", command=self._tool_update_open,
                                         bg=PANEL, fg=BLUE, activebackground=PANEL, activeforeground=BLUE_H,
                                         relief="flat", bd=0, highlightthickness=0, font=font(8, True), cursor="hand2",
                                         padx=0, pady=0)
        self.lbl_map_ver = tk.Label(maprow, text="", bg=PANEL, fg=FAINT, font=font(8), anchor="e")
        self.lbl_map_ver.pack(side="right")
        ovrow = tk.Frame(inner, bg=PANEL)
        ovrow.pack(fill="x", pady=PX((2, 0)))
        tk.Label(ovrow, text="「悬浮地图」：贴边置顶小窗，默认跟随人物居中；可点击缩放 / 看详情 / 规划路线，支持刷新、隐藏成小胶囊。",
                 bg=PANEL, fg=FAINT, font=font(8), anchor="w").pack(side="left")
        self.lnk_overlay_help = tk.Button(ovrow, text="悬浮地图说明 →", command=lambda: self._open_guide(step=GUIDE_OVERLAY_STEP),
                                          bg=PANEL, fg=BLUE, activebackground=PANEL, activeforeground=BLUE_H,
                                          relief="flat", bd=0, highlightthickness=0, font=font(8), cursor="hand2", padx=0, pady=0)
        self.lnk_overlay_help.pack(side="left", padx=PX((6, 0)))

        auto = self._card(page)
        auto.pack(fill="x", pady=PX((8, 0)))
        abox = tk.Frame(auto, bg=PANEL)
        abox.pack(fill="x", padx=PX(24), pady=PX((7, 7)))
        aleft = tk.Frame(abox, bg=PANEL)
        aleft.pack(side="left", fill="x", expand=True)
        arow = tk.Frame(aleft, bg=PANEL)
        arow.pack(fill="x")
        tk.Label(arow, text="自动同步", bg=PANEL, fg=TEXT, font=font(11, True)).pack(side="left")
        self.lbl_auto_state = tk.Label(arow, text="未开启", bg=PANEL, fg=MUTED, font=font(9))
        self.lbl_auto_state.pack(side="left", padx=PX((12, 0)))
        tk.Label(aleft, text="建议开启：照常游玩即可，开箱、拾取、解谜或推进任务时后台会自动更新进度并写入地图，不用手动导出 / 导入；空闲时不占资源、不弹窗，退出游戏或关闭工具时自动保存一次；打开工具或重开游戏时若需要重新定位会自动扫描，无需手动点击。",
                 bg=PANEL, fg=FAINT, font=font(9), anchor="w", justify="left", wraplength=PX(670)).pack(fill="x", pady=PX((5, 0)))
        alocal = tk.Frame(aleft, bg=PANEL)
        alocal.pack(fill="x", pady=PX((4, 0)))
        self.lbl_auto_local = tk.Label(alocal, text="", bg=PANEL, fg=AMBER, font=font(9))
        self.lbl_auto_local.pack(side="left")
        self.lnk_auto_guide = tk.Button(alocal, text="查看本地部署教程 →", command=self._goto_local_tutorial,
                                        bg=PANEL, fg=BLUE, activebackground=PANEL, activeforeground=BLUE_H,
                                        relief="flat", bd=0, highlightthickness=0, font=font(9), cursor="hand2", padx=0, pady=0)
        self.lnk_auto_guide.pack(side="left", padx=PX((8, 0)))
        afr = tk.Frame(abox, bg=PANEL)
        afr.pack(side="right", padx=PX((18, 0)))
        self.cv_toggle = tk.Canvas(afr, width=PX(54), height=PX(28), bg=PANEL, highlightthickness=0, bd=0, cursor="hand2")
        self.cv_toggle.pack()
        self.cv_toggle.bind("<Button-1>", lambda e: self._on_toggle_click())
        self.cv_toggle.bind("<Enter>", lambda e: self._draw_toggle(hover=True))
        self.cv_toggle.bind("<Leave>", lambda e: self._draw_toggle(hover=False))
        self._toggle_pos = 0.0
        self._toggle_anim_id = None
        self._auto_busy = False
        self._draw_toggle()

        imp = self._card(page)
        imp.pack(fill="x", pady=PX((8, 0)))
        ii = tk.Frame(imp, bg=PANEL)
        ii.pack(fill="x", padx=PX(24), pady=PX((8, 8)))
        head = tk.Frame(ii, bg=PANEL)
        head.pack(fill="x")
        tk.Label(head, text="导出文件（手动导入用）", bg=PANEL, fg=TEXT, font=font(11, True)).pack(side="left")
        self.lnk_all = tk.Button(head, text="全部导出记录  →", command=lambda: self._set_page("exports"), bg=PANEL, fg=BLUE,
                                 activebackground=PANEL, activeforeground=BLUE_H, relief="flat", bd=0,
                                 highlightthickness=0, font=font(9), cursor="hand2")
        self.lnk_all.pack(side="right")
        self.lbl_exp_file = tk.Label(ii, text="还没有导出文件", bg=PANEL, fg=TEXT, font=font(10), anchor="w")
        self.lbl_exp_file.pack(fill="x", pady=PX((4, 0)))
        self.lbl_exp_counts = tk.Label(ii, text="进入游戏世界并完成读取后自动生成", bg=PANEL, fg=MUTED, font=font(9), anchor="w")
        self.lbl_exp_counts.pack(fill="x", pady=PX((1, 4)))
        irow = tk.Frame(ii, bg=PANEL)
        irow.pack(fill="x")
        self._btn(irow, "复制文件路径", self._copy_latest_path, kind="outline", size=9, padx=PX(14), pady=PX(6)).pack(side="left")
        self._btn(irow, "打开导出文件夹", self._open_folder, kind="ghost", size=9, padx=PX(12), pady=PX(6)).pack(side="left", padx=PX((8, 0)))
        tk.Label(ii, text="手动导入（可选）：Gucia 地图 → 设置 → 进度管理 → 导入进度，选择上面这份文件即可。",
                 bg=PANEL, fg=FAINT, font=font(9), anchor="w", justify="left",
                 wraplength=PX(700)).pack(fill="x", pady=PX((4, 0)))

    def _home_wheel(self, e):
        try:
            if self._home_inner.winfo_reqheight() > self.home_canvas.winfo_height() + 1:
                self.home_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        except Exception:
            pass

    def _home_canvas_cfg(self, e):
        try:
            self.home_canvas.itemconfigure(self._home_win, width=e.width)
        except Exception:
            pass
        self._home_sync_scroll()

    def _home_sync_scroll(self):
        """内容放得下就隐藏滚动条；窗口较小或 DPI 较大时出现滚动条，保证导出卡片等不会被裁切。"""
        try:
            ch = self.home_canvas.winfo_height()
            rh = self._home_inner.winfo_reqheight()
            if ch <= 10:
                return
            if rh > ch + 1:
                self.home_canvas.configure(scrollregion=(0, 0, 0, rh))
                if not self.home_sb.winfo_manager():
                    self.home_sb.grid()
            else:
                self.home_canvas.configure(scrollregion=(0, 0, 0, 0))
                self.home_canvas.yview_moveto(0)
                if self.home_sb.winfo_manager():
                    self.home_sb.grid_remove()
        except Exception:
            pass

    def _draw_bar(self):
        try:
            w = max(10, self.cv_bar.winfo_width())
            self.cv_bar.delete("all")
            sf = getattr(self, "_scan_frac", None)
            if sf is not None:
                pct = max(0.0, min(1.0, float(sf)))
                fill = AMBER
            else:
                c, t = self._progress
                pct = min(1.0, (c or 0) / float(t or 1))
                fill = ACCENT
            y0, y1 = PX(2), PX(7)
            self.cv_bar.create_rectangle(0, y0, w, y1, fill="#1c2b45", outline="")
            if pct > 0:
                self.cv_bar.create_rectangle(0, y0, max(PX(6), int(w * pct)), y1, fill=fill, outline="")
        except Exception:
            pass

    def _set_progress(self, collected, total):
        try:
            if collected is not None:
                total = total or V.COVERED_MARKERS
                self._progress = (collected, total)
                self.lbl_big.configure(text=str(collected))
                self.lbl_total.configure(text="/ %d  个可判定点位（不含采集物）" % total)
            sf = getattr(self, "_scan_frac", None)
            if sf is not None:
                self.lbl_pct.configure(text="扫描 %d%%" % int(100.0 * max(0.0, min(1.0, float(sf)))))
            elif collected is not None:
                c, t = self._progress
                self.lbl_pct.configure(text="%.0f%%" % (100.0 * c / t if t else 0))
            self._draw_bar()
        except Exception:
            pass

    # ------------------------------------------------------------ page: exports
    def _build_exports(self):
        page = tk.Frame(self.body, bg=BG)
        self._pages["exports"] = page
        card = self._card(page)
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=PX(22), pady=PX(18))

        top = tk.Frame(inner, bg=PANEL)
        top.pack(fill="x")
        tk.Label(top, text="进度有变化时自动存一份带时间的文件，最新的在最上面；保留最近 %d 份，更早的自动清理" % SC.Q.KEEP_EXPORTS,
                 bg=PANEL, fg=MUTED, font=font(9)).pack(side="left")
        self._btn(top, "打开导出文件夹", self._open_folder, kind="ghost", size=9, padx=PX(10), pady=PX(5)).pack(side="right")
        self._btn(top, "刷新", self._refresh_exports, kind="ghost", size=9, padx=PX(10), pady=PX(5)).pack(side="right", padx=PX((0, 6)))
        tk.Label(inner, text="保存位置：" + trim_path(SC.EXPORTS_DIR, 64), bg=PANEL, fg=FAINT, font=font(9),
                 anchor="w").pack(fill="x", pady=PX((5, 0)))

        listwrap = tk.Frame(inner, bg=PANEL)
        listwrap.pack(fill="both", expand=True, pady=PX((12, 6)))
        self.exp_canvas = tk.Canvas(listwrap, bg=PANEL, highlightthickness=0, bd=0)
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("Vertical.TScrollbar", background="#263a5a", troughcolor=PANEL, bordercolor=PANEL,
                     darkcolor=PANEL, lightcolor=PANEL, arrowcolor=MUTED, relief="flat", borderwidth=0)
        st.map("Vertical.TScrollbar", background=[("active", "#36527e")])
        self.exp_sb = ttk.Scrollbar(listwrap, orient="vertical", command=self.exp_canvas.yview)
        self.exp_canvas.configure(yscrollcommand=self.exp_sb.set)
        self.exp_canvas.pack(side="left", fill="both", expand=True)
        self.exp_sb.pack(side="right", fill="y")
        self.exp_inner = tk.Frame(self.exp_canvas, bg=PANEL)
        self._exp_win = self.exp_canvas.create_window((0, 0), window=self.exp_inner, anchor="nw")
        self.exp_inner.bind("<Configure>", lambda e: self.exp_canvas.configure(scrollregion=self.exp_canvas.bbox("all")))
        self.exp_canvas.bind("<Configure>", lambda e: self.exp_canvas.itemconfigure(self._exp_win, width=e.width))
        self.exp_canvas.bind("<Enter>", lambda e: self.exp_canvas.bind_all("<MouseWheel>", self._exp_wheel))
        self.exp_canvas.bind("<Leave>", lambda e: self.exp_canvas.unbind_all("<MouseWheel>"))
        self.exp_empty = tk.Label(self.exp_inner, text="还没有导出文件 · 进入游戏世界并完成读取后自动生成",
                                  bg=PANEL, fg=FAINT, font=font(10), pady=PX(30))

        brow = tk.Frame(inner, bg=PANEL)
        brow.pack(fill="x")
        self._btn(brow, "复制所选文件路径", self._copy_export_path, kind="primary", size=9, padx=PX(16), pady=PX(7)).pack(side="left")
        self.lbl_export_note = tk.Label(brow, text="", bg=PANEL, fg=FAINT, font=font(9), anchor="w")
        self.lbl_export_note.pack(side="left", padx=PX((12, 0)), fill="x", expand=True)

    def _exp_wheel(self, e):
        try:
            self.exp_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        except Exception:
            pass

    # ------------------------------------------------------------ page: settings
    def _build_settings(self):
        page = tk.Frame(self.body, bg=BG)
        self._pages["settings"] = page

        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("Vertical.TScrollbar", background="#263a5a", troughcolor=PANEL, bordercolor=PANEL,
                     darkcolor=PANEL, lightcolor=PANEL, arrowcolor=MUTED, relief="flat", borderwidth=0)
        st.map("Vertical.TScrollbar", background=[("active", "#36527e")])
        wrap = tk.Frame(page, bg=BG)
        wrap.pack(fill="both", expand=True)
        self.set_canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, bd=0)
        self.set_sb = ttk.Scrollbar(wrap, orient="vertical", command=self.set_canvas.yview)
        self.set_canvas.configure(yscrollcommand=self.set_sb.set)
        self.set_canvas.pack(side="left", fill="both", expand=True)
        self.set_sb.pack(side="right", fill="y")
        sf = tk.Frame(self.set_canvas, bg=BG)
        self._set_inner = sf
        self._set_win = self.set_canvas.create_window((0, 0), window=sf, anchor="nw")
        sf.bind("<Configure>", lambda e: self.set_canvas.configure(scrollregion=self.set_canvas.bbox("all")))
        self.set_canvas.bind("<Configure>", lambda e: self.set_canvas.itemconfigure(self._set_win, width=e.width))
        self.set_canvas.bind("<Enter>", lambda e: self.set_canvas.bind_all("<MouseWheel>", self._set_wheel))
        self.set_canvas.bind("<Leave>", lambda e: self.set_canvas.unbind_all("<MouseWheel>"))
        cpad = PX((0, 8))

        c1 = self._card(sf)
        c1.pack(fill="x", padx=cpad)
        f1 = tk.Frame(c1, bg=PANEL)
        f1.pack(fill="x", padx=PX(22), pady=PX(14))
        tk.Label(f1, text="Gucia Library 地图来源", bg=PANEL, fg=TEXT, font=font(11, True)).pack(anchor="w")
        cur_mode = "local" if self.controller.mode_pref == "local" else "online"
        self.var_mode = tk.StringVar(value=cur_mode)
        modes = [("online", "官方在线（推荐）", "直接使用 Gucia Library 在线地图，不需要本地站点"),
                 ("local", "本地离线（可选）", "使用本地站点目录（需包含 index.html），可配合自动同步写入进度")]
        self._mode_desc = {k: d for k, _, d in modes}
        mrow = tk.Frame(f1, bg=PANEL)
        mrow.pack(fill="x", pady=PX((10, 2)))
        for k, lab, _ in modes:
            tk.Radiobutton(mrow, text=lab, value=k, variable=self.var_mode, command=self._on_mode_pick,
                           bg=PANEL, fg=TEXT, selectcolor=PANEL2, activebackground=PANEL, activeforeground=TEXT,
                           highlightthickness=0, font=font(10), cursor="hand2").pack(side="left", padx=PX((0, 16)))
        self.lbl_mode_desc = tk.Label(f1, text="", bg=PANEL, fg=FAINT, font=font(9), anchor="w")
        self.lbl_mode_desc.pack(fill="x", pady=PX((2, 10)))
        self._on_mode_pick()

        drow = tk.Frame(f1, bg=PANEL)
        drow.pack(fill="x")
        tk.Label(drow, text="Gucia Library 本地目录", bg=PANEL, fg=MUTED, font=font(9)).pack(side="left")
        self.lbl_mapdir = tk.Label(drow, text="", bg=PANEL, fg=TEXT, font=font(9), anchor="w")
        self.lbl_mapdir.pack(side="left", padx=PX(10), fill="x", expand=True)
        self._btn(drow, "选择目录…", self._choose_map_dir, kind="outline", size=9, padx=PX(12), pady=PX(5)).pack(side="right")
        self._update_mapdir_label()

        brow = tk.Frame(f1, bg=PANEL)
        brow.pack(fill="x", pady=PX((14, 0)))
        self.btn_apply_mode = self._btn(brow, "应用地图设置", self._apply_map_settings, kind="primary", size=9, padx=PX(16), pady=PX(7))
        self.btn_apply_mode.pack(side="left")
        tk.Label(brow, text="修改地图来源后点此生效；选择目录后会自动应用", bg=PANEL, fg=FAINT, font=font(9)).pack(side="left", padx=PX((12, 0)))

        # ---------- 本地部署教程（可展开）
        cl = self._card(sf)
        self._card_local_guide = cl
        cl.pack(fill="x", padx=cpad, pady=PX((10, 0)))
        fl = tk.Frame(cl, bg=PANEL)
        fl.pack(fill="x", padx=PX(22), pady=PX(12))
        hrow = tk.Frame(fl, bg=PANEL)
        hrow.pack(fill="x")
        tk.Label(hrow, text="本地部署 Gucia Library 教程", bg=PANEL, fg=TEXT, font=font(11, True)).pack(side="left")
        tk.Label(hrow, text="配置后可在首页开启「自动同步」，自动写入进度", bg=PANEL, fg=FAINT, font=font(9)).pack(side="left", padx=PX((12, 0)))
        self.btn_local_guide = self._btn(hrow, "展开教程 ▾", self._toggle_local_guide, kind="ghost", size=9, padx=PX(12), pady=PX(5))
        self.btn_local_guide.pack(side="right")
        drow = tk.Frame(fl, bg=PANEL)
        drow.pack(fill="x", pady=PX((10, 0)))
        self.btn_deploy = self._btn(drow, "从 GitHub 自动部署", self._deploy_map_from_github, kind="primary", size=9, padx=PX(14), pady=PX(6))
        self.btn_deploy.pack(side="left")
        self.btn_check_update = self._btn(drow, "检查地图更新", self._map_update_check_manual, kind="outline", size=9, padx=PX(12), pady=PX(6))
        self.btn_check_update.pack(side="left", padx=PX((8, 0)))
        self.lbl_deploy = tk.Label(drow, text="下载官方原版站点到 gucia_map，自动选用并切本地离线（需联网）",
                                   bg=PANEL, fg=FAINT, font=font(9), anchor="w")
        self.lbl_deploy.pack(side="left", fill="x", expand=True, padx=PX((10, 0)))
        urow = tk.Frame(fl, bg=PANEL)
        urow.pack(fill="x", pady=PX((10, 0)))
        self.btn_map_auto = self._btn(urow, "地图自动更新：开", self._toggle_map_auto_update, kind="outline", size=9, padx=PX(12), pady=PX(6))
        self.btn_map_auto.pack(side="left")
        self.lbl_map_update = tk.Label(urow, text="", bg=PANEL, fg=FAINT, font=font(9), anchor="w")
        self.lbl_map_update.pack(side="left", padx=PX((10, 0)))
        tk.Label(fl, text="地图自动更新说明：开启后，工具启动时以及每隔 6 小时对照 GitHub 检查一次本地离线地图；发现新版本会在后台自动下载并替换本地站点，不弹窗，完成后地图窗口会自动刷新，结果写入运行日志。只更新本工具自动部署的目录（gucia_map），不会覆盖你自己手动放置或修改的地图目录；当前使用「官方在线」时也会顺带更新本地副本。关闭后仍可点「检查地图更新」手动检查与更新。",
                 bg=PANEL, fg=FAINT, font=font(9), anchor="w", justify="left", wraplength=PX(720)).pack(fill="x", pady=PX((6, 0)))
        self.f_loc_body = tk.Frame(fl, bg=PANEL)
        self._local_guide_open = False
        steps = [
            "1. 点击上方「从 GitHub 自动部署」：工具会下载 Gucia Library 官方原版站点并解压到工具目录下的 gucia_map 文件夹（约 180 MB，需要联网）；完成后自动选用这个目录，并把地图来源切换为「本地离线」。自动部署的是官方原版站点；用本工具打开地图时会自动应用本工具的功能与修改（启动不自动播放音乐、「全部显示」不含采集物、悬浮地图等），不会改动站点文件，重新部署后依然保留。",
            "2. 地图自动更新：开启后，工具启动时及每 6 小时对照 GitHub 检查本地离线地图；发现新版本会在后台自动下载并覆盖本地站点（只更新自动部署的目录；不弹窗，完成后自动刷新已打开的地图窗口，结果写入运行日志）。也可以随时点「检查地图更新」手动检查更新；关闭自动更新后，发现新版会在首页提示并可一键更新。",
            "3. 也可以手动下载：在 GitHub 仓库 Mercynuonuo/gucia-library-map 的 main 分支下载完整文件，解压到任意目录，然后在本页点击「选择目录…」选中它（目录里要有 index.html）——选好后会自动切换为本地离线并应用。手动放置的目录不会被自动更新覆盖。",
            "4. 点击首页「打开 Gucia 地图」，工具会通过 http://127.0.0.1:8765/ 在本机提供地图并自动写入进度，不需要联网。",
            "5. 返回首页开启「自动同步」：采用事件驱动方案，只在视觉靠近未收集点位、30~60 秒随机兜底或切回游戏时增量读取并写入本地地图（约 2~3 毫秒；游戏不在前台时不读进度内存），不做固定节律高频轮询；打开工具或重开游戏若需要重新定位会自动扫描（无需手动点击）；游戏退出或关闭工具时会补导出一次。",
            "6. 本地离线与自动同步使用本机 8765 端口，请避免与其他占用该端口的程序同时运行；切回「官方在线」会关闭自动同步；关闭工具时，本地服务与地图窗口会一起关闭。",
        ]
        for stp in steps:
            tk.Label(self.f_loc_body, text=stp, bg=PANEL, fg=MUTED, font=font(9), anchor="w", justify="left",
                     wraplength=PX(710)).pack(fill="x", pady=PX((8, 0)))
        self._btn(self.f_loc_body, "打开 Gucia Library 项目主页（GitHub）", self._open_gibrary_github,
                  kind="outline", size=9, padx=PX(12), pady=PX(5)).pack(anchor="w", pady=PX((10, 0)))

        c3 = self._card(sf)
        c3.pack(fill="x", padx=cpad, pady=PX((10, 0)))
        f3 = tk.Frame(c3, bg=PANEL)
        f3.pack(fill="x", padx=PX(22), pady=PX(12))
        tk.Label(f3, text="高级工具", bg=PANEL, fg=TEXT, font=font(11, True)).pack(anchor="w")
        trow = tk.Frame(f3, bg=PANEL)
        trow.pack(fill="x", pady=PX((10, 0)))
        self._btn(trow, "运行日志  ›", lambda: self._set_page("logs"), kind="outline", size=9, padx=PX(14), pady=PX(6)).pack(side="left")
        self._btn(trow, "点位查询  ›", lambda: self._set_page("lookup"), kind="outline", size=9, padx=PX(14), pady=PX(6)).pack(side="left", padx=PX((8, 0)))
        self._btn(trow, "打开导出文件夹", self._open_folder, kind="ghost", size=9, padx=PX(12), pady=PX(6)).pack(side="left", padx=PX((8, 0)))
        self._btn(trow, "重新打开 Gucia 地图", self._open_map, kind="ghost", size=9, padx=PX(12), pady=PX(6)).pack(side="left", padx=PX((8, 0)))
        self._btn(trow, "新手引导", self._open_guide, kind="ghost", size=9, padx=PX(12), pady=PX(6)).pack(side="left", padx=PX((8, 0)))

        c4 = self._card(sf)
        c4.pack(fill="x", padx=cpad, pady=PX((10, 0)))
        f4 = tk.Frame(c4, bg=PANEL)
        f4.pack(fill="x", padx=PX(22), pady=PX(10))
        tk.Label(f4, text="版本信息", bg=PANEL, fg=TEXT, font=font(11, True)).pack(anchor="w")
        l1 = tk.Label(f4, text="工具 v%s（最后测试 %s）  ·  适配游戏 %s %s" % (
            V.APP_VERSION, V.RELEASE_DATE, V.GAME_NAME, V.GAME_VERSION_FULL),
            bg=PANEL, fg=MUTED, font=font(9), anchor="w", justify="left", wraplength=PX(700))
        l1.pack(fill="x", pady=PX((4, 0)))
        l2 = tk.Label(f4, text="点位数据：%s，共 %d 个点位，可判定 %d 个（不含采集物）· 地图与数据作者：五号（@Mercynuonuo），在此致谢" % (
            V.MAP_DATA, V.TOTAL_MARKERS, V.COVERED_MARKERS),
            bg=PANEL, fg=MUTED, font=font(9), anchor="w", justify="left", wraplength=PX(700))
        l2.pack(fill="x", pady=PX((2, 0)))
        l3 = tk.Label(f4, text="作者：%s" % V.AUTHOR, bg=PANEL, fg=FAINT, font=font(8), anchor="w")
        l3.pack(fill="x", pady=PX((4, 0)))
        drow = tk.Frame(f4, bg=PANEL)
        drow.pack(fill="x", pady=PX((6, 0)))
        tk.Label(drow, text="如果这个工具对你有帮助，欢迎", bg=PANEL, fg=MUTED, font=font(9)).pack(side="left")
        self.lnk_donate = tk.Label(drow, text="打赏作者", bg=PANEL, fg=BLUE, activebackground=PANEL,
                                   activeforeground=BLUE_H, font=(FONT, 10, "underline"), cursor="hand2")
        self.lnk_donate.pack(side="left", padx=PX((5, 0)))
        self.lnk_donate.bind("<Button-1>", lambda _e: self._open_afdian())
        self.lnk_donate.bind("<Enter>", lambda _e: self.lnk_donate.configure(fg=BLUE_H))
        self.lnk_donate.bind("<Leave>", lambda _e: self.lnk_donate.configure(fg=BLUE))
        self._version_labels = [l1, l2, l3]
        self._refresh_auto_ui()

    def _set_wheel(self, e):
        try:
            self.set_canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        except Exception:
            pass

    def _toggle_local_guide(self):
        try:
            if self._local_guide_open:
                self.f_loc_body.pack_forget()
                self.btn_local_guide.configure(text="展开教程 ▾")
                self._local_guide_open = False
            else:
                self.f_loc_body.pack(fill="x", pady=PX((6, 0)))
                self.btn_local_guide.configure(text="收起教程 ▴")
                self._local_guide_open = True
            self.root.update_idletasks()
            self.set_canvas.configure(scrollregion=self.set_canvas.bbox("all"))
        except Exception:
            pass

    def _open_gibrary_github(self):
        url = "https://github.com/Mercynuonuo/gucia-library-map"
        try:
            if not webbrowser.open(url, new=2):
                os.startfile(url)
        except Exception:
            try:
                os.startfile(url)
            except Exception as e:
                messagebox.showerror("打开失败", str(e), parent=self.root)

    def _open_afdian(self):
        url = str(getattr(V, "AFDIAN_URL", "") or "").strip()
        if not url:
            return
        try:
            if not webbrowser.open(url, new=2):
                os.startfile(url)
        except Exception:
            try:
                os.startfile(url)
            except Exception as e:
                messagebox.showerror("打开失败", str(e), parent=self.root)

    # ------------------------------------------------------------ 从 GitHub 自动部署本地地图
    def _set_deploy_text(self, text, color=None):
        def upd():
            try:
                self.lbl_deploy.configure(text=text, fg=color or FAINT)
            except Exception:
                pass
        try:
            self.root.after(0, upd)
        except Exception:
            pass

    def _deploy_map_from_github(self):
        if getattr(self, "_deploying", False):
            return
        target = os.path.join(P.ROOT, "gucia_map")
        if os.path.isfile(os.path.join(target, "index.html")):
            if not messagebox.askyesno("更新本地地图",
                                       "工具目录下已经有本地地图站点（gucia_map）。\n\n是否从 GitHub 重新下载并覆盖？",
                                       parent=self.root):
                return
        self._deploying = True
        try:
            self.btn_deploy.configure(state="disabled", text="正在部署…")
        except Exception:
            pass
        self._set_deploy_text("正在连接 GitHub…", BLUE)
        self._log_async("[%s] 开始从 GitHub 自动部署本地地图站点 → %s" % (SC.ts(), target))
        last = [0.0, ""]

        def prog(msg, detail="", frac=None):
            text = msg + (("：" + detail) if detail else "")
            if text == last[1]:
                return
            last[1] = text
            self._set_deploy_text(text, BLUE)
            now = time.time()
            if now - last[0] >= 0.4:
                last[0] = now
                self._log_async("[%s] %s" % (SC.ts(), text))

        def work():
            ok = False
            res = None
            try:
                res = MD.deploy(target, progress=prog, log=self._log_async)
                ok = True
            except Exception as e:
                msg = str(e)
                self._set_deploy_text("部署失败：" + msg[:68], RED)
                self._log_async("[%s] 自动部署失败：%s" % (SC.ts(), msg))
                try:
                    self.root.after(0, lambda: messagebox.showerror("自动部署失败", msg, parent=self.root))
                except Exception:
                    pass
            finally:
                def back():
                    self._deploying = False
                    try:
                        self.btn_deploy.configure(state="normal", text="从 GitHub 自动部署")
                    except Exception:
                        pass
                    if ok and res:
                        try:
                            self._after_deploy(res)
                        except Exception:
                            self._log_async("处理部署结果异常：\n" + traceback.format_exc())
                try:
                    self.root.after(0, back)
                except Exception:
                    pass

        threading.Thread(target=work, daemon=True).start()

    def _switch_to_local_dir(self, target):
        """把本地地图目录设为 target 并切换到「本地离线」，同步写入设置与界面。"""
        self.controller.map_dir = target
        self.controller.mode_pref = "local"
        self.var_mode.set("local")
        self._on_mode_pick()
        self._update_mapdir_label()
        self._save_settings("local")
        self._refresh_auto_ui()

    def _after_deploy(self, res):
        target = res.get("target") or os.path.join(P.ROOT, "gucia_map")
        try:
            meta = MD.read_meta(target)
            self._map_update_info = {"status": "latest", "target": os.path.abspath(target), "managed": True,
                                     "local_commit": str(meta.get("commit") or ""),
                                     "remote_commit": str(meta.get("commit") or ""),
                                     "remote_date": "", "deployed_at": str(meta.get("deployed_at") or ""),
                                     "error": ""}
            self._map_update_next = time.time() + 6 * 3600
            self._map_update_last_err = ""
            self._save_map_update_cache(self._map_update_info)
            self._map_update_ui()
        except Exception:
            pass
        if not os.path.isfile(os.path.join(target, "index.html")):
            self._log_async("[%s] 自动部署完成但目录里没有 index.html：%s" % (SC.ts(), target))
            try:
                messagebox.showerror("本地地图不完整", "部署完成，但目录里没有找到 index.html：\n%s" % target, parent=self.root)
            except Exception:
                pass
            return
        try:
            self._switch_to_local_dir(target)
        except Exception:
            self._log_async("切换本地地图设置异常：\n" + traceback.format_exc())
        self._log_async("[%s] 已自动选用本地地图目录并切换为本地离线：%s" % (SC.ts(), target))
        self._log_async("[%s] 提示：自动部署的是 Gucia Library 官方原版站点；本工具的功能与修改（不自动播放音乐、「全部显示」不含采集物、悬浮地图等）在打开地图时自动注入，不修改站点文件，重新部署后依然保留" % SC.ts())
        try:
            was_open = False
            try:
                was_open = self.controller.is_page_open()
            except Exception:
                pass
            if self.controller.is_started():
                def rest():
                    try:
                        self.controller.restart("local")
                        # 重启会关掉旧地图窗口：之前在开着就按新设置重新打开（自动同步不再自动开窗）
                        if was_open:
                            self.controller.relaunch_browser()
                    except Exception:
                        self._log_async("重启地图服务异常：\n" + traceback.format_exc())
                threading.Thread(target=rest, daemon=True).start()
        except Exception:
            pass
        try:
            messagebox.showinfo("本地地图已就绪",
                                "已部署到：\n%s\n\n已自动选用该目录，地图来源切换为「本地离线」，设置已保存。\n点击首页「打开 Gucia 地图」查看；需要自动同步时，打开首页的「自动同步」开关。\n\n之后工具启动时及每 6 小时会自动检查地图更新，有新版本会在后台自动下载替换（可在设置页关闭，或点「检查地图更新」手动检查）。\n\n说明：自动部署下载的是 Gucia Library 官方原版站点；用本工具打开地图时会自动应用本工具的功能与修改（启动不自动播放音乐、「全部显示」不含采集物、悬浮地图等），不会改动站点文件，重新部署或更新后依然保留。"
                                % trim_path(target, 64), parent=self.root)
        except Exception:
            pass

    # ------------------------------------------------------------ 本地地图更新（自动检查 / 自动更新）
    def _map_update_cache_path(self):
        return os.path.join(SC.CACHE_DIR, "map_update.json")

    def _save_map_update_cache(self, info):
        try:
            os.makedirs(SC.CACHE_DIR, exist_ok=True)
            info = info or {}
            d = {"last_check": time.time(), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "status": info.get("status", ""), "target": info.get("target", ""),
                 "remote_commit": info.get("remote_commit", ""), "remote_date": info.get("remote_date", ""),
                 "local_commit": info.get("local_commit", ""), "managed": bool(info.get("managed")),
                 "error": str(info.get("error") or "")[:200]}
            with open(self._map_update_cache_path(), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
        except Exception:
            pass

    def _map_ver_text(self, info=None):
        info = info or self._map_update_info or {}
        date = str(info.get("remote_date") or "")
        return date[:10] if len(date) >= 10 else date

    def _map_update_ui(self, phase=""):
        """刷新设置页 / 首页的地图更新状态与按钮。"""
        try:
            on = bool(getattr(self, "map_auto_update", True))
            try:
                self.btn_map_auto.configure(text=("地图自动更新：开" if on else "地图自动更新：关"),
                                            fg=(GREEN if on else MUTED))
            except Exception:
                pass
            info = self._map_update_info or {}
            st = info.get("status") if info else ""
            date = self._map_ver_text(info)
            col = FAINT
            state_txt = ""
            home_txt = ""
            link_txt = ""
            if self._map_update_busy:
                state_txt = "正在后台更新本地地图…"
                home_txt = "本地地图：正在更新…"
                col = BLUE
            elif self._map_update_checking or phase == "checking":
                state_txt = "正在检查地图更新…"
                home_txt = "本地地图：正在检查更新…"
                col = BLUE
            elif st == "latest":
                state_txt = "本地地图已是最新" + (("（%s）" % date) if date else "")
                home_txt = "本地地图：已是最新"
                col = GREEN
            elif st == "update":
                if info.get("managed"):
                    state_txt = "发现新版本" + (("（%s）" % date) if date else "") + ("，等待自动更新" if on else "，可更新")
                    home_txt = "本地地图发现新版" + (("（%s）" % date) if date else "")
                    link_txt = "立即更新 →"
                else:
                    state_txt = "发现上游新版本" + (("（%s）" % date) if date else "") + "（当前目录非本工具自动部署，不会自动覆盖）"
                    home_txt = "本地地图发现新版（手动目录，不自动覆盖）"
                    link_txt = "查看 →"
                col = AMBER
            elif st == "missing":
                state_txt = "尚未部署本地离线地图（当前使用官方在线，无需更新）"
                home_txt = ""
                col = MUTED
            elif st == "error":
                emsg = str(info.get("error") or "网络不可用")[:46]
                state_txt = "检查更新失败：%s（稍后自动重试）" % emsg
                home_txt = "本地地图：检查更新失败"
                col = AMBER
            else:
                state_txt = "本地地图：等待检查更新" if on else "地图自动更新已关闭，可点「检查地图更新」手动检查"
            try:
                self.lbl_map_update.configure(text=state_txt, fg=col)
            except Exception:
                pass
            try:
                self.lbl_map_ver.configure(text=home_txt, fg=col)
                if link_txt:
                    self.lnk_map_update.configure(text=link_txt, fg=(BLUE if info.get("managed") else AMBER))
                    if not self.lnk_map_update.winfo_manager():
                        self.lnk_map_update.pack(side="left", padx=PX((8, 0)))
                else:
                    self.lnk_map_update.pack_forget()
            except Exception:
                pass
            try:
                self.btn_check_update.configure(state=("disabled" if (self._map_update_busy or self._map_update_checking) else "normal"),
                                                text=("正在检查…" if self._map_update_checking else "检查地图更新"))
                if self._map_update_busy:
                    self.btn_deploy.configure(state="disabled", text="正在部署…")
                elif not self._deploying:
                    self.btn_deploy.configure(state="normal", text="从 GitHub 自动部署")
            except Exception:
                pass
        except Exception:
            pass

    def _map_update_tick(self):
        try:
            self._map_update_maybe_auto()
        except Exception:
            pass
        try:
            self._tool_update_maybe_check()
        except Exception:
            pass
        try:
            self.root.after(60000, self._map_update_tick)
        except Exception:
            pass

    # ---------- 工具自身新版本提示（只提示、不自动下载/安装；发布后把 version.UPDATE_REPO 填成 owner/repo 即启用） ----------
    def _tool_update_maybe_check(self):
        repo = str(getattr(V, "UPDATE_REPO", "") or "").strip()
        if not repo:
            return
        if self._tool_update_checking or self._tool_update_info is not None:
            return
        now = time.time()
        if now < float(self._tool_update_next or 0):
            return
        interval = float(getattr(V, "UPDATE_CHECK_INTERVAL", 43200) or 43200)
        cache_f = os.path.join(SC.CACHE_DIR, "tool_update.json")
        try:
            d = json.load(open(cache_f, encoding="utf-8"))
        except Exception:
            d = None
        if isinstance(d, dict):
            ts = float(d.get("checked_at") or 0)
            if ts and (now - ts) < interval:
                self._tool_update_next = ts + interval
                if d.get("status") == "new" and d.get("latest"):
                    self._tool_update_show(d)
                return
        self._tool_update_checking = True

        def work():
            try:
                res = MD.check_tool_update(V.APP_VERSION, repo)
            except Exception as e:
                res = {"status": "error", "error": str(e)[:120]}
            res["checked_at"] = time.time()
            try:
                os.makedirs(SC.CACHE_DIR, exist_ok=True)
                tmp = cache_f + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(res, f, ensure_ascii=False)
                os.replace(tmp, cache_f)
            except Exception:
                pass
            try:
                self.root.after(0, lambda: self._tool_update_done(res))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _tool_update_done(self, res):
        self._tool_update_checking = False
        self._tool_update_next = time.time() + float(getattr(V, "UPDATE_CHECK_INTERVAL", 43200) or 43200)
        r = res or {}
        if r.get("status") == "new" and r.get("latest"):
            self._tool_update_show(r)
            self._log_async("[%s] 发现工具新版本 v%s（当前 v%s）：可点首页「前往下载」到 GitHub Releases 获取（只提示，不自动安装）" % (
                SC.ts(), r.get("latest"), V.APP_VERSION))

    def _tool_update_show(self, res):
        self._tool_update_info = res
        try:
            if not hasattr(self, "lnk_tool_update"):
                return
            self.lnk_tool_update.configure(text="工具新版 v%s → 前往下载" % str(res.get("latest") or ""))
            if not self.lnk_tool_update.winfo_manager():
                self.lnk_tool_update.pack(side="left", padx=PX((10, 0)))
        except Exception:
            pass

    def _tool_update_open(self):
        try:
            url = str((self._tool_update_info or {}).get("url") or "")
            if url:
                webbrowser.open(url)
        except Exception:
            pass

    def _map_update_maybe_auto(self):
        if not getattr(self, "map_auto_update", True):
            return
        if self._map_update_busy or self._map_update_checking or self._deploying:
            return
        if time.time() < float(self._map_update_next or 0):
            return
        self._start_map_update_check(auto=True, manual=False)

    def _map_update_check_manual(self):
        if self._map_update_busy:
            self._toast("正在更新本地地图，请稍候…")
            return
        self._start_map_update_check(auto=False, manual=True)

    def _start_map_update_check(self, auto=False, manual=False):
        if self._map_update_busy or self._map_update_checking or self._deploying:
            if manual:
                self._toast("正在检查或更新地图，请稍候…")
            return
        target = self.controller.map_dir
        self._map_update_checking = True
        self._map_update_ui("checking")

        def work():
            try:
                res = MD.check_update(target, timeout=10.0)
            except Exception as e:
                res = {"status": "error", "target": os.path.abspath(target), "managed": False, "local_commit": "",
                       "remote_commit": "", "remote_date": "", "error": str(e)}
            try:
                self.root.after(0, lambda: self._map_update_checked(res, auto=auto, manual=manual))
            except Exception:
                self._map_update_checking = False

        threading.Thread(target=work, daemon=True).start()

    def _map_update_checked(self, res, auto=False, manual=False):
        self._map_update_checking = False
        self._map_update_info = res
        self._save_map_update_cache(res)
        st = (res or {}).get("status")
        date = self._map_ver_text(res)
        now = time.time()
        if st == "error":
            emsg = str((res or {}).get("error") or "网络不可用")
            self._map_update_next = now + 1800
            if emsg != self._map_update_last_err:
                self._map_update_last_err = emsg
                self._log_async("[%s] 检查地图更新失败（稍后会自动重试）：%s" % (SC.ts(), emsg))
            if manual:
                try:
                    messagebox.showwarning("检查地图更新失败", emsg + "\n\n请检查网络或代理设置后重试。", parent=self.root)
                except Exception:
                    pass
        elif st == "missing":
            self._map_update_next = now + 6 * 3600
            if manual:
                self._log_async("[%s] 检查地图更新：当前没有本地离线地图（目录中没有 index.html），官方在线地图无需更新" % SC.ts())
                self._toast("当前没有本地离线地图；使用「官方在线」时无需更新")
        elif st == "latest":
            self._map_update_next = now + 6 * 3600
            self._map_update_last_err = ""
            if manual:
                self._log_async("[%s] 检查地图更新：本地地图已是最新%s" % (SC.ts(), ("（%s）" % date) if date else ""))
                self._toast("本地地图已是最新版本")
        elif st == "update":
            self._map_update_next = now + 6 * 3600
            managed = bool(res.get("managed"))
            label = ("新版本（%s）" % date) if date else "新版本"
            if auto and managed and getattr(self, "map_auto_update", True):
                self._log_async("[%s] 发现 Gucia Library 地图%s，开始在后台自动更新本地地图…" % (SC.ts(), label))
                self._map_update_apply(res, auto=True)
                return
            if managed and auto:
                self._log_async("[%s] 发现 Gucia Library 地图%s：地图自动更新已关闭，可在首页或设置页点击更新" % (SC.ts(), label))
            elif not managed:
                self._log_async("[%s] 发现 Gucia Library 地图%s：当前本地目录不是本工具自动部署的，自动更新不会覆盖它" % (SC.ts(), label))
            if manual:
                self._map_update_ui()
                self._map_update_link_clicked()
                return
        self._map_update_ui()

    def _map_update_link_clicked(self):
        if self._map_update_busy or self._deploying:
            self._toast("正在更新本地地图，请稍候…")
            return
        info = self._map_update_info or {}
        st = info.get("status")
        date = self._map_ver_text(info)
        ds = ("（%s）" % date) if date else ""
        if st == "update":
            if not info.get("managed"):
                try:
                    ans = messagebox.askyesno(
                        "更新本地地图",
                        "发现 Gucia Library 地图新版本%s。\n\n当前本地目录不是由本工具自动部署的（可能是手动下载或自己修改过的版本），自动更新不会覆盖它。\n\n是否从 GitHub 自动部署官方最新版到工具目录下的 gucia_map 并切换使用？" % ds,
                        parent=self.root)
                except Exception:
                    ans = False
                if ans:
                    self._deploy_map_from_github()
                return
            try:
                ans = messagebox.askyesno(
                    "更新本地地图",
                    "发现 Gucia Library 地图新版本%s。\n\n是否立即下载并覆盖本地离线地图？\n下载在后台进行，期间可以继续游戏；完成后已打开的地图窗口会自动刷新。\n\n（自动部署的是官方原版站点，本工具的功能与修改在打开地图时自动生效，不会丢失。）" % ds,
                    parent=self.root)
            except Exception:
                ans = False
            if ans:
                self._map_update_apply(info, auto=False)
            return
        if st == "latest":
            self._toast("本地地图已是最新版本")
            return
        if st == "missing":
            try:
                ans = messagebox.askyesno("尚未部署本地地图",
                                          "当前没有本地离线地图（目录中没有 index.html）。\n\n是否从 GitHub 自动部署一份到工具目录下的 gucia_map？",
                                          parent=self.root)
            except Exception:
                ans = False
            if ans:
                self._deploy_map_from_github()
            return
        self._start_map_update_check(auto=False, manual=True)

    def _toggle_map_auto_update(self):
        if self._map_update_busy:
            self._toast("正在更新本地地图，完成后再切换")
            return
        self.map_auto_update = not bool(self.map_auto_update)
        self._save_settings()
        self._log_async("[%s] %s地图自动更新" % (SC.ts(), "已开启" if self.map_auto_update else "已关闭"))
        if self.map_auto_update:
            self._map_update_next = 0.0
        self._map_update_ui()
        self._toast("已开启地图自动更新" if self.map_auto_update else "已关闭地图自动更新（仍可手动检查更新）")
        if self.map_auto_update:
            self._map_update_maybe_auto()

    def _map_update_apply(self, res, auto=False):
        if self._map_update_busy or self._deploying:
            return
        target = os.path.abspath(str((res or {}).get("target") or self.controller.map_dir))
        remote_commit = str((res or {}).get("remote_commit") or "")
        self._map_update_busy = True
        self._deploying = True
        self._map_update_ui()
        self._log_async("[%s] 开始更新本地地图：%s → 上游提交 %s" % (SC.ts(), trim_path(target, 46), remote_commit[:10] or "最新"))

        def work():
            ok = False
            err = ""
            try:
                MD.deploy(target, log=None, commit=remote_commit or None)
                ok = True
            except Exception as e:
                err = str(e)
            try:
                self.root.after(0, lambda: self._map_update_applied(ok, err, target, res, auto))
            except Exception:
                self._map_update_busy = False
                self._deploying = False

        threading.Thread(target=work, daemon=True).start()

    def _map_update_applied(self, ok, err, target, res, auto):
        self._map_update_busy = False
        self._deploying = False
        now = time.time()
        if ok:
            date = self._map_ver_text(res)
            new_info = dict(res or {})
            new_info.update({"status": "latest", "target": target, "managed": True,
                             "local_commit": str((res or {}).get("remote_commit") or ""),
                             "deployed_at": time.strftime("%Y-%m-%d %H:%M:%S"), "error": ""})
            self._map_update_info = new_info
            self._map_update_next = now + 6 * 3600
            self._map_update_last_err = ""
            self._save_map_update_cache(new_info)
            self._log_async("[%s] 本地地图已%s更新到最新版%s（%s）" % (
                SC.ts(), "自动" if auto else "", ("（%s）" % date) if date else "", trim_path(target, 48)))
            self._log_async("[%s] 提示：更新的是 Gucia Library 官方原版站点；本工具的功能与修改（不自动播放音乐、「全部显示」不含采集物、悬浮地图等）在打开地图时自动注入，不会丢失" % SC.ts())
            self._map_update_ui()
            self._toast("本地地图已自动更新到最新版" if auto else "本地地图已更新到最新版")
            self._refresh_map_after_update()
        else:
            self._map_update_next = now + 1800
            self._log_async("[%s] 本地地图更新失败%s：%s" % (SC.ts(), "（稍后自动重试）" if auto else "", err))
            self._map_update_ui()
            if not auto:
                try:
                    messagebox.showerror("更新本地地图失败", err + "\n\n原有本地地图保持不变。", parent=self.root)
                except Exception:
                    pass

    def _refresh_map_after_update(self):
        try:
            c = self.controller
            if not c.is_page_open():
                return
            if c.overlay_mode:
                ok = c.refresh_overlay_page()
                if ok:
                    self._log_async("[%s] 已刷新悬浮地图以加载新版本" % SC.ts())
                else:
                    self._log_async("[%s] 悬浮地图自动刷新未完成，可点控制条「刷新」" % SC.ts())
            else:
                SC.cdp_eval(c.dbg_port,
                            "(function(){setTimeout(function(){try{location.reload();}catch(e){}},20);return 'ok';})()",
                            c.url_prefix, timeout=2.0)
                self._log_async("[%s] 已让打开的地图窗口重新加载以显示新版本" % SC.ts())
        except Exception as e:
            self._log_async("[%s] 更新后刷新地图窗口失败：%r（可手动刷新页面或重新打开地图）" % (SC.ts(), e))

    # ------------------------------------------------------------ 悬浮小地图
    def _set_overlay_btn(self, on):
        try:
            self.btn_overlay.configure(text=("悬浮地图：开" if on else "悬浮地图：关"),
                                       fg=(BLUE if on else TEXT))
        except Exception:
            pass

    def _ensure_overlay_hotkeys(self):
        if getattr(self, "_hk", None) is not None:
            return
        try:
            mods = MO.MOD_ALT | MO.MOD_CONTROL | MO.MOD_NOREPEAT
            defs = [
                (1, mods, 0x4D, "Ctrl+Alt+M", lambda bid: self._hk_q.put("visible")),
                (2, mods, 0x4E, "Ctrl+Alt+N", lambda bid: self._hk_q.put("click")),
                (3, mods, 0x42, "Ctrl+Alt+B", lambda bid: self._hk_q.put("big")),
                (4, mods, 0x52, "Ctrl+Alt+R", lambda bid: self._hk_q.put("refresh")),
            ]
            hk = MO.GlobalHotkeys(defs, log=self._log_async)
            failed = hk.start()
            self._hk = hk
            self._hk_failed = list(failed or [])
            for label in self._hk_failed:
                self._log_async("[%s] 全局快捷键注册失败（可能被其他程序占用）：%s；可用控制条操作" % (SC.ts(), label))
        except Exception as e:
            self._hk_failed = ["Ctrl+Alt+M", "Ctrl+Alt+N", "Ctrl+Alt+B", "Ctrl+Alt+R"]
            self._log_async("注册全局快捷键失败：%r" % (e,))

    def _poll_hotkeys(self):
        try:
            while True:
                act = self._hk_q.get_nowait()
                if act == "visible":
                    self._hk_toggle_overlay_visible()
                elif act == "click":
                    self._hk_toggle_overlay_click()
                elif act == "big":
                    self._overlay_toggle_big()
                elif act == "refresh":
                    self._overlay_refresh()
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            self.root.after(80, self._poll_hotkeys)
        except Exception:
            pass

    def _overlay_bar_obj(self):
        if self._overlay_bar is None:
            self._overlay_bar = OverlayBar(self)
        return self._overlay_bar

    def _overlay_tick(self):
        try:
            c = self.controller
            try:
                gn = getattr(c, "game_update_notice", None)
                if gn and gn.get("id") != getattr(self, "_game_notice_shown", None):
                    self._game_notice_shown = gn.get("id")
                    self._toast(str(gn.get("msg") or "")[:320], 8000)
            except Exception:
                pass
            info = c.overlay_info()
            active = bool(info.get("active"))
            if active:
                bar = self._overlay_bar_obj()
                sig = (tuple(info.get("rect") or ()), info.get("click_through"), info.get("size_label"),
                       info.get("alpha_label"), info.get("hidden"), info.get("big"), info.get("clean"),
                       info.get("trail"), info.get("player_ok"), info.get("player_scanning"),
                       info.get("follow"), info.get("refreshing"))
                mapped = False
                try:
                    mapped = bool(bar.win.winfo_ismapped())
                except Exception:
                    mapped = False
                if sig != self._overlay_bar_sig or not bar._visible or not mapped:
                    bar.show(info)
                    self._overlay_bar_sig = sig
                if not self._overlay_was_active:
                    self._maybe_overlay_tip()
                now = time.time()
                if now - self._tv_last >= 2.0:
                    self._tv_last = now
                    if not info.get("hidden"):
                        try:
                            if not MO.is_topmost_front(c.browser_hwnd):
                                MO.reassert_topmost(c.browser_hwnd)
                        except Exception:
                            pass
                    try:
                        bar.raise_top()
                    except Exception:
                        pass
            else:
                # 悬浮开启期间用户关掉了地图窗口：立即收尾（结束悬浮、隐藏控制条、关闭按钮复位），不必等后台扫描周期
                if info.get("on") and c._overlay_saved is not None and c._browser_window_gone():
                    try:
                        c._handle_browser_closed()
                    except Exception:
                        pass
                    info = c.overlay_info()
                if self._overlay_bar is not None:
                    self._overlay_bar.hide()
                self._overlay_bar_sig = None
            if not info.get("on") and self._overlay_btn_on:
                self._set_overlay_btn(False)
                self._overlay_btn_on = False
            elif info.get("on") and not self._overlay_btn_on:
                self._set_overlay_btn(True)
                self._overlay_btn_on = True
            self._overlay_was_active = active
            cfg = c.get_overlay_config()
            if cfg != self._overlay_cfg_saved:
                self._overlay_cfg_saved = cfg
                self._save_settings()
        except Exception:
            pass
        try:
            self.root.after(280, self._overlay_tick)
        except Exception:
            pass

    def _maybe_overlay_tip(self):
        if getattr(self, "_overlay_tip_shown", False):
            return
        self._overlay_tip_shown = True
        tip = "悬浮地图已开启：可直接点击缩放、看详情和路线；下方控制条：可操作 / 分类 / 放大 / 定位 / 刷新 / 更多（大小·透明度·轨迹·界面）/ 隐藏"
        self._toast(tip, 6000)

    def _toast(self, text, ms=4500):
        try:
            w = getattr(self, "_toast_win", None)
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
            w = tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            f = tk.Frame(w, bg="#1b2c49", highlightbackground="#3d7ff2", highlightthickness=1)
            f.pack(fill="both", expand=True)
            tk.Label(f, text=text, bg="#1b2c49", fg=TEXT, font=font(9), padx=PX(14), pady=PX(8),
                     justify="left", wraplength=PX(520)).pack()
            w.update_idletasks()
            ww, wh = w.winfo_reqwidth(), w.winfo_reqheight()
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            w.geometry("+%d+%d" % (max(0, (sw - ww) // 2), max(0, sh - wh - PX(90))))
            self._toast_win = w

            def close_toast():
                try:
                    if self._toast_win is w:
                        w.destroy()
                        self._toast_win = None
                except Exception:
                    pass
            self.root.after(int(ms), close_toast)
        except Exception:
            pass

    def _overlay_toggle_click(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        cur = bool(c.overlay_click_through)
        try:
            c.set_overlay_click_through(not cur)
        except Exception:
            pass
        self._log_async("[%s] 悬浮地图：%s" % (
            SC.ts(), "鼠标穿透（不影响游戏操作）" if c.overlay_click_through else "鼠标可操作（可缩放或点击地图）"))

    def _overlay_toggle_sidebar(self):
        c = self.controller
        r = c.toggle_overlay_sidebar()
        if r is None:
            self._log_async("[%s] 悬浮地图：切换分类栏失败" % SC.ts())
            return
        self._log_async("[%s] 悬浮地图：%s" % (SC.ts(), "分类栏已收起" if r else "分类栏已展开"))

    def _overlay_toggle_ui(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        r = c.toggle_overlay_clean()
        if r is None:
            self._log_async("[%s] 悬浮地图：切换地图界面失败" % SC.ts())
        else:
            self._log_async("[%s] 悬浮地图：%s" % (
                SC.ts(), "已隐藏地图工具界面（只保留地图与点位）" if r else "已显示地图工具界面"))

    def _overlay_recalibrate_player(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        ok = c.recalibrate_player()
        self._log_async("[%s] 悬浮地图：%s" % (
            SC.ts(), "已触发玩家位置校准（重新读取坐标与朝向）" if ok else "校准失败（请先开启悬浮地图）"))
        self._toast("正在重新校准玩家位置…" if ok else "校准失败：请先开启悬浮地图", 2000)

    def _overlay_toggle_trail(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        r = c.toggle_overlay_trail()
        try:
            bar = self._overlay_bar
            if bar is not None:
                bar._info = c.overlay_info()
                bar._build_more_menu()
        except Exception:
            pass
        self._overlay_bar_sig = None
        self._save_settings()
        self._log_async("[%s] 悬浮地图：%s" % (SC.ts(), "行走轨迹已开启（角色走过的路线显示为细蓝线）" if r else "行走轨迹已关闭"))

    def _overlay_toggle_big(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        ok = c.toggle_overlay_big()
        if ok:
            self._overlay_bar_sig = None
            self._save_settings()
            self._log_async("[%s] 悬浮地图：%s" % (SC.ts(), "已放大（规划模式）" if c.overlay_big else "已还原为小窗"))
            if c.overlay_big:
                self._toast("已放大（规划模式）：点左上角「路线指引」→「从此图钉出发」；读到人物位置时会按你所在位置预选最近区域和起点，开箱后路线自动跳下一站。再点「还原」回到小窗", 6500)
        else:
            self._log_async("[%s] 悬浮地图：切换放大失败" % SC.ts())

    def _overlay_refresh(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        if getattr(self, "_overlay_refresh_busy", False):
            return
        self._overlay_refresh_busy = True
        self._overlay_bar_sig = None
        self._log_async("[%s] 悬浮地图：正在刷新页面…" % SC.ts())

        def work():
            ok = False
            try:
                ok = c.refresh_overlay_page()
            except Exception:
                self._log_async("刷新悬浮地图异常：\n" + traceback.format_exc())
            finally:
                self._overlay_refresh_busy = False
                self._overlay_bar_sig = None
                self._log_async("[%s] 悬浮地图：%s" % (SC.ts(), "页面已刷新" if ok else "刷新失败，可再试一次"))
                try:
                    if ok:
                        self._toast("悬浮地图已刷新", 1800)
                except Exception:
                    pass
        threading.Thread(target=work, daemon=True).start()

    def _overlay_locate_player(self):
        c = self.controller
        if c.locate_player():
            self._log_async("[%s] 悬浮地图：已定位到玩家当前位置并开启跟随" % SC.ts())
        elif getattr(c, "_player_locating", False):
            self._log_async("[%s] 悬浮地图：正在定位角色坐标（后台进行中），不用重复点，稍等几秒即可" % SC.ts())
            self._toast("正在定位角色坐标…稍等几秒，不用重复点", 2400)
        else:
            self._log_async("[%s] 悬浮地图：暂未读到玩家位置，已重新尝试定位（确认角色已在城内主城地图内）" % SC.ts())
            self._toast("还没有读到玩家位置：正在重新定位…请确认角色已在城内主城地图内", 4200)

    def _overlay_cycle_size(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        c.cycle_overlay_size()
        self._save_settings()
        self._log_async("[%s] 悬浮地图大小：%s" % (SC.ts(), c.overlay_size_label()))

    def _overlay_cycle_alpha(self):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        c.cycle_overlay_alpha()
        self._save_settings()
        self._log_async("[%s] 悬浮地图不透明度：%s" % (SC.ts(), c.overlay_alpha_label()))

    def _overlay_set_size(self, key):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        c.set_overlay_size(key)
        self._save_settings()
        self._log_async("[%s] 悬浮地图大小：%s" % (SC.ts(), c.overlay_size_label()))

    def _overlay_set_alpha(self, idx):
        c = self.controller
        if not c.overlay_info().get("active"):
            return
        c.set_overlay_alpha_index(idx)
        self._save_settings()
        self._log_async("[%s] 悬浮地图透明度：%s" % (SC.ts(), c.overlay_alpha_label()))

    def _overlay_after_move(self):
        try:
            if self._overlay_bar is not None:
                self._overlay_bar.place(self.controller.overlay_info())
            self._save_settings()
        except Exception:
            pass

    def _overlay_set_visible(self, show=True):
        c = self.controller
        info = c.overlay_info()
        if not info.get("active"):
            return
        if bool(info.get("hidden")) == bool(not show):
            return
        vis = c.toggle_overlay_visible()
        if vis is None:
            return
        self._overlay_bar_sig = None
        self._log_async("[%s] 悬浮地图已%s" % (
            SC.ts(), "显示" if vis else "隐藏（可点控制条「显示地图」恢复）"))

    def _toggle_overlay(self):
        c = self.controller
        info = c.overlay_info()
        if getattr(self, "_overlay_opening", False):
            # 正在打开地图窗口 / 开启悬浮中：重复点击直接忽略，避免取消后重来或连续开两次窗口
            self._toast("正在开启悬浮地图…请稍候", 1600)
            return
        if c.overlay_mode and info.get("active"):
            try:
                c.set_overlay(False)
            except Exception:
                c.overlay_mode = False
                c._overlay_saved = None
                c._overlay_layout = None
            if self._overlay_bar is not None:
                self._overlay_bar.hide()
            self._set_overlay_btn(False)
            self._overlay_btn_on = False
            self._overlay_was_active = False
            self._overlay_bar_sig = None
            self._save_settings()
            self._log_async("[%s] 已关闭悬浮地图" % SC.ts())
            self._toast("已关闭悬浮地图，地图窗口恢复为普通窗口")
            return
        if c.overlay_mode and not info.get("active"):
            try:
                c.set_overlay(False)
            except Exception:
                c.overlay_mode = False
        if not self.admin:
            messagebox.showwarning("需要管理员权限", "请先点右上角「以管理员身份启动」。", parent=self.root)
            return
        c.overlay_mode = True
        c.overlay_click_through = False
        self._ensure_overlay_hotkeys()
        self._set_overlay_btn(True)
        self._overlay_btn_on = True
        self._save_settings()
        hwnd_ok = False
        try:
            hwnd = c.browser_hwnd
            hwnd_ok = bool(hwnd and MO.is_window(hwnd))
        except Exception:
            hwnd_ok = False
        self._log_async("[%s] %s" % (
            SC.ts(), "悬浮地图：正在开启…" if hwnd_ok else "悬浮地图：正在打开 Gucia 地图窗口…"))
        self._toast("正在开启悬浮地图…", 2500)
        self._overlay_opening = True

        def clear_busy():
            self._overlay_opening = False

        def fail(msg=None):
            c.overlay_mode = False
            c._overlay_saved = None
            c._overlay_layout = None
            self._set_overlay_btn(False)
            self._overlay_btn_on = False
            self._overlay_was_active = False
            self._overlay_bar_sig = None
            self._save_settings()
            if msg:
                self._log_async("[%s] %s" % (SC.ts(), msg))
            messagebox.showwarning("无法开启悬浮地图",
                                   "无法启动地图服务。\n如果当前是「本地离线」，请检查本地地图目录里是否有 index.html，或先切回「官方在线」。",
                                   parent=self.root)

        def work():
            try:
                if hwnd_ok:
                    ok = False
                    try:
                        ok = c.set_overlay(True)
                    except Exception:
                        ok = False
                    if ok:
                        self._log_async("[%s] 悬浮地图已开启（可直接点击地图）" % SC.ts())
                        return
                    try:
                        self.root.after(0, lambda: fail("悬浮地图开启失败：无法应用悬浮窗口状态"))
                    except Exception:
                        pass
                    return
                # 已有地图窗口（可能刚点过「打开 Gucia 地图」还没完全就绪）→ 直接套用悬浮，不要再重启浏览器
                try:
                    present = bool(c.is_page_open() or c._browser_window_present())
                except Exception:
                    present = False
                if present:
                    ok = False
                    try:
                        ok = c.set_overlay(True)
                    except Exception:
                        ok = False
                    if ok:
                        self._log_async("[%s] 悬浮地图已开启（可直接点击地图）" % SC.ts())
                        return
                if not c.is_started():
                    if not c.start():
                        try:
                            self.root.after(0, lambda: fail("悬浮地图开启失败：无法启动地图服务"))
                        except Exception:
                            pass
                        return
                c.overlay_mode = True
                c.overlay_click_through = False
                if not c.relaunch_browser():
                    try:
                        self.root.after(0, lambda: fail("悬浮地图开启失败：未能打开地图窗口（请确认 Edge/Chrome 可正常启动）"))
                    except Exception:
                        pass
            except Exception:
                self._log_async("打开悬浮地图窗口异常：\n" + traceback.format_exc())
                try:
                    self.root.after(0, lambda: fail("悬浮地图开启失败：打开地图窗口异常"))
                except Exception:
                    pass
            finally:
                try:
                    self.root.after(0, clear_busy)
                except Exception:
                    self._overlay_opening = False

        threading.Thread(target=work, daemon=True).start()

    def _hk_toggle_overlay_visible(self):
        c = self.controller
        info = c.overlay_info()
        if not c.overlay_mode or not info.get("active"):
            return
        vis = None
        try:
            vis = c.toggle_overlay_visible()
        except Exception:
            vis = None
        if vis is not None:
            self._log_async("[%s] 悬浮地图已%s" % (SC.ts(), "显示" if vis else "隐藏"))

    def _hk_toggle_overlay_click(self):
        self._overlay_toggle_click()

    def _refresh_auto_ui(self):
        try:
            on = bool(getattr(self.controller, "auto_scan", False))
            cst = getattr(self.controller, "state", {}) or {}
            st = cst.get("status", "")
            cmsg = cst.get("msg", "") or ""
            if on and st == "wait_world" and "正在自动定位" in cmsg:
                txt, col = ("已开启 · 正在自动定位…", AMBER)
            elif on and st == "wait_world" and "需要手动定位" in cmsg:
                txt, col = ("已开启 · 需要手动定位一次", AMBER)
            elif on:
                txt, col = {
                    "synced": ("已开启 · 已同步到本地地图", GREEN),
                    "wait_game": ("已开启 · 等待游戏运行", MUTED),
                    "wait_world": ("已开启 · 暂未定位到游戏数据", AMBER),
                    "syncing": ("已开启 · 正在读取进度", BLUE),
                    "wait_page": ("已开启 · 等待本地地图就绪", AMBER),
                    "no_page": ("已开启 · 本地地图窗口未打开", AMBER),
                    "error": ("已开启 · 读取失败，稍后自动重试", RED),
                    "starting": ("已开启 · 正在启动", BLUE),
                    "paused": ("已开启 · 已暂停", MUTED),
                }.get(st, ("已开启", GREEN))
            else:
                txt, col = ("未开启", MUTED)
            self.lbl_auto_state.configure(text=txt, fg=col)
            target = 1.0 if on else 0.0
            if self._toggle_anim_id is None and abs(self._toggle_pos - target) > 0.01:
                self._toggle_pos = target
                self._draw_toggle()
            has = self.controller.has_local()
            if has:
                self.lbl_auto_local.configure(text="本地地图已就绪：" + trim_path(self.controller.map_dir, 40), fg=GREEN)
                self.lnk_auto_guide.pack_forget()
            else:
                self.lbl_auto_local.configure(text="尚未设置本地地图目录（目录中需包含 index.html）", fg=AMBER)
                if not self.lnk_auto_guide.winfo_manager():
                    self.lnk_auto_guide.pack(side="left", padx=PX((8, 0)))
        except Exception:
            pass

    def _toggle_image(self, state):
        """取当前 DPI 档位的开关位图（app/toggle/{state}_{scale}.png，预渲染抗锯齿，1:1 物理像素显示）。"""
        target = PX(54) / 54.0
        sc = min(_TOGGLE_SCALES, key=lambda x: abs(x - target))
        name = "%s_%d.png" % (state, int(round(sc * 100)))
        img = self._toggle_imgs.get(name)
        if img is None:
            try:
                img = tk.PhotoImage(file=P.resource("app", "toggle", name))
            except Exception:
                img = None
            self._toggle_imgs[name] = img
        return img

    def _draw_toggle(self, hover=False):
        try:
            c = self.cv_toggle
            pos = max(0.0, min(1.0, float(self._toggle_pos)))
            if pos <= 0.34:
                state = "offh" if hover else "off"
            elif pos >= 0.66:
                state = "onh" if hover else "on"
            else:
                state = "midh" if hover else "mid"
            img = self._toggle_image(state)
            c.delete("all")
            if img is not None:
                c.configure(width=img.width(), height=img.height())
                c.create_image(0, 0, anchor="nw", image=img)
                c.image = img
        except Exception:
            pass

    def _animate_toggle(self, target):
        target = 1.0 if target else 0.0
        start = self._toggle_pos
        steps = 7

        def step(i):
            try:
                t = i / float(steps)
                e = 1.0 - (1.0 - t) ** 2
                self._toggle_pos = start + (target - start) * e
                self._draw_toggle()
                if i < steps:
                    self._toggle_anim_id = self.root.after(16, lambda: step(i + 1))
                else:
                    self._toggle_anim_id = None
                    self._refresh_auto_ui()
            except Exception:
                self._toggle_anim_id = None
        step(0)

    def _on_toggle_click(self):
        if self._auto_busy:
            return
        self._toggle_auto_scan()

    def _goto_local_tutorial(self):
        try:
            self._set_page("settings")
            if not self._local_guide_open:
                self._toggle_local_guide()
            self.root.update_idletasks()
            y = self._card_local_guide.winfo_y()
            total = max(1, self._set_inner.winfo_height())
            self.set_canvas.yview_moveto(max(0.0, min(1.0, (y - PX(4)) / float(total))))
        except Exception:
            pass

    def _toggle_auto_scan(self):
        try:
            if self.controller.auto_scan:
                self._set_auto_scan(False)
                return
            if not self.controller.has_local():
                # 当前目录没有 index.html：先自动找磁盘上已有的本地地图站点（旧部署/搬家/同盘目录），找到就直接用
                try:
                    found = P.discover_local_maps(P.ROOT)
                except Exception:
                    found = []
                if found:
                    self.controller.map_dir = found[0]
                    try:
                        self._update_mapdir_label()
                    except Exception:
                        pass
                    self._log_async("[%s] 已自动识别到已有的本地地图：%s" % (SC.ts(), found[0]))
            if not self.controller.has_local():
                if messagebox.askyesno(
                        "需要先设置本地地图",
                        "自动同步需要本地 Gucia Library 站点目录（目录中需包含 index.html）。\n\n是否前往设置页，用「从 GitHub 自动部署」或「选择目录…」进行配置？",
                        parent=self.root):
                    self._goto_local_tutorial()
                self._refresh_auto_ui()
                return
            if self.controller.mode_pref != "local":
                self.var_mode.set("local")
                self._on_mode_pick()
                self.controller.mode_pref = "local"
                self._save_settings("local")
                self._log_async("[%s] 自动同步使用本地地图，已将地图来源切换为本地离线" % SC.ts())
            self._set_auto_scan(True)
        except Exception as e:
            self._log_async("切换自动同步失败：%r" % (e,))

    def _set_auto_scan(self, on):
        if on and not self.admin:
            messagebox.showwarning("需要管理员权限", "请先点右上角「以管理员身份启动」。", parent=self.root)
            self._refresh_auto_ui()
            return
        self._auto_busy = True
        self.controller.auto_scan = bool(on)
        self._save_settings()
        self._log_async("[%s] %s自动同步" % (SC.ts(), "已开启" if on else "已关闭"))
        self._animate_toggle(1.0 if on else 0.0)
        self._refresh_auto_ui()

        def work():
            try:
                ok = True
                was_open = False
                try:
                    was_open = self.controller.is_page_open()
                except Exception:
                    was_open = False
                if self.controller.is_started():
                    ok = self.controller.set_auto_scan(bool(on))
                elif on:
                    self.controller.auto_scan = True
                    ok = self.controller.start()
                # 软切换正常情况下不会关窗口；只有模式/目录变化触发重启时才需要重新打开
                if ok and was_open and not self.controller.is_page_open():
                    self.controller.relaunch_browser()
                if on and not ok:
                    self.controller.auto_scan = False
                    self._save_settings()
                    self._log_async("[%s] 自动同步启动失败，已关闭（请检查本地地图目录是否仍包含 index.html）" % SC.ts())
                    try:
                        self.root.after(0, lambda: (self._animate_toggle(0.0), self._refresh_auto_ui()))
                    except Exception:
                        pass
            except Exception:
                self._log_async("切换自动同步异常：\n" + traceback.format_exc())
            finally:
                self._auto_busy = False
                try:
                    self.root.after(0, self._refresh_auto_ui)
                except Exception:
                    pass
        threading.Thread(target=work, daemon=True).start()

    def _on_mode_pick(self):
        try:
            self.lbl_mode_desc.configure(text=self._mode_desc.get(self.var_mode.get(), ""))
        except Exception:
            pass

    # ------------------------------------------------------------ page: logs
    def _build_logs(self):
        page = tk.Frame(self.body, bg=BG)
        self._pages["logs"] = page
        card = self._card(page)
        card.pack(fill="both", expand=True)
        self.txt_log = scrolledtext.ScrolledText(card, wrap="word", state="disabled", bg="#0c1424", fg="#cbd5e6",
                                                 font=font(9), relief="flat", padx=PX(14), pady=PX(12), insertbackground=TEXT,
                                                 selectbackground="#274573")
        self.txt_log.pack(fill="both", expand=True, padx=PX(10), pady=PX(10))

    def _paint_logs(self):
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.delete("1.0", "end")
            self.txt_log.insert("end", "\n".join(self._logs[-2000:]) + ("\n" if self._logs else ""))
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        except Exception:
            pass

    # ------------------------------------------------------------ page: lookup
    def _build_lookup(self):
        page = tk.Frame(self.body, bg=BG)
        self._pages["lookup"] = page
        top = tk.Frame(page, bg=BG)
        top.pack(fill="x", pady=PX((0, 10)))
        tk.Label(top, text="点位 ID 或关键词", bg=BG, fg=MUTED, font=font(9)).pack(side="left")
        self.var_q = tk.StringVar()
        self.ent_q = tk.Entry(top, textvariable=self.var_q, width=34, font=font(10), bg=PANEL2, fg=TEXT,
                              insertbackground=TEXT, relief="flat", highlightthickness=1, highlightbackground=LINE,
                              highlightcolor=ACCENT)
        self.ent_q.pack(side="left", padx=PX(8), ipady=5)
        self.ent_q.bind("<Return>", lambda e: self._do_search())
        self._btn(top, "查询", self._do_search, kind="primary", size=9, padx=PX(16), pady=PX(6)).pack(side="left")
        tk.Label(top, text="例：EG1001 / RM0504 / 坊间流言 / 保险箱", bg=BG, fg=FAINT, font=font(9)).pack(side="left", padx=PX(12))

        card = self._card(page)
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=PX(12), pady=PX(12))

        style = ttk.Style()
        style.configure("Dark2.Treeview", background=PANEL2, fieldbackground=PANEL2, foreground=TEXT,
                        bordercolor=PANEL2, borderwidth=0, rowheight=PX(28), font=font(9))
        style.configure("Dark2.Treeview.Heading", background="#0d1626", foreground=MUTED, relief="flat",
                        font=font(9, True), borderwidth=0)
        style.map("Dark2.Treeview", background=[("selected", "#274573")], foreground=[("selected", TEXT)])

        tw = tk.Frame(inner, bg=PANEL)
        tw.pack(fill="x")
        self.tree = ttk.Treeview(tw, columns=("id", "name", "status"), show="headings", height=5,
                                style="Dark2.Treeview", selectmode="browse")
        self.tree.heading("id", text="点位 ID")
        self.tree.heading("name", text="名称")
        self.tree.heading("status", text="状态")
        self.tree.column("id", width=PX(90), anchor="w", stretch=False)
        self.tree.column("name", width=PX(500), anchor="w")
        self.tree.column("status", width=PX(130), anchor="w", stretch=False)
        self.tree.pack(side="left", fill="x", expand=True)
        sb = ttk.Scrollbar(tw, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_pick)
        self.txt_detail = scrolledtext.ScrolledText(inner, wrap="word", state="disabled", bg="#0c1424", fg="#cbd5e6",
                                                    font=font(9), relief="flat", padx=PX(10), pady=PX(10), height=12,
                                                    insertbackground=TEXT, selectbackground="#274573")
        self.txt_detail.pack(fill="both", expand=True, pady=PX((10, 0)))
        self._results = []

    # ------------------------------------------------------------ page: guide
    def _build_guide(self):
        page = tk.Frame(self.body, bg=BG)
        self._pages["guide"] = page
        card = self._card(page)
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=PX(26), pady=PX(20))

        top = tk.Frame(inner, bg=PANEL)
        top.pack(fill="x")
        self.lbl_guide_step = tk.Label(top, text="", bg=PANEL, fg=BLUE, font=font(10, True))
        self.lbl_guide_step.pack(side="left")
        tk.Label(top, text="Gucia Library 进度导出", bg=PANEL, fg=FAINT, font=font(9)).pack(side="right")

        self.guide_row = tk.Frame(inner, bg=PANEL)
        self.guide_text = tk.Frame(self.guide_row, bg=PANEL)
        self.guide_text.pack(side="left", fill="both", expand=True)
        self.lbl_guide_title = tk.Label(self.guide_text, text="", bg=PANEL, fg=TEXT, font=font(20, True), anchor="w", justify="left")
        self.lbl_guide_title.pack(anchor="w", pady=PX((6, 14)))
        self.lbl_guide_body = tk.Label(self.guide_text, text="", bg=PANEL, fg=MUTED, font=font(11), anchor="nw",
                                       justify="left", wraplength=PX(300))
        self.lbl_guide_body.pack(anchor="w", fill="x")
        self.guide_imgwrap = tk.Frame(self.guide_row, bg=PANEL)
        self.guide_imgwrap.pack(side="right", padx=PX((16, 0)))
        self.lbl_guide_img = tk.Label(self.guide_imgwrap, bg=PANEL, bd=0, highlightthickness=0)
        self.lbl_guide_img.pack()

        nav = tk.Frame(inner, bg=PANEL)
        nav.pack(side="bottom", fill="x", pady=PX((8, 0)))
        self.btn_guide_skip = self._btn(nav, "跳过引导", lambda: self._close_guide(False), kind="ghost", size=9, padx=PX(12), pady=PX(8))
        self.btn_guide_skip.pack(side="left")
        self.btn_guide_next = self._btn(nav, "下一步", self._guide_next, kind="primary", size=10, padx=PX(26), pady=PX(9))
        self.btn_guide_next.pack(side="right")
        self.btn_guide_prev = self._btn(nav, "上一步", self._guide_prev, kind="outline", size=9, padx=PX(16), pady=PX(8))
        self.btn_guide_prev.pack(side="right", padx=PX((0, 8)))
        self.lbl_guide_dots = tk.Label(nav, text="", bg=PANEL, fg=FAINT, font=font(11), anchor="center")
        self.lbl_guide_dots.pack(side="left", fill="x", expand=True)
        # 内容区最后再放入：底栏按钮先占位，文案再长也不会把「下一步 / 开始使用」挤出窗口
        self.guide_row.pack(side="top", fill="both", expand=True, pady=PX((16, 8)))

    def _load_guide_image(self, name):
        if not name:
            return None
        if name in self._guide_imgs:
            return self._guide_imgs[name]
        try:
            img = tk.PhotoImage(file=P.resource("docs", "images", name))
            if abs(UI_SCALE - 1.0) > 0.01:
                z, sub = _zoom_factor(UI_SCALE)
                img = img.zoom(z).subsample(sub)
            self._guide_imgs[name] = img
            return img
        except Exception:
            self._guide_imgs[name] = None
            return None

    def _open_guide(self, first_run=False, step=0):
        if first_run and not self._guide_seen:
            # 首次自动弹出即算「出现过」：哪怕直接点窗口 × 关闭，下次也不再自动弹出
            self._mark_guide_seen()
        self._set_page("guide")
        self._guide_show(step)

    def _mark_guide_seen(self):
        self._guide_seen = True
        self._save_settings()
        _write_guide_marker()

    def _guide_show(self, idx):
        try:
            n = len(GUIDE_STEPS)
            idx = max(0, min(n - 1, idx))
            self._guide_idx = idx
            st = GUIDE_STEPS[idx]
            self.lbl_guide_step.configure(text="第 %d 步 / 共 %d 步" % (idx + 1, n))
            self.lbl_guide_title.configure(text=st["title"])
            body = "\n\n".join(st["lines"])
            img = self._load_guide_image(st.get("image"))
            if img is not None:
                self.lbl_guide_img.configure(image=img)
                if not self.guide_imgwrap.winfo_manager():
                    self.guide_imgwrap.pack(side="right", padx=PX((16, 0)))
                self.lbl_guide_title.configure(font=font(18, True), wraplength=PX(300))
                self.lbl_guide_body.configure(text=body, wraplength=PX(300), font=font(9), justify="left")
            else:
                self.lbl_guide_img.configure(image="")
                self.guide_imgwrap.pack_forget()
                self.lbl_guide_title.configure(font=font(21, True), wraplength=PX(700))
                self.lbl_guide_body.configure(text=body, wraplength=PX(660), font=font(12), justify="left")
            self.lbl_guide_dots.configure(text="   ".join(("●" if i == idx else "○") for i in range(n)))
            if idx <= 0:
                self.btn_guide_prev.pack_forget()
            else:
                if not self.btn_guide_prev.winfo_manager():
                    self.btn_guide_prev.pack(side="right", padx=PX((0, 8)))
            self.btn_guide_next.configure(text=("开始使用" if idx == n - 1 else "下一步"))
            self.btn_guide_skip.configure(text=("关闭" if idx == n - 1 else "跳过引导"))
        except Exception:
            pass

    def _guide_next(self):
        if self._guide_idx >= len(GUIDE_STEPS) - 1:
            self._close_guide(True)
        else:
            self._guide_show(self._guide_idx + 1)

    def _guide_prev(self):
        self._guide_show(self._guide_idx - 1)

    def _close_guide(self, finished=True):
        self._mark_guide_seen()
        self._set_page("home")
        if self._pending_auto_start:
            self._pending_auto_start = False
            self.root.after(200, self._auto_start)

    def _go_back(self):
        if self._current == "guide":
            self._close_guide(False)
        else:
            self._set_page("home")

    # ------------------------------------------------------------ thread callbacks
    def _log_async(self, msg):
        with self._log_lock:
            try:
                os.makedirs(SC.CACHE_DIR, exist_ok=True)
                if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 1024 * 1024:
                    os.replace(LOG_FILE, LOG_FILE + ".old")
                with open(LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass
        try:
            self.root.after(0, self._append_log, msg)
        except Exception:
            pass

    def _append_log(self, msg):
        try:
            self._logs.append(msg)
            if len(self._logs) > 2500:
                self._logs = self._logs[-1500:]
            if self._current == "logs":
                self.txt_log.configure(state="normal")
                self.txt_log.insert("end", msg + "\n")
                try:
                    n = int(self.txt_log.index("end-1c").split(".")[0])
                    if n > 3000:
                        self.txt_log.delete("1.0", "500.0")
                except Exception:
                    pass
                self.txt_log.see("end")
                self.txt_log.configure(state="disabled")
        except Exception:
            pass

    def _state_async(self, st):
        try:
            self.root.after(0, self._apply_state, st)
        except Exception:
            pass

    def _apply_state(self, st):
        try:
            status = st.get("status", "idle")
            msg = st.get("msg", "") or "—"
            detail = st.get("detail", "") or ""
            colors = {"synced": GREEN, "wait_game": MUTED, "wait_world": AMBER, "syncing": BLUE,
                      "starting": BLUE, "paused": MUTED, "error": RED, "wait_page": AMBER,
                      "no_page": AMBER, "idle": MUTED}
            col = colors.get(status, MUTED)
            pretty = {"synced": "已同步到 Gucia Library 地图", "wait_game": "等待游戏运行", "wait_world": "暂未定位到游戏数据",
                      "syncing": "正在读取进度…", "starting": "正在启动…", "paused": "已暂停自动同步",
                      "error": "读取失败", "wait_page": "已导出，等待 Gucia Library 地图就绪",
                      "no_page": "已导出 · Gucia Library 地图未打开", "idle": msg}.get(status, msg)
            if msg and ((status == "syncing" and not msg.startswith("正在读取"))
                        or (status == "wait_world" and msg != "暂未定位到游戏数据")):
                pretty = msg
            self.lbl_status.configure(text="●  " + pretty, fg=col)
            if detail:
                hint = detail
            else:
                hint = {"synced": "进度已写入 Gucia Library 地图，无需手动导入",
                        "wait_game": "启动游戏并进入城内后，点「立即读取并同步」",
                        "wait_world": "若角色已在城内，请点击「立即读取并同步」重试；若仍在标题界面或加载中，进入游戏世界后会自动读取",
                        "paused": "在首页把「自动同步」开关拨回去即可继续",
                        "starting": "正在启动…"}.get(status, self.lbl_hint.cget("text"))
            self.lbl_hint.configure(text=hint)
            scan = st.get("scan")
            self._scan_frac = scan if (status == "syncing" and isinstance(scan, (int, float))) else None
            self._set_progress(st.get("collected"), st.get("total"))
            ls = st.get("last_sync")
            if ls:
                self.lbl_updated.configure(text="上次更新  %s" % ls)
            mode = st.get("mode")
            page = bool(st.get("page"))
            if mode:
                src = "本地离线" if mode == "local" else "官方在线"
                url = "http://127.0.0.1:8765/" if mode == "local" else "https://gucia-library.pages.dev/"
                self.lbl_mapinfo.configure(text="地图工具：Gucia Library（%s）· %s · %s" % (
                    url, src, "已打开" if page else "未打开"), fg=(GREEN if page else AMBER))
            else:
                self.lbl_mapinfo.configure(text="地图工具：Gucia Library（https://gucia-library.pages.dev）", fg=FAINT)
            self._refresh_auto_ui()
            ef = st.get("export_file")
            if ef and ef != self._last_export_file:
                self._last_export_file = ef
                self._refresh_exports()
        except Exception:
            pass

    # ------------------------------------------------------------ actions
    def _auto_start(self):
        def work():
            try:
                if not self.admin:
                    self._state_async({"status": "idle", "msg": "需要管理员权限",
                                       "detail": "点右上角「以管理员身份启动」后自动开始同步",
                                       "collected": None, "total": V.COVERED_MARKERS, "last_sync": None,
                                       "mode": None, "url": "", "page": False})
                    return
                want = bool(self._auto_scan_saved) and self.controller.mode_pref == "local" and self.controller.has_local()
                if self._auto_scan_saved and not want:
                    self._log_async("[%s] 已保存的自动扫描不可用（需要本地离线地图且目录含 index.html），已自动关闭" % SC.ts())
                    self._auto_scan_saved = False
                    self.controller.auto_scan = False
                    self._save_settings()
                else:
                    self.controller.auto_scan = want
                if not self.controller.start():
                    return
            except Exception:
                self._log_async("启动读取异常：\n" + traceback.format_exc())
        threading.Thread(target=work, daemon=True).start()

    def _manual_scan(self):
        if not self.admin:
            messagebox.showwarning("需要管理员权限", "读取游戏数据需要管理员权限，请先点右上角「以管理员身份启动」。", parent=self.root)
            return
        self.btn_sync.configure(state="disabled", text="读取中…")
        self._log_async("[%s] 立即读取并同步：开始" % SC.ts())
        cur = self.controller.state
        self._apply_state({"status": "syncing", "msg": "正在读取进度…", "detail": "",
                           "collected": cur.get("collected"), "total": cur.get("total", V.COVERED_MARKERS),
                           "last_sync": cur.get("last_sync"), "mode": cur.get("mode"), "url": cur.get("url"),
                           "page": cur.get("page"), "export_file": cur.get("export_file")})

        def work():
            try:
                self.controller.run_once()
            except Exception:
                self._log_async("立即读取并同步异常：\n" + traceback.format_exc())
            finally:
                try:
                    self.root.after(0, lambda: (self.btn_sync.configure(state="normal", text="立即读取并同步"),
                                                self._refresh_exports()))
                except Exception:
                    pass
        threading.Thread(target=work, daemon=True).start()

    def _open_map(self):
        if not self.admin:
            messagebox.showwarning("需要管理员权限", "请先点右上角「以管理员身份启动」。", parent=self.root)
            return
        if getattr(self, "_map_open_busy", False):
            # 正在打开中（或机器繁忙时响应稍慢）：忽略重复点击，不再开第二个窗口
            self._toast("地图窗口正在打开…请稍候", 1800)
            return
        self._map_open_busy = True
        self._log_async("[%s] 正在打开 Gucia Library 地图窗口…" % SC.ts())

        def clear_busy():
            self._map_open_busy = False

        def work():
            try:
                if not self.controller.is_started():
                    if not self.controller.start():
                        return
                # 启动时不会自动开地图窗口；这里是用户主动点按钮，显式打开（已有窗口会直接复用并置前）
                self.controller.relaunch_browser()
            except Exception:
                self._log_async("打开 Gucia Library 地图窗口异常：\n" + traceback.format_exc())
            finally:
                try:
                    self.root.after(0, clear_busy)
                except Exception:
                    self._map_open_busy = False
        threading.Thread(target=work, daemon=True).start()

    def _open_web_map(self):
        """用系统默认浏览器打开 Gucia Library 官方在线网页（网页版，无需本地部署，也不需要管理员权限）。"""
        url = "https://gucia-library.pages.dev/"
        ok = False
        try:
            ok = bool(webbrowser.open(url, new=2))
        except Exception:
            ok = False
        if not ok:
            try:
                os.startfile(url)
                ok = True
            except Exception as e:
                messagebox.showerror("打开网页版失败", str(e), parent=self.root)
                return
        self._log_async("[%s] 已用默认浏览器打开网页版 Gucia Library：%s" % (SC.ts(), url))
        try:
            self.lbl_hint.configure(text="已用默认浏览器打开网页版 Gucia Library；想自动写入进度请点「打开 Gucia 地图」。")
        except Exception:
            pass

    def _open_folder(self):
        try:
            os.makedirs(SC.EXPORTS_DIR, exist_ok=True)
            os.startfile(SC.EXPORTS_DIR)
        except Exception as e:
            messagebox.showerror("打开失败", str(e), parent=self.root)

    # ------------------------------------------------------------ exports
    def _refresh_exports(self):
        if not hasattr(self, "exp_inner"):
            return
        try:
            files = SC.Q.export_files()
        except Exception:
            files = []
        self._export_paths = []
        self._exp_rows = []
        try:
            for w in self.exp_inner.winfo_children():
                w.destroy()
        except Exception:
            pass
        latest_info = None
        for i, (label, fn) in enumerate(files):
            path = os.path.join(SC.EXPORTS_DIR, fn)
            try:
                d = json.load(open(path, encoding="utf-8"))
                vals = [v for k, v in d.items() if not k.startswith("__")]
                tr = sum(1 for v in vals if v is True)
                fa = sum(1 for v in vals if v is False)
                meta = "已收集 %d  ／  未收集 %d" % (tr, fa)
            except Exception:
                meta, tr, fa = "（读取失败）", 0, 0
            try:
                size = "%.1f KB" % (os.path.getsize(path) / 1024.0)
            except OSError:
                size = ""
            self._export_paths.append(path)
            row = tk.Frame(self.exp_inner, bg=PANEL2, highlightbackground=LINE, highlightthickness=1, cursor="hand2")
            row.pack(fill="x", pady=PX((0, 6)), padx=PX((0, 4)))
            nm = tk.Label(row, text=fn, bg=PANEL2, fg=TEXT, font=font(10), anchor="w")
            nm.pack(fill="x", padx=PX(14), pady=PX((9, 0)))
            sub = tk.Label(row, text="%s   ·   %s   ·   %s" % (label, meta, size), bg=PANEL2, fg=MUTED, font=font(9), anchor="w")
            sub.pack(fill="x", padx=PX(14), pady=PX((2, 9)))
            for w in (row, nm, sub):
                w.bind("<Button-1>", lambda e, idx=i: self._select_export(idx))
                w.bind("<Double-Button-1>", lambda e, idx=i: (self._select_export(idx), self._copy_export_path()))
            self._exp_rows.append((row, nm, sub))
            if latest_info is None:
                latest_info = (fn, tr, fa)
        if not files:
            self.exp_empty = tk.Label(self.exp_inner, text="还没有导出文件 · 进入游戏世界并完成读取后自动生成",
                                      bg=PANEL, fg=FAINT, font=font(10), pady=PX(30))
            self.exp_empty.pack(fill="x")
        self._exp_sel = 0
        self._paint_export_selection()
        if hasattr(self, "lbl_exp_file"):
            if latest_info:
                fn, tr, fa = latest_info
                self.lbl_exp_file.configure(text=fn)
                self.lbl_exp_counts.configure(text="已收集 %d  ／  未收集 %d" % (tr, fa))
            else:
                self.lbl_exp_file.configure(text="还没有导出文件")
                self.lbl_exp_counts.configure(text="进入游戏世界并完成读取后自动生成")
        if hasattr(self, "lbl_export_note"):
            self.lbl_export_note.configure(text="共 %d 份 · 选中后复制路径，在 Gucia Library 地图「设置 → 进度管理 → 导入进度」中选择该文件" % len(files))

    def _paint_export_selection(self):
        try:
            for i, (row, nm, sub) in enumerate(self._exp_rows):
                sel = (i == self._exp_sel)
                bg = "#1b2f52" if sel else PANEL2
                row.configure(bg=bg, highlightbackground=(ACCENT if sel else LINE))
                nm.configure(bg=bg)
                sub.configure(bg=bg)
        except Exception:
            pass

    def _select_export(self, idx):
        try:
            if 0 <= idx < len(self._exp_rows):
                self._exp_sel = idx
                self._paint_export_selection()
        except Exception:
            pass

    def _selected_export_path(self):
        try:
            if self._export_paths and 0 <= self._exp_sel < len(self._export_paths):
                return self._export_paths[self._exp_sel]
        except Exception:
            pass
        if self._export_paths:
            return self._export_paths[0]
        p = os.path.join(SC.EXPORTS_DIR, SC.Q.LATEST_NAME)
        return p if os.path.exists(p) else None

    def _copy_latest_path(self):
        p = self._export_paths[0] if self._export_paths else os.path.join(SC.EXPORTS_DIR, SC.Q.LATEST_NAME)
        if not os.path.exists(p):
            messagebox.showinfo("还没有导出文件", "进入游戏世界并完成读取后自动生成导出文件。", parent=self.root)
            return
        self._copy_path(p)

    def _copy_export_path(self):
        p = self._selected_export_path()
        if not p or not os.path.exists(p):
            messagebox.showinfo("还没有导出文件", "进入游戏世界并完成读取后自动生成导出文件。", parent=self.root)
            return
        self._copy_path(p)

    def _copy_path(self, p):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(p)
            self.root.update_idletasks()
            self._log_async("[%s] 已复制导出文件路径：%s" % (SC.ts(), p))
            if hasattr(self, "lbl_export_note"):
                self.lbl_export_note.configure(text="已复制：%s" % os.path.basename(p))
            if self._current == "home":
                self.lbl_hint.configure(text="已复制文件路径：在 Gucia Library 地图「设置 → 进度管理 → 导入进度」里选择它即可。")
        except Exception as e:
            messagebox.showerror("复制失败", str(e), parent=self.root)

    # ------------------------------------------------------------ map dir & mode
    def _update_mapdir_label(self):
        try:
            d = self.controller.map_dir
            ok = os.path.isfile(os.path.join(d, "index.html"))
            text = trim_path(d, 56) + ("" if ok else "   （未找到 index.html）")
            self.lbl_mapdir.configure(text=text, fg=(TEXT if ok else AMBER))
        except Exception:
            pass

    def _choose_map_dir(self):
        cur = self.controller.map_dir
        init = cur if os.path.isdir(cur) else P.ROOT
        try:
            d = filedialog.askdirectory(parent=self.root, title="选择 Gucia Library 本地地图目录（需包含 index.html）", initialdir=init)
        except Exception as e:
            messagebox.showerror("选择目录失败", str(e), parent=self.root)
            return
        if not d:
            return
        d = os.path.abspath(d)
        if not os.path.isfile(os.path.join(d, "index.html")):
            if not messagebox.askyesno("目录里没有 index.html",
                                       "所选目录中没有 index.html，可能不是 Gucia Library 地图站点。\n\n是否仍使用该目录？（本地离线模式将不可用，可改用官方在线）",
                                       parent=self.root):
                return
        self.controller.map_dir = d
        self._update_mapdir_label()
        if os.path.isfile(os.path.join(d, "index.html")):
            # 选到含 index.html 的站点目录：自动选用该目录并切到「本地离线」
            self.controller.mode_pref = "local"
            self.var_mode.set("local")
            self._on_mode_pick()
            self._save_settings("local")
            self._refresh_auto_ui()
            self._log_async("[%s] 本地地图目录已设为并自动选用：%s（地图来源：本地离线）" % (SC.ts(), d))
            try:
                if self.controller.is_started():
                    was_open = False
                    try:
                        was_open = self.controller.is_page_open()
                    except Exception:
                        pass

                    def rest():
                        try:
                            self.controller.restart("local")
                            if was_open:
                                self.controller.relaunch_browser()
                        except Exception:
                            self._log_async("重启地图服务异常：\n" + traceback.format_exc())
                    threading.Thread(target=rest, daemon=True).start()
            except Exception:
                pass
        else:
            self._save_settings()
            self._log_async("[%s] 本地地图目录已设为：%s（未找到 index.html）" % (SC.ts(), d))

    def _apply_map_settings(self):
        pref = self.var_mode.get()
        if pref == "local" and not self.controller.has_local():
            # 当前目录没有 index.html：先自动找磁盘上已有的本地地图站点（旧部署 / 搬家 / 同盘目录），找到就选用
            try:
                found = P.discover_local_maps(P.ROOT)
            except Exception:
                found = []
            if found:
                self.controller.map_dir = found[0]
                self._update_mapdir_label()
                self._log_async("[%s] 已自动识别到已有的本地地图：%s" % (SC.ts(), found[0]))
        if pref == "local" and not self.controller.has_local():
            messagebox.showwarning("没有本地地图文件",
                                   "本地地图目录里没有 index.html：\n%s\n\n请点「选择目录…」重新选择，或改用「官方在线」。"
                                   % trim_path(self.controller.map_dir, 70), parent=self.root)
            return
        if not self.admin:
            messagebox.showwarning("需要管理员权限", "请先点右上角「以管理员身份启动」。", parent=self.root)
            return
        self.btn_apply_mode.configure(state="disabled")
        self._log_async("[%s] 应用地图设置：%s" % (SC.ts(), pref))
        if pref != "local" and self.controller.auto_scan:
            # 自动扫描只支持本地地图：切到官方在线时自动关闭，避免功能冲突
            self.controller.auto_scan = False
            self._save_settings(pref)
            self._log_async("[%s] 自动扫描仅支持本地地图，切换到官方在线后已自动关闭" % SC.ts())
        else:
            self.controller.mode_pref = pref
            self._save_settings(pref)

        def work():
            try:
                was_open = False
                try:
                    was_open = self.controller.is_page_open()
                except Exception:
                    pass
                if self.controller.is_started():
                    self.controller.restart(pref)
                else:
                    self.controller.start()
                # 若改设置前地图窗口就开着，重启后按新设置重新打开；没开着就不弹窗
                if was_open:
                    self.controller.relaunch_browser()
            except Exception:
                self._log_async("应用地图设置异常：\n" + traceback.format_exc())
            finally:
                try:
                    self.root.after(0, lambda: self.btn_apply_mode.configure(state="normal"))
                except Exception:
                    pass
        threading.Thread(target=work, daemon=True).start()

    def _load_settings(self):
        try:
            d = json.load(open(SETTINGS_FILE, encoding="utf-8"))
        except Exception:
            d = {}
        if not isinstance(d, dict):
            d = {}
        self._guide_seen = bool(d.get("guide_seen", False))
        if not self._guide_seen:
            try:
                self._guide_seen = os.path.isfile(GUIDE_MARKER)
            except Exception:
                self._guide_seen = False
        if self._guide_seen:
            _write_guide_marker()
        md = d.get("map_dir")
        saved_map = isinstance(md, str) and bool(md.strip())

        def _discover():
            try:
                return P.discover_local_maps(P.ROOT)
            except Exception:
                return []

        if saved_map:
            md = os.path.abspath(md)
            if os.path.isdir(md) and os.path.isfile(os.path.join(md, "index.html")):
                self.controller.map_dir = md
            else:
                # 保存过的本地地图目录不在了 / 里面没有 index.html（工具文件夹搬家 / 换盘 / 只拷走 gucia_map）：
                # 不直接放弃，按优先级找磁盘上已有的本地站点（工具目录内 → 上级 → 同盘同级目录 / 旧工具目录的设置）
                found = _discover()
                if found:
                    self.controller.map_dir = found[0]
                    self._load_warn = "已保存的本地地图目录不可用：%s（已自动识别到已有的本地地图：%s）" % (md, found[0])
                else:
                    self._load_warn = "已保存的本地地图目录不存在：%s（已回退到默认目录）" % md
        pref = d.get("mode_pref")
        if pref == "local" and self.controller.has_local():
            self.controller.mode_pref = "local"
        else:
            self.controller.mode_pref = "online"
        # 从没保存过地图来源（首次使用 / 换了新工具目录没有 gui_settings.json）：
        # 自动识别磁盘上已有的本地部署——本工具部署过的（带 .gucia_deploy.json 或旧版默认 gucia_map）直接选用并切本地离线；
        # 只找到手动放置的站点时仅把目录指过去（保持默认的官方在线，不擅自切换）。
        if (not saved_map) and ("mode_pref" not in d):
            found = _discover()
            managed = []
            try:
                managed = [x for x in found if MD.is_managed(x)]
            except Exception:
                managed = []
            if managed:
                self.controller.map_dir = managed[0]
                self.controller.mode_pref = "local"
                self._load_warn = "已识别到之前部署的本地地图：%s（已自动选用本地离线）" % managed[0]
            elif found:
                self.controller.map_dir = found[0]
        self._auto_scan_saved = bool(d.get("auto_scan", False))
        self.map_auto_update = bool(d.get("map_auto_update", True))
        oc = d.get("overlay")
        if isinstance(oc, dict):
            self.controller.set_overlay_config(oc)
        self._overlay_cfg_saved = self.controller.get_overlay_config()

    def _save_settings(self, pref=None):
        try:
            os.makedirs(SC.CACHE_DIR, exist_ok=True)
            data = {"mode_pref": pref or self.controller.mode_pref, "map_dir": self.controller.map_dir,
                    "guide_seen": bool(self._guide_seen),
                    "auto_scan": bool(getattr(self.controller, "auto_scan", False)),
                    "map_auto_update": bool(getattr(self, "map_auto_update", True)),
                    "overlay": self.controller.get_overlay_config()}
            tmp = SETTINGS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, SETTINGS_FILE)
            self._overlay_cfg_saved = data["overlay"]
        except Exception:
            pass

    def _elevate(self):
        try:
            frozen = bool(getattr(sys, "frozen", False))
            if frozen:
                exe = sys.executable
                params = ""
                workdir = P.ROOT
            else:
                exe = sys.executable
                if exe.lower().endswith("python.exe"):
                    cand = exe[:-len("python.exe")] + "pythonw.exe"
                    if os.path.exists(cand):
                        exe = cand
                params = '"%s"' % os.path.abspath(__file__)
                workdir = HERE
            try:
                self.controller.stop()
            except Exception:
                pass
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, workdir, 1)
            if rc > 32:
                try:
                    self.root.destroy()
                except Exception:
                    pass
            else:
                messagebox.showwarning("未获得管理员权限", "未获得管理员权限（代码 %s）。\n可关闭本窗口，右键 exe 选择「以管理员身份运行」。" % rc,
                                       parent=self.root)
        except Exception as e:
            messagebox.showerror("提权失败", str(e), parent=self.root)

    def on_close(self):
        try:
            if getattr(self, "_hk", None) is not None:
                self._hk.stop()
                self._hk = None
        except Exception:
            pass
        try:
            if getattr(self, "_overlay_bar", None) is not None:
                self._overlay_bar.destroy()
                self._overlay_bar = None
        except Exception:
            pass
        try:
            if getattr(self, "_toast_win", None) is not None:
                self._toast_win.destroy()
                self._toast_win = None
        except Exception:
            pass
        try:
            self._save_settings()
        except Exception:
            pass
        try:
            self.root.withdraw()
        except Exception:
            pass
        try:
            self.controller.stop(final=True)
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------ lookup
    def _do_search(self):
        q = self.var_q.get().strip()
        if not q:
            return
        try:
            total, res = lookup.search(q, limit=60)
        except Exception as e:
            self._set_detail("查询失败：%r" % (e,))
            return
        self._results = res
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        if not res:
            self._set_detail("没找到：%s" % q)
            return
        for i, r in enumerate(res):
            title = r["name"] + ((" · " + r["title"]) if r.get("title") else "")
            self.tree.insert("", "end", iid=str(i), values=(r["id"], title, r["status_text"]))
        more = "（匹配 %d 个，仅列前 %d 个）" % (total, len(res)) if total > len(res) else ""
        self.tree.selection_set("0")
        self.tree.focus("0")
        if more:
            self._set_detail(more + "\n\n" + "\n".join(lookup.format_result(r) for r in res))
        else:
            self._on_pick()

    def _on_pick(self, _evt=None):
        try:
            sel = self.tree.selection()
            if not sel:
                return
            idx = int(sel[0])
            if 0 <= idx < len(self._results):
                self._set_detail(lookup.format_result(self._results[idx]))
        except Exception:
            pass

    def _set_detail(self, text):
        try:
            self.txt_detail.configure(state="normal")
            self.txt_detail.delete("1.0", "end")
            self.txt_detail.insert("1.0", text)
            self.txt_detail.configure(state="disabled")
        except Exception:
            pass


def main(prewarm=None):
    smoke = "--smoke" in sys.argv
    root = tk.Tk()
    # 先隐藏着把界面建好再显示：启动时不会先闪出一个空白 / 未排版的窗口（内容一次到位）
    root.withdraw()
    app = App(root, auto_start=not smoke, smoke=smoke)
    if prewarm is not None and not smoke:
        # 窗口先出现：延迟导入的预热（numpy / http.server 等，约 100~200ms）放到首帧之后的后台线程，不挡启动
        def _bg_prewarm():
            try:
                threading.Thread(target=prewarm, name="gucia-prewarm", daemon=True).start()
            except Exception:
                pass
        root.after(60, _bg_prewarm)
    if not smoke:
        root.deiconify()
    if smoke:
        def check():
            app.var_q.set("EG1001")
            app._do_search()
            ok1 = bool(app._results) and app._results[0]["id"] == "EG1001"
            total, res = lookup.search("坊间流言")
            ok2 = len(res) > 0
            app._refresh_exports()
            nfiles = len(app._export_paths)
            ok4 = os.path.isfile(os.path.join(app.controller.map_dir, "index.html"))
            app._apply_state({"status": "synced", "msg": "已同步到 Gucia Library 地图", "detail": "",
                              "collected": 481, "total": V.COVERED_MARKERS, "last_sync": "12:00:00",
                              "mode": "online", "url": "https://gucia-library.pages.dev/", "page": True,
                              "export_file": app._last_export_file})
            app._open_guide()
            app._guide_next(); app._guide_prev()
            for pg in ("exports", "settings", "logs", "lookup", "home"):
                app._set_page(pg)
            app._log_async("smoke ok1=%s ok2=%s exports=%d mapdir_ok=%s" % (ok1, ok2, nfiles, ok4))
            print("SMOKE ok1=%s ok2=%s exports=%d mapdir_ok=%s mapdir=%s" % (ok1, ok2, nfiles, ok4, app.controller.map_dir))
            root.after(300, app.on_close)
        root.after(400, check)
    root.mainloop()


if __name__ == "__main__":
    main()
