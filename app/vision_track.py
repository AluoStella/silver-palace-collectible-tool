# -*- coding: utf-8 -*-
"""纯视觉定位主方案（不读游戏内存坐标的截图定位：SIFT 全局定位 + 局部模板跟踪 + 箭头朝向）

思路参考：BetterGI（原神：OpenCV 小地图模板匹配定位/朝向）、StarRailCopilot（模板匹配 + OCR）、
本作 SilverRing（BitBlt 截屏 + 特征索引匹配定位，不 OpenProcess 读游戏内存）。

用法：
  python vision_track.py --selftest 8          # 离线自测：从本地地图随机裁片验证匹配精度
  python vision_track.py --hwnd 0x1234 --rect 20,20,220,220 [--map 路径]
                                               # 截取游戏窗口客户区里的矩形区域并在地图中定位（需运行游戏/OpenCV）
说明：
  · 输入小地图局部截图，输出它在 Gucia 底图（map.webp）上的像素中心与旋转角，并识别玩家箭头朝向（世界朝向）；
    与 Gucia (lat,lng) 的换算、分辨率自适应、旋转小地图去旋与箭头模板保护均已接入主流程（sync_core._player_vision_loop）。
  · 宝箱/进度状态无法从画面可靠获得，仍必须读内存（见 quick_export.py 的瘦身读取方案）；
    视觉路线只用来替换“持续读坐标”的那部分。
  · 依赖 OpenCV（开发机 D:/python 已装 cv2 5.0.0）；正式集成前不需要加入 PyInstaller 依赖。
"""
import argparse
import json
import os
import sys

import paths as P


def _cv():
    try:
        import cv2
        import numpy as np
        return cv2, np
    except Exception as e:
        raise RuntimeError("视觉定位原型需要 OpenCV 与 numpy：%s" % (e,))


def _map_candidates(map_path=None):
    out = []
    if map_path:
        out.append(map_path)
    try:
        for d in [getattr(P, "MAP_DIR", None)] + (P.discover_local_maps(P.ROOT) if hasattr(P, "discover_local_maps") else []):
            if d:
                out.append(os.path.join(d, "assets", "map.webp"))
                out.append(os.path.join(d, "assets", "map.png"))
    except Exception:
        pass
    seen = set()
    res = []
    for c in out:
        if not c:
            continue
        k = os.path.normcase(os.path.abspath(c))
        if k in seen or not os.path.isfile(c):
            continue
        seen.add(k)
        res.append(os.path.abspath(c))
    return res


def _imread_gray(path):
    """读灰度图：Windows 下 cv2.imread 不支持中文路径，退回 np.fromfile + cv2.imdecode。"""
    cv2, np = _cv()
    img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if img is not None and img.size > 0:
        return img
    try:
        buf = np.fromfile(path, dtype=np.uint8)
        if buf.size <= 0:
            return None
        return cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    except Exception:
        return None


def load_map_gray(map_path=None):
    for c in _map_candidates(map_path):
        img = _imread_gray(c)
        if img is not None and img.size > 0:
            return img, c
    raise RuntimeError("找不到 Gucia 地图底图（assets/map.webp）；可用 --map 指定路径")


def _to_gray(img):
    cv2, _ = _cv()
    if len(img.shape) == 2:
        return img
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


class VisionLocator(object):
    """多尺度模板匹配：把小地图/大地图截图定位到 Gucia 底图的像素坐标（中心返回原图像素）。"""

    def __init__(self, map_gray, scales=(0.45, 0.55, 0.65, 0.75, 0.85, 1.0), coarse=0.25, min_score=0.45):
        self.cv2, self.np = _cv()
        self.map = map_gray
        self.scales = list(scales)
        self.coarse = float(coarse)
        self.min_score = float(min_score)
        self._cache = {}

    def _scaled_map(self, f):
        key = round(float(f), 5)
        if key not in self._cache:
            h, w = self.map.shape[:2]
            nw, nh = max(8, int(round(w * f))), max(8, int(round(h * f)))
            self._cache[key] = self.cv2.resize(self.map, (nw, nh), interpolation=self.cv2.INTER_AREA)
        return self._cache[key]

    def _match(self, tpl, img):
        cv2 = self.cv2
        if tpl.shape[0] > img.shape[0] or tpl.shape[1] > img.shape[1]:
            return None
        res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
        _, mx, _, loc = cv2.minMaxLoc(res)
        return float(mx), int(loc[0]), int(loc[1])

    def locate(self, crop_gray, scales=None):
        """返回 {"ok", "x", "y", "scale", "score"}：x/y 为 Gucia 底图像素中心（与输入裁剪同构）。"""
        cv2 = self.cv2
        tpl = _to_gray(crop_gray)
        th, tw = tpl.shape[:2]
        best = None
        for s in (scales or self.scales):
            try:
                f = float(s) * self.coarse
                # 1) 粗匹配：地图与模板同比例缩小 coarse 倍（只缩模板；地图按 f 缩）
                tpl_c = cv2.resize(tpl, (max(8, int(round(tw * self.coarse))), max(8, int(round(th * self.coarse)))),
                                   interpolation=cv2.INTER_AREA)
                if tpl_c.shape[0] > 6 and tpl_c.shape[1] > 6:
                    m = self._match(tpl_c, self._scaled_map(f))
                else:
                    m = None
                if m is None:
                    continue
                sc, lx, ly = m
                cx = (lx + tpl_c.shape[1] / 2.0) / f
                cy = (ly + tpl_c.shape[0] / 2.0) / f
                # 2) 精匹配：在估计中心附近、精确比例 s 的缩放地图上做原生分辨率匹配
                ms = self._scaled_map(s)
                mh, mw = ms.shape[:2]
                hw, hh = int(round(tw * 1.1)), int(round(th * 1.1))
                x0 = max(0, min(mw - 1, int(round(cx * s)) - hw))
                y0 = max(0, min(mh - 1, int(round(cy * s)) - hh))
                x1 = min(mw, x0 + 2 * hw)
                y1 = min(mh, y0 + 2 * hh)
                win = ms[y0:y1, x0:x1]
                m2 = self._match(tpl, win)
                if m2 is not None and m2[0] >= sc - 0.05:
                    sc, ox, oy = m2
                    cx = (x0 + ox + tw / 2.0) / s
                    cy = (y0 + oy + th / 2.0) / s
                if best is None or sc > best["score"]:
                    best = {"ok": True, "x": round(float(cx), 2), "y": round(float(cy), 2),
                            "scale": float(s), "score": round(float(sc), 4)}
            except Exception:
                continue
        if best is None:
            return {"ok": False, "error": "no match"}
        best["ok"] = best["score"] >= self.min_score
        return best


