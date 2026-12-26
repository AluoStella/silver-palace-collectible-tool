# -*- coding: utf-8 -*-
"""回退用内存定位（player_track.py）：OpenCV/视觉不可用时回退只读内存定位“玩家位置 / 朝向”Lua 表，并提供 --player-track 子进程入口。
主流程默认使用纯视觉定位（vision_track.py + sync_core._player_vision_loop，不读内存坐标）；本模块分两级：
  A. 运行时模块树直达（v9，毫秒级，首选且实机验证）：从全局表 _SP → ModuleManager → CurrentModule → SubModules
     → RoleManager → SubSystems → CharacterOperatorSystem 拿到
       · CachedCharacterLocation(x, y, z)   —— 角色实时位置（与锁定表 LastPrecisePlayerPosX/Y 逐帧一致）；
       · CachedCharacterRotation(yaw, pitch, roll) —— 真实角色朝向（UE 度；x=cos(yaw), y=sin(yaw)）；
       · CachedCharacterDirection(x, y, z)   —— 朝向单位向量（校验用）。
     屏幕朝向（顺时针、正上方 0°）= (90 + yaw) mod 360（实机 M 地图箭头角度验证）；角色转身（即使原地不动）箭头实时跟随。
  B. GC 链兜底（模块树不可用/结构变化时）：
  1. 用 cache/live_addrs.json 里的 lua_hint（lua_State / g_off / allgc_off）读 global_State 的 GC 对象链；
  2. 遍历一次 GC 对象，收集“含两个世界坐标数字字段”的小表（候选表）；
     为了快：扫描阶段不解析字符串键（字符串键只在表通过数值范围初筛后才解码，按 TString 指针缓存）；
  3. 连续采样候选表的字段槽位，找出随角色移动而明显变化的表（静态配置 / 计时器 / 任务点不会持续平滑移动）；
     需要至少两次连续移动或一次明显位移才锁定，避免被微小抖动误导；
  4. 记住该表 x / y 字段的槽位地址（以及同表 / 父表 / 兄弟表里的 yaw 类字段），之后每次只读 2~3 个 8 字节值；
     若此时模块树直达可用且坐标一致，则用其中的真实 yaw 槽位；
  5. 世界坐标 → Gucia 地图像素用已知拟合变换（90 度旋转 + 0.0256 px/cm）；
  6. 朝向优先用真实 yaw 字段（cached 校准模型 rot=90+yaw，持续复核），否则按移动方向估算。
找不到时把候选与采样信息写到 cache/player_debug.txt，便于排查。
"""
import ctypes
import json
import math
import os
import random
import re
import struct
import sys
import threading
import time

import paths as P
import rediscover as R
import quick_export as Q
import lua_locate as L

MAP_W, MAP_H = 6144, 4096
# 世界坐标范围与换算（2026-12-23 实机用游戏内 M 地图标定，旧版把 lng/lat 写反已修正）：
#   lng = 0.0256*X + 1e-6*Y + 618.021；lat = 2e-6*X - 0.025601*Y + 3978.679
#   148 个迷失包裹点位拟合（残差中位 0.375px）+ 实机在城内 5 个位置用 M 地图截图与 map.webp 模板匹配核对（误差 ≤4px）。
#   像素空间：lng（横）∈[0,6144]、lat（纵，向上增大）∈[0,4096]；Gucia 点位 pos=[lat,lng]，lat∈[603,3815]、lng∈[1468,5786]。
# 由地图图像边界反推世界范围（再留余量）：lng∈[0,6144] → X∈[-24141, 215859]；lat∈[0,4096] → Y∈[-4583, 155411]。
# 只靠整个地图反变换会把大量小数字（计时器/索引等）误判成坐标（世界原点像素也在图内），
# 所以再要求：坐标量级 max(|X|,|Y|) >= 5000cm（原点 50m 内全图仅 1 个点位）、不能为 0、不能两个都是整数。
XR = (-30000.0, 220000.0)
YR = (-15000.0, 162000.0)
PIX_XMIN, PIX_YMIN = 1100.0, 240.0
MAG_MIN = 5000.0
ABS_MAX = 400000.0
YAW_RE = re.compile(r"(yaw|heading|facing|facedir|faceyaw|facerot|playerface|rot|angle|dir|forward|fwd|turn|orient|quat|euler|azimuth)", re.I)
# 名字明显是计时/计数/金钱等的字段不参与「未命名朝向字段」的自动校准（避免把 TickTime/HouseSumMoney 当成朝向）
_NON_YAW_RE = re.compile(r"(time|tick|duration|delay|interval|frame|fps|count|index|handle|serial|stamp|money|income|price|cost|speed|health|level)", re.I)
X_RE = re.compile(r"^(x|posx|locx|px)$", re.I)
Y_RE = re.compile(r"^(y|posy|locy|py)$", re.I)
Z_RE = re.compile(r"^(z|posz|locz|pz|height)$", re.I)
# 本游戏角色位置表的字段名：PlayerPosX / PlayerPosY / LastPrecisePlayerPosX / LastPrecisePlayerPosY / LastUpdatePlayerPosY
# （旧 X_RE/Y_RE 只认 x/posx 这种短名，PlayerPosX 不匹配，曾导致把浮点的 TickTime 误选成 Y → 定位不准）
# 位置字段名：只认玩家/角色位置（PlayerPosX、LastPrecisePlayerPosX…）或最朴素的 pos/loc/x/y；
# GridPosX/GridPosY（流式区块格坐标）、CameraPosX、SpeakerPosX 等不是角色世界坐标，必须排除
POS_X_RE = re.compile(
    r"^(?:x|px|pos[_ ]?x|position[_ ]?x|loc[_ ]?x|location[_ ]?x|coord(?:inate)?[_ ]?x|"
    r"(?:.*(?:player|role|character|hero|avatar)[_ ]?pos(?:ition)?)[_ ]?x)$", re.I)
POS_Y_RE = re.compile(
    r"^(?:y|py|pos[_ ]?y|position[_ ]?y|loc[_ ]?y|location[_ ]?y|coord(?:inate)?[_ ]?y|"
    r"(?:.*(?:player|role|character|hero|avatar)[_ ]?pos(?:ition)?)[_ ]?y)$", re.I)
# 这些字段名即使数值小也不可能是朝向（格坐标 / 流式状态 / 距离等）
_NON_YAW_NAME_RE = re.compile(
    r"(grid|posx|posy|position|stream|speaker|scenario|dist|dissq|instance|handle|serial)", re.I)

# 本游戏（UnLua）RoleManager 子模块读取角色位置 / 朝向的方法名（仅诊断时用来定位模块表）
ROLE_METHODS = ("GetCharacterLocation", "GetCurrentCharacterFeetLocation", "GetCharacterRotation",
                "GetCharacterDirection", "GetCameraLocationRotation")

_DEBUG = os.path.join(P.CACHE, "player_debug.txt")
_HINT = os.path.join(P.CACHE, "player_hint.json")


def world_to_map(X, Y):
    """游戏世界坐标（cm）→ Gucia Library 地图像素 (lng, lat)。
    2026-12-23 实机标定（游戏内 M 地图截图与 map.webp 模板匹配 5 点误差 ≤4px；与迷失包裹拟合一致）：
      lng = 0.0256*X + 1e-6*Y + 618.021
      lat = 2e-6*X - 0.025601*Y + 3978.679
    旧版把两式结果 lng/lat 写反了（地图上蓝点偏到海面/与游戏内地图不一致），已修正。"""
    lng = 0.0256 * X + 1e-6 * Y + 618.021
    lat = 2e-6 * X - 0.025601 * Y + 3978.679
    return lng, lat


def in_map(lng, lat, margin=120.0):
    return -margin <= lng <= MAP_W + margin and -margin <= lat <= MAP_H + margin


def _u64(b, o):
    return struct.unpack_from("<Q", b, o)[0]


def _i64(v):
    return struct.unpack("<q", struct.pack("<Q", v))[0]


def _f64(v):
    return struct.unpack("<d", struct.pack("<Q", v))[0]


def _num(tt, v):
    if tt == 0x03:
        return float(_i64(v))
    if tt == 0x13:
        return _f64(v)
    return None


def _dbg_path():
    return _DEBUG


def _dbg_write(text):
    try:
        os.makedirs(os.path.dirname(_DEBUG), exist_ok=True)
        lines = text.rstrip("\n").splitlines()
        cur = ""
        try:
            if os.path.exists(_DEBUG) and os.path.getsize(_DEBUG) < 240000:
                cur = open(_DEBUG, encoding="utf-8", errors="replace").read()
        except Exception:
            cur = ""
        out = cur + ("\n" if cur and not cur.endswith("\n") else "") + "\n".join(lines) + "\n"
        if len(out) > 300000:
            out = out[-280000:]
        with open(_DEBUG, "w", encoding="utf-8", newline="\n") as f:
            f.write(out)
    except Exception:
        pass


class RawReader(object):
    """小槽位直读（16 字节），供高频轮询使用，不走页缓存。"""

    def __init__(self, k):
        self._k = k
        self._buf = ctypes.create_string_buffer(16)

    def read16(self, addr):
        try:
            got = ctypes.c_size_t(0)
            ok = self._k.ReadProcessMemory(ctypes.c_void_p(R.H), ctypes.c_void_p(int(addr)),
                                           self._buf, 16, ctypes.byref(got))
            if got.value < 16:
                return None
            return self._buf.raw[:16]
        except Exception:
            return None


def _slot_read(rd, slot, tt_expected, raw16=None):
    """读取字段槽位，校验类型并返回浮点值；失败/类型变化返回 None。"""
    if raw16 is not None:
        b = raw16(slot)
    elif hasattr(rd, "_raw"):
        try:
            b = rd._raw(int(slot), 16)
        except Exception:
            b = None
    else:
        try:
            b = rd.read(int(slot), 16)
        except Exception:
            b = None
    if not b or len(b) < 16:
        return None
    tt = b[8]
    if tt != tt_expected:
        return None
    return _num(tt, _u64(b, 0))


_UQ_FROM = struct.Struct("<q").unpack_from
_UD_FROM = struct.Struct("<d").unpack_from
_U32_FROM = struct.Struct("<I").unpack_from


def _raw_fields(rd, tptr, max_ls=8, head=None):
    """快速读取小表的数值字段（不解析字符串键）与子表引用。
    fields: [(ktt, kval, vtt, slot_addr, value)]；字符串键只保留指针 kval，等表通过初筛后再解码。
    head: 调用方已从当前页缓存取到的表头 56 字节（GC 链遍历时省一次 rd.read）。"""
    if head is None:
        th = L._table_head(rd, tptr)
        if not th:
            return None
        ls, head = th
    else:
        if len(head) < 56 or head[8] != 5:
            return None
        ls = head[11]
        if ls > max_ls:
            return None
    alimit = _U32_FROM(head, 12)[0]
    array = _u64(head, 16)
    node = _u64(head, 24)
    if ls == 0 and not alimit and not array:
        return [], []   # 空表（无哈希槽也无数组）：GC 堆里约四分之一是空表，直接跳过
    fields = []
    refs = []
    n = 1 << ls
    if n and node and 0x10000 < node < L._LIMIT:
        try:
            nb = rd.read(node, n * 24)
        except Exception:
            nb = b""
        if len(nb) < n * 24:
            return None
        for o in range(0, n * 24, 24):
            vtt = nb[o + 8]
            if vtt == 0x03:
                ktt = nb[o + 9]
                if ktt != 0x00 and ktt != 0x0B:
                    fields.append((ktt, _u64(nb, o + 16), 0x03, node + o, float(_UQ_FROM(nb, o)[0])))
            elif vtt == 0x13:
                ktt = nb[o + 9]
                if ktt != 0x00 and ktt != 0x0B:
                    fields.append((ktt, _u64(nb, o + 16), 0x13, node + o, _UD_FROM(nb, o)[0]))
            elif vtt == 0x05 or vtt == 0x45:
                refs.append(_u64(nb, o))
    if alimit and array and 0x10000 < array < L._LIMIT:
        cnt = min(int(alimit), 12)
        try:
            ab = rd.read(array, cnt * 16)
        except Exception:
            ab = b""
        for j in range(len(ab) >> 4):
            tt = ab[j * 16 + 8]
            if tt == 0x03:
                fields.append((0x03, j + 1, tt, array + j * 16, float(_UQ_FROM(ab, j * 16)[0])))
            elif tt == 0x13:
                fields.append((0x03, j + 1, tt, array + j * 16, _UD_FROM(ab, j * 16)[0]))
            elif tt == 0x05 or tt == 0x45:
                refs.append(_u64(ab, j * 16))
    return fields, refs


def _key_text(rd, ktt, kval):
    """把原始键（字符串指针 / 整数）解码成字符串；仅在已初筛的表上调用。"""
    if ktt == 0x44 or ktt == 0x54:
        kb = L._read_tstring_bytes(rd, kval)
        return kb.decode("utf-8", "ignore") if kb is not None else ""
    if ktt == 0x03:
        return str(_i64(kval))
    if ktt == 0x13:
        return "%.6g" % _f64(kval)
    return ""


def _key_text_fast(rd, ktt, kval, cache, max_len=64):
    """带缓存的键解码（GC 扫描里几十万张表共用同一批 Lua 驻留字符串，按 TString 指针缓存即可大幅提速）；
    字符串一次读 24+64 字节（短字符串直接取，长字符串再按需完整读）。"""
    if ktt == 0x44 or ktt == 0x54:
        txt = cache.get(kval)
        if txt is not None:
            return txt
        txt = ""
        try:
            hb = rd.read(kval, 24 + max_len)
            if len(hb) >= 24:
                kt = hb[8]
                if kt == 0x04:
                    ln = hb[11]
                elif kt == 0x14:
                    ln = _u64(hb, 16)
                else:
                    ln = -1
                if 0 < ln <= max_len and 24 + ln <= len(hb):
                    txt = hb[24:24 + ln].decode("utf-8", "ignore")
                elif ln > max_len:
                    kb = L._read_tstring_bytes(rd, kval)
                    if kb is not None:
                        txt = kb[:max_len].decode("utf-8", "ignore")
        except Exception:
            txt = ""
        cache[kval] = txt
        return txt
    if ktt == 0x03:
        return str(_i64(kval))
    if ktt == 0x13:
        return "%.6g" % _f64(kval)
    return ""


def _decode_fields(rd, raw_fields, key_cache=None):
    """[(ktt, kval, vtt, slot, val)] → [(key_str, vtt, slot, val)]。"""
    out = []
    if key_cache is None:
        for ktt, kval, vtt, slot, val in raw_fields:
            out.append((_key_text(rd, ktt, kval), vtt, slot, val))
        return out
    for ktt, kval, vtt, slot, val in raw_fields:
        out.append((_key_text_fast(rd, ktt, kval, key_cache), vtt, slot, val))
    return out


def _read_table_numeric(rd, tptr, max_ls=7):
    """读取小表的数值字段 [(key, tt, slot_addr, value)] 与子表引用 [addr]（解码键）。"""
    res = _raw_fields(rd, tptr, max_ls=max_ls)
    if res is None:
        return None
    raw, refs = res
    return _decode_fields(rd, raw), refs


def _field_by_key(fields, pattern):
    idx = []
    for i, f in enumerate(fields):
        if pattern.match(f[0] or ""):
            idx.append(i)
    return idx


def _map_pair(x, y, tx=None, ty=None, allow_int_int=False, named=False):
    """(x 作为世界 X, y 作为世界 Y) 是否是可信的玩家坐标并落在地图有内容的区域；是则返回 (gx, gy)。
    named=True：调用方已确认这两个字段是显式的、同前缀成对的角色位置字段（如 PlayerPosX/PlayerPosY、
    LastPrecisePlayerPosX/LastPrecisePlayerPosY）：允许两者都是整数，也允许数值较小（角色靠近世界原点时
    坐标可能只有几百~几千厘米，以前会把这种真实坐标过滤掉）。其余情况仍按数值范围严格初筛。"""
    if x is None or y is None:
        return None
    if abs(x) > ABS_MAX or abs(y) > ABS_MAX:
        return None
    if not (XR[0] <= x <= XR[1] and YR[0] <= y <= YR[1]):
        return None
    if max(abs(x), abs(y)) < (50.0 if named else MAG_MIN) or x == 0.0 or y == 0.0:
        return None
    if not named:
        if (not allow_int_int) and x == int(x) and y == int(y):
            return None  # 两个都是整数（计数/ID/次数 等）不像角色坐标
        if (not allow_int_int) and tx == 0x03 and ty == 0x03:
            return None
    gx, gy = world_to_map(x, y)
    if not (PIX_XMIN <= gx <= MAP_W + 20.0 and PIX_YMIN <= gy <= MAP_H + 20.0):
        return None
    return gx, gy


def _compact_key(k):
    return (k or "").lower().replace("_", "").replace(" ", "")


_POS_KEY_INFO = {}


def _pos_key_info(k):
    """位置字段名分类缓存：返回 (is_x, is_y, stem, tier)。
    GC 扫描约 13 万张含数字对的小表、每张 4~8 个字段都要查 POS_X_RE/POS_Y_RE，按小写键名缓存后只剩字典查找。"""
    low = (k or "").lower()
    info = _POS_KEY_INFO.get(low)
    if info is not None:
        return info
    is_x = bool(low) and POS_X_RE.match(low) is not None
    is_y = bool(low) and POS_Y_RE.match(low) is not None
    stem = low[:-1] if (is_x or is_y) else ""
    tier = 0
    if is_x or is_y:
        cx = _compact_key(stem)
        if "playerpos" in cx or ("player" in cx and ("pos" in cx or "loc" in cx)):
            tier = 3
        elif any(w in cx for w in ("rolepos", "characterpos", "charpos", "heropos", "avatarpos")):
            tier = 3
        elif cx in ("pos", "position", "loc", "location", "coord", "coordinate"):
            tier = 2
        else:
            tier = 1
    info = (is_x, is_y, stem, tier)
    if len(_POS_KEY_INFO) > 200000:
        _POS_KEY_INFO.clear()
    _POS_KEY_INFO[low] = info
    return info


def _pos_tier(kx, ky):
    """位置字段成对的“可信等级”：
    3 = 显式玩家/角色位置（PlayerPosX/PlayerPosY、LastPrecisePlayerPosX/Y 等）
    2 = 通用 pos/position/loc/coord（如物件表的 PosX/PosY）
    1 = x/y 或 px/py
    0 = 不是位置字段成对（GridPosX/GridPosY 等非角色坐标在这里直接为 0）"""
    ix, _iyx, sx, tier = _pos_key_info(kx)
    _ix2, iy, sy, _t2 = _pos_key_info(ky)
    if not (ix and iy and sx == sy):
        return 0
    return tier


def _is_pos_named_pair(fx, fy):
    """两个字段是否是显式的位置字段同前缀成对（PlayerPosX/PlayerPosY、LastPrecisePlayerPosX/Y、PosX/PosY 等）。"""
    try:
        kx = (fx[0] if isinstance(fx, (tuple, list)) else str(fx or ""))
        ky = (fy[0] if isinstance(fy, (tuple, list)) else str(fy or ""))
    except Exception:
        return False
    return _pos_tier(kx, ky) > 0


def _has_map_pair(pairs):
    """pairs: [(val, tt)]；只按数值快速判断是否存在一对可信的世界坐标（任一方向）。
    显式整数坐标（如 PlayerPosX/PlayerPosY 均为整数）也放行初筛（要求量级 >= 50cm，避免计数/ID 泛滥），
    由后续解码字段名后的 _pick_xy 再严格判断。
    为速度先按世界坐标范围预筛 X/Y 候选（GC 扫描约 50 万张含数字的表，O(n²) 全配对调 _map_pair 曾占 40% 时间）；
    判定语义与 _map_pair 的三段规则完全一致：
      · 两字段都是整型(tt=0x03)：max(|a|,|b|) >= 50cm 且落点在地图内（命名位置字段对，由 _pick_xy 把关）；
      · 其余：max >= 5000cm、不能两个值都是整数、落点在地图内。"""
    n = len(pairs)
    if n < 2:
        return False
    xr0, xr1 = XR
    yr0, yr1 = YR
    xs = []
    ys = []
    for i in range(n):
        v, tt = pairs[i]
        if v != v or v == 0.0 or v > ABS_MAX or v < -ABS_MAX:
            continue
        if xr0 <= v <= xr1:
            xs.append((i, v, tt))
        if yr0 <= v <= yr1:
            ys.append((i, v, tt))
    if not xs or not ys:
        return False
    for i, a, ta in xs:
        ai_int = (a == int(a))
        for j, b, tb in ys:
            if i == j:
                continue
            m = a if a >= 0 else -a
            ab = b if b >= 0 else -b
            mx = m if m >= ab else ab
            if ta == 0x03 and tb == 0x03:
                if mx < 50.0:
                    continue
            else:
                if mx < MAG_MIN:
                    continue
                if ai_int and b == int(b):
                    continue
            lng = 0.0256 * a + 1e-6 * b + 618.021
            if lng < PIX_XMIN or lng > MAP_W + 20.0:
                continue
            lat = 2e-6 * a - 0.025601 * b + 3978.679
            if lat < PIX_YMIN or lat > MAP_H + 20.0:
                continue
            return True
    return False


def _iter_objects(rd, head, stop_event=None, max_steps=4000000):
    """沿 GC 链产出 (cur, tt, buf, off)；只读对象头，供方法名检索等一次性任务使用。"""
    pages = getattr(rd, "_pages", None)
    raw = getattr(rd, "_raw", None)
    page_sz = getattr(rd, "PAGE", 0)
    max_pages = getattr(rd, "MAX_PAGES", 0)
    unpack_next = struct.Struct("<Q").unpack_from
    cur = head
    seen = set()
    steps = 0
    while cur and steps < max_steps:
        if stop_event is not None and stop_event.is_set():
            break
        if cur in seen:
            break
        seen.add(cur)
        if (cur & 7) or not (0x10000 < cur < L._LIMIT):
            break
        buf = None
        off = 0
        nxt = None
        if pages is not None and raw is not None:
            pg = cur & ~(page_sz - 1)
            off = cur - pg
            buf = pages.get(pg)
            if buf is None:
                buf = raw(pg, page_sz)
                if len(pages) >= max_pages:
                    pages.clear()
                pages[pg] = buf
            if off + 16 <= len(buf):
                nxt = unpack_next(buf, off)[0]
                tt = buf[off + 8] & 0x7F
            else:
                tt = -1
        else:
            tt = -1
        if nxt is None:
            hd = rd.read(cur, 16)
            if len(hd) < 16:
                break
            nxt = unpack_next(hd, 0)[0]
            tt = hd[8] & 0x7F
            buf = None
        yield cur, tt, buf, off
        cur = nxt
        steps += 1