def _printwindow_bgr(hwnd):
    """PrintWindow(PW_RENDERFULLCONTENT) 截整个窗口（含 DirectX 画面；实测能实时跟上游戏变化）。"""
    _cv()
    import ctypes
    import ctypes.wintypes as wt
    import numpy as np
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    u = ctypes.windll.user32
    g = ctypes.windll.gdi32
    PV = ctypes.c_void_p
    u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    u.GetWindowRect.restype = wt.BOOL
    rc = wt.RECT()
    if not u.GetWindowRect(wt.HWND(int(hwnd)), ctypes.byref(rc)):
        raise RuntimeError("GetWindowRect 失败")
    w, h = int(rc.right - rc.left), int(rc.bottom - rc.top)
    if w <= 0 or h <= 0:
        raise RuntimeError("窗口尺寸无效 %dx%d" % (w, h))
    u.GetDC.argtypes = [wt.HWND]
    u.GetDC.restype = PV
    src = u.GetDC(wt.HWND(int(hwnd)))
    if not src:
        raise RuntimeError("GetDC 失败")
    try:
        g.CreateCompatibleDC.argtypes = [PV]
        g.CreateCompatibleDC.restype = PV
        mem = g.CreateCompatibleDC(src)
        g.CreateCompatibleBitmap.argtypes = [PV, ctypes.c_int, ctypes.c_int]
        g.CreateCompatibleBitmap.restype = PV
        bmp = g.CreateCompatibleBitmap(src, w, h)
        g.SelectObject.argtypes = [PV, PV]
        g.SelectObject.restype = PV
        old = g.SelectObject(mem, bmp)
        u.PrintWindow.argtypes = [wt.HWND, PV, wt.UINT]
        u.PrintWindow.restype = wt.BOOL
        okp = u.PrintWindow(wt.HWND(int(hwnd)), mem, 2)   # PW_RENDERFULLCONTENT
        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]
        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = w
        bi.biHeight = -h
        bi.biPlanes = 1
        bi.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        g.GetDIBits.argtypes = [PV, PV, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
        g.GetDIBits.restype = ctypes.c_int
        g.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
        arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))[:, :, :3].copy()
        try:
            g.SelectObject(mem, old)
        except Exception:
            pass
        g.DeleteObject.argtypes = [PV]
        g.DeleteObject.restype = wt.BOOL
        g.DeleteObject(bmp)
        g.DeleteDC.argtypes = [PV]
        g.DeleteDC.restype = wt.BOOL
        g.DeleteDC(mem)
    finally:
        u.ReleaseDC.argtypes = [wt.HWND, PV]
        u.ReleaseDC.restype = ctypes.c_int
        u.ReleaseDC(wt.HWND(int(hwnd)), src)
    if not okp:
        raise RuntimeError("PrintWindow 失败")
    return arr


def capture_client_bgr(hwnd):
    """截取游戏窗口实时画面（PrintWindow PW_RENDERFULLCONTENT，不读游戏内存；整窗约 57ms）。
    注意：GDI BitBlt 窗口 DC 对 DirectX 窗口会拿到陈旧帧，不要用。"""
    return _printwindow_bgr(hwnd)


def capture_client_region_bgr(hwnd, x, y, w, h):
    """只截取窗口客户区内的一个子矩形（如小地图区域）：前台可见时用屏幕抓取（几毫秒）；
    不可用（最小化/被遮挡）时回退 PrintWindow 整窗再裁剪。"""
    _cv()
    import ctypes
    import ctypes.wintypes as wt
    import numpy as np
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    x, y, w, h = int(x), int(y), int(w), int(h)
    if w <= 0 or h <= 0:
        raise RuntimeError("无效区域 %dx%d" % (w, h))
    try:
        from PIL import ImageGrab
        u = ctypes.windll.user32
        u.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
        u.ClientToScreen.restype = wt.BOOL
        pt = wt.POINT(0, 0)
        if u.ClientToScreen(wt.HWND(int(hwnd)), ctypes.byref(pt)):
            img = ImageGrab.grab(bbox=(pt.x + x, pt.y + y, pt.x + x + w, pt.y + y + h), all_screens=True).convert("RGB")
            arr = np.array(img)[:, :, ::-1].copy()
            if arr.shape[0] == h and arr.shape[1] == w and float(arr.std()) > 1.0:
                return arr
    except Exception:
        pass
    full = _printwindow_bgr(hwnd)
    return full[y:y + h, x:x + w].copy()


_DPI_DONE = False


def _ensure_dpi():
    global _DPI_DONE
    if _DPI_DONE:
        return
    _DPI_DONE = True
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def is_window(hwnd):
    try:
        _ensure_dpi()
        import ctypes
        return bool(hwnd and ctypes.windll.user32.IsWindow(ctypes.c_void_p(int(hwnd))))
    except Exception:
        return False


def window_rect(hwnd):
    """窗口物理像素矩形 (left, top, width, height)（与 PrintWindow 整窗截图坐标一致）。"""
    try:
        _ensure_dpi()
        import ctypes
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u.GetWindowRect.restype = wt.BOOL
        r = wt.RECT()
        if not u.GetWindowRect(wt.HWND(int(hwnd)), ctypes.byref(r)):
            return None
        w, h = int(r.right - r.left), int(r.bottom - r.top)
        if w <= 0 or h <= 0:
            return None
        return int(r.left), int(r.top), w, h
    except Exception:
        return None


def find_game_window():
    """找可见的 UnrealWindow 游戏主窗口（面积最大者）。"""
    try:
        _ensure_dpi()
        import ctypes
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        EP = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        hits = []

        def cb(h, l):
            try:
                if u.IsWindowVisible(h):
                    c = ctypes.create_unicode_buffer(64)
                    u.GetClassNameW(h, c, 64)
                    if c.value == "UnrealWindow":
                        r = wt.RECT()
                        u.GetWindowRect(h, ctypes.byref(r))
                        hits.append(((r.right - r.left) * (r.bottom - r.top), int(h)))
            except Exception:
                pass
            return True
        u.EnumWindows(EP(cb), 0)
        return max(hits)[1] if hits else None
    except Exception:
        return None


_GDI_GRAB = {}


def _gdi_grab_region(x, y, w, h):
    """原生 GDI BitBlt 截屏幕矩形（缓存 DC/位图；小区域约 2~10ms，远快于整窗 PrintWindow 的 ~60ms）。"""
    try:
        _ensure_dpi()
        import ctypes
        import ctypes.wintypes as wt
        import numpy as np
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        PV = ctypes.c_void_p
        key = (int(w), int(h))
        st = _GDI_GRAB.get(key)
        if st is None:
            u.GetDC.argtypes = [wt.HWND]; u.GetDC.restype = PV
            g.CreateCompatibleDC.argtypes = [PV]; g.CreateCompatibleDC.restype = PV
            g.CreateCompatibleBitmap.argtypes = [PV, ctypes.c_int, ctypes.c_int]; g.CreateCompatibleBitmap.restype = PV
            g.SelectObject.argtypes = [PV, PV]; g.SelectObject.restype = PV
            g.BitBlt.argtypes = [PV, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, PV, ctypes.c_int, ctypes.c_int, wt.DWORD]
            g.BitBlt.restype = wt.BOOL
            g.GetDIBits.argtypes = [PV, PV, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
            g.GetDIBits.restype = ctypes.c_int

            class BIH(ctypes.Structure):
                _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                            ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                            ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                            ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]
            src = u.GetDC(0)
            mem = g.CreateCompatibleDC(src)
            bmp = g.CreateCompatibleBitmap(src, int(w), int(h))
            old = g.SelectObject(mem, bmp)
            bi = BIH()
            bi.biSize = ctypes.sizeof(BIH)
            bi.biWidth = int(w)
            bi.biHeight = -int(h)
            bi.biPlanes = 1
            bi.biBitCount = 32
            buf = ctypes.create_string_buffer(int(w) * int(h) * 4)
            st = (src, mem, bmp, old, bi, buf)
            _GDI_GRAB[key] = st
        src, mem, bmp, old, bi, buf = st
        if not g.BitBlt(mem, 0, 0, int(w), int(h), src, int(x), int(y), 0x00CC0020 | 0x40000000):
            return None
        if g.GetDIBits(mem, bmp, 0, int(h), buf, ctypes.byref(bi), 0) != int(h):
            return None
        return np.frombuffer(buf, dtype=np.uint8).reshape((int(h), int(w), 4))[:, :, :3].copy()
    except Exception:
        return None