def find_role_tables(rd, head, stop_event=None, max_hits=12):
    """按本游戏 RoleManager 的方法名（GetCharacterLocation / GetCharacterRotation 等）定位模块表与元表。
    返回 [{"table": ptr, "meta": ptr, "methods": [...]}]；找不到返回 []。"""
    want = {m.encode("ascii"): m for m in ROLE_METHODS}
    lens = set(len(k) for k in want)
    str_addrs = {}
    for cur, tt, buf, off in _iter_objects(rd, head, stop_event):
        if tt not in (0x04, 0x14):
            continue
        ln = None
        if buf is not None and off + 24 <= len(buf):
            ln = buf[off + 11] if tt == 0x04 else _u64(buf, off + 16)
        if ln is None:
            hd = rd.read(cur, 24)
            if len(hd) < 24:
                continue
            ln = hd[11] if tt == 0x04 else _u64(hd, 16)
        if ln not in lens:
            continue
        try:
            sb = rd.read(cur + 24, ln)
        except Exception:
            continue
        if len(sb) == ln and sb in want:
            str_addrs[cur] = want[sb]
    if not str_addrs:
        return []
    hits = []
    seen = set()
    for cur, tt, buf, off in _iter_objects(rd, head, stop_event):
        if tt != 5 or cur in seen:
            continue
        try:
            hd = rd.read(cur, 56)
        except Exception:
            continue
        if len(hd) < 56 or hd[8] != 5 or hd[11] > 8:
            continue
        ls = hd[11]
        node = _u64(hd, 24)
        meta = _u64(hd, 40)
        matched = []
        n = 1 << ls
        if n and node and 0x10000 < node < L._LIMIT:
            try:
                nb = rd.read(node, n * 24)
            except Exception:
                nb = b""
            for i in range(min(n, len(nb) // 24)):
                o = i * 24
                if nb[o + 9] in (0x44, 0x54):
                    kval = _u64(nb, o + 16)
                    if kval in str_addrs:
                        matched.append(str_addrs[kval])
        if meta and 0x10000 < meta < L._LIMIT:
            try:
                mh = rd.read(meta, 56)
            except Exception:
                mh = b""
            if len(mh) >= 56 and mh[8] == 5 and mh[11] <= 8:
                mnode = _u64(mh, 24)
                mn = 1 << mh[11]
                if mn and mnode and 0x10000 < mnode < L._LIMIT:
                    try:
                        mnb = rd.read(mnode, mn * 24)
                    except Exception:
                        mnb = b""
                    for i in range(min(mn, len(mnb) // 24)):
                        o = i * 24
                        if mnb[o + 9] in (0x44, 0x54):
                            kval = _u64(mnb, o + 16)
                            if kval in str_addrs:
                                matched.append(str_addrs[kval])
        if matched:
            seen.add(cur)
            hits.append({"table": cur, "meta": meta if (meta and 0x10000 < meta < L._LIMIT) else 0,
                         "methods": sorted(set(matched))})
            if len(hits) >= max_hits:
                break
    return hits


def _pick_xy(fields, want_unnamed=True):
    """从数值字段里选出 (世界 X 字段, 世界 Y 字段) 的下标；优先按显式字段名成对选择，其次数组 1/2，再其次按范围配对。
    本游戏位置表用 PlayerPosX / PlayerPosY（整数厘米）、LastPrecisePlayerPosX / LastPrecisePlayerPosY（浮点精确值）：
      · 同前缀的 X/Y 成对使用并允许都是整数（真实坐标，不是计数）；「LastUpdate…」这类旧值副本降级；
      · 精确字段（Precise）与主字段都在且相差不超过 30m 时用精确字段（更平滑），相差过大以主字段为准；
      · 其余情况都要求两个值落在世界坐标范围内、且按地图公式落在地图内（避免计时器/动画小数字被当成坐标）。
    want_unnamed=False：只找命名字段对（GC 扫描里未命名数值对只用于 weak 诊断，weak 收满 12 个后不必再算）。"""
    def _valid(i, j, allow_int_int=False, named=False):
        va, vb = fields[i][3], fields[j][3]
        ta, tb = fields[i][1], fields[j][1]
        if _map_pair(va, vb, ta, tb, allow_int_int=allow_int_int, named=named) is not None:
            return i, j
        if _map_pair(vb, va, tb, ta, allow_int_int=allow_int_int, named=named) is not None:
            return j, i
        return None

    xs = []
    ys = []
    infos = []
    for i, f in enumerate(fields):
        inf = _pos_key_info(f[0])
        infos.append(inf)
        if inf[0]:
            xs.append(i)
        if inf[1]:
            ys.append(i)
    named_pairs = []
    for i in xs:
        fx = fields[i]
        sx = infos[i][2]
        tx = infos[i][3]
        for j in ys:
            if i == j:
                continue
            if infos[j][2] != sx:
                continue
            tier = tx
            if tier <= 0:
                continue
            got = _valid(i, j, allow_int_int=True, named=True)
            if got:
                named_pairs.append((_compact_key(sx), got, tier))
    if named_pairs:
        def _rank(item):
            stem, _got, tier = item
            s = float(tier) * 10.0
            if "precise" in stem:
                s += 2.0
            if stem == "playerpos":
                s += 1.0
            if "lastupdate" in stem:
                s -= 3.0
            return -s
        named_pairs.sort(key=_rank)
        stem, (i, j), tier = named_pairs[0]
        if "precise" in stem:
            mains = [p for p in named_pairs if p[0] == "playerpos"]
            if mains:
                mi, mj = mains[0][1]
                if abs(fields[mi][3] - fields[i][3]) > 3000.0 or abs(fields[mj][3] - fields[j][3]) > 3000.0:
                    i, j = mi, mj
        # 主字段 / 精确字段的值域再兜底校验（_valid 已校验范围与地图落点）
        return i, j, True

    # 前缀不同但都明确是「玩家位置」的字段兜底（如 PlayerPosX + LastUpdatePlayerPosY / LastPrecisePlayerPosY）
    xs2 = [i for i in xs if "playerpos" in (fields[i][0] or "").lower()]
    ys2 = [j for j in ys if "playerpos" in (fields[j][0] or "").lower()]
    if xs2 and ys2:
        best2 = None
        for i in xs2:
            for j in ys2:
                got = _valid(i, j, allow_int_int=True, named=True)
                if not got:
                    continue
                kx, ky = fields[i][0].lower(), fields[j][0].lower()
                sc = 0.0
                if "precise" in kx and "precise" in ky:
                    sc += 3.0
                if "lastupdate" in kx or "lastupdate" in ky:
                    sc -= 3.0
                if best2 is None or sc > best2[0]:
                    best2 = (sc, got)
        if best2 is not None:
            return best2[1][0], best2[1][1], True

    # 兼容通用名：x / y、posx / posy 等不成同前缀时取第一对有效
    plain_x = _field_by_key(fields, X_RE)
    plain_y = _field_by_key(fields, Y_RE)
    if plain_x and plain_y:
        got = _valid(plain_x[0], plain_y[0])
        if got:
            return got[0], got[1], True
    if not want_unnamed:
        return None
    by_int = {f[0]: i for i, f in enumerate(fields) if (f[0] or "").isdigit()}
    if "1" in by_int and "2" in by_int:
        got = _valid(by_int["1"], by_int["2"])
        if got:
            return got[0], got[1], False
    for i in range(len(fields)):
        for j in range(len(fields)):
            if i == j:
                continue
            got = _valid(i, j)
            if got:
                return got[0], got[1], False
    return None


# ------------------------------------------------------------------ 快速模块树探测（经 registry → 全局表 → _SP）
FOCUS_MODULES = ("RoleManager", "PlayerControl", "SmallMapSubModule", "MapSubModule",
                 "MapUISubModule", "CameraActionInstanceSubModule", "LocationPointModule",
                 "PlayerDetailDataModule")
_SP_FALLBACK_RE = re.compile(r"(^_sp$|module|manager|role|player|smallmap|map|control|character|camera|location)", re.I)
# _LOADED 模块路径的优先级：以前用 "submodule" 泛匹配，前 24 个命中几乎全是无关 UI 模块，模块树探测经常
# 在 420 张表预算内找不到 RoleManager/PlayerControl（只能回退 20~25 秒的 GC 链遍历 → 首次定位慢）。
_SEED_PRIORITY = (
    ("rolemanager", 120), ("playercontrol", 112), ("smallmap", 104), ("mapviewmgr", 96),
    ("mapui", 90), ("locationpoint", 84), ("playerdetail", 78), ("modulemanager", 72),
)
# 这些是 Lua 调度器/计时器表（TickItemCount / CurrentTimeStamp 等会误落进地图范围），不是角色位置，模块树探测时直接跳过
_TICKER_HINT = ("LuaCoreTicker", "CoreTickProxy", "FastTickProxy", "TickProxy")


def _is_ticker_cand(c):
    src = str(c.get("src") or "")
    return any(t in src for t in _TICKER_HINT)


def _validate_ptr(tp):
    return bool(tp and 0x10000 < tp < L._LIMIT)


def _registry_globals(rd, khint):
    """由 lua_hint 找到 registry 与其全局表（registry 数组下标 2）。返回 (reg, globals, G, state)。"""
    state = int(khint.get("state") or 0)
    if not _validate_ptr(state):
        return None
    st = None
    try:
        st = L._validate_state(rd, state, khint.get("g_off"), khint.get("hash_off"))
    except Exception:
        st = None
    reg = None
    G = None
    if st:
        G = st.get("G")
        try:
            gb = rd.read(G, 0x140)
            off = getattr(L, "L_REGISTRY_OFF", 0x40)
            if len(gb) >= off + 16 and gb[off + 8] in (0x45, 0x05):
                r = _u64(gb, off)
                if L._table_header_ok(rd, r):
                    reg = r
        except Exception:
            reg = None
    if reg is None:
        try:
            ev = L._probe_state_datadriven(rd, state)
        except Exception:
            ev = None
        if ev:
            reg = ev.get("reg_table")
            G = G or ev.get("G")
    if not reg:
        return None
    glob = None
    try:
        th = L._table_head(rd, reg)
        if th:
            ls, head = th
            arr = _u64(head, 16)
            alimit = struct.unpack_from("<I", head, 12)[0]
            gidx = getattr(L, "REG_GLOBALS_IDX", 2)
            if _validate_ptr(arr) and alimit >= gidx:
                ab = rd.read(arr, gidx * 16)
                off = (gidx - 1) * 16
                if len(ab) >= off + 16 and ab[off + 8] in (0x45, 0x05):
                    cand = _u64(ab, off)
                    if L._table_header_ok(rd, cand):
                        glob = cand
    except Exception:
        glob = None
    loaded = None
    glob_keys = []
    try:
        rents = L._table_string_entries(rd, reg, max_ls=16, max_len=80)
        for kb, vtt, vval in rents or []:
            if kb == b"_LOADED" and vtt in (0x45, 0x05) and _validate_ptr(vval):
                loaded = vval
            elif kb:
                try:
                    glob_keys.append(kb.decode("utf-8", "ignore"))
                except Exception:
                    pass
    except Exception:
        loaded = None
    return {"state": state, "G": G, "reg": reg, "globals": glob, "loaded": loaded,
            "reg_keys": glob_keys[:40]}


def _key_text_cached(rd, ktt, kval, cache, max_len=64):
    if ktt in (0x44, 0x54):
        return _key_text_fast(rd, ktt, kval, cache, max_len=max_len)
    try:
        return _key_text(rd, ktt, kval)
    except Exception:
        return ""


def _snapshot_table(rd, tp, key_cache, max_ls=12, max_len=64, max_array=48):
    """读取一张表的字符串键/数值字段/子表引用（用于模块树探测，表通常很小）。
    返回 {"ls","fields":[(key,tt,slot,val)],"children":[(key,ptr)],"meta":ptr} 或 None。"""
    try:
        th = L._table_head(rd, tp)
    except Exception:
        th = None
    if not th:
        return None
    ls, head = th
    if ls > max_ls:
        return None
    n = 1 << ls
    fields = []
    children = []
    names = []
    node = _u64(head, 24)
    if n and _validate_ptr(node):
        try:
            nb = rd.read(node, n * 24)
        except Exception:
            nb = b""
        if len(nb) >= n * 24:
            for i in range(n):
                o = i * 24
                ktt = nb[o + 9]
                if ktt == 0x00 or ktt == 0x0B:
                    continue
                vtt = nb[o + 8] & 0x3F
                kval = _u64(nb, o + 16)
                key = _key_text_cached(rd, ktt, kval, key_cache, max_len)
                if not key:
                    continue
                names.append(key)
                if vtt in (0x03, 0x13):
                    val = _num(vtt, _u64(nb, o))
                    if val is not None:
                        fields.append((key, vtt, node + o, val))
                elif vtt == 0x05:
                    ch = _u64(nb, o)
                    if _validate_ptr(ch):
                        children.append((key, ch))
    alimit = struct.unpack_from("<I", head, 12)[0]
    array = _u64(head, 16)
    if alimit and _validate_ptr(array):
        cnt = min(int(alimit), max_array)
        try:
            ab = rd.read(array, cnt * 16)
        except Exception:
            ab = b""
        for j in range(len(ab) // 16):
            tt = ab[j * 16 + 8] & 0x3F
            if tt in (0x03, 0x13):
                val = _num(tt, _u64(ab, j * 16))
                if val is not None:
                    fields.append((str(j + 1), tt, array + j * 16, val))
            elif tt == 0x05:
                ch = _u64(ab, j * 16)
                if _validate_ptr(ch):
                    children.append((str(j + 1), ch))
    meta = _u64(head, 40)
    if not _validate_ptr(meta):
        meta = 0
    return {"ls": ls, "fields": fields, "children": children, "names": names, "meta": meta}


def _cand_from_snapshot(tp, snap):
    if not snap:
        return None
    fields = snap["fields"]
    if len(fields) < 2:
        return None
    xy = _pick_xy(fields)
    if xy is None:
        return None
    ix, iy, named = xy
    if not named:
        return None   # 只接受命名字段对（x/y、PlayerPosX/PlayerPosY 等），拒绝任意数字配成坐标
    fx = (fields[ix][0], fields[ix][1], fields[ix][2], fields[ix][3])
    fy = (fields[iy][0], fields[iy][1], fields[iy][2], fields[iy][3])
    return {
        "table": tp, "x": fx, "y": fy, "named": True,
        "pos_named": _is_pos_named_pair(fx, fy),
        "pos_tier": _pos_tier(fx[0], fy[0]),
        "fields": [(f[0], f[1], f[2]) for f in fields[:16]],
        "fields_val": {f[0]: f[3] for f in fields[:16]},
        "refs": [p for _, p in (snap.get("children") or [])[:12]],
    }


def probe_sp_tree(rd, khint, log=None, max_tables=420):
    """从 lua_hint 走 registry → 全局表 → _SP 模块树（毫秒级，无需遍历 GC 链）。
    查找 RoleManager / PlayerControl / 小地图等模块及其子模块表，收集坐标候选与朝向字段候选。
    返回 {"ok","sp","globals","module_map","cands","role_tables","role_yaw","lines"}。"""
    log = log or (lambda *a: None)
    out = {"ok": False, "sp": 0, "globals": 0, "module_map": 0, "cands": [], "role_tables": [],
           "role_yaw": [], "lines": []}
    lines = out["lines"]
    try:
        base = _registry_globals(rd, khint)
    except Exception as e:
        lines.append("registry/globals 读取失败: %r" % (e,))
        return out
    if not base:
        lines.append("未找到 Lua registry（base 为空）")
        return out
    glob = base.get("globals")
    out["globals"] = glob or 0
    key_cache = {}
    sp = 0
    gkeys = []
    if glob:
        gsnap = _snapshot_table(rd, glob, key_cache, max_ls=12, max_len=64)
        if gsnap:
            gkeys = [f[0] for f in gsnap["fields"]] + list(gsnap.get("names") or [])
            for k, ch in gsnap["children"]:
                if k == "_SP":
                    sp = ch
                    break
        else:
            lines.append("全局表 0x%X 读取失败" % glob)
    out["sp"] = sp
    lines.append("registry=0x%X globals=%s _SP=%s 注册表键=%s" % (
        base.get("reg") or 0, hex(glob) if glob else "无", hex(sp) if sp else "无",
        ",".join((base.get("reg_keys") or [])[:12])))
    if not sp and not base.get("loaded"):
        lines.append("全局表键名样本: %s" % (", ".join(gkeys[:80]),))
        return out

    inspected = {}   # ptr -> (path, snap)
    order = []
    queue = []
    if sp:
        # _SP 只按关键字跟进（follow_all=False），否则它下面的 UI/杂项子表会先吃光 max_tables 预算
        queue.append(("_SP", sp, 0, False))
    # 备用入口：_LOADED 模块表里直接找 RoleManager / PlayerControl / 小地图 / ModuleManager 等模块表
    loaded = base.get("loaded")
    if loaded:
        try:
            lents = L._table_string_entries(rd, loaded, max_ls=18, max_len=200) or []
        except Exception:
            lents = []
        scored = []
        for kb, vtt, vval in lents:
            if vtt not in (0x45, 0x05) or not _validate_ptr(vval):
                continue
            nm = kb.decode("utf-8", "ignore")
            low = nm.lower()
            pri = 0
            for token, sc in _SEED_PRIORITY:
                if token in low and sc > pri:
                    pri = sc
            for fm in FOCUS_MODULES:
                if fm.lower() in low and 80 > pri:
                    pri = 80
            if pri > 0:
                scored.append((pri, len(nm), nm, vval))
        scored.sort(key=lambda x: (-x[0], x[1]))
        hit_seeds = []
        seen_seed_ptr = set()
        for pri, _ln, nm, vval in scored:
            if vval in seen_seed_ptr:
                continue
            seen_seed_ptr.add(vval)
            hit_seeds.append((nm, vval))
        lines.append("_LOADED=%s 模块 %d 个，命中种子 %d 个: %s" % (
            hex(loaded), len(lents), len(hit_seeds), [n for n, _ in hit_seeds[:16]]))
        for nm, vval in hit_seeds[:32]:
            queue.append(("LOADED." + nm, vval, 0, True))
    if not queue:
        lines.append("全局表键名样本: %s" % (", ".join(gkeys[:80]),))
        return out
    qh = 0
    module_map = 0
    role_ptrs = set()
    while qh < len(queue) and len(inspected) < max_tables:
        path, ptr, depth, follow_all = queue[qh]
        qh += 1
        if ptr in inspected or not _validate_ptr(ptr):
            continue
        snap = _snapshot_table(rd, ptr, key_cache)
        if snap is None:
            continue
        inspected[ptr] = (path, snap)
        order.append(ptr)
        keys = set(snap.get("names") or []) | set(f[0] for f in snap["fields"])
        if "RoleManager" in keys and any(k in keys for k in ("PlayerControl", "SmallMapSubModule", "MapSubModule")):
            if not module_map:
                module_map = ptr
                out["module_map"] = ptr
        if any(m in keys for m in ROLE_METHODS):
            role_ptrs.add(ptr)
        if depth >= 6:
            continue
        children = list(snap.get("children") or [])
        if snap.get("meta"):
            children.append(("__meta", snap["meta"]))
        for k, ch in children:
            if not _validate_ptr(ch) or ch in inspected:
                continue
            if follow_all:
                queue.append(("%s.%s" % (path, k), ch, depth + 1, True))
            else:
                if _SP_FALLBACK_RE.search(k or ""):
                    queue.append(("%s.%s" % (path, k), ch, depth + 1, True))
    if not module_map:
        # 在已检查的表里找 SubModules 模块表（含 RoleManager 键且子表很多）
        for ptr, (path, snap) in inspected.items():
            keys = set(snap.get("names") or []) | set(f[0] for f in snap["fields"])
            if "RoleManager" in keys and len(snap.get("children") or []) > 20:
                module_map = ptr
                out["module_map"] = ptr
                break
    lines.append("已检查表 %d 个；module_map=%s；含 RoleManager 方法名的表 %d 个" % (
        len(inspected), hex(module_map) if module_map else "无", len(role_ptrs)))
    if not module_map and not role_ptrs:
        for ptr in order[:30]:
            path, snap = inspected[ptr]
            names = list(dict.fromkeys(list(snap.get("names") or []) + [f[0] for f in snap["fields"]]))
            lines.append("  [表] %s 0x%X keys(%d)=%s" % (path, ptr, len(names), names[:18]))

    # 聚焦模块：从 module_map 取 RoleManager / PlayerControl / 小地图 等模块及其子模块（2~3 层）
    focus = []
    if module_map and module_map in inspected:
        msnap = inspected[module_map][1]
        for k, ch in msnap.get("children") or []:
            if k in FOCUS_MODULES:
                focus.append((k, ch))
        focus_paths = {ch for _, ch in focus}
        fq = [(k, ch, 0, "M." + k) for k, ch in focus]
        # 也把 inspected 里路径已包含这些模块名的表加入（已有子模块）
        fqh = 0
        added = 0
        while fqh < len(fq) and added < 160:
            k, ptr, depth, path = fq[fqh]
            fqh += 1
            if not _validate_ptr(ptr):
                continue
            if ptr not in inspected:
                snap = _snapshot_table(rd, ptr, key_cache)
                if snap is None:
                    continue
                inspected[ptr] = (path, snap)
                order.append(ptr)
                added += 1
            snap = inspected[ptr][1]
            keys = set(snap.get("names") or []) | set(f[0] for f in snap["fields"])
            if any(m in keys for m in ROLE_METHODS) or k in FOCUS_MODULES:
                role_ptrs.add(ptr)
            if depth >= 3:
                continue
            for ck, ch in snap.get("children") or []:
                if _validate_ptr(ch) and ch not in inspected:
                    fq.append((ck, ch, depth + 1, path + "." + ck))
            meta = snap.get("meta")
            if meta and _validate_ptr(meta) and meta not in inspected:
                fq.append(("__meta", meta, depth + 1, path + ".__meta"))
    else:
        # 没找到 module_map：从 _SP 的子表里直接找 RoleManager 方法表（已纳入 inspected）
        for ptr, (path, snap) in inspected.items():
            keys = set(snap.get("names") or []) | set(f[0] for f in snap["fields"])
            if any(k in FOCUS_MODULES or k in ROLE_METHODS for k in keys):
                focus.append((path, ptr))

    # 收集候选：所有已检查表达标的小表（坐标对映射落图内）
    cands = []
    seen_t = set()
    for ptr in order:
        path, snap = inspected[ptr]
        if any(t in path for t in _TICKER_HINT):
            continue
        c = _cand_from_snapshot(ptr, snap)
        if c is not None and ptr not in seen_t:
            seen_t.add(ptr)
            c["src"] = "sp:" + path
            cands.append(c)
    out["cands"] = cands

    # role_tables（供写入 player_role.txt 与后续朝向候选）
    role_tables = []
    seen_r = set()

    def add_role(ptr, path):
        if not ptr or ptr in seen_r or ptr not in inspected:
            return
        seen_r.add(ptr)
        snap = inspected[ptr][1]
        keys = list(dict.fromkeys(list(snap.get("names") or []) + [f[0] for f in snap["fields"]]))
        methods = sorted(set(k for k in keys if k in ROLE_METHODS))
        role_tables.append({"table": ptr, "meta": snap.get("meta") or 0, "methods": methods,
                            "path": path, "keys": keys})

    # 含 RoleManager 方法名的表（及其元表）
    for ptr in sorted(role_ptrs):
        path = inspected[ptr][0]
        add_role(ptr, path)
        meta = inspected[ptr][1].get("meta")
        if meta and meta in inspected:
            add_role(meta, inspected[meta][0])
    # 聚焦模块树（RoleManager、PlayerControl、SmallMap 等）以及它们下面的子表
    focus_roots = []
    for k, ch in focus:
        focus_roots.append(ch)
    for ptr in order:
        path, snap = inspected[ptr]
        p0 = path.split(".")[0] if path.startswith("M.") else ""
        if path.startswith("M."):
            add_role(ptr, path)
        elif ptr in role_ptrs:
            pass
    # 从 _SP 里路径含 Role/Player/SmallMap 的表也纳入
    for ptr in order:
        path, snap = inspected[ptr]
        if any(t in path for t in ("Role", "PlayerControl", "SmallMap", "Player", "Camera")):
            add_role(ptr, path)
    out["role_tables"] = role_tables

    # 朝向候选：聚焦模块树里的数值字段（排除 x/y/z 坐标名，优先 yaw/rot/angle 等）
    yaw_fields = []
    seen_slot = set()
    for rt in role_tables:
        ptr = rt["table"]
        snap = inspected[ptr][1]
        for key, tt, slot, val in snap["fields"]:
            if (ptr, slot) in seen_slot:
                continue
            if X_RE.match(key or "") or Y_RE.match(key or "") or Z_RE.match(key or ""):
                continue
            if not (abs(val) <= 720.0 or abs(val) <= 13.0):
                continue
            if key.startswith("__"):
                continue
            seen_slot.add((ptr, slot))
            yaw_fields.append({"table": ptr, "key": key, "tt": tt, "slot": slot, "sample": val,
                               "named": bool(YAW_RE.search(key or ""))})
    # 子表名像朝向 / 方向（Rotation / Direction / Forward 等）时，其 X/Y/Z 或 Pitch/Yaw/Roll 都可能是朝向
    ROT_CHILD_RE = re.compile(r"(rot|rotat|dir|facing|face|forward|fwd|yaw|orient|angle|heading|turn|quat|euler)", re.I)
    for rt in role_tables:
        ptr = rt["table"]
        snap = inspected[ptr][1]
        for ck, ch in (snap.get("children") or [])[:20]:
            if not ROT_CHILD_RE.search(ck or ""):
                continue
            csnap = inspected.get(ch)
            if not csnap:
                try:
                    cs = _snapshot_table(rd, ch, key_cache)
                except Exception:
                    cs = None
                if cs:
                    inspected[ch] = ("%s.%s" % (rt.get("path"), ck), cs)
                    csnap = inspected[ch]
            if not csnap:
                continue
            for key, tt, slot, val in csnap[1]["fields"][:12]:
                if (ch, slot) in seen_slot:
                    continue
                if not (abs(val) <= 720.0 or abs(val) <= 13.0):
                    continue
                if (key or "").startswith("__"):
                    continue
                seen_slot.add((ch, slot))
                yaw_fields.append({"table": ch, "key": key, "tt": tt, "slot": slot, "sample": val, "named": True})
    yaw_fields.sort(key=lambda y: (0 if y.get("named") else 1,))
    out["role_yaw"] = [{k: y[k] for k in ("table", "key", "tt", "slot", "sample")} for y in yaw_fields[:16]]

    # 调试输出（player_role.txt）
    lines.append("坐标候选 %d 个；朝向候选字段 %d 个" % (len(cands), len(out["role_yaw"])))
    for rt in role_tables[:14]:
        ptr = rt["table"]
        snap = inspected[ptr][1]
        fs = []
        for key, tt, slot, val in snap["fields"][:48]:
            if YAW_RE.search(key or "") or any(t in (key or "") for t in ("Position", "Location", "Rot", "Dir", "Facing", "Forward", "Yaw", "Speed", "Velocity")):
                fs.append("%s=%s(%s)" % (key, ("%.3f" % val).rstrip("0").rstrip(".") if isinstance(val, float) else val, "int" if tt == 0x03 else "num"))
            elif len(fs) < 12 and any(t in (key or "") for t in ("SubSystem", "SubModule", "Main", "Parent", "Name")):
                fs.append("%s=%s" % (key, ("%.3f" % val).rstrip("0").rstrip(".") if isinstance(val, float) else val))
        chd = [k for k, _ in (snap.get("children") or [])][:24]
        lines.append("  %s 0x%X methods=%s keys(%d)=%s" % (
            rt.get("path"), ptr, ",".join(rt.get("methods") or []) or "-", len(snap["fields"]), fs[:24]))
        if chd:
            lines.append("    子表: %s" % (", ".join(chd),))
        # 子表里的关键数值（位置/朝向常放在 Position / Rotation 这类子表）
        for ck, ch in (snap.get("children") or [])[:16]:
            csnap = inspected.get(ch)
            if not csnap:
                continue
            cfs = []
            for key, tt, slot, val in csnap[1]["fields"][:24]:
                if isinstance(val, (int, float)):
                    cfs.append("%s=%s" % (key, ("%.3f" % val).rstrip("0").rstrip(".") if isinstance(val, float) else val))
            if cfs:
                lines.append("      .%s 0x%X: %s" % (ck, ch, "; ".join(cfs[:16])))
    out["ok"] = True
    return out


# ------------------------------------------------------------------ 运行时模块树直达（角色位置 / 朝向，v9）
# 实机验证（2026-12-22 23:26，游戏 1.0.0.36 / Patch 21，pid 63996）：
#   _G._SP → ModuleManager → CurrentModule → SubModules → RoleManager → SubSystems → CharacterOperatorSystem
#   的子表 CachedCharacterLocation(x,y,z) / CachedCharacterRotation(yaw,pitch,roll) / CachedCharacterDirection(x,y,z)
#   由 RoleManager 的 UpdateCachedCharacterTransform 每帧更新：
#   · CachedCharacterLocation 与锁定表 0x26727B780 的 LastPrecisePlayerPosX/Y 逐帧一致（误差 ≤1cm）；
#   · CachedCharacterRotation.yaw 是 UE 度（x=cos(yaw), y=sin(yaw) 见 CachedCharacterDirection / CharacterTransform.rotator
#     四元数 2*atan2(z,w)），随转身实时变化；
#   · 屏幕朝向约定（顺时针，从正上方 0°）与 UE 世界坐标系的关系：lng≈+0.0256*X、lat≈-0.0256*Y
#     → 屏幕朝向 rot = (90 + yaw) mod 360（实机 M 地图玩家箭头角度 90+yaw 验证）。
_PLAYER_MODULE_KEYS = ("_SP", "ModuleManager", "CurrentModule", "SubModules", "RoleManager", "SubSystems",
                       "CharacterOperatorSystem")


def _child_table(rd, tp, key, key_cache, max_ls=14):
    """读取表 tp 的子表指针 child[key]；返回 (ptr, snap)。找不到/读失败时 ptr=0。"""
    try:
        snap = _snapshot_table(rd, tp, key_cache, max_ls=max_ls, max_len=64, max_array=12)
    except Exception:
        snap = None
    if not snap:
        return 0, None
    for k, ch in snap.get("children") or []:
        if k == key and _validate_ptr(ch):
            return ch, snap
    return 0, snap


def _snap_fields_by_key(snap):
    """快照数值字段 → {(key.lower()): (key, tt, slot, val)}。"""
    out = {}
    for key, tt, slot, val in (snap or {}).get("fields") or []:
        out.setdefault((key or "").lower(), (key, tt, slot, val))
    return out


def _table_bool_field(rd, tp, name):
    """读取表里的布尔字段（Lua 5.4 TValue：tt 0x01=false / 0x11=true）；找不到返回 None。"""
    try:
        th = L._table_head(rd, tp)
    except Exception:
        th = None
    if not th:
        return None
    ls, head = th
    if ls > 10:
        return None
    n = 1 << ls
    node = _u64(head, 24)
    if not n or not _validate_ptr(node):
        return None
    try:
        nb = rd.read(node, n * 24)
    except Exception:
        return None
    if len(nb) < n * 24:
        return None
    want = name.lower()
    for i in range(n):
        o = i * 24
        ktt = nb[o + 9]
        if ktt not in (0x44, 0x54):
            continue
        if (_key_text(rd, ktt, _u64(nb, o + 16)) or "").lower() != want:
            continue
        vtt = nb[o + 8]
        if (vtt & 0x0F) == 0x01:   # Lua 5.4：LUA_VFALSE=0x01 / LUA_VTRUE=0x11（bit4 为变体位）
            return bool(vtt & 0x10)
        return None
    return None


def probe_player_module(rd, khint, log=None):
    """运行时模块树直达角色子系统（毫秒级，不遍历 GC 链）：
        globals._SP → ModuleManager → CurrentModule → SubModules → RoleManager → SubSystems
        → CharacterOperatorSystem → {CachedCharacterLocation, CachedCharacterRotation, CachedCharacterDirection}
    返回 {"ok", "reason", "path", "pos", "yaw", "dir", "lines"}。
    reason：
      ok                找到并校验通过；
      no_tree           模块树不可用（registry/全局表/_SP/ModuleManager/CurrentModule 缺失）；
      not_in_world      CurrentModule 不是大世界（SubModules 里没有 RoleManager，标题/菜单/切换中）；
      structural        大世界模块已加载但角色子系统/缓存表结构不符（可由调用方回退 GC 扫描）；
      invalid_transform 角色变换缓存尚未生效（bCharacterTransformValid=false 或数值不在世界坐标范围）。"""
    out = {"ok": False, "reason": "no_tree", "path": "", "pos": None, "yaw": None, "dir": None, "lines": []}
    lines = out["lines"]
    try:
        base = _registry_globals(rd, khint)
    except Exception as e:
        lines.append("registry/globals 读取失败: %r" % (e,))
        base = None
    if not base or not base.get("globals"):
        lines.append("未找到 Lua 全局表，无法走模块树")
        return out
    kc = {}
    cur = base["globals"]
    path = []
    out["path"] = "_G"
    for key in _PLAYER_MODULE_KEYS:
        nxt, snap = _child_table(rd, cur, key, kc, max_ls=16 if key == "SubModules" else 14)
        if not nxt:
            if key == "RoleManager" and snap is not None:
                out["reason"] = "not_in_world"
                lines.append("SubModules 中未加载 RoleManager（当前不在大世界/世界加载中）")
            elif path:
                out["reason"] = "structural" if path[-1] == "SubModules" else "no_tree"
                lines.append("模块路径缺失：%s（已到 _G.%s）" % (key, ".".join(path)))
            else:
                out["reason"] = "no_tree"
                lines.append("模块路径缺失：%s" % key)
            return out
        path.append(key)
        cur = nxt
        out["path"] = "_G." + ".".join(path)
    cos = cur
    kc2 = {}
    try:
        snap = _snapshot_table(rd, cos, kc2, max_ls=14, max_len=64, max_array=12)
    except Exception:
        snap = None
    children = dict((snap or {}).get("children") or [])
    loc_tp = children.get("CachedCharacterLocation") or 0
    rot_tp = children.get("CachedCharacterRotation") or 0
    dir_tp = children.get("CachedCharacterDirection") or 0
    if not _validate_ptr(loc_tp):
        out["reason"] = "structural"
        lines.append("CharacterOperatorSystem 缺少 CachedCharacterLocation（结构可能随游戏版本变化）")
        return out
    valid = _table_bool_field(rd, cos, "bCharacterTransformValid")
    loc_snap = _snapshot_table(rd, loc_tp, kc2, max_ls=8, max_len=32, max_array=8)
    lf = _snap_fields_by_key(loc_snap)
    fx, fy, fz = lf.get("x"), lf.get("y"), lf.get("z")
    if not (fx and fy):
        out["reason"] = "structural"
        lines.append("CachedCharacterLocation 缺少数值字段 x/y")
        return out
    xv, yv = float(fx[3]), float(fy[3])
    zv = float(fz[3]) if fz else None
    if valid is False:
        out["reason"] = "invalid_transform"
        lines.append("bCharacterTransformValid=false（角色变换缓存尚未生效）")
        return out
    if (not (math.isfinite(xv) and math.isfinite(yv)) or abs(xv) > ABS_MAX or abs(yv) > ABS_MAX
            or not (XR[0] <= xv <= XR[1] and YR[0] <= yv <= YR[1])
            or max(abs(xv), abs(yv)) < 50.0 or xv == 0.0 or yv == 0.0):
        out["reason"] = "invalid_transform"
        lines.append("CachedCharacterLocation 数值不在世界坐标范围: (%.1f, %.1f)" % (xv, yv))
        return out
    gx, gy = world_to_map(xv, yv)
    out["pos"] = {
        "table": loc_tp, "path": out["path"] + ".CachedCharacterLocation",
        "x_key": fx[0], "y_key": fy[0], "z_key": fz[0] if fz else None,
        "x_tt": fx[1], "x_slot": fx[2], "y_tt": fy[1], "y_slot": fy[2],
        "z_tt": fz[1] if fz else None, "z_slot": fz[2] if fz else None,
        "x": xv, "y": yv, "z": zv, "mapped_px": [round(gx, 2), round(gy, 2)], "b_valid": valid,
        "fields": [(k, tt, slot, v) for k, tt, slot, v in (loc_snap or {}).get("fields") or []],
    }
    if _validate_ptr(rot_tp):
        rs = _snapshot_table(rd, rot_tp, kc2, max_ls=8, max_len=32, max_array=8)
        rf = _snap_fields_by_key(rs)
        yw = rf.get("yaw")
        if (yw and isinstance(yw[3], (int, float)) and math.isfinite(float(yw[3]))
                and abs(float(yw[3])) <= 36000.0):
            out["yaw"] = {"table": rot_tp, "key": yw[0], "tt": yw[1], "slot": yw[2], "sample": float(yw[3]),
                          "path": out["path"] + ".CachedCharacterRotation",
                          "fields": [(k, tt, slot, v) for k, tt, slot, v in (rs or {}).get("fields") or []]}
    if _validate_ptr(dir_tp):
        ds = _snapshot_table(rd, dir_tp, kc2, max_ls=8, max_len=32, max_array=8)
        df = _snap_fields_by_key(ds)
        dx, dy, dz = df.get("x"), df.get("y"), df.get("z")
        if dx and dy and isinstance(dx[3], (int, float)) and isinstance(dy[3], (int, float)):
            out["dir"] = {"table": dir_tp, "x": float(dx[3]), "y": float(dy[3]),
                          "z": float(dz[3]) if dz else 0.0, "x_slot": dx[2], "y_slot": dy[2]}
    out["ok"] = True
    out["reason"] = "ok"
    lines.append("模块树直达 %s：CachedCharacterLocation=(%.2f, %.2f, %s) → 像素 (%.2f, %.2f)；CachedCharacterRotation.yaw=%s" % (
        out["path"], xv, yv, ("%.2f" % zv) if zv is not None else "-", gx, gy,
        ("%.2f°" % out["yaw"]["sample"]) if out["yaw"] else "未找到"))
    if log:
        try:
            log("玩家位置定位：" + lines[-1])
        except Exception:
            pass
    return out


def scan_candidates(rd, head, stop_event=None, log=None, max_steps=9000000):
    """遍历 GC 对象链，收集可能存玩家坐标的小表。
    返回 (candidates, parents, children, stats)。
    candidate = {"table", "x": field, "y": field, "named", "fields": [...], "fields_val", "refs"}
    field = (key, tt, slot_addr, value)
    """
    log = log or (lambda *a: None)
    cands = []
    parents = {}
    children = {}
    steps = 0
    weak = []
    t_scan = time.time()
    cur = head
    tortoise = head
    brent_power = 1
    brent_lam = 0
    pages = getattr(rd, "_pages", None)
    raw = getattr(rd, "_raw", None)
    page_sz = getattr(rd, "PAGE", 0)
    max_pages = getattr(rd, "MAX_PAGES", 0)
    unpack_next = struct.Struct("<Q").unpack_from
    last_emit = time.time()
    key_cache = {}
    while cur and steps < max_steps:
        if stop_event is not None and stop_event.is_set():
            break
        if brent_lam and cur == tortoise:
            break   # Brent 环检测：O(1) 内存，不再为百万对象建 seen 集合
        if (cur & 7) or not (0x10000 < cur < L._LIMIT):
            break
        nxt = None
        tt = -1
        buf = None
        off = 0
        if pages is not None and raw is not None:
            pg = cur & ~(page_sz - 1)
            off = cur - pg
            buf = pages.get(pg)
            if buf is None:
                buf = raw(pg, page_sz)
                if len(pages) >= max_pages:
                    pages.clear()
                pages[pg] = buf
            if off + 16 <= len(buf):
                nxt = unpack_next(buf, off)[0]
                tt = buf[off + 8] & 0x7F
        if nxt is None:
            hd = rd.read(cur, 16)
            if len(hd) < 16:
                break
            nxt = unpack_next(hd, 0)[0]
            tt = hd[8] & 0x7F
        if tt == 5:
            head_b = buf[off:off + 56] if (buf is not None and off + 56 <= len(buf)) else None
            res = _raw_fields(rd, cur, max_ls=8, head=head_b)
            if res is not None:
                rfields, refs = res
                if rfields:
                    for ref in refs:
                        if 0x10000 < ref < L._LIMIT:
                            pl = parents.setdefault(ref, [])
                            if len(pl) < 4:
                                pl.append(cur)
                            cl = children.setdefault(cur, [])
                            if len(cl) < 24:
                                cl.append(ref)
                    # 只按数值初筛（不读字符串），通过后才解码键、套用命名优先规则
                    if _has_map_pair([(f[4], f[2]) for f in rfields]):
                        fields = _decode_fields(rd, rfields, key_cache)
                        xy = _pick_xy(fields, want_unnamed=(len(weak) < 12))
                        if xy is not None:
                            ix, iy, named = xy
                            fx, fy = fields[ix], fields[iy]
                            if named:
                                cands.append({
                                    "table": cur, "x": fx, "y": fy, "named": True,
                                    "pos_named": _is_pos_named_pair(fx, fy),
                                    "pos_tier": _pos_tier(fx[0], fy[0]),
                                    "fields": [(f[0], f[1], f[2]) for f in fields[:16]],
                                    "fields_val": {f[0]: f[3] for f in fields[:16]},
                                    "refs": refs[:12], "src": "gc",
                                })
                            elif len(weak) < 12:
                                # 未命名的数值对（如住宅收益 TotalIncomePerSecond / HouseSumMoney）只留作诊断，绝不当作角色坐标
                                weak.append((cur, fx[0], fy[0], fx[3], fy[3]))
        steps += 1
        cur = nxt
        brent_lam += 1
        if brent_lam == brent_power:
            tortoise = cur
            brent_power <<= 1
            brent_lam = 0
        if (steps & 4095) == 0:
            time.sleep(0)  # 让出 GIL（sleep(0) 不触发 15ms 定时器粒度），界面 / 控制条 / CDP 推送不卡
        if log and steps % 40000 == 0:
            now = time.time()
            if now - last_emit >= 0.6:
                last_emit = now
                try:
                    log("玩家位置定位：已遍历 %d 个对象，候选 %d 个（%.1fs）" % (steps, len(cands), now - t_scan))
                except Exception:
                    pass
    return cands, parents, children, {"steps": steps, "weak": weak, "named": len(cands)}


def _bulk_read_slots(rd, specs):
    """一次批量读取多个 16B 数值槽位：同一 4KB 页只读一次原始内存，避免几千个候选逐槽 ReadProcessMemory。
    specs: [(slot_addr, tt_expected)]；返回 {slot_addr: value_or_None}。"""
    out = {}
    raw = getattr(rd, "_raw", None)
    if raw is None:
        for slot, tt in specs:
            out[slot] = _slot_read(rd, slot, tt)
        return out
    pages = {}
    for slot, tt in specs:
        pg = slot & ~4095
        off = slot - pg
        buf = pages.get(pg)
        if buf is None:
            try:
                buf = raw(pg, 4096)
            except Exception:
                buf = b""
            pages[pg] = buf
        if off >= 0 and off + 16 <= len(buf):
            b = buf[off:off + 16]
        else:
            try:
                b = raw(slot, 16)
            except Exception:
                b = b""
        if len(b) >= 16 and b[8] == tt:
            out[slot] = _num(tt, _u64(b, 0))
        else:
            out[slot] = None
    return out


def _find_yaw_fields(rd, cand, parents, children, limit=18):
    """在候选表自身、子表、父表与兄弟表里找朝向数值字段：
    优先取 yaw / rot / dir / angle 等命名字段；不足时也纳入同表/子表里的其他小数值字段（自动校准筛选）。"""
    named = []
    others = []
    seen = set()
    MAX_OTHER = 16

    def consider(tp, all_fields=False, max_other=3, max_ls=8):
        if not tp or len(named) >= limit or len(others) >= MAX_OTHER:
            return
        res = _read_table_numeric(rd, tp, max_ls=max_ls)
        if not res:
            return
        fields, _ = res
        n_other = 0
        for key, tt, slot, val in fields:
            if (tp, slot) in seen:
                continue
            if X_RE.match(key or "") or Y_RE.match(key or "") or Z_RE.match(key or ""):
                continue
            if POS_X_RE.match(key or "") or POS_Y_RE.match(key or ""):
                continue
            if _NON_YAW_NAME_RE.search(key or ""):
                continue
            if not (abs(val) <= 720.0 or abs(val) <= 13.0):
                continue
            if (key or "").startswith("__"):
                continue
            ent = {"table": tp, "key": key, "tt": tt, "slot": slot, "sample": val}
            if YAW_RE.search(key or ""):
                seen.add((tp, slot))
                named.append(ent)
            elif (all_fields and n_other < max_other and len(others) < MAX_OTHER
                  and not _NON_YAW_RE.search(key or "")):
                seen.add((tp, slot))
                others.append(ent)
                n_other += 1

    consider(cand["table"], True, 6)
    for ref in (cand.get("refs") or [])[:10]:
        consider(ref, True, 4)
    for p in (parents.get(cand["table"]) or [])[:4]:
        consider(p, True, 4)
        for sib in (children.get(p) or [])[:12]:
            if sib != cand["table"]:
                consider(sib, True, 2)
    out = named[:limit] + others[:MAX_OTHER]
    return out[:limit + MAX_OTHER]


def _fmt_field_val(tt, val):
    try:
        if tt == 0x03:
            return str(int(val))
        return ("%.3f" % float(val)).rstrip("0").rstrip(".")
    except Exception:
        return str(val)


def _lock_neighbors_dump(rd, c, parents, children, max_lines=170, data_out=None):
    """锁定时围绕位置表做一次「顺着表地址找朝向字段」的快照：
    记录锁定表自身的全部数值字段 / 子表 / 元表，以及 refs / 父表 / 兄弟表的字段，
    并把结构化结果填入 data_out（由调用方写入 cache/player_lock.json，便于离线核对真正的朝向字段）。"""
    lines = ["--- 锁定表周边字段（排查朝向 / 位置字段） ---"]
    kc = {}
    seen = set()
    neighbors = []
    yaw_named = []

    def dump(tag, tp, depth=0):
        if not tp or tp in seen or len(lines) >= max_lines or len(seen) >= 48:
            return
        seen.add(tp)
        try:
            snap = _snapshot_table(rd, tp, kc, max_ls=12, max_len=80, max_array=64)
        except Exception:
            snap = None
        if not snap:
            lines.append("  [%s] 0x%X <读取失败或表过大>" % (tag, tp))
            neighbors.append({"tag": tag, "addr": tp, "error": "unreadable_or_too_large"})
            return
        nums = []
        num_keys = set()
        for key, tt, slot, val in snap["fields"][:80]:
            num_keys.add(key)
            nums.append({"k": key, "tt": tt, "slot": slot, "v": val})
            if YAW_RE.search(key or ""):
                yaw_named.append({"tag": tag, "table": tp, "key": key, "tt": tt,
                                  "slot": slot, "v": val, "depth": depth})
        other = [k for k in (snap.get("names") or []) if k not in num_keys][:80]
        rec = {"tag": tag, "addr": tp, "meta": snap.get("meta") or 0, "fields": nums, "keys": other,
               "children": [{"k": k, "addr": ch} for k, ch in (snap.get("children") or [])[:32]]}
        neighbors.append(rec)
        fs = ["%s=%s%s" % (f["k"], _fmt_field_val(f["tt"], f["v"]), "(f)" if f["tt"] == 0x13 else "")
              for f in nums[:28]]
        lines.append("  [%s] 0x%X meta=0x%X 字段: %s" % (tag, tp, rec["meta"], "; ".join(fs) or "-"))
        if other:
            lines.append("      其他键: %s" % ", ".join(other[:28]))
        chd = ["%s->0x%X" % (k, ch) for k, ch in (snap.get("children") or [])[:16]]
        if chd:
            lines.append("      子表: %s" % ", ".join(chd))
        # 只展开锁定表自身的一层子表与元表；父/兄弟表只记录字段，避免遍历整个表图
        if depth == 0:
            if snap.get("meta"):
                dump(tag + ".meta", snap["meta"], 1)
            for ck, ch in (snap.get("children") or [])[:16]:
                dump("child:" + str(ck), ch, 1)

    dump("self", c["table"], 0)
    for i, ref in enumerate((c.get("refs") or [])[:10]):
        dump("ref%d" % i, ref, 1)
    for i, p in enumerate((parents.get(c["table"]) or [])[:4]):
        dump("parent%d" % i, p, 1)
        for sib in (children.get(p) or [])[:12]:
            if sib != c["table"]:
                dump("sib", sib, 1)
    if yaw_named:
        lines.append("  朝向类命名字段: %s" % "; ".join(
            "%s@0x%X=%s" % (y["key"], y["table"], _fmt_field_val(y["tt"], y["v"])) for y in yaw_named[:40]))
    if data_out is not None:
        data_out["neighbors"] = neighbors
        data_out["yaw_named"] = yaw_named
    return lines


def _try_calibrate(yaw_candidates, samples):
    """用移动方向样本校准 yaw 字段：返回 (yaw_index, model) 或 None；model 带 rms。
    samples: [(raw_values_dict_by_index, move_rot_deg)]。
    规则：至少 3 个样本且移动方向分散；命名像朝向的字段（yaw/rot/forward...）RMS<=20°；
    未命名字段需要 >=4 个样本且 RMS<=10°，并跳过名字像计时/计数/金钱的字段，避免把计时器/收益凑成朝向。"""
    if not yaw_candidates or len(samples) < 3:
        return None
    # 至少要有几个不同方向的移动样本（直线走时角度几乎相同，任何字段都能凑出偏移，容易误校准）
    sx0 = sum(math.cos(math.radians(s[1])) for s in samples)
    sy0 = sum(math.sin(math.radians(s[1])) for s in samples)
    if math.hypot(sx0, sy0) / len(samples) > 0.92:
        return None
    best = None
    for idx, yc in enumerate(yaw_candidates):
        key = yc.get("key") or ""
        named = bool(YAW_RE.search(key))
        if (not named) and (_NON_YAW_RE.search(key) or len(samples) < 4):
            continue
        raws = [s[0].get(idx) for s in samples]
        if any(v is None for v in raws):
            continue
        if max(raws) - min(raws) < 1e-6:
            continue
        units = [("deg", 1.0), ("rad", 180.0 / math.pi)]
        signs = (1.0, -1.0)
        for uname, scale in units:
            if uname == "rad" and max(abs(x) for x in raws) > 8.0:
                continue
            for sign in signs:
                ys = [sign * r * scale for r in raws]
                if max(ys) - min(ys) < 20.0:
                    continue   # 样本里字段值几乎不变（不足 20° 范围）无法可靠校准
                diffs = []
                for y, s in zip(ys, samples):
                    d = (s[1] - y + 180.0) % 360.0 - 180.0
                    diffs.append(d)
                # 圆均值求偏移
                sx = sum(math.cos(math.radians(d)) for d in diffs)
                sy = sum(math.sin(math.radians(d)) for d in diffs)
                offset = math.degrees(math.atan2(sy, sx))
                errs = [abs(((s[1] - (y + offset)) + 180.0) % 360.0 - 180.0) for y, s in zip(ys, samples)]
                rms = math.sqrt(sum(e * e for e in errs) / len(errs))
                if rms > (20.0 if named else 10.0):
                    continue
                # 命名像朝向的字段优先；非命名字段需要明显更贴合
                rank = rms + (0.0 if named else 8.0)
                if best is None or rank < best[0]:
                    best = (rank, rms, idx, {"unit": uname, "scale": scale, "sign": sign, "offset": offset,
                                              "rms": rms})
    if best is None:
        return None
    rank, rms, idx, model = best
    return idx, model


def _yaw_rot(model, raw):
    y = model["sign"] * raw * model["scale"]
    return (model["offset"] + y) % 360.0


class PlayerTracker(object):
    """玩家位置追踪器：update() 返回 {"ok", "X", "Y", "lng", "lat", "rot", "in_map", ...} 或 None。"""

    def __init__(self, log=None, stop_event=None, hint_path=None, debug_path=None, live_addrs_path=None,
                 raw_reader=None, pid_fn=None, open_proc_fn=None, reader_fn=None):
        self._log = log or (lambda m: None)
        self.stop_event = stop_event or threading.Event()
        self._hint_path = hint_path or _HINT
        self._debug_path = debug_path or _DEBUG
        self._live_path = live_addrs_path or os.path.join(P.CACHE, "live_addrs.json")
        self._reader_fn = reader_fn   # 测试注入：返回模块树探测用的读取器（默认 L.FastReader(R.k)）
        self.hint = None
        self.hint_pid = None
        self.pending = None          # 已扫描候选，等待角色移动确认
        self._state = "idle"
        self._last_disc = 0.0
        self._disc_interval = 2.0
        self._last_logged = {}
        self.last = None             # 上一次位置结果
        self._last_heading = 0.0
        self._calib_idx = None
        self._calib_model = None
        self._calib_samples = []
        self._calib_prev_vals = None
        self._calib_tried = False
        self._live_hint = None
        self._raw = raw_reader or RawReader(R.k)
        self._pid_fn = pid_fn or R.find_pid
        self._open_proc = open_proc_fn or Q.open_proc
        self._pid = None
        self._pid_ts = 0.0
        self._status_cb = None
        self._head = None
        self._G = None
        self._allgc_off = None
        self._load_saved_hint()

    def _bump_disc(self, cap=30.0):
        """定位失败/无候选时逐渐拉长重试间隔（2s→3.6s→…→30s），避免在标题界面/世界未加载时
        每隔 2 秒就整链遍历一次 Lua 对象（后台子进程持续高 CPU）。"""
        self._disc_interval = min(cap, max(2.0, float(getattr(self, "_disc_interval", 2.0)) * 1.8))

    def _reset_disc(self):
        self._disc_interval = 2.0

    def _notify_state(self):
        cb = self._status_cb
        if cb is not None:
            try:
                cb(self.status())
            except Exception:
                pass

    # ---------- logging / debug ----------
    def _log_once(self, key, msg):
        now = time.time()
        last = self._last_logged.get(key)
        if last is None or now - last > 30.0:
            self._last_logged[key] = now
            try:
                self._log(msg)
            except Exception:
                pass

    def _dbg(self, lines):
        try:
            if self._debug_path != _DEBUG:
                os.makedirs(os.path.dirname(self._debug_path), exist_ok=True)
                with open(self._debug_path, "a", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
            else:
                _dbg_write("\n".join(lines))
        except Exception:
            pass

    # ---------- hint ----------
    def _load_saved_hint(self):
        try:
            d = json.load(open(self._hint_path, encoding="utf-8"))
            # 只接受当前版本 v9（v7/v8 及更早缓存的坐标换算把 lng/lat 写反、朝向模型也是旧坐标系下的，
            # 全部自动作废；v9 = 修正后的世界→像素换算 + 模块树直达 CachedCharacterLocation / CachedCharacterRotation.yaw）。
            if isinstance(d, dict) and d.get("v") == 9 and d.get("table") and d.get("x") and d.get("y"):
                self.hint = d
                self.hint_pid = d.get("pid")
                # 已校准过的朝向字段 / 模型随缓存一起恢复，重开工具后无需再走几步重新校准
                cal = d.get("calib")
                yaws = d.get("yaw") or []
                if isinstance(cal, dict):
                    try:
                        ci = int(cal.get("idx"))
                        cm = cal.get("model")
                        if (0 <= ci < len(yaws) and isinstance(cm, dict)
                                and all(k in cm for k in ("scale", "sign", "offset"))):
                            self._calib_idx = ci
                            self._calib_model = cm
                    except Exception:
                        pass
        except Exception:
            self.hint = None

    def _save_hint(self):
        try:
            if not self.hint:
                return
            os.makedirs(os.path.dirname(self._hint_path), exist_ok=True)
            tmp = self._hint_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(self.hint, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self._hint_path)
        except Exception:
            pass

    def reset(self):
        """要求下次 update() 重新扫描（角色不在城内/换图/提示失效时调用）。"""
        self.hint = None
        self.hint_pid = None
        self.pending = None
        self.last = None
        self._calib_idx = None
        self._calib_model = None
        self._calib_samples = []
        self._calib_prev_vals = None
        self._calib_tried = False
        self._last_disc = 0.0
        self._disc_interval = 2.0
        self._last_heading = 0.0
        self._state = "idle"

    def _read_live_addrs(self):
        try:
            return json.load(open(self._live_path, encoding="utf-8"))
        except Exception:
            return None

    def _live_hint_for(self, pid=None):
        la = self._read_live_addrs()
        if not la:
            return None
        if pid is not None and la.get("pid") is not None and str(la.get("pid")) != str(pid):
            return None
        h = la.get("lua_hint")
        if isinstance(h, dict) and h.get("state") and h.get("allgc_off") is not None:
            return h
        return None

    # ---------- read hint ----------
    def _read_hint(self, pid=None):
        if not self.hint:
            return None
        pid_now = pid or self._pid_fn()
        if not pid_now:
            self._state = "no_game"
            return None
        if self.hint_pid is not None and str(self.hint_pid) != str(pid_now):
            self._log_once("pid_changed", "游戏进程已变化，玩家位置需要重新定位")
            self.reset()
            return None
        _pid, h = self._open_proc(pid_now)
        if not h:
            self._state = "no_perm"
            return None
        rr = self._raw
        hx, hy = self.hint["x"], self.hint["y"]
        vx = _slot_read(None, hx["slot"], hx["tt"], raw16=rr.read16)
        vy = _slot_read(None, hy["slot"], hy["tt"], raw16=rr.read16)
        if vx is None or vy is None:
            self._log_once("hint_lost", "玩家位置缓存失效，准备重新定位")
            self._dbg(["--- %s 玩家位置 hint 失效（table=0x%X）" % (time.strftime("%H:%M:%S"), self.hint.get("table", 0))])
            self.reset()
            return None
        # 字段顺序：hint 里 x 字段 = 世界 X，y 字段 = 世界 Y（建 hint 时已按映射关系排好）
        X, Y = vx, vy
        if not (XR[0] <= X <= XR[1] and YR[0] <= Y <= YR[1]):
            # 读到的不是世界坐标（缓存失效 / 槽位被别的数据复用）：作废并重新定位
            self._log_once("hint_range", "玩家位置缓存数值异常，准备重新定位")
            self.reset()
            return None
        gx, gy = world_to_map(X, Y)
        ok_map = in_map(gx, gy, 120)
        now = time.time()
        moved = False
        move_rot = None
        rot = None
        dpx = 0.0
        if self.last is not None:
            dpx = math.hypot(gx - self.last["lng"], gy - self.last["lat"])
            if dpx > 0.05 and dpx < 600:
                moved = True
                # 屏幕坐标下的朝向（顺时针，从屏幕上方 0° 起算）：向右走 90°、向上走 0°、向下走 180°
                dxs = gx - self.last["lng"]
                dys = -(gy - self.last["lat"])
                move_rot = (math.degrees(math.atan2(dxs, -dys))) % 360.0
        # yaw 读取：静止且尚未校准时不必每帧读几十个候选槽（省只读开销）；
        # 已校准时即使原地转身（位置不动）也只需读命中的那 1 个槽，箭头才能跟着实时转。
        ylist = self.hint.get("yaw") or []
        yaws = []
        if ylist:
            if moved:
                for y in ylist:
                    yaws.append(_slot_read(None, y["slot"], y["tt"], raw16=rr.read16))
            elif self._calib_model is not None and self._calib_idx is not None and self._calib_idx < len(ylist):
                yaws = [None] * len(ylist)
                yy = ylist[self._calib_idx]
                yaws[self._calib_idx] = _slot_read(None, yy["slot"], yy["tt"], raw16=rr.read16)
            else:
                yaws = [None] * len(ylist)
        if moved and dpx >= 0.3 and ylist and move_rot is not None:
            vals = {i: v for i, v in enumerate(yaws) if v is not None}
            prev_vals = self._calib_prev_vals
            self._calib_samples.append((vals, move_rot, prev_vals))
            self._calib_prev_vals = vals
            if len(self._calib_samples) > 60:
                self._calib_samples = self._calib_samples[-60:]
            n_s = len(self._calib_samples)
            if n_s >= 3:
                if not self._calib_tried:
                    self._calib_tried = True
                if self._calib_model is None:
                    if n_s % 2 == 0:
                        got = _try_calibrate(ylist, self._calib_samples)
                        if got is not None:
                            self._calib_idx, self._calib_model = got
                            self.hint["calib"] = {"idx": self._calib_idx, "model": self._calib_model}
                            self._save_hint()
                            self._log_once("yaw_ok", "玩家朝向已用 yaw 字段校准（移动样本 %d 个）" % n_s)
                            self._dbg(["--- %s 朝向校准成功 idx=%d model=%s" % (time.strftime("%H:%M:%S"), self._calib_idx, self._calib_model)])
                        elif n_s >= 4:
                            self._calib_samples = self._calib_samples[-10:]
                elif n_s % 6 == 0 and self._calib_idx is not None:
                    # 已校准后持续复核：如果当初凑巧拟合到无关字段（例如随时间变化的计时器），
                    # 后续移动样本误差会变大 → 自动作废重找，避免箭头一直错下去。
                    # 移动样本的方向是两次读数之间的位移方向：转身/移动中用两次朝向读数的圆均值作为区间朝向，
                    # 否则「上一刻朝向」和「这段位移方向」的差会被误算成误差（快速转身时误废真实 yaw 模型）。
                    errs = []
                    for tup in self._calib_samples[-12:]:
                        vals2, ang2 = tup[0], tup[1]
                        pv = tup[2] if len(tup) > 2 else None
                        raw2 = vals2.get(self._calib_idx)
                        if raw2 is None:
                            continue
                        exp = _yaw_rot(self._calib_model, raw2)
                        if pv is not None:
                            raw0 = pv.get(self._calib_idx)
                            if raw0 is not None:
                                r0 = _yaw_rot(self._calib_model, raw0)
                                exp = math.degrees(math.atan2(
                                    math.sin(math.radians(r0)) + math.sin(math.radians(exp)),
                                    math.cos(math.radians(r0)) + math.cos(math.radians(exp))))
                        errs.append((ang2 - exp + 180.0) % 360.0 - 180.0)
                    verified = bool(isinstance(self._calib_model, dict) and self._calib_model.get("verified"))
                    need = 8 if verified else 6
                    limit = 60.0 if verified else 32.0
                    if len(errs) >= need:
                        rms_now = math.sqrt(sum(e * e for e in errs) / len(errs))
                        if rms_now > limit:
                            self._log_once("yaw_recal", "玩家朝向字段校准偏差变大，重新校准")
                            self._dbg(["--- %s 朝向校准失效 rms=%.1f°，重新校准" % (time.strftime("%H:%M:%S"), rms_now)])
                            self._calib_model = None
                            self._calib_idx = None
                            self.hint.pop("calib", None)
                            self._save_hint()
                            self._calib_samples = self._calib_samples[-12:]
                            self._calib_prev_vals = None
                            got = _try_calibrate(ylist, self._calib_samples)
                            if got is not None:
                                self._calib_idx, self._calib_model = got
                                self.hint["calib"] = {"idx": self._calib_idx, "model": self._calib_model}
                                self._save_hint()
        if self._calib_model is not None and self._calib_idx is not None:
            raw = yaws[self._calib_idx] if self._calib_idx < len(yaws) else None
            if raw is not None:
                rot = _yaw_rot(self._calib_model, raw)
        if rot is None:
            if moved and move_rot is not None:
                self._last_heading = move_rot
            rot = self._last_heading
        res = {
            "ok": True, "X": X, "Y": Y, "lng": gx, "lat": gy, "rot": rot % 360.0,
            "in_map": ok_map, "yaw": bool(self._calib_model is not None), "moved": moved,
            "ts": now,
        }
        self.last = res
        self._state = "ok"
        self._reset_disc()
        return res

    # ---------- 模块树直达（v9）：角色子系统缓存表 ----------
    def _build_module_hint(self, pid, pm):
        """由 probe_player_module 的结果构造 hint v9（位置 = CachedCharacterLocation.x/y，
        朝向 = CachedCharacterRotation.yaw + 预置校准模型 屏幕朝向 rot = (90 + yaw) mod 360）。返回 (hint, model|None)。"""
        pos = pm["pos"]
        yw = pm.get("yaw")
        yaws = []
        if yw:
            yaws.append({"table": yw["table"], "key": yw["key"], "tt": yw["tt"], "slot": yw["slot"],
                         "sample": yw["sample"]})
        all_fields = []
        for key, tt, slot, val in pos.get("fields") or []:
            all_fields.append({"k": key, "tt": tt, "slot": slot, "v": val})
        if yw:
            for key, tt, slot, val in yw.get("fields") or []:
                if (key or "").lower() == (yw["key"] or "").lower():
                    continue
                all_fields.append({"k": "CachedCharacterRotation." + str(key), "tt": tt, "slot": slot, "v": val})
        gx, gy = pos["mapped_px"]
        basis = {
            "src": "module",
            "pos_named": True,
            "pos_tier": 3,
            "x_key": pos["x_key"], "y_key": pos["y_key"],
            "x_value": pos["x"], "y_value": pos["y"],
            "mapped_px": [gx, gy],
            "transform": "lng=0.0256*X+1e-6*Y+618.021; lat=2e-6*X-0.025601*Y+3978.679",
            "method": "运行时模块树直达角色子系统：%s.CachedCharacterLocation（角色实时位置缓存，与锁定表 LastPrecisePlayerPosX/Y 逐帧一致）" % (pm.get("path"),),
            "map_fit": "由 148 个迷失包裹点位的游戏世界坐标与地图像素拟合，残差中位 0.375px；实机游戏内 M 地图 5 点复核误差 ≤4px",
            "module_path": pm.get("path"),
            "transform_valid": pos.get("b_valid"),
        }
        if yaws:
            basis["yaw_field"] = "%s.yaw（UE 度：x=cos(yaw), y=sin(yaw)；屏幕朝向 = 90°+yaw）" % (
                yw.get("path") or "CharacterOperatorSystem.CachedCharacterRotation")
        hint = {
            "v": 9, "pid": pid, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "src": "module", "path": pm.get("path"),
            "table": pos["table"],
            "x": {"key": pos["x_key"], "tt": pos["x_tt"], "slot": pos["x_slot"]},
            "y": {"key": pos["y_key"], "tt": pos["y_tt"], "slot": pos["y_slot"]},
            "yaw": yaws,
            "yaw_path": yw.get("path") if yw else None,
            "fields": all_fields,
            "basis": basis,
            "sample": {"X": pos["x"], "Y": pos["y"], "Z": pos.get("z"),
                       "table_keys": [f["k"] for f in all_fields]},
        }
        model = None
        if yaws:
            # 实机标定（M 地图箭头角度 p1-p5 验证）：屏幕朝向 rot = (90 + yaw) mod 360
            model = {"unit": "deg", "scale": 1.0, "sign": 1.0, "offset": 90.0, "rms": 0.0, "verified": True}
            hint["calib"] = {"idx": 0, "model": dict(model)}
        return hint, model

    def _lock_module_candidate(self, pid, pm):
        """模块树直达命中：立即锁定（无需等待角色移动、无需遍历 GC 链）。"""
        hint, model = self._build_module_hint(pid, pm)
        pos = pm["pos"]
        yw = pm.get("yaw")
        gx, gy = pos["mapped_px"]
        self.hint = hint
        self.hint_pid = pid
        self.pending = None
        self._calib_idx = 0 if model else None
        self._calib_model = model
        self._calib_samples = []
        self._calib_prev_vals = None
        self._calib_tried = False
        self._save_hint()
        yaw_desc = ("朝向 CachedCharacterRotation.%s=%.2f°（屏幕朝向 = 90°+yaw）" % (yw["key"], yw["sample"])) \
            if yw else "未找到角色朝向字段（朝向先用移动方向估算）"
        self._log("玩家位置已锁定：模块树 %s → %s/%s（表 0x%X），世界坐标 (%.1f, %.1f) → 地图像素 (%.1f, %.1f)；%s；依据：%s；%s" % (
            pm.get("path"), pos["x_key"], pos["y_key"], pos["table"], pos["x"], pos["y"], gx, gy,
            yaw_desc, hint["basis"]["method"], hint["basis"]["map_fit"]))
        rot_fields = [(k, v) for k, tt, sl, v in (yw or {}).get("fields") or [] if (k or "").lower() != (yw or {}).get("key", "").lower()]
        lines = ["--- %s 玩家位置已锁定（模块树直达 v9）" % time.strftime("%H:%M:%S"),
                 "  路径=%s" % pm.get("path"),
                 "  CachedCharacterLocation 0x%X: x=%.3f y=%.3f z=%s → 地图像素 (%.2f, %.2f)" % (
                     pos["table"], pos["x"], pos["y"],
                     ("%.3f" % pos["z"]) if pos.get("z") is not None else "-", gx, gy),
                 ("  CachedCharacterRotation 0x%X: %s=%.3f；%s" % (yw["table"], yw["key"], yw["sample"], rot_fields))
                 if yw else "  未找到 CachedCharacterRotation.yaw",
                 "  依据=%s" % (hint["basis"],)]
        if pm.get("dir"):
            lines.append("  CachedCharacterDirection: x=%.4f y=%.4f z=%.4f" % (
                pm["dir"]["x"], pm["dir"]["y"], pm["dir"]["z"]))
        self._dbg(lines)
        try:
            lock_dump = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "pid": pid, "src": "module",
                "table": pos["table"], "score": None, "dpx": None, "chx": None, "chy": None,
                "coord": {"X": pos["x"], "Y": pos["y"], "Z": pos.get("z"),
                          "x_key": pos["x_key"], "y_key": pos["y_key"]},
                "basis": hint["basis"], "fields": hint["fields"],
                "yaw_candidates": hint["yaw"],
                "neighbors": [{"tag": "CachedCharacterLocation", "addr": pos["table"],
                               "fields": [{"k": k, "tt": tt, "slot": sl, "v": v} for k, tt, sl, v in pos.get("fields") or []]}]
                + ([{"tag": "CachedCharacterRotation", "addr": yw["table"],
                     "fields": [{"k": k, "tt": tt, "slot": sl, "v": v} for k, tt, sl, v in yw.get("fields") or []]}]
                   if yw else []),
                "yaw_named": ([{"tag": "yaw", "table": yw["table"], "key": yw["key"], "tt": yw["tt"],
                                "slot": yw["slot"], "v": yw["sample"], "depth": 0}] if yw else []),
            }
            lock_path = os.path.join(os.path.dirname(self._debug_path) or ".", "player_lock.json")
            tmp = lock_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(lock_dump, f, ensure_ascii=False, indent=1)
            os.replace(tmp, lock_path)
        except Exception:
            pass
        self._state = "ok"
        self._reset_disc()
        self._notify_state()
        return True

    # ---------- discovery ----------
    def _discover(self, pid, khint):
        t0 = time.time()
        self._state = "scanning"
        self._notify_state()
        self._log_once("scan_start", "首次同步玩家位置：正在定位角色坐标（后台进行，不影响地图使用）")
        k = R.k
        rd = self._reader_fn() if self._reader_fn else L.FastReader(k)
        if not self._reader_fn:
            rd.PAGE = 32768
            rd.MAX_PAGES = 8192   # 256MB 页缓存：GC 链遍历时每个 32KB 页只远程读一次（4KB 页缓存时百万对象需几十万次 RPM）

        # 第零步（最快）：运行时模块树直达角色子系统（_SP → ModuleManager → CurrentModule → SubModules → RoleManager
        # → SubSystems → CharacterOperatorSystem → CachedCharacterLocation / CachedCharacterRotation），毫秒级，
        # 不需要读 GC 链头、更不需要遍历整个 Lua 堆；只有模块树结构不可用/变化时才回退到 probe_sp_tree + GC 链扫描。
        try:
            pm = probe_player_module(rd, khint)
        except Exception as e:
            pm = {"ok": False, "reason": "error", "lines": ["probe_player_module 异常：%r" % (e,)]}
        if self.stop_event.is_set():
            self._state = "idle"
            return False
        if pm.get("ok"):
            self._write_role_dump(["--- %s 模块树直达角色子系统（v9）" % time.strftime("%H:%M:%S")]
                                  + list(pm.get("lines") or []))
            self._lock_module_candidate(pid, pm)
            return True
        reason = pm.get("reason")
        if reason in ("not_in_world", "invalid_transform"):
            self._write_role_dump(["--- %s 模块树直达未就绪（%s）" % (time.strftime("%H:%M:%S"), reason)]
                                  + list(pm.get("lines") or []))
            if reason == "not_in_world":
                self._log_once("mod_wait", "玩家位置同步：大世界模块尚未加载（标题/菜单/切换场景中），进入游戏世界后自动定位")
            else:
                self._log_once("mod_wait", "玩家位置同步：角色变换缓存尚未就绪，稍后自动重试")
            self._state = "wait_locate"
            self._bump_disc(cap=8.0)
            self._notify_state()
            return False
        # 模块树不可用 / 结构不符：记录诊断并回退到旧的探测 + GC 链遍历兜底
        self._write_role_dump(["--- %s 模块树直达失败（%s）" % (time.strftime("%H:%M:%S"), reason or "?")]
                              + list(pm.get("lines") or []))

        st = int(khint["state"])
        g_off = int(khint.get("g_off", 24) or 24)
        allgc_off = int(khint.get("allgc_off", 0xE8) or 0)
        gb_ = rd.read(st + g_off, 8)
        if len(gb_) < 8:
            self._log_once("state_bad", "玩家位置定位：无法读取 Lua 状态机（等待下一次进度读取后重试）")
            self._state = "wait_locate"
            return False
        G = _u64(gb_, 0)
        if not (0x10000 < G < L._LIMIT):
            self._state = "wait_locate"
            self._bump_disc()
            return False
        gb = rd.read(G, max(0x400, allgc_off + 8))
        head = _u64(gb, allgc_off) if len(gb) >= allgc_off + 8 else 0
        if not (0x10000 < head < L._LIMIT):
            # 兜底：数据驱动挑 GC 链
            try:
                cands0 = L._allgc_candidates(gb, len(gb), rd)
                for c in cands0[:5]:
                    h2 = _u64(gb, c[0])
                    if 0x10000 < h2 < L._LIMIT:
                        allgc_off = c[0]
                        head = h2
                        break
            except Exception:
                pass
        if not (0x10000 < head < L._LIMIT):
            self._log_once("head_bad", "玩家位置定位：GC 对象链头无效（等待重新定位）")
            self._state = "wait_locate"
            self._bump_disc()
            return False
        self._head = head
        self._G = G
        self._allgc_off = allgc_off

        # 第一步：快速模块树探测（registry → 全局表 → _SP → ModuleManager/RoleManager/PlayerControl/小地图），毫秒~百毫秒级
        role_yaw = []
        role_tables = []
        fast_cands = []
        try:
            sp = probe_sp_tree(rd, khint, log=self._log)
            self._write_role_dump(sp.get("lines") or [])
            fast_cands = [c for c in (sp.get("cands") or []) if not _is_ticker_cand(c)]
            role_yaw = list(sp.get("role_yaw") or [])
            role_tables = list(sp.get("role_tables") or [])
            if sp.get("ok"):
                self._log("玩家位置定位：模块树探测完成，候选表 %d 个（朝向字段 %d 个，%.2fs）" % (
                    len(fast_cands), len(role_yaw), time.time() - t0))
            else:
                self._log("玩家位置定位：模块树探测未命中（%.2fs），将使用 GC 链扫描" % (time.time() - t0))
        except Exception as e:
            self._log("玩家位置定位：模块树探测异常：%r" % (e,))
            self._write_role_dump(["probe_sp_tree 异常: %r" % (e,)])
        if self.stop_event.is_set():
            self._state = "idle"
            return False
        if fast_cands:
            self.pending = {"pid": pid, "cands": fast_cands, "parents": {}, "children": {},
                            "role_tables": role_tables, "role_yaw": role_yaw,
                            "rd": rd, "sweeps": 0, "started": time.time(), "last_sweep": time.time() - 1.0,
                            "logged_wait": False, "khint": khint,
                            "need_scan": True, "scan_after": 5.0, "head": head, "G": G, "allgc_off": allgc_off,
                            "scan_done": False, "scan_steps": 0, "scan_rounds": 0, "scan_retry_at": 0.0,
                            "scan_busy": False}
            self._state = "watching"
            self._notify_state()
            self._log("玩家位置定位：已从模块树找到 %d 个坐标候选（等待角色移动；若 5 秒未锁定会自动补充扫描）" % len(fast_cands))
            self._reset_disc()
            return True

        # 第二步：模块树没找到可用候选 → 后台（独立子进程内）遍历 GC 链
        return self._run_gc_scan_new(pid, khint, rd, head, G, allgc_off, role_tables, role_yaw, t0)

    def _new_gc_reader(self):
        try:
            r = L.FastReader(R.k)
            r.PAGE = 32768
            r.MAX_PAGES = 8192
            return r
        except Exception:
            return None

    def _fresh_gc_head(self, rd, pend):
        G = pend.get("G")
        ago = int(pend.get("allgc_off") or 0)
        if G and ago:
            try:
                gb = rd.read(G, max(0x400, ago + 8))
                if len(gb) >= ago + 8:
                    h = _u64(gb, ago)
                    if 0x10000 < h < L._LIMIT:
                        return h
            except Exception:
                pass
        return pend.get("head")

    def _gc_walk_retry(self, pend, max_tries=3, min_steps=5000, tag="遍历"):
        """沿 GC 链遍历候选表。游戏线程在同时分配/回收 Lua 对象，直接走链偶尔会中途断开（只走几百个对象）；
        遇到明显不完整（对象数 < min_steps）就换新的读取缓存和最新链头重试，最多 max_tries 次。
        返回 (cands, parents, children, stats, rd)。"""
        cands, parents, children = [], {}, {}
        best_steps = 0
        best_extra = {}
        used = 0
        for att in range(max_tries):
            if self.stop_event.is_set():
                break
            rdx = self._new_gc_reader() or pend.get("rd")
            if rdx is None:
                break
            head = self._fresh_gc_head(rdx, pend)
            used += 1
            try:
                c, pa, ch, st = scan_candidates(rdx, head, stop_event=self.stop_event, log=self._log)
            except Exception as e:
                self._log("玩家位置定位：%s异常：%r" % (tag, e))
                c, pa, ch, st = [], {}, {}, {}
            finally:
                # 遍历完成立即释放大页缓存（峰值约 190MB，锁定后长期保留没有意义）
                try:
                    if rdx is not None and getattr(rdx, "_pages", None):
                        rdx._pages.clear()
                except Exception:
                    pass
            steps = int(st.get("steps", 0) or 0)
            extra = {k2: v2 for k2, v2 in (st or {}).items() if k2 != "steps"}
            existing = {x.get("table") for x in cands}
            for item in c:
                if item.get("table") not in existing:
                    existing.add(item.get("table"))
                    cands.append(item)
            for k, v in (pa or {}).items():
                parents.setdefault(k, v)
            for k, v in (ch or {}).items():
                children.setdefault(k, v)
            if steps >= best_steps:
                best_steps = steps
                best_extra = extra
                pend["rd"] = rdx
            if steps >= min_steps:
                break
            if att + 1 < max_tries and not self.stop_event.is_set():
                time.sleep(0.3)
        stats_out = {"steps": best_steps, "tries": used}
        stats_out.update({k2: v2 for k2, v2 in best_extra.items() if k2 not in stats_out})
        return cands, parents, children, stats_out, pend.get("rd")

    def _run_gc_scan_new(self, pid, khint, rd, head, G, allgc_off, role_tables, role_yaw, t0):
        self._state = "scanning"
        self._notify_state()
        self._log("玩家位置定位：GC 链 0x%X（G=0x%X allgc_off=0x%X），开始遍历（后台进行，预计 10~20 秒）…" % (
            head, G, allgc_off))
        pend0 = {"rd": rd, "head": head, "G": G, "allgc_off": allgc_off}
        cands, parents, children, stats, rd2 = self._gc_walk_retry(pend0, max_tries=3, min_steps=5000, tag="遍历")
        if self.stop_event.is_set():
            self._state = "idle"
            return False
        steps = int(stats.get("steps", 0) or 0)
        n_pos = sum(1 for c in cands if c.get("pos_named"))
        self._log("玩家位置定位：遍历 %d 个对象，候选表 %d 个（显式位置字段 %d 个；%.1fs，尝试 %d 次），等待角色移动以确认…" % (
            steps, len(cands), n_pos, time.time() - t0, stats.get("tries", 1)))
        if not cands:
            wl = stats.get("weak") or []
            self._dbg(["--- %s 玩家位置：遍历 %d 个对象没有「字段名成对」的角色位置表（未命名数值对示例 %d 个：%s）" % (
                time.strftime("%H:%M:%S"), steps, len(wl),
                [(hex(x[0]), x[1], x[2], x[3], x[4]) for x in wl[:8]])])
            self._log("玩家位置定位：没有找到字段名成对的角色位置字段（不会把收益/计时等其他数字当成坐标）；角色在城内移动几步后会自动重试")
            self._state = "none"
            self._last_disc = time.time()
            self._bump_disc()
            return False
        self.pending = {"pid": pid, "cands": cands, "parents": parents, "children": children,
                        "role_tables": role_tables or [], "role_yaw": role_yaw or [],
                        "rd": rd2 or rd, "sweeps": 0, "started": time.time(), "last_sweep": time.time() - 1.0,
                        "logged_wait": False, "khint": khint,
                        "need_scan": False, "head": head, "G": G, "allgc_off": allgc_off,
                        "scan_done": True, "scan_steps": steps, "scan_rounds": 1, "scan_retry_at": 0.0,
                        "scan_busy": False}
        self._state = "watching"
        self._notify_state()
        self._reset_disc()
        return True

    def _run_gc_scan_merge(self, pend):
        """模块树候选在几秒内没有被角色移动确认时：补充遍历 GC 链并合并候选（链断开会换新缓存重试）。"""
        if pend.get("scan_busy") or self.stop_event.is_set():
            return
        head, G, ago = pend.get("head"), pend.get("G"), pend.get("allgc_off")
        if not ((head or G) and ago):
            pend["need_scan"] = False
            return
        pend["scan_busy"] = True
        self._state = "scanning"
        self._notify_state()
        t0 = time.time()
        rounds = int(pend.get("scan_rounds", 0) or 0)
        self._log("玩家位置定位：模块树候选暂未锁定，开始补充遍历 Lua 对象（第 %d 轮，后台进行，不影响地图使用）…" % (rounds + 1))
        try:
            cands, parents, children, stats, rd2 = self._gc_walk_retry(pend, max_tries=3, min_steps=5000, tag="补充扫描")
        except Exception as e:
            self._log("玩家位置定位：补充扫描异常：%r" % (e,))
            cands, parents, children, stats = [], {}, {}, {"steps": 0, "tries": 0}
        finally:
            pend["scan_busy"] = False
        if self.stop_event.is_set():
            return
        existing = {c.get("table"): c for c in (pend.get("cands") or [])}
        added = 0
        for c in cands:
            if c.get("table") not in existing:
                existing[c.get("table")] = c
                pend["cands"].append(c)
                added += 1
        for k, v in (parents or {}).items():
            pend["parents"].setdefault(k, v)
        for k, v in (children or {}).items():
            pend["children"].setdefault(k, v)
        pend["rd"] = rd2 or pend.get("rd")
        steps = int(stats.get("steps", 0) or 0)
        best = max(int(pend.get("scan_steps", 0) or 0), steps)
        pend["scan_steps"] = best
        pend["scan_rounds"] = rounds + 1
        pend["scan_retry_at"] = time.time() + 6.0
        pend["scan_done"] = True
        # 链没走完（对象数太少）且还没到 3 轮：保留 need_scan，由 update() 隔 6 秒自动重试
        pend["need_scan"] = bool(steps < 5000 and (rounds + 1) < 3)
        self._state = "watching"
        self._notify_state()
        if steps < 5000:
            self._log("玩家位置定位：GC 链遍历不完整（只读到 %d 个对象，游戏同时在回收对象），稍后会自动重试（已试 %d 次）" % (
                steps, stats.get("tries", 1)))
        else:
            n_pos = sum(1 for c in pend.get("cands") or [] if c.get("pos_named"))
            self._log("玩家位置定位：遍历 %d 个对象，新增候选表 %d 个（共 %d 个，显式位置字段 %d 个，%.1fs），角色移动几步后自动锁定…" % (
                steps, added, len(pend["cands"]), n_pos, time.time() - t0))

    def _write_role_dump(self, lines):
        """把模块树探测结果写到 cache/player_role.txt，便于排查角色位置 / 朝向字段（不影响主流程）。"""
        try:
            path = os.path.join(os.path.dirname(self._debug_path) or ".", "player_role.txt")
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("--- %s 模块树探测\n" % time.strftime("%H:%M:%S"))
                for ln in lines:
                    f.write(str(ln) + "\n")
        except Exception:
            pass

    def _watch_once(self):
        pend = self.pending
        if not pend:
            return None
        rd = pend["rd"]
        now = time.time()
        cands = pend["cands"]
        # 收集所有候选的 x / y 槽位，按页合并读取（候选几千个时也只需要读少量 4KB 页）
        specs = []
        seen_slots = set()
        for c in cands:
            if c.get("dead"):
                continue
            fx, fy = c["x"], c["y"]
            for s_, tt_ in ((fx[2], fx[1]), (fy[2], fy[1])):
                if s_ not in seen_slots:
                    seen_slots.add(s_)
                    specs.append((s_, tt_))
        vals = _bulk_read_slots(rd, specs) if specs else {}
        best = None
        alive = 0
        alive_c = [c for c in cands if not c.get("dead")]
        has_player = any(int(c.get("pos_tier") or 0) >= 3 for c in alive_c)
        has_strict = any(int(c.get("pos_tier") or 0) >= 2 for c in alive_c)
        has_strong = any(c.get("pos_named") for c in alive_c)
        for c in cands:
            if c.get("dead"):
                continue
            tier0 = int(c.get("pos_tier") or 0)
            if has_player and tier0 < 3:
                continue   # 有显式的 PlayerPosX/PlayerPosY 表时，绝不再考虑通用 PosX/PosY、x/y 表
            if has_strict and tier0 < 2:
                continue
            if has_strong and not c.get("pos_named"):
                continue   # 已有字段名明确的位置表，不再考虑未命名 x/y / 模块树候选
            fx, fy = c["x"], c["y"]
            vx = vals.get(fx[2])
            vy = vals.get(fy[2])
            if vx is None or vy is None:
                c["dead"] = True
                continue
            alive += 1
            lx, ly = c.get("lx"), c.get("ly")
            c["lx"], c["ly"] = vx, vy
            if lx is None or ly is None:
                continue
            chx = abs(vx - lx)
            chy = abs(vy - ly)
            if chx < 0.25 and chy < 0.25:
                continue
            # 变化过大（计时器/动画跳变）或数值越界：不算移动，并清空累计
            if chx > 8000 or chy > 8000:
                c["moves"] = 0
                c["hist_px"] = 0.0
                continue
            gx, gy = world_to_map(vx, vy)
            if not in_map(gx, gy, 140):
                continue
            ox, oy = world_to_map(lx, ly)
            dpx = math.hypot(gx - ox, gy - oy)
            if dpx < 0.25 or dpx > 600:
                continue
            c["moves"] = int(c.get("moves", 0)) + 1
            # 连续移动累计（中断超过 2.5 秒重新累计，避免陈旧表叠加得分）
            if c.get("hist_move_ts") is not None and now - c["hist_move_ts"] > 2.5:
                c["hist_px"] = 0.0
            c["hist_px"] = float(c.get("hist_px", 0.0)) + dpx
            c["hist_move_ts"] = now
            named = bool(c.get("named"))
            both = (chx >= 0.25 and chy >= 0.25)
            nf = len(c.get("fields") or [])
            score = min(2.5, dpx) + (2.5 if named else 0.0) + (1.0 if both else 0.0)
            if 2 <= nf <= 5:
                score += 0.5
            tier = int(c.get("pos_tier") or 0)
            if c.get("pos_named"):
                score += 1.2 + 1.2 * tier
            if any(YAW_RE.search(f[0] or "") for f in c.get("fields") or []):
                score += 1.0
            if str(c.get("src") or "").startswith("sp:"):
                score += 0.6
            if int(c.get("moves", 0)) >= 2 or float(c.get("hist_px", 0.0)) >= 1.5:
                score += 0.8
            if best is None or score > best[0]:
                best = (score, c, vx, vy, dpx, chx, chy)
        pend["sweeps"] = pend.get("sweeps", 0) + 1
        pend["last_sweep"] = now
        if cands and alive == 0:
            # 所有候选表的槽位都读不出来了（角色换场景 / 重登后 Lua 表被回收重建）：
            # 不能一直守着空的 pending 等待（旧逻辑会永远停在 watching，既不移动也不重新扫描）。
            self._log_once("cand_all_dead", "玩家位置候选表已全部失效，准备重新定位")
            self._dbg(["--- %s 玩家位置：%d 个候选槽位全部失效（table=0x%X 等），重新定位" % (
                time.strftime("%H:%M:%S"), len(cands), cands[0].get("table", 0))])
            self.pending = None
            self._state = "idle"
            self._reset_disc()
            self._last_disc = time.time() - self._disc_interval + 1.2
            self._notify_state()
            return None
        if best is not None:
            score, c, vx, vy, dpx, chx, chy = best
            # 分级阈值：显式玩家位置字段（tier 3）沿用「两次移动或一次明显位移」；
            # 通用 PosX/PosY（tier 2）和 x/y（tier 1）要求更强的连续移动证据，避免流式区块/物件表随机抖动误锁
            tier = int(c.get("pos_tier") or 0)
            mv = int(c.get("moves", 0))
            hp = float(c.get("hist_px", 0.0))
            if tier >= 3:
                lock_ok = mv >= 2 or (dpx >= 0.8 and hp >= 0.8)
            elif tier == 2:
                lock_ok = mv >= 4 or hp >= 4.0
            else:
                lock_ok = mv >= 3 or hp >= 2.5
            if lock_ok:
                self._lock_candidate(pend, c, score, dpx, chx, chy)
                res = self._read_hint(pend["pid"])
                if res is not None:
                    res["discovered"] = True
                    return res
                return None
        if not pend.get("logged_wait") and now - pend["started"] > 4.0:
            pend["logged_wait"] = True
            self._log_once("watch_wait", "玩家位置候选已就绪：角色移动几步后会自动锁定位置")
        # 长时间未移动：放慢采样并给出诊断
        if now - pend["started"] > 35.0 and not pend.get("slow_logged"):
            pend["slow_logged"] = True
            top = sorted(cands, key=lambda c: (-int(c.get("moves", 0)), -float(c.get("hist_px", 0.0))))[:10]
            named_c = [c for c in cands if c.get("pos_named")]
            self._dbg(["--- %s 玩家位置：35 秒内未发现持续移动的候选（角色可能一直静止）" % time.strftime("%H:%M:%S"),
                       "候选数=%d（其中显式位置字段 %d 个）示例=%s" % (len(cands), len(named_c), [
                           (hex(c["table"]), c.get("src"), c["x"][0], c["y"][0], c.get("lx"), c.get("ly"),
                            c.get("moves"), round(float(c.get("hist_px", 0.0)), 2), bool(c.get("pos_named")))
                           for c in top])])
        return None

    def _lock_candidate(self, pend, c, score, dpx, chx, chy):
        rd = pend["rd"]
        parents = pend.get("parents") or {}
        children = pend.get("children") or {}
        yaws = _find_yaw_fields(rd, c, parents, children)
        # 只有锁定表来自角色模块树（sp: 路径，RoleManager/PlayerControl 等）时，才合并其中「名字像朝向」的
        # 字段（如 Rotation.Yaw）；GC 扫描锁定的位置表绝不混入 role_yaw——那些多是无关配置常量/计时字段
        # （RotateMode / TickTime 等），会被自动校准凑出错误朝向。
        if str(c.get("src") or "").startswith("sp:") and pend.get("role_yaw"):
            seen_y = set((y["table"], y["slot"]) for y in yaws)
            for y in (pend.get("role_yaw") or []):
                if not YAW_RE.search(y.get("key") or "") or _NON_YAW_RE.search(y.get("key") or ""):
                    continue
                key = (y.get("table"), y.get("slot"))
                if key in seen_y:
                    continue
                yaws.append({"table": y["table"], "key": y["key"], "tt": y["tt"], "slot": y["slot"],
                             "sample": y["sample"]})
                seen_y.add(key)
                if len(yaws) >= 40:
                    break
        # 若运行时模块树直达可用、且其角色坐标与 GC 候选一致（≤30m），优先使用真实 yaw 字段
        # （RoleManager → CharacterOperatorSystem.CachedCharacterRotation.yaw，屏幕朝向 = 90°+yaw）
        mod_yaw = None
        kh0 = pend.get("khint")
        if kh0:
            try:
                pm0 = probe_player_module(rd, kh0)
                if pm0.get("ok") and pm0.get("yaw"):
                    p0 = pm0["pos"]
                    if abs(p0["x"] - float(cvx or 0.0)) < 3000.0 and abs(p0["y"] - float(cvy or 0.0)) < 3000.0:
                        mod_yaw = pm0["yaw"]
            except Exception:
                mod_yaw = None
        if mod_yaw is not None:
            yaws = [{"table": mod_yaw["table"], "key": mod_yaw["key"], "tt": mod_yaw["tt"],
                     "slot": mod_yaw["slot"], "sample": mod_yaw["sample"]}] + [
                y for y in yaws if (y.get("table"), y.get("slot")) != (mod_yaw["table"], mod_yaw["slot"])]
        # 锁定表本身的全部数值字段（便于核对 PlayerPosX/Y、LastPrecisePlayerPosX/Y 等原始数值）
        fvals = c.get("fields_val") or {}
        all_fields = []
        for key, tt, slot in (c.get("fields") or []):
            all_fields.append({"k": key, "tt": tt, "slot": slot, "v": fvals.get(key)})
        cvx, cvy = c.get("lx"), c.get("ly")
        try:
            mgx, mgy = world_to_map(float(cvx), float(cvy))
        except Exception:
            mgx = mgy = 0.0
        tier = int(c.get("pos_tier") or 0)
        basis = {
            "src": c.get("src"),
            "pos_named": bool(c.get("pos_named")),
            "pos_tier": tier,
            "x_key": c["x"][0], "y_key": c["y"][0],
            "x_value": cvx, "y_value": cvy,
            "mapped_px": [round(mgx, 2), round(mgy, 2)],
            "transform": "lng=0.0256*X+1e-6*Y+618.021; lat=2e-6*X-0.025601*Y+3978.679",
            "method": ("Lua 表里的显式玩家位置字段（PlayerPosX/PlayerPosY、LastPrecisePlayerPosX/Y 等）"
                       if tier >= 3 else
                       ("Lua 表里的通用位置字段（PosX/PosY 等；当前未见显式 PlayerPos 字段）" if tier == 2 else
                        ("Lua 表里的 x/y 字段（当前未见显式 PlayerPos / Pos 字段）" if tier >= 1 else
                         "角色模块树/通用候选（未找到显式位置字段名）"))),
            "map_fit": "由 148 个迷失包裹点位的游戏世界坐标与地图像素拟合，残差中位 0.375px；实机游戏内 M 地图 5 点复核误差 ≤4px",
        }
        yaw_model = None
        if mod_yaw is not None:
            basis["yaw_field"] = "%s.yaw（UE 度：x=cos(yaw), y=sin(yaw)；屏幕朝向 = 90°+yaw）" % (
                mod_yaw.get("path") or "CharacterOperatorSystem.CachedCharacterRotation")
            yaw_model = {"unit": "deg", "scale": 1.0, "sign": 1.0, "offset": 90.0, "rms": 0.0, "verified": True}
        hint = {
            "v": 9,
            "pid": pend["pid"], "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "table": c["table"],
            "x": {"key": c["x"][0], "tt": c["x"][1], "slot": c["x"][2]},
            "y": {"key": c["y"][0], "tt": c["y"][1], "slot": c["y"][2]},
            "yaw": yaws,
            "fields": all_fields,
            "basis": basis,
            "sample": {"X": cvx, "Y": cvy, "table_keys": [f[0] for f in (c.get("fields") or [])]},
        }
        if mod_yaw is not None:
            hint["yaw_path"] = mod_yaw.get("path")
            hint["calib"] = {"idx": 0, "model": dict(yaw_model)}
        self.hint = hint
        self.hint_pid = pend["pid"]
        self.pending = None
        if yaw_model is not None:
            self._calib_idx = 0
            self._calib_model = dict(yaw_model)
        else:
            self._calib_idx = None
            self._calib_model = None
        self._calib_samples = []
        self._calib_prev_vals = None
        self._calib_tried = False
        self._save_hint()
        self._log("玩家位置已锁定：字段 %s/%s（表 0x%X），世界坐标 (%.1f, %.1f) → 地图像素 (%.1f, %.1f)；依据：%s；%s；朝向候选 %d 个%s" % (
            c["x"][0], c["y"][0], c["table"], float(cvx or 0.0), float(cvy or 0.0), mgx, mgy,
            basis["method"], basis["map_fit"], len(yaws),
            "（含角色子系统真实 yaw 字段）" if yaw_model is not None else ""))
        lines = ["--- %s 玩家位置已锁定 %s" % (time.strftime("%H:%M:%S"), hint["sample"]),
                 "  表=0x%X 字段=%s 得分=%.1f 位移=%.2fpx 候选数=%d" % (c["table"], [f[0] for f in (c.get("fields") or [])], score, dpx, len(pend.get("cands") or [])),
                 "  依据=%s" % (basis,),
                 "  yaw 候选=%s" % [(hex(y["table"]), y["key"], y["sample"]) for y in yaws]]
        lock_dump = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "pid": pend["pid"],
                     "table": c["table"], "score": score, "dpx": dpx, "chx": chx, "chy": chy,
                     "coord": {"X": c.get("lx"), "Y": c.get("ly"), "x_key": c["x"][0], "y_key": c["y"][0]},
                     "basis": basis,
                     "fields": all_fields, "yaw_candidates": yaws,
                     "neighbors": [], "yaw_named": []}
        try:
            lines.extend(_lock_neighbors_dump(rd, c, parents, children, data_out=lock_dump))
        except Exception as e:
            lines.append("  （周边字段转储异常：%r）" % (e,))
        self._dbg(lines)
        try:
            lock_path = os.path.join(os.path.dirname(self._debug_path) or ".", "player_lock.json")
            tmp = lock_path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(lock_dump, f, ensure_ascii=False, indent=1)
            os.replace(tmp, lock_path)
        except Exception:
            pass

    # ---------- main update ----------
    def update(self):
        if self.stop_event.is_set():
            return None
        now = time.time()
        if self._pid is None or now - self._pid_ts >= 0.8:
            self._pid_ts = now
            self._pid = self._pid_fn() or None
        pid = self._pid
        if not pid:
            if self._state != "no_game":
                self._state = "no_game"
                self.last = None
            return None
        if self.hint is not None:
            res = self._read_hint(pid)
            if res is not None:
                return res
            if self.stop_event.is_set():
                return None
        now = time.time()
        if self.pending is not None and str(self.pending.get("pid")) == str(pid):
            pend = self.pending
            elapsed = now - pend.get("started", now)
            if pend.get("need_scan") and not pend.get("scan_busy"):
                due = False
                if not pend.get("scan_done") and elapsed >= float(pend.get("scan_after", 5.0)):
                    due = True
                elif (int(pend.get("scan_steps", 0) or 0) < 5000 and int(pend.get("scan_rounds", 0) or 0) < 3
                      and now >= float(pend.get("scan_retry_at", 0.0) or 0.0)):
                    # 上一轮 GC 链只走了几百个对象（被游戏 GC 打断）→ 隔几秒换新缓存再试，最多 3 轮
                    due = True
                if due:
                    self._run_gc_scan_merge(pend)
                    now = time.time()
            if self.pending is not pend:
                return None
            interval = 0.12 if elapsed < 15 else (0.25 if elapsed < 35 else 0.6)
            if now - pend.get("last_sweep", 0) >= interval:
                return self._watch_once()
            return None
        if now - self._last_disc < self._disc_interval:
            return None
        self._last_disc = now
        pid2, h = self._open_proc(pid)
        if not h:
            if self._state != "no_perm":
                self._state = "no_perm"
            self._log_once("no_perm", "玩家位置同步：读取游戏内存需要管理员权限")
            return None
        kh = self._live_hint_for(pid)
        if not kh:
            if self._state != "wait_locate":
                self._state = "wait_locate"
            self._log_once("wait_locate", "玩家位置同步：等待一次进度读取完成后启用")
            return None
        try:
            self._discover(pid, kh)
        except Exception as e:
            self._log_once("disc_err", "玩家位置定位异常：%r" % (e,))
            self._dbg(["--- %s 玩家位置定位异常: %r" % (time.strftime("%H:%M:%S"), e)])
            self._state = "error"
            self._bump_disc()
        # 刚扫完若候选就绪，本次不阻塞采样；下次 update 再检测
        return None

    def status(self):
        return {"state": self._state, "ok": bool(self.hint is not None and self._state == "ok"),
                "watching": self._state == "watching", "scanning": self._state == "scanning",
                "has_hint": self.hint is not None}

# ------------------------------------------------------------------ 独立子进程模式（--player-track）
def _parent_alive(ppid):
    """父进程（工具主窗口）是否还在；用于主进程异常退出后自动结束追踪子进程。"""
    try:
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.GetLastError.restype = ctypes.c_uint32
        h = k.OpenProcess(0x00100000, False, int(ppid))  # SYNCHRONIZE
        if not h:
            err = int(k.GetLastError() or 0)
            if err in (87, 1168):  # ERROR_INVALID_PARAMETER / ERROR_NOT_FOUND：父进程已不存在
                return False
            return True  # 拿不到句柄（权限等）时保守视为仍在运行
        try:
            k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            r = k.WaitForSingleObject(ctypes.c_void_p(h), 0)
            return r != 0  # WAIT_OBJECT_0(0) = 已退出；WAIT_TIMEOUT(0x102) = 存活
        finally:
            try:
                k.CloseHandle(ctypes.c_void_p(h))
            except Exception:
                pass
    except Exception:
        return True


def _foreground_active():
    """当前前台窗口是否属于游戏或浏览器（地图悬浮窗）：都不是（用户在别的应用里）时追踪器暂停读内存。
    拿不到前台信息（进程查询失败等）时按活跃处理，保证不误停。"""
    try:
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        h = u.GetForegroundWindow()
        if not h:
            return True
        pid = ctypes.c_ulong(0)
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        u.GetWindowThreadProcessId.restype = ctypes.c_ulong
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if not pid.value:
            return True
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        ph = k.OpenProcess(0x1000, False, int(pid.value))
        if not ph:
            return True
        try:
            buf = ctypes.create_unicode_buffer(512)
            sz = ctypes.c_uint32(512)
            k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
            k.QueryFullProcessImageNameW.restype = ctypes.c_int
            if not k.QueryFullProcessImageNameW(ph, 0, buf, ctypes.byref(sz)):
                return True
            name = os.path.basename(buf.value).lower()
        finally:
            try:
                k.CloseHandle(ctypes.c_void_p(ph))
            except Exception:
                pass
        if "silverpalace" in name:
            return True
        if name in ("msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe", "360se.exe", "qqbrowser.exe"):
            return True
        return False
    except Exception:
        return True


def cli_main(argv=None):
    """独立进程运行玩家位置追踪：把位置 / 状态以 JSON 行写到 stdout，供主进程读取。
    放在单独进程里运行是为了让 Lua GC 链扫描（约 10~20 秒）不占用主进程 GIL，界面、控制条和地图页面保持流畅。"""
    argv = list(argv or [])
    ppid = 0
    stopfile = None
    _skip = set()
    for i, a in enumerate(argv):
        if a == "--tier" and i + 1 < len(argv):
            _skip.add(i + 1)
    for i, a in enumerate(argv):
        if a == "--tier" or i in _skip:
            continue
        if stopfile is None and a and (os.sep in a or "/" in a or ":" in a) and not a.isdigit():
            stopfile = a
            continue
        try:
            if not ppid:
                ppid = int(a)
        except Exception:
            continue
    import signal
    real_out = sys.stdout
    try:
        if real_out is not None and hasattr(real_out, "reconfigure"):
            real_out.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        sys.stdout = sys.stderr
    except Exception:
        pass
    lock = threading.Lock()
    stop = threading.Event()

    def emit(obj):
        try:
            data = (json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        except Exception:
            return
        try:
            with lock:
                if real_out is None:
                    stop.set()
                    return
                real_out.write(data.decode("utf-8"))
                real_out.flush()
        except Exception:
            stop.set()

    def on_sig(signum, frame):
        stop.set()

    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
        if sig is not None:
            try:
                signal.signal(sig, on_sig)
            except Exception:
                pass

    if ppid or stopfile:
        def watch_parent():
            while not stop.is_set():
                try:
                    if stopfile and os.path.exists(stopfile):
                        stop.set()
                        break
                except Exception:
                    pass
                if ppid and not _parent_alive(ppid):
                    stop.set()
                    break
                stop.wait(0.08)
        threading.Thread(target=watch_parent, daemon=True).start()

    def log(msg):
        emit({"t": "log", "m": str(msg)[:900]})

    tr = PlayerTracker(log=log, stop_event=stop)
    tr._status_cb = lambda st: emit({"t": "st", "d": st})
    last_st = tr.status()
    emit({"t": "st", "d": last_st})
    last_st_ts = time.time()

    def _emit_pos(d):
        emit({"t": "pos", "d": d})

    def _find_game_win():
        try:
            import ctypes.wintypes as wt
            u = ctypes.windll.user32
            EP = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
            hits = []

            def _cb(h, l):
                if u.IsWindowVisible(h):
                    cls = ctypes.create_unicode_buffer(64)
                    u.GetClassNameW(h, cls, 64)
                    if cls.value == "UnrealWindow":
                        r = wt.RECT()
                        u.GetWindowRect(h, ctypes.byref(r))
                        hits.append(((r.right - r.left) * (r.bottom - r.top), int(h)))
                return True
            u.EnumWindows(EP(_cb), 0)
            return max(hits)[1] if hits else None
        except Exception:
            return None

    def _win_ok(hw):
        try:
            return bool(hw and ctypes.windll.user32.IsWindow(ctypes.c_void_p(int(hw))))
        except Exception:
            return False

    # ---------- 固定方案：纯视觉定位（只截图跟踪位置/朝向，不读游戏内存坐标）；视觉不可用时才回退内存模块树 ----------
    vis = None
    VT = None
    hwnd = None
    try:
        import vision_track as VTmod
        try:
            _cv2, _ = VTmod._cv()
            _cv2.setNumThreads(1)   # 局部小模板匹配单线程，避免 OpenCV 多线程自旋空耗
        except Exception:
            pass
        gray, _mpath = VTmod.load_map_gray()
        idx = VTmod.FeatureIndex(gray, cache_path=os.path.join(P.CACHE, "vision_sift.npz"))
        vis = VTmod.HybridVisionTracker(gray, index=idx)
        VT = VTmod
        log("已启用纯视觉定位：只截图跟踪位置与朝向（不读游戏内存坐标）")
    except Exception as e:
        vis = None
        log("视觉定位不可用（%s），回退内存坐标定位" % str(e)[:80])

    vis_fail_n = 0
    vis_lost_logged = 0.0
    last_heading = None
    last_pos = None
    next_reloc = 0.0

    def _emit_vis(lg, lt, hd):
        nonlocal last_heading
        if hd is not None:
            last_heading = hd
        if last_heading is None:
            last_heading = 0.0
        _emit_pos({"ok": True, "X": 0.0, "Y": 0.0, "lng": lg, "lat": lt, "rot": float(last_heading),
                   "in_map": bool(in_map(lg, lt, 120)), "yaw": bool(hd is not None or last_heading is not None),
                   "moved": True, "src": "vision"})

    while not stop.is_set():
        if not _foreground_active():
            # 游戏和悬浮地图都不在前台（用户切到别的应用）：暂停截屏/读取，等切回再继续
            stop.wait(0.5)
            continue
        if vis is not None:
            try:
                now = time.time()
                if not _win_ok(hwnd):
                    hwnd = _find_game_win()
                frame = None
                try:
                    if hwnd:
                        frame = VT.capture_client_bgr(hwnd)
                except Exception:
                    frame = None
                if frame is not None and ((not vis.anchor_ok) or now >= next_reloc):
                    rr = None
                    try:
                        rr = vis.relocalize(frame, use_prior=bool(vis.anchor_ok))
                    except Exception:
                        rr = None
                    if rr and rr.get("ok"):
                        next_reloc = time.time() + random.uniform(20.0, 40.0)
                        vis_fail_n = 0
                        last_pos = None
                    else:
                        if not vis.anchor_ok:
                            vis_fail_n += 1
                            if time.time() - vis_lost_logged > 8.0:
                                vis_lost_logged = time.time()
                                log("等待小地图可见以完成视觉定位…")
                            stop.wait(0.15)
                            continue
                        next_reloc = time.time() + 0.35
                        stop.wait(0.04)
                        continue
                r = None
                if frame is not None and vis.anchor_ok:
                    try:
                        r = vis.update(frame)
                    except Exception:
                        r = {"ok": False}
                if r and r.get("ok"):
                    vis_fail_n = 0
                    lg, lt = r["lng"], r["lat"]
                    hd = r.get("heading")
                    if hd is None and last_pos is not None:
                        # 箭头图标样式变化导致识别失败时：用移动方向（世界朝向）自校准箭头模板
                        dx = lg - last_pos[0]
                        dy = last_pos[1] - lt
                        if dx * dx + dy * dy >= 2.25:
                            mh = (math.degrees(math.atan2(dx, -dy)) % 360.0)
                            if vis.calibrate_heading_from_motion(frame, mh):
                                try:
                                    r2 = vis.update(frame)
                                except Exception:
                                    r2 = None
                                if r2 and r2.get("ok"):
                                    r, hd = r2, r2.get("heading")
                                    lg, lt = r["lng"], r["lat"]
                                else:
                                    hd = mh
                    _emit_vis(lg, lt, hd)
                    last_pos = (lg, lt)
                    if float(r.get("score") or 0.0) < 0.92 or int(r.get("patches") or 0) < 2:
                        next_reloc = 0.0
                    stop.wait(0.02)
                    continue
                # 局部跟踪失败：下一帧立即 SIFT 重定位（相机转向 / 遮挡 / 切场景）
                vis_fail_n += 1
                next_reloc = 0.0
                if time.time() - vis_lost_logged > 8.0:
                    vis_lost_logged = time.time()
                    log("视觉定位暂时失锁（小地图被遮挡或不在画面），等待画面恢复…")
                stop.wait(0.04)
                continue
            except Exception as e:
                log("视觉定位异常：%r，回退内存坐标定位" % (e,))
                vis = None
        try:
            res = tr.update()
        except Exception as e:
            log("追踪异常：%r" % (e,))
            res = None
        if res is not None:
            emit({"t": "pos", "d": {
                "ok": True, "X": res.get("X"), "Y": res.get("Y"),
                "lng": res.get("lng"), "lat": res.get("lat"), "rot": res.get("rot", 0.0),
                "in_map": bool(res.get("in_map", True)), "yaw": bool(res.get("yaw", False)),
                "moved": bool(res.get("moved", False))}})
        st = tr.status()
        now = time.time()
        if st != last_st or now - last_st_ts >= 1.5:
            last_st = st
            last_st_ts = now
            emit({"t": "st", "d": st})
        stop.wait(0.07)
    return 0


if __name__ == "__main__":
    sys.exit(cli_main(sys.argv[1:]))