def capture_window_region_fast(hwnd, x, y, w, h):
    """快速截取窗口内一个矩形（物理像素，相对窗口左上角）——仅当该区域当前在屏幕上完整可见、
    没有被其他窗口（包括悬浮地图/聊天窗口/锁屏等）遮挡时用屏幕 BitBlt（约 2~10ms）；
    否则返回 None（调用方回退 PrintWindow）。"""
    if not hwnd:
        return None
    try:
        _ensure_dpi()
        import ctypes
        import ctypes.wintypes as wt
        u = ctypes.windll.user32
        if not u.IsWindowVisible(int(hwnd)) or u.IsIconic(int(hwnd)):
            return None
        wr = window_rect(hwnd)
        if not wr:
            return None
        wl, wtop, ww, wh = wr
        x, y, w, h = int(x), int(y), int(w), int(h)
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > ww or y + h > wh:
            return None
        # 取区域内 5 个采样点：任何一个点被别的窗口盖住就放弃屏幕抓取（避免把悬浮窗/聊天窗截进小地图）
        u.WindowFromPoint.argtypes = [wt.POINT]
        u.WindowFromPoint.restype = wt.HWND
        u.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        u.GetAncestor.restype = wt.HWND
        for fx, fy in ((0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.2, 0.8), (0.8, 0.8)):
            pt = wt.POINT(int(wl + x + w * fx), int(wtop + y + h * fy))
            hp = u.WindowFromPoint(pt)
            if not hp:
                return None
            root = u.GetAncestor(hp, 2)  # GA_ROOT
            if int(root) != int(hwnd) and int(hp) != int(hwnd):
                return None
        arr = _gdi_grab_region(wl + x, wtop + y, w, h)
        if arr is None or arr.shape[0] != h or arr.shape[1] != w or float(arr.std()) < 1.0:
            return None
        return arr
    except Exception:
        return None


_INDEX_CACHE = {}


def get_shared_index(cache_path=None):
    """进程内共享 (map_gray, FeatureIndex)：预温热缓存后，后续开悬浮地图不再重复加载底图/重建 SIFT 索引。"""
    gray, used = load_map_gray()
    try:
        st = os.stat(used)
        key = (os.path.abspath(used), int(st.st_mtime_ns), int(st.st_size),
               os.path.abspath(cache_path) if cache_path else "")
    except Exception:
        key = None
    hit = _INDEX_CACHE.get("cur")
    if hit and key is not None and hit[0] == key:
        return hit[1], hit[2]
    idx = FeatureIndex(gray, cache_path=cache_path)
    if key is not None:
        _INDEX_CACHE.clear()
        _INDEX_CACHE["cur"] = (key, gray, idx)
    return gray, idx


def prewarm(cache_path=None):
    """后台预热视觉定位（读底图 + 加载/构建 SIFT 索引）；成功返回 True。"""
    try:
        get_shared_index(cache_path)
        return True
    except Exception:
        return False


def selftest(n=6, map_path=None):
    cv2, np = _cv()
    gray, used = load_map_gray(map_path)
    H, W = gray.shape[:2]
    loc = VisionLocator(gray)
    ok = 0
    rng = np.random.RandomState(20261224)
    tried = 0
    results = []
    while ok < n and tried < n * 8:
        tried += 1
        t = int(rng.choice([200, 240, 280]))
        x0 = int(rng.randint(600, W - t - 600))
        y0 = int(rng.randint(400, H - t - 400))
        crop = gray[y0:y0 + t, x0:x0 + t]
        if float(crop.std()) < 18.0:      # 跳过海面/纯色区域（地图上本就自相似，定位本就没有信息量）
            continue
        s_true = float(rng.choice([0.55, 0.7, 0.85, 1.0]))
        tpl = cv2.resize(crop, None, fx=s_true, fy=s_true, interpolation=cv2.INTER_AREA)
        # 加一点亮度/噪声扰动模拟游戏画面
        tpl = np.clip(tpl.astype(np.float32) * float(rng.uniform(0.9, 1.1)) + rng.normal(0, 4, tpl.shape), 0, 255).astype(np.uint8)
        r = loc.locate(tpl)
        cx_true, cy_true = x0 + t / 2.0, y0 + t / 2.0
        err = None
        if r.get("ok"):
            err = float(np.hypot(r["x"] - cx_true, r["y"] - cy_true))
            if err <= 4.0:
                ok += 1
        results.append({"true": [round(cx_true, 1), round(cy_true, 1)], "s_true": s_true, **r, "err": None if err is None else round(err, 2)})
    print("map:", used, "size:", W, "x", H)
    for r in results:
        print("  ", json.dumps(r, ensure_ascii=False))
    print("selftest passed %d/%d" % (ok, n))
    return 0 if ok >= n else 1



# =======================================================================
# Plan B 第二阶段：面向本作小地图的视觉跟踪（参考 BetterGI 的「地图金字塔 + SIFT 索引 + 模板匹配」与 SilverRing 的特征索引）
#   · FeatureIndex：离线对 Gucia 底图做 SIFT 关键点/描述子（0.5 倍金字塔层，缓存到 cache/vision_sift.npz），
#     运行时对小地图内圈（遮住中央箭头）提 SIFT 做比值检验 + RANSAC 仿射 → 地图像素 / 缩放 / 旋转角，
#     与旋转无关（默认随角色旋转的小地图也能定位），遮挡/图标干扰下靠内点数量兜底；实测中心误差 ~0.3px。
#   · MiniMapTracker：已知当前地图位置时，用 4 块避开箭头/图标的模板小块在缩放后的地图上做局部搜索
#     （上一位置 ± 搜索半径），毫秒级/帧，适合 10Hz 跟随；失锁再交给 FeatureIndex 全局重定位。
#   · 小地图圆心/缩放/小块位置来自实机标定（2240×1400 客户区、小地图固定朝北设置，屏幕 px / Gucia px = 0.85）；
#     分辨率不同按比例缩放（patch/center 以 base_size 为基准）。
#   坐标：Gucia 地图像素 x=lng、y=4096-lat（与 map.webp 6144×4096 对齐，已用内存真值验证）。
# =======================================================================

MAP_HEIGHT = 4096.0
DEFAULT_MINIMAP_CFG = {
    "base_size": (2240, 1400),
    "center": (220.0, 166.6),      # 小地图圆心（= 玩家所在点）
    "map_scale": 0.85,             # 屏幕 px / Gucia 地图 px（2240×1400 实测）
    "patches": [(-41.0, 11.4, 40), (33.0, 35.4, 40), (-15.0, 48.0, 34), (44.0, -6.0, 30)],
    "arrow_r": 28,
}


def map_to_gucia(x, y):
    """Gucia 底图像素 → (lng, lat)（Leaflet CRS.Simple + bounds [[0,0],[4096,6144]]：lng=x，lat=4096-y）。"""
    return round(float(x), 2), round(MAP_HEIGHT - float(y), 2)


def gucia_to_map(lng, lat):
    return float(lng), MAP_HEIGHT - float(lat)


def _arrow_mask(frame_bgr, center, r=28):
    """在圆心附近提取玩家箭头（高亮米金色连通块）的 0/255 掩码；没有箭头露出来时返回 None。"""
    cv2, np = _cv()
    cx, cy = int(round(center[0])), int(round(center[1]))
    x0, y0 = cx - r, cy - r
    if x0 < 0 or y0 < 0 or y0 + 2 * r > frame_bgr.shape[0] or x0 + 2 * r > frame_bgr.shape[1]:
        return None
    crop = frame_bgr[y0:y0 + 2 * r, x0:x0 + 2 * r]
    b = crop[:, :, 0].astype(np.int16)
    g = crop[:, :, 1].astype(np.int16)
    rr = crop[:, :, 2].astype(np.int16)
    mask = ((rr > 225) & (g > 210) & (b > 150) & ((rr - b) > 25) & ((rr - b) < 95)
            & (np.abs(rr - g) < 28)).astype(np.uint8)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(mask, 8)
    best = None
    for i in range(1, n):
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < 50 or area > 1200:
            continue
        dx = cent[i][0] - r
        dy = cent[i][1] - r
        d = (dx * dx + dy * dy) ** 0.5
        if d <= 16:
            # 箭头典型面积 ~170px、质心距圆心约 4px：按面积偏差 + 距离挑最像的连通块
            cost = abs(area - 170) + 12.0 * d
            if best is None or cost < best[0]:
                best = (cost, i)
    if best is None:
        return None
    return ((lab == best[1]).astype(np.uint8) * 255)


_ARROW_TPL_CACHE = {}


def _arrow_train(template, r):
    """箭头模板的粗角度（每 3°）旋转位图训练集（质心对齐到圆心），按模板内容缓存；每帧只需一次向量化 IoU。"""
    cv2, np = _cv()
    key = (int(r), template.shape, hash(template.tobytes()))
    hit = _ARROW_TPL_CACHE.get(key)
    if hit is not None:
        return hit
    arrs, angs = [], []
    for a in range(0, 360, 3):
        Mr = cv2.getRotationMatrix2D((r, r), -float(a), 1.0)
        t = cv2.warpAffine(template, Mr, (2 * r, 2 * r), flags=cv2.INTER_LINEAR) > 127
        ty, tx = np.where(t)
        if len(tx) == 0:
            continue
        dx = int(round(r - float(tx.mean())))
        dy = int(round(r - float(ty.mean())))
        b = np.zeros((2 * r, 2 * r), bool)
        b[np.clip(ty + dy, 0, 2 * r - 1), np.clip(tx + dx, 0, 2 * r - 1)] = True
        arrs.append(b)
        angs.append(float(a))
    val = (np.stack(arrs, 0) if arrs else None, np.array(angs, np.float32))
    if len(_ARROW_TPL_CACHE) > 12:
        _ARROW_TPL_CACHE.clear()
    _ARROW_TPL_CACHE[key] = val
    return val


def arrow_match(frame_bgr, center, r=28, template=None, min_score=0.55):
    """返回 (角度, IoU 分数)；template=None 时只返回箭头掩码。
    用「质心对齐的旋转模板 IoU」（粗 3° 向量化 + 细 0.5°）定位最佳角度；
    掩码面积与模板差太多、最佳 IoU 低于 min_score，或峰值相对次峰不够突出（战斗特效/其他金色图标形成的假块）
    时返回 None（调用方保持上一朝向）。"""
    cv2, np = _cv()
    m = _arrow_mask(frame_bgr, center, r)
    if m is None:
        return None
    if template is None:
        return m
    mm = m > 0
    m_area = int(mm.sum())
    t_area = int((template > 127).sum())
    if t_area <= 0 or m_area < 0.5 * t_area or m_area > 2.0 * t_area:
        return None
    ys, xs = np.where(mm)
    mcx, mcy = float(xs.mean()), float(ys.mean())
    ma = np.zeros((2 * r, 2 * r), bool)
    dx = int(round(r - mcx))
    dy = int(round(r - mcy))
    ma[np.clip(ys + dy, 0, 2 * r - 1), np.clip(xs + dx, 0, 2 * r - 1)] = True
    T, angs = _arrow_train(template, r)
    if T is None or len(angs) == 0:
        return None
    inter = np.logical_and(T, ma).sum(axis=(1, 2))
    union = np.logical_or(T, ma).sum(axis=(1, 2))
    iou = inter / np.maximum(1, union)
    bi = int(np.argmax(iou))
    best = (float(iou[bi]), float(angs[bi]))
    # 次峰（离最佳方向 ≥45°）如果和主峰差不多高，说明这个色块没有清晰的箭头方向，宁可判为未识别也不输出错方向
    other = iou.copy()
    for _i, _a in enumerate(angs):
        if abs(((_a - best[1] + 180.0) % 360.0) - 180.0) < 45.0:
            other[_i] = -1.0
    second = float(other.max()) if len(other) else 0.0
    if best[0] - second < 0.12:
        return None
    fine = (best[0], best[1])
    for da in np.arange(-3.0, 3.01, 0.5):
        a = (best[1] + float(da)) % 360.0
        Mr = cv2.getRotationMatrix2D((r, r), -a, 1.0)
        t = cv2.warpAffine(template, Mr, (2 * r, 2 * r), flags=cv2.INTER_LINEAR) > 127
        ty2, tx2 = np.where(t)
        if len(tx2) == 0:
            continue
        dx2 = int(round(r - float(tx2.mean())))
        dy2 = int(round(r - float(ty2.mean())))
        b = np.zeros((2 * r, 2 * r), bool)
        b[np.clip(ty2 + dy2, 0, 2 * r - 1), np.clip(tx2 + dx2, 0, 2 * r - 1)] = True
        inter2 = np.logical_and(b, ma).sum()
        union2 = np.logical_or(b, ma).sum()
        sc = float(inter2) / max(1.0, float(union2))
        if sc > fine[0]:
            fine = (sc, a)
    if fine[0] < min_score:
        return None
    return fine[1], fine[0]


def arrow_heading(frame_bgr, center, r=28, template=None, min_score=0.55):
    r2 = arrow_match(frame_bgr, center, r, template=template, min_score=min_score)
    if r2 is None:
        return None
    return r2 if template is None else r2[0]


def make_arrow_template(frame_bgr, center, heading_deg, r=28):
    """已知朝向时，把当前箭头掩码旋成「朝上」的标准模板。"""
    cv2, np = _cv()
    m = _arrow_mask(frame_bgr, center, r)
    if m is None:
        return None
    M = cv2.getRotationMatrix2D((r, r), float(heading_deg), 1.0)
    return cv2.warpAffine(m, M, (2 * r, 2 * r), flags=cv2.INTER_LINEAR)


# 内置的标准箭头模板（朝上，56×56：由实机标定帧按 heading=61.13° 旋正后压缩；纯视觉模式/新 UI 图标变化时
# 无需内存校准即可直接识别朝向；若游戏更新后箭头样式变化，会由 movement 方向自动重建模板）。
_DEFAULT_ARROW_TPL_B64 = (
    "eNpjYBgFowANzNUmT1+4I3n6VnWSpc3t//8uZjL0Hfz//xgZ2mL/A4Ep6fpugPS1k6ytBKTt/3oRErUJvAfr+/+YnTR93RBt/"
    "58bk6RNHaRnJdCLf7xJ0rcIqO0OA8O9//+XkqLNDmRdIgPnuv//f9YyEq9vJ1DbUSDdDKRvEq8tFGSdF5ChC2L4E63vAlD1OjAr//P//9OYiNQmfR6oDxL+HO/+/99JdBQe//9/OpTZBDTimRhx2pL///8tA2U7Hf3//6U5cfqAsdYA51gBLYwnSlvV//9PWOE8lnOQKCEIRL/+/5+J4HIs+P//YwER+ib+/38WRWAqUCMnQW06/xGBCQFh3///TyWobwVQ3zUUEROgvrlSBLQ5//n75H80qpj4zf//NxPQl5XuzBSHJsY3S2+lzWj1NQpGwSigDwAAh6qsLA=="
)
_DEFAULT_TPL_CACHE = {}


def default_arrow_template(r=28):
    """返回内置的标准箭头模板（朝上，尺寸 2r×2r）；按 r 缓存。"""
    cv2, np = _cv()
    r = int(max(10, round(r)))
    hit = _DEFAULT_TPL_CACHE.get(r)
    if hit is not None:
        return hit
    import base64
    import zlib
    raw = zlib.decompress(base64.b64decode(_DEFAULT_ARROW_TPL_B64))
    base = np.frombuffer(raw, dtype=np.uint8).reshape((56, 56))
    if r == 28:
        tpl = base.copy()
    else:
        t = cv2.resize(base, (2 * r, 2 * r), interpolation=cv2.INTER_LINEAR)
        tpl = ((t > 127).astype(np.uint8) * 255)
    _DEFAULT_TPL_CACHE[r] = tpl
    return tpl


class FeatureIndex(object):
    """SIFT 全局定位：Gucia 底图（0.5 倍层）SIFT 索引 ↔ 小地图内圈 SIFT 匹配 + RANSAC 仿射。"""

    def __init__(self, map_gray, kf=0.5, cache_path=None, max_map_kp=30000):
        self.cv2, self.np = _cv()
        self.kf = float(kf)
        self.map_gray = map_gray
        self.cache_path = cache_path
        self.sift = self.cv2.SIFT_create(nfeatures=0, contrastThreshold=0.025, edgeThreshold=15)
        self.kp_pts = None
        self.des = None
        self.map_sig = self._map_signature(map_gray)
        if not self._load_cache():
            self._build(max_map_kp)

    @staticmethod
    def _map_signature(map_gray):
        """底图内容指纹：Gucia 底图更新（新区域/重绘）后，SIFT 缓存自动失效重建。"""
        import hashlib
        try:
            arr = map_gray if getattr(map_gray, "flags", None) is not None else map_gray
            h = hashlib.blake2b(digest_size=8)
            h.update(memoryview(arr))
            return h.digest()
        except Exception:
            return b""

    def _build(self, max_map_kp):
        cv2, np = self.cv2, self.np
        w = max(64, int(round(self.map_gray.shape[1] * self.kf)))
        h = max(64, int(round(self.map_gray.shape[0] * self.kf)))
        small = cv2.resize(self.map_gray, (w, h), interpolation=cv2.INTER_AREA)
        kps, des = self.sift.detectAndCompute(small, None)
        if des is None or len(kps) == 0:
            raise RuntimeError("地图 SIFT 特征为空")
        idx = np.argsort([-k.response for k in kps])[:max_map_kp]
        pts = np.float32([kps[int(i)].pt for i in idx])
        des = des[idx]
        self.kp_pts = pts
        self.des = self._quant_des(des)
        self._save_cache()

    @staticmethod
    def _quant_des(des):
        np = __import__("numpy")
        d = des.astype(np.float32)
        n = np.linalg.norm(d, axis=1, keepdims=True)
        n[n == 0] = 1.0
        d = np.clip(d / n * 64.0, 0, 255)
        return d.astype(np.uint8)

    def _save_cache(self):
        try:
            if not self.cache_path:
                return
            np = self.np
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            tmp = self.cache_path + ".tmp.npz"
            np.savez(tmp, pts=self.kp_pts, des=self.des, kf=np.float64(self.kf),
                     shape=np.array(self.map_gray.shape[:2]),
                     sig=np.frombuffer(self.map_sig, dtype=np.uint8))
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def _load_cache(self):
        try:
            np = self.np
            if not self.cache_path or not os.path.isfile(self.cache_path):
                return False
            d = np.load(self.cache_path)
            if abs(float(d["kf"]) - self.kf) > 1e-6:
                return False
            shp = tuple(int(v) for v in d["shape"])
            if shp != tuple(self.map_gray.shape[:2]):
                return False
            try:
                sig = d["sig"].astype(np.uint8).tobytes()
            except Exception:
                return False
            if self.map_sig and sig != bytes(self.map_sig):
                return False
            self.kp_pts = d["pts"].astype(np.float32)
            self.des = d["des"].astype(np.uint8)
            return True
        except Exception:
            return False

    def locate(self, crop_gray, inner_radius=24, min_inliers=8, near=None, near_radius=300.0):
        """小地图内圈图（正方形，圆心即玩家位置）→ {ok, x, y, scale, rot, inliers}。
        near=(map_x, map_y) 时只和该点附近 near_radius（底图像素）内的地图特征匹配（快，约 20~35ms）；
        near=None 或附近特征太少时用全图 3 万特征匹配。"""
        cv2, np = self.cv2, self.np
        if self.kp_pts is None or self.des is None or crop_gray is None:
            return {"ok": False, "error": "no index"}
        R = crop_gray.shape[0] // 2
        mask = np.zeros((crop_gray.shape[0], crop_gray.shape[1]), np.uint8)
        cv2.circle(mask, (R, R), R - 2, 255, -1)
        if inner_radius:
            cv2.circle(mask, (R, R), int(inner_radius), 0, -1)
        kp2, des2 = self.sift.detectAndCompute(crop_gray, mask)
        if des2 is None or len(kp2) < 6:
            return {"ok": False, "error": "few keypoints"}
        sub = None
        if near is not None:
            nr = float(near_radius) * self.kf
            nx, ny = float(near[0]) * self.kf, float(near[1]) * self.kf
            dd = (self.kp_pts[:, 0] - nx) ** 2 + (self.kp_pts[:, 1] - ny) ** 2
            sub = np.where(dd <= nr * nr)[0]
            if len(sub) < 64:
                sub = None
        d1 = self.des.astype(np.float32) if sub is None else self.des[sub].astype(np.float32)
        d2 = self._quant_des(des2).astype(np.float32)
        bf = cv2.BFMatcher(cv2.NORM_L2)
        knn = bf.knnMatch(d2, d1, k=2)
        good = []
        for pair in knn:
            if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance:
                good.append(pair[0])
        if len(good) < 6:
            return {"ok": False, "error": "few matches", "good": len(good)}
        src = np.float32([kp2[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
        if sub is None:
            dst = np.float32([self.kp_pts[m.trainIdx] for m in good]).reshape(-1, 1, 2)
        else:
            dst = np.float32([self.kp_pts[int(sub[m.trainIdx])] for m in good]).reshape(-1, 1, 2)
        M, inl = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=3.0)
        if M is None or inl is None:
            return {"ok": False, "error": "ransac fail"}
        ninl = int(inl.sum())
        if ninl < min_inliers:
            return {"ok": False, "error": "low inliers", "inliers": ninl, "good": len(good)}
        sc = float((M[0, 0] ** 2 + M[1, 0] ** 2) ** 0.5)
        rot = float(np.degrees(np.arctan2(M[1, 0], M[0, 0])))
        pt = M @ np.array([R, R, 1.0])
        x = float(pt[0]) / self.kf
        y = float(pt[1]) / self.kf
        return {"ok": True, "x": round(x, 2), "y": round(y, 2), "scale": round(sc / self.kf, 4),
                "rot": round(rot, 2), "inliers": ninl, "good": len(good)}


class MiniMapTracker(object):
    """小地图局部跟踪：多块干净模板在缩放后的地图上做局部搜索（毫秒级）；失锁交给 FeatureIndex 全局重定位。"""

    def __init__(self, map_gray, cfg=None):
        self.cv2, self.np = _cv()
        cfg = dict(DEFAULT_MINIMAP_CFG, **(cfg or {}))
        self.cfg = cfg
        self.center = tuple(cfg["center"])
        self.scale = float(cfg["map_scale"])
        self.patches = [tuple(float(v) for v in p) for p in cfg["patches"]]
        self.arrow_r = int(cfg.get("arrow_r") or 28)
        self.map_gray = map_gray
        h, w = map_gray.shape[:2]
        self._map_s = self.cv2.resize(map_gray, (max(8, int(round(w * self.scale))), max(8, int(round(h * self.scale)))),
                                      interpolation=self.cv2.INTER_AREA)
        self.map_px = None
        self.heading = None
        self.arrow_tpl = None
        self.last_score = 0.0

    def for_frame(self, frame_shape):
        base_w = float(self.cfg["base_size"][0])
        return max(0.3, min(3.0, frame_shape[1] / base_w))

    def set_anchor(self, frame_bgr, lng, lat, heading_deg=None, build_arrow=True):
        self.map_px = gucia_to_map(lng, lat)
        self.heading = None if heading_deg is None else float(heading_deg) % 360.0
        if build_arrow and heading_deg is not None:
            k = self.for_frame(frame_bgr.shape)
            c = (self.center[0] * k, self.center[1] * k)
            r = max(14, int(round(self.arrow_r * k)))
            self.arrow_tpl = make_arrow_template(frame_bgr, c, self.heading, r)
        return True

    def update(self, frame_bgr, search_px=16, min_score=0.55, with_heading=True, k=None, center=None):
        cv2, np = self.cv2, self.np
        if self.map_px is None:
            return {"ok": False, "error": "no anchor"}
        gray = _to_gray(frame_bgr) if len(frame_bgr.shape) == 3 else frame_bgr
        if k is None:
            k = self.for_frame(frame_bgr.shape)
        if center is None:
            cx, cy = self.center[0] * k, self.center[1] * k
        else:
            cx, cy = float(center[0]), float(center[1])
        s = self.scale * k
        ms = self._map_s if abs(k - 1.0) < 1e-3 else cv2.resize(
            self.map_gray, (int(round(self.map_gray.shape[1] * s)), int(round(self.map_gray.shape[0] * s))),
            interpolation=cv2.INTER_AREA)
        mh, mw = ms.shape[:2]
        est_s = (self.map_px[0] * s, self.map_px[1] * s)
        sr = max(4, int(round(search_px * k)))
        results = []
        for i, (dx, dy, sz) in enumerate(self.patches):
            sz = max(10, int(round(sz * k)))
            dxk, dyk = dx * k, dy * k
            x0 = int(round(cx + dxk - sz / 2.0))
            y0 = int(round(cy + dyk - sz / 2.0))
            if x0 < 0 or y0 < 0 or x0 + sz > gray.shape[1] or y0 + sz > gray.shape[0]:
                continue
            tpl = gray[y0:y0 + sz, x0:x0 + sz]
            if float(tpl.std()) < 6.0:
                continue
            ex = est_s[0] + dxk
            ey = est_s[1] + dyk
            wx0 = max(0, int(round(ex - sz / 2.0)) - sr)
            wy0 = max(0, int(round(ey - sz / 2.0)) - sr)
            wx1 = min(mw, int(round(ex + sz / 2.0)) + sr + 1)
            wy1 = min(mh, int(round(ey + sz / 2.0)) + sr + 1)
            win = ms[wy0:wy1, wx0:wx1]
            if win.shape[0] <= tpl.shape[0] or win.shape[1] <= tpl.shape[1]:
                continue
            res = cv2.matchTemplate(win, tpl, cv2.TM_CCOEFF_NORMED)
            _, mx, _, loc = cv2.minMaxLoc(res)
            ix, iy = int(loc[0]), int(loc[1])
            # 亚像素峰值：对相关峰做一维抛物线拟合（±0.5px），减少模板匹配整像素量化造成的逐帧台阶抖动
            sdx = sdy = 0.0
            try:
                if 0 < ix < res.shape[1] - 1:
                    lv, cv, rv = float(res[iy, ix - 1]), float(res[iy, ix]), float(res[iy, ix + 1])
                    den = lv - 2.0 * cv + rv
                    if abs(den) > 1e-6:
                        sdx = max(-0.5, min(0.5, 0.5 * (lv - rv) / den))
                if 0 < iy < res.shape[0] - 1:
                    uv, cv, dv = float(res[iy - 1, ix]), float(res[iy, ix]), float(res[iy + 1, ix])
                    den = uv - 2.0 * cv + dv
                    if abs(den) > 1e-6:
                        sdy = max(-0.5, min(0.5, 0.5 * (uv - dv) / den))
            except Exception:
                sdx = sdy = 0.0
            pcx = wx0 + ix + sdx + sz / 2.0
            pcy = wy0 + iy + sdy + sz / 2.0
            px = (pcx - dxk) / s
            py = (pcy - dyk) / s
            results.append((float(mx), px, py))
        good = [r for r in results if r[0] >= min_score]
        if not good:
            return {"ok": False, "error": "no patch matched", "scores": [round(r[0], 2) for r in results]}
        # 多块一致性：四块中若有一块被特效/图标带偏，先按中值剔除离群块，再按相关分数加权（低分块权重更低）
        if len(good) >= 3:
            medx = sorted(r[1] for r in good)[len(good) // 2]
            medy = sorted(r[2] for r in good)[len(good) // 2]
            kept = [r for r in good if float(np.hypot(r[1] - medx, r[2] - medy)) <= 3.5]
            if len(kept) >= 2:
                good = kept
        wsum = 0.0
        sx = sy = 0.0
        for sc, gx, gy in good:
            w = max(0.02, float(sc) - min_score + 0.08) ** 2
            wsum += w
            sx += w * gx
            sy += w * gy
        px = sx / wsum
        py = sy / wsum
        self.map_px = (px, py)
        self.last_score = max(r[0] for r in good)
        hd = None
        if with_heading and self.arrow_tpl is not None:
            r = max(14, int(round(self.arrow_r * k)))
            hd = arrow_heading(frame_bgr, (cx, cy), r, template=self.arrow_tpl)
            if hd is None:
                # 自愈：若当前模板（例如旧的运动校准模板）识别失败，而标准箭头模板能清晰识别，则恢复标准模板
                dt = default_arrow_template(r)
                try:
                    same = (self.arrow_tpl is not None and self.arrow_tpl.shape == dt.shape
                            and bool(np.array_equal(self.arrow_tpl, dt)))
                except Exception:
                    same = False
                if not same:
                    hd2 = arrow_heading(frame_bgr, (cx, cy), r, template=dt, min_score=0.60)
                    if hd2 is not None:
                        self.arrow_tpl = dt
                        hd = hd2
            if hd is not None:
                self.heading = hd
        lng, lat = map_to_gucia(px, py)
        return {"ok": True, "x": round(px, 2), "y": round(py, 2), "lng": lng, "lat": lat,
                "score": round(self.last_score, 3), "heading": None if hd is None else round(hd, 1),
                "patches": len(good)}





# -----------------------------------------------------------------------
# 旋转小地图（游戏默认「随主角方向旋转」）支持：
#   SIFT 全局定位给出小地图相对底图的旋转角 rot（实测转 35° → 34.96°），
#   局部跟踪前把画面绕圆心反向旋转 rot 变回朝北视角，再套用同一套模板小块；失锁/定时用 SIFT 重定位。
# -----------------------------------------------------------------------

def _derotate_frame(frame_bgr, center, rot_deg):
    """绕圆心反向旋转 rot_deg（把旋转小地图转回朝北视角）。"""
    cv2, np = _cv()
    if not rot_deg or abs(rot_deg) < 0.05:
        return frame_bgr
    M = cv2.getRotationMatrix2D((float(center[0]), float(center[1])), -float(rot_deg), 1.0)
    return cv2.warpAffine(frame_bgr, M, (frame_bgr.shape[1], frame_bgr.shape[0]),
                          flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


class HybridVisionTracker(object):
    """面向主流程的视觉定位器封装（Plan B 的对外接口）：
      · relocalize(frame)：SIFT 全局定位 → 位置 / 缩放 / 旋转角 / 置信度；
      · update(frame)：局部模板跟踪（自动按最近一次旋转角去旋），失锁时返回 ok=False 由调用方 relocalize 或回退内存；
      · heading：固定小地图时由箭头模板给出朝向；旋转小地图时给出 map_rot（朝北方向相对屏幕角度）。
    分辨率适配由 cfg 的 base_size 比例 k 处理。"""

    def __init__(self, map_gray, cfg=None, index=None, cache_path=None):
        self.cv2, self.np = _cv()
        self.map_gray = map_gray
        self.cfg = dict(DEFAULT_MINIMAP_CFG, **(cfg or {}))
        self.index = index or FeatureIndex(map_gray, cache_path=cache_path)
        self.tracker = MiniMapTracker(map_gray, self.cfg)
        self.rotation = 0.0          # 小地图相对底图的旋转角（SIFT 测得；固定小地图≈0）
        self.rotating = False
        self.anchor_ok = False
        self.rot_measured = False    # 是否已用 SIFT 测过旋转角（锚点前先用 relocalize 测一次）

    def _center(self, shape):
        k = shape[1] / float(self.cfg["base_size"][0])
        cx = self.cfg["center"][0] * k
        cy = self.cfg["center"][1] * k
        return k, cx, cy

    def _disc_gray(self, frame_bgr, k, cx, cy, radius=88):
        gray = _to_gray(frame_bgr) if len(frame_bgr.shape) == 3 else frame_bgr
        R = int(round(radius * k))
        x0, y0 = int(round(cx - R)), int(round(cy - R))
        return gray[max(0, y0):y0 + 2 * R, max(0, x0):x0 + 2 * R], R

    def relocalize(self, frame_bgr, inner_radius=24, use_prior=True, prior_radius=300.0):
        """全局定位（SIFT）：返回 {ok,x,y,lng,lat,scale,rot,inliers}；成功后自动设置跟踪锚点。
        有跟踪位置时先在附近 300 底图像素内做局部 SIFT 匹配（约 20~35ms），失败再全图匹配。"""
        k, cx, cy = self._center(frame_bgr.shape)
        crop, R = self._disc_gray(frame_bgr, k, cx, cy)
        r = None
        if use_prior and self.tracker.map_px is not None:
            r = self.index.locate(crop, inner_radius=int(round(inner_radius * k)),
                                  near=self.tracker.map_px, near_radius=prior_radius)
            if not r.get("ok"):
                r = None
        if r is None:
            r = self.index.locate(crop, inner_radius=int(round(inner_radius * k)))
        if not r.get("ok"):
            return r
        self.rotation = float(r.get("rot") or 0.0)
        self.rotating = abs(self.rotation) >= 1.5
        self.rot_measured = True
        lng, lat = map_to_gucia(r["x"], r["y"])
        r2 = dict(r, lng=lng, lat=lat, rotating=self.rotating)
        # 建立锚点（不重建箭头模板：朝向由调用方用内存校准后的 heading 另行处理）
        self.tracker.set_anchor(frame_bgr, lng, lat, heading_deg=None, build_arrow=False)
        self.anchor_ok = True
        return r2

    def set_heading_anchor(self, frame_bgr, heading_deg):
        """内存校准读提供当前朝向时建箭头模板（固定/旋转小地图都先转回朝北视角再取箭头）。"""
        k, cx, cy = self._center(frame_bgr.shape)
        fr = _derotate_frame(frame_bgr, (cx, cy), self.rotation) if self.rotating else frame_bgr
        r = max(14, int(round(self.cfg["arrow_r"] * k)))
        self.tracker.arrow_tpl = make_arrow_template(fr, (cx, cy), float(heading_deg), r)
        self.tracker.heading = float(heading_deg) % 360.0

    def update(self, frame_bgr, with_heading=True):
        """局部跟踪（每帧调用，毫秒级）。旋转小地图只需对圆心附近小块去旋（约 2ms）再匹配；
        返回 {ok,x,y,lng,lat,score,rot,heading}（heading 为世界朝向，与内存 rot 同一基准）。
        未用内存建立箭头模板时自动使用内置标准模板（纯视觉模式无需任何内存读取）。"""
        k, cx, cy = self._center(frame_bgr.shape)
        if with_heading:
            rr = max(14, int(round(self.cfg["arrow_r"] * k)))
            tpl = self.tracker.arrow_tpl
            if tpl is None or tpl.shape[:2] != (2 * rr, 2 * rr):
                self.tracker.arrow_tpl = default_arrow_template(rr)
        if self.rotating:
            H = max(24, int(round(78 * k)))
            ix, iy = int(round(cx)), int(round(cy))
            x0, y0 = ix - H, iy - H
            if x0 >= 0 and y0 >= 0 and x0 + 2 * H + 1 <= frame_bgr.shape[1] and y0 + 2 * H + 1 <= frame_bgr.shape[0]:
                crop = frame_bgr[y0:y0 + 2 * H + 1, x0:x0 + 2 * H + 1]
                crop = _derotate_frame(crop, (H, H), self.rotation)
                r = self.tracker.update(crop, with_heading=with_heading, k=k, center=(H, H))
            else:
                fr = _derotate_frame(frame_bgr, (cx, cy), self.rotation)
                r = self.tracker.update(fr, with_heading=with_heading)
        else:
            r = self.tracker.update(frame_bgr, with_heading=with_heading)
        if not r.get("ok"):
            return dict(r, rot=round(self.rotation, 2))
        r["rot"] = round(self.rotation, 2)
        r["rotating"] = self.rotating
        if self.tracker.heading is not None:
            r["heading"] = round(float(self.tracker.heading), 1)
        return r

    def anchor_from_memory(self, frame_bgr, lng, lat, heading_deg=None, with_arrow=True):
        """内存校准锚点：把视觉位置对齐到内存真值（并可选重建箭头模板）。
        旋转小地图时先用最近一次 SIFT 旋转角把画面转回朝北视角，箭头模板之后在去旋帧上按世界朝向匹配；
        未提供朝向/不重建模板时保留已有箭头模板（不能把之前正确的模板清掉）。"""
        k, cx, cy = self._center(frame_bgr.shape)
        fr = _derotate_frame(frame_bgr, (cx, cy), self.rotation) if self.rotating else frame_bgr
        build = bool(with_arrow and heading_deg is not None)
        self.tracker.set_anchor(fr, lng, lat, heading_deg=heading_deg if build else None, build_arrow=build)
        self.anchor_ok = True
        return True

    def calibrate_heading_from_motion(self, frame_bgr, heading_deg):
        """箭头图标样式变化/无模板时，用移动方向（世界朝向）从当前帧重建标准箭头模板；成功返回 True。"""
        k, cx, cy = self._center(frame_bgr.shape)
        r = max(14, int(round(self.cfg["arrow_r"] * k)))
        rot = self.rotation if self.rotating else 0.0
        screen_hd = (float(heading_deg) - float(rot)) % 360.0
        tpl = make_arrow_template(frame_bgr, (cx, cy), screen_hd, r)
        if tpl is None or int((tpl > 127).sum()) < 40:
            return False
        self.tracker.arrow_tpl = tpl
        self.tracker.heading = float(heading_deg) % 360.0
        return True

    def calibrate_heading_from_motion_safe(self, frame_bgr, heading_deg):
        """保守的运动校准：如果当前画面里的箭头本来就能被标准箭头模板识别（图标没有换样式），
        绝不能拿运动方向去覆盖模板——战斗横移 / 击退 / 闪避时运动方向 ≠ 角色面向，
        一次错误校准会把模板转偏，战后朝向会一直错。只有标准模板完全解释不了当前画面（确实换了图标样式）才重建。"""
        k, cx, cy = self._center(frame_bgr.shape)
        r = max(14, int(round(self.cfg["arrow_r"] * k)))
        try:
            if arrow_match(frame_bgr, (cx, cy), r, template=default_arrow_template(r), min_score=0.55) is not None:
                return False
        except Exception:
            return False
        return self.calibrate_heading_from_motion(frame_bgr, heading_deg)

    def reset_heading_template(self):
        """丢弃运行时学习/校准的箭头模板，下一次 update 会恢复内置标准模板（用于长时间失锁恢复后）。"""
        self.tracker.arrow_tpl = None
        self.tracker.heading = None


# -----------------------------------------------------------------------
# 三档「稳妥等级」策略骨架（Plan A+B 融合的统一调度）：
#   L1 极速：内存定位每帧（现状，读内存最多）；视觉关闭
#   L2 均衡：视觉 10Hz 为主；内存校准锚点每 60~120s 随机一次 / 失锁 / 用户点校准；进度走 A 的热探测
#   L3 低风险：视觉为主；内存校准锚点每 300~600s 随机一次；进度走稳妥档（1.2~2.0s）或按需
# -----------------------------------------------------------------------
FUSION_TIERS = {
    "L1": {"vision": False, "anchor_interval": (0.0, 0.0), "relocalize_interval": (0.0, 0.0)},
    "L2": {"vision": True, "anchor_interval": (60.0, 120.0), "relocalize_interval": (20.0, 40.0)},
    "L3": {"vision": True, "anchor_interval": (300.0, 600.0), "relocalize_interval": (60.0, 120.0)},
}


class PositionFuser(object):
    """位置来源调度器（纯逻辑，便于测试；由主流程选视觉/内存、何时做内存校准锚点与 SIFT 重定位）。"""

    def __init__(self, tier="L2", rng=None):
        self.rng = rng or __import__("random")
        self.tier = None
        self.next_anchor = 0.0
        self.next_relocalize = 0.0
        self.vision_lost = False
        self.set_tier(tier, now=0.0)

    def _u(self, rng_pair):
        lo, hi = rng_pair
        if hi <= lo:
            return lo
        return self.rng.uniform(lo, hi)

    def set_tier(self, tier, now=0.0):
        if tier not in FUSION_TIERS:
            tier = "L2"
        self.tier = tier
        cfg = FUSION_TIERS[tier]
        self.next_anchor = now + self._u(cfg["anchor_interval"])
        self.next_relocalize = now + self._u(cfg["relocalize_interval"])
        self.vision_lost = False
        return tier

    def vision_enabled(self):
        return bool(FUSION_TIERS[self.tier]["vision"])

    def anchor_due(self, now, force=False):
        if not self.vision_enabled():
            return True
        return bool(force or now >= self.next_anchor)

    def relocalize_due(self, now, lost=False, force=False):
        if not self.vision_enabled():
            return False
        return bool(force or lost or now >= self.next_relocalize)

    def on_anchor(self, now):
        self.next_anchor = now + self._u(FUSION_TIERS[self.tier]["anchor_interval"])
        self.vision_lost = False

    def on_relocalize(self, now):
        self.next_relocalize = now + self._u(FUSION_TIERS[self.tier]["relocalize_interval"])

    def pick_source(self, vision_ok, force_memory=False):
        """本次位置输出用视觉还是内存：L1 或 视觉失锁/未锚定/强制 → memory。"""
        if not self.vision_enabled() or force_memory:
            return "memory"
        if vision_ok and not self.vision_lost:
            return "vision"
        return "memory"

    def mark_vision_lost(self, on=True):
        self.vision_lost = bool(on)


def main(argv=None):
    ap = argparse.ArgumentParser(description="视觉定位原型（截图 → Gucia 地图像素）")
    ap.add_argument("--selftest", type=int, default=0, help="离线自测次数")
    ap.add_argument("--map", default=None, help="Gucia map.webp 路径")
    ap.add_argument("--hwnd", default=None, help="游戏窗口句柄（十六进制或十进制）")
    ap.add_argument("--rect", default=None, help="客户区内的裁剪矩形 x,y,w,h（小地图区域）")
    ap.add_argument("--scales", default=None, help="逗号分隔的候选比例，如 0.5,0.65,0.8,1.0")
    ap.add_argument("--calib-shot", default=None, help="实机截图路径（验证 SIFT 定位 + 局部跟踪 + 箭头朝向）")
    ap.add_argument("--lng", type=float, default=None)
    ap.add_argument("--lat", type=float, default=None)
    ap.add_argument("--rot", type=float, default=None)
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest(a.selftest, a.map)
    if a.calib_shot:
        if a.lng is None or a.lat is None:
            print("需要 --lng/--lat 真值")
            return 2
        cv2, np = _cv()
        gray, used = load_map_gray(a.map)
        shot = cv2.imdecode(np.fromfile(a.calib_shot, dtype=np.uint8), cv2.IMREAD_COLOR)
        if shot is None:
            print("读不到截图:", a.calib_shot)
            return 2
        sg = cv2.cvtColor(shot, cv2.COLOR_BGR2GRAY)
        k = shot.shape[1] / float(DEFAULT_MINIMAP_CFG["base_size"][0])
        cx, cy = DEFAULT_MINIMAP_CFG["center"][0] * k, DEFAULT_MINIMAP_CFG["center"][1] * k
        R = int(round(64 * k))
        x0, y0 = int(round(cx - R)), int(round(cy - R))
        crop = sg[y0:y0 + 2 * R, x0:x0 + 2 * R]
        tx, ty = gucia_to_map(a.lng, a.lat)
        out = {"truth_px": [round(tx, 2), round(ty, 2)], "frame": [shot.shape[1], shot.shape[0]]}
        import time as _t
        t0 = _t.time()
        fi = FeatureIndex(gray, cache_path=os.path.join(P.CACHE, "vision_sift.npz"))
        r1 = fi.locate(crop, inner_radius=int(round(24 * k)))
        out["sift"] = dict(r1, ms=round((_t.time() - t0) * 1000))
        if r1.get("ok"):
            out["sift"]["err_px"] = round(float(np.hypot(r1["x"] - tx, r1["y"] - ty)), 2)
            out["sift"]["scale_screen_per_map"] = round(1.0 / r1["scale"], 4)
        tr = MiniMapTracker(gray)
        tr.set_anchor(shot, a.lng, a.lat, heading_deg=a.rot, build_arrow=(a.rot is not None))
        t0 = _t.time()
        r2 = tr.update(shot)
        out["tracker"] = dict(r2, ms=round((_t.time() - t0) * 1000, 1))
        if r2.get("ok"):
            out["tracker"]["err_px"] = round(float(np.hypot(r2["x"] - tx, r2["y"] - ty)), 2)
        if a.rot is not None:
            out["rot_truth"] = a.rot
            hd = arrow_heading(shot, (cx, cy), int(round(DEFAULT_MINIMAP_CFG["arrow_r"] * k)), template=tr.arrow_tpl)
            out["heading_est"] = None if hd is None else round(hd, 1)
            if hd is not None:
                d = abs(((hd - a.rot + 180.0) % 360.0) - 180.0)
                out["heading_err"] = round(d, 2)
        print(json.dumps(out, ensure_ascii=False))
        ok = bool(r1.get("ok") and r2.get("ok") and out.get("tracker", {}).get("err_px", 99) <= 4.0
                  and (out.get("heading_err") is None or out.get("heading_err", 99) <= 5.0))
        return 0 if ok else 1
    if a.hwnd and a.rect:
        gray, used = load_map_gray(a.map)
        scales = tuple(float(x) for x in a.scales.split(",")) if a.scales else (0.45, 0.55, 0.65, 0.75, 0.85, 1.0)
        loc = VisionLocator(gray, scales=scales)
        hwnd = int(a.hwnd, 0)
        img = capture_client_bgr(hwnd)
        x, y, w, h = [int(v) for v in a.rect.split(",")]
        crop = img[y:y + h, x:x + w]
        r = loc.locate(crop)
        print(json.dumps({"map": used, "result": r}, ensure_ascii=False))
        return 0 if r.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
