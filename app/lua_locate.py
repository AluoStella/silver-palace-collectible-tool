# -*- coding: utf-8 -*-
"""极速定位（只读，不扫 GB 级堆）：
  1) 优先用上次成功定位留下的「指针槽偏移 + Lua 结构偏移」提示：模块基址 + 槽偏移直接读出
     lua_State*，验证后经注册表（package.loaded）快速查找 4 张状态表（失败再沿 GC 链表），
     游戏重启后仍然有效，通常 1~3 秒；
  2) 没有提示或提示失效时：扫 exe/dll 可写数据区里的指针，按 16MB 私有内存位图过滤 + 并行分块
     验证候选 lua_State；每找到一个合法 lua_State 就用它自己的 global_State 解析目标表
    （lua_State.l_G 固定在偏移 24；global_State 各字段按 Lua 5.4.3 64 位布局校验），
     解析成功即停止扫描；
  3) 解析路径：registry._LOADED（模块表）→ 字段匹配；失败则沿 global_State.allgc(0x70) 的
     GC 链表匹配；仍失败写 cache/locate_debug.txt 供排查。
只读内存，不写、不注入。"""
import array
import bisect
import ctypes
import ctypes.wintypes as w
import os
import struct
import threading
import time

import rediscover as R  # noqa: E402

# ---- Lua 5.4.3（64 位）结构偏移 ----
L_G_OFF = 24            # struct lua_State: global_State *l_G
MAINTHREAD_OFF = 0x108  # struct global_State: lua_State *mainthread
STRT_HASH_OFF = 0x30    # struct global_State: stringtable strt.hash
L_REGISTRY_OFF = 0x40   # struct global_State: TValue l_registry
ALLGC_OFF = 0x70        # struct global_State: GCObject *allgc
REG_GLOBALS_IDX = 2     # LUA_RIDX_GLOBALS

VALID_TT = {4, 0x14, 5, 6, 0x16, 0x26, 0x46, 0x56, 0x66, 7, 8, 0x18, 0x48, 0x58, 9, 0x09, 10, 0x0A}
NEED = ("StaticServerItemMap", "CollectionObjList", "AllFinishedTask", "AllTask", "TaskInstanceID2Data",
        "ObserveCollectionData", "UnlockedTeleportPointList", "TeleportPointInstTable")
MODULE_NAMES = ("WorldCollectionSystem", "TaskInfoSystem", "UrbanMemory", "LocationPointModule")
_BY_LEN = {}
for _n in NEED:
    _BY_LEN.setdefault(len(_n), []).append((_n, _n.encode("ascii")))
_LIMIT = 0x7FFFFFFF0000
_BM_SHIFT = 24  # 16MB 粒度私有内存位图


def _u64(b, o):
    return struct.unpack_from("<Q", b, o)[0]


def _valid_ptr(p):
    return 0x10000 < p < _LIMIT and (p & 7) == 0


class FastReader(object):
    """复用缓冲区的 ReadProcessMemory 封装；测试时可传入 rd=callable(addr,size)->bytes。

    带小块页缓存（默认 1KB）：沿 GC 链表逐个对象读 16 字节头时，同一块内的对象共用一次远程读取，
    把大量零散小读取合并成少量大读取（缓存上限约 4MB，仅在一次定位过程内有效）。
    """

    PAGE = 1024
    MAX_PAGES = 4096

    def __init__(self, k=None, rd=None, cache=True):
        self._k = k
        self._rd = rd
        self._buf = ctypes.create_string_buffer(4096) if rd is None else None
        self._pages = {} if cache else None

    def _raw(self, addr, size):
        if self._rd is not None:
            return self._rd(addr, size)
        got = ctypes.c_size_t(0)
        buf = self._buf if size <= 4096 else ctypes.create_string_buffer(size)
        ok = self._k.ReadProcessMemory(ctypes.c_void_p(R.H), ctypes.c_void_p(addr), buf, size, ctypes.byref(got))
        if got.value == 0:
            return b""
        # 跨未提交页时 ReadProcessMemory 返回 FALSE 但已读出前面可读部分：照样使用这部分数据
        return buf.raw[:got.value]

    def read(self, addr, size):
        if addr is None or addr <= 0 or addr >= _LIMIT or size <= 0 or size > 16 * 1024 * 1024:
            return b""
        pages = self._pages
        if pages is not None and size <= self.PAGE:
            pg = addr & ~(self.PAGE - 1)
            off = addr - pg
            buf = pages.get(pg)
            if buf is None:
                buf = self._raw(pg, self.PAGE)
                if len(pages) >= self.MAX_PAGES:
                    pages.clear()
                pages[pg] = buf
            if off + size <= len(buf):
                return buf[off:off + size]
            if not buf and off >= len(buf):
                return b""
        return self._raw(addr, size)


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", w.DWORD), ("th32ModuleID", w.DWORD), ("th32ProcessID", w.DWORD),
                ("GlblcntUsage", w.DWORD), ("ProccntUsage", w.DWORD),
                ("modBaseAddr", ctypes.c_void_p), ("modBaseSize", w.DWORD),
                ("hModule", ctypes.c_void_p), ("szModule", w.WCHAR * 256), ("szExePath", w.WCHAR * 260)]


def _modules(k, h, pid):
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    k.Module32FirstW.argtypes = [w.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    k.Module32NextW.argtypes = [w.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    snap = k.CreateToolhelp32Snapshot(0x1A, pid)
    mods = []
    if snap and snap != w.HANDLE(-1).value:
        me = MODULEENTRY32W()
        me.dwSize = ctypes.sizeof(me)
        ok = k.Module32FirstW(snap, ctypes.byref(me))
        while ok:
            mods.append((me.szModule, me.modBaseAddr or 0, me.modBaseSize))
            ok = k.Module32NextW(snap, ctypes.byref(me))
        k.CloseHandle(snap)
    return mods


def _writable_regions(k, h, mods):
    """模块映像内可写数据区：[(base, size, mod_name, mod_base), ...]"""
    regs = []
    mbi = R.MBI()
    for nm, b, s in mods:
        addr = b
        end = b + s
        while addr < end:
            if not k.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            rb = mbi.BaseAddress or 0
            rs = mbi.RegionSize
            if rs == 0:
                break
            prot = mbi.Protect & 0xFF
            if prot in (0x04, 0x08, 0x40, 0x80) and mbi.State == 0x1000:
                regs.append((rb, min(rs, max(0, end - rb)), nm, b))
            addr = rb + rs
    return regs


def _private_bitmap(k, h):
    """16MB 粒度的 MEM_PRIVATE 已提交可读位图（8MB），用于快速过滤非堆指针。"""
    bm = bytearray(1 << 23)  # 2^23 × 16MB = 128TB，覆盖到 0x7FFFFFFF0000
    mbi = R.MBI()
    addr = 0x10000
    while addr < _LIMIT:
        if not k.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            addr += 0x10000
            continue
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if size == 0:
            break
        prot = mbi.Protect & 0xFF
        if mbi.State == 0x1000 and mbi.Type == 0x20000 and prot in (0x02, 0x04, 0x08, 0x20, 0x40, 0x80):
            a = max(0, base >> _BM_SHIFT)
            b = min(len(bm) - 1, (base + size - 1) >> _BM_SHIFT)
            if b >= a:
                bm[a:b + 1] = b"\x01" * (b - a + 1)
        nxt = base + size
        if nxt <= addr:
            break
        addr = nxt
    return bm


# ------------------------------------------------------------------ validation
def _tstring_type_ok(rd, p):
    hb = rd.read(p, 16)
    return len(hb) >= 12 and hb[8] in (0x04, 0x14)


def _hash_ok(rd, arr_ptr):
    """字符串哈希表（TString** 数组）：读 2KB 抽样最多 12 个节点，多数指向 TString 即通过。"""
    if not _valid_ptr(arr_ptr):
        return False
    arr = rd.read(arr_ptr, 2048)
    if len(arr) < 2048:
        return False
    ptrs = []
    for j in range(0, 2048, 8):
        p = struct.unpack_from("<Q", arr, j)[0]
        if _valid_ptr(p):
            ptrs.append(p)
    if len(ptrs) < 4:
        return False
    step = max(1, len(ptrs) // 12)
    sample = ptrs[::step][:12]
    ok = 0
    for p in sample:
        if _tstring_type_ok(rd, p):
            ok += 1
    return ok >= max(3, (len(sample) * 3 + 3) // 4)


def _table_header_ok(rd, tptr):
    if not _valid_ptr(tptr):
        return False
    head = rd.read(tptr, 16)
    return len(head) >= 12 and head[8] == 5


def _validate_G(rd, gptr, hash_hint=None):
    """校验 global_State。返回 dict(hash_off, strong) 或 None。

    strong 条件（Lua 5.4.3 64 位真实布局）：
      · 字符串哈希表指针在 +0x30 且抽样通过；
      · l_registry(+0x40) 是 Table（tt=0x45）；
      · mainthread(+0x108) 指向 tt=8 的 lua_State 且其 l_G(+24) == 本 G。
    仅哈希抽样通过但上述不符时返回 strong=False（兼容非标准构建的兜底）。
    """
    if not _valid_ptr(gptr):
        return None
    gb = rd.read(gptr, 0x200)
    if len(gb) < 0x200:
        return None
    offs = []
    if isinstance(hash_hint, int) and 0 <= hash_hint <= 0x1F8 and (hash_hint & 7) == 0:
        offs.append(hash_hint)
    if STRT_HASH_OFF not in offs:
        offs.append(STRT_HASH_OFF)
    offs.extend(o for o in range(0, 0x200 - 8, 8) if o not in offs)
    hash_off = None
    for off in offs:
        if _hash_ok(rd, _u64(gb, off)):
            hash_off = off
            break
    if hash_off is None:
        return None
    if hash_off != STRT_HASH_OFF:
        return {"hash_off": hash_off, "strong": False}
    reg = _u64(gb, L_REGISTRY_OFF)
    ok_reg = gb[L_REGISTRY_OFF + 8] in (0x45, 0x05) and _table_header_ok(rd, reg)
    mt = _u64(gb, MAINTHREAD_OFF)
    ok_mt = False
    if _valid_ptr(mt):
        th = rd.read(mt, 32)
        if len(th) >= 32 and th[8] == 8 and _u64(th, L_G_OFF) == gptr:
            ok_mt = True
    return {"hash_off": hash_off, "strong": bool(ok_reg and ok_mt)}


def _validate_state(rd, state, g_hint=None, hash_hint=None):
    """确认 state 是 lua_State（tt==8、栈字段合理）且 l_G 指向真实的 global_State。

    注意：Lua 5.4.3 的 l_G 在偏移 24；旧实现从偏移 16 开始试，可能把栈指针 top 误认成
    global_State，进而在错误的 G 里按偏移找到某个 GCObject 指针、沿其 next 走一段 GC 链却
    永远找不到目标表。这里优先校验偏移 24 并按 global_State 结构做交叉验证。
    """
    if not _valid_ptr(state):
        return None
    hd = rd.read(state, 0x10)
    if len(hd) < 0x10 or hd[8] != 8:
        return None
    body = rd.read(state, 0x100)
    if len(body) < 0x100:
        return None
    status = body[10]
    allowhook = body[11]
    top = _u64(body, 16)
    stack_last = _u64(body, 40)
    stack = _u64(body, 48)
    plausible = (status <= 6 and allowhook <= 1 and _valid_ptr(stack) and _valid_ptr(top)
                 and _valid_ptr(stack_last) and stack <= top <= stack_last)
    offs = []
    if isinstance(g_hint, int) and 16 <= g_hint <= 0xF8 and (g_hint & 7) == 0:
        offs.append(g_hint)
    for o in (L_G_OFF, 16, 32, 40, 48, 56, 64, 72, 80, 88):
        if o not in offs:
            offs.append(o)
    offs.extend(o for o in range(16, 0x100, 8) if o not in offs)
    strong = None
    weak = None
    for g_off in offs:
        gptr = _u64(body, g_off)
        if not _valid_ptr(gptr):
            continue
        v = _validate_G(rd, gptr, hash_hint)
        if not v:
            continue
        cand = {"state": state, "G": gptr, "g_off": g_off, "hash_off": v["hash_off"]}
        if v["strong"]:
            if plausible:
                return cand
            if strong is None:
                strong = cand
        elif plausible and weak is None:
            weak = cand
    if strong is not None:
        return strong
    return weak


# ------------------------------------------------------------------ table helpers
def _table_head(rd, tptr):
    if not _valid_ptr(tptr):
        return None
    head = rd.read(tptr, 56)
    if len(head) < 56 or head[8] != 5:
        return None
    ls = head[11]
    if ls > 24:
        return None
    return ls, head


def _read_tstring_bytes(rd, kval):
    if not _valid_ptr(kval):
        return None
    kh = rd.read(kval, 24)
    if len(kh) < 24:
        return None
    kt = kh[8]
    if kt == 0x04:
        ln = kh[11]
    elif kt == 0x14:
        ln = _u64(kh, 16)
    else:
        return None
    if ln <= 0 or ln > 256:
        return None
    kb = rd.read(kval + 24, ln)
    if len(kb) < ln:
        return None
    return kb


def _table_string_entries(rd, tptr, max_ls=16, max_len=160):
    """返回表的字符串键条目 [(key_bytes, vtt, vval), ...]；表过大或读取失败返回 None。"""
    th = _table_head(rd, tptr)
    if not th:
        return None
    ls, head = th
    if ls > max_ls:
        return None
    n = 1 << ls
    if n == 0:
        return []
    node = _u64(head, 24)
    if not _valid_ptr(node):
        return None
    nb = rd.read(node, n * 24)
    if len(nb) < n * 24:
        return None
    out = []
    for i in range(n):
        o = i * 24
        ktt = nb[o + 9]
        if ktt != 0x44 and ktt != 0x54:
            continue
        kval = _u64(nb, o + 16)
        if not _valid_ptr(kval):
            continue
        kb = _read_tstring_bytes(rd, kval)
        if kb is None or len(kb) > max_len:
            continue
        out.append((kb, nb[o + 8], _u64(nb, o)))
    return out


def _match_fields(rd, tptr, found, max_ls=16):
    """读表的字符串键，与目标字段名比对（命中才读键内容），结果写入 found[name]=(vtt, vval)。
    ls 过大的表（数万槽以上）直接跳过：目标模块表/子系统表字段都很少。"""
    th = _table_head(rd, tptr)
    if not th:
        return None
    ls, head = th
    if ls > max_ls:
        return ls
    n = 1 << ls
    if n == 0:
        return ls
    node = _u64(head, 24)
    if not _valid_ptr(node):
        return ls
    nb = rd.read(node, n * 24)
    if len(nb) < n * 24:
        return ls
    remain = [nm for nm in NEED if nm not in found]
    if not remain:
        return ls
    for i in range(n):
        o = i * 24
        ktt = nb[o + 9]
        if ktt != 0x44 and ktt != 0x54:
            continue
        kval = _u64(nb, o + 16)
        if not _valid_ptr(kval):
            continue
        kh = rd.read(kval, 24)
        if len(kh) < 24:
            continue
        kt = kh[8]
        if kt == 0x04:
            ln = kh[11]
        elif kt == 0x14:
            ln = _u64(kh, 16)
        else:
            continue
        cands = _BY_LEN.get(ln)
        if not cands:
            continue
        kb = rd.read(kval + 24, ln)
        for nm, nm_b in cands:
            if nm in found or kb != nm_b:
                continue
            found[nm] = (nb[o + 8], _u64(nb, o))
            remain.remove(nm)
            if not remain:
                return ls
    return ls


def _table_entries_count(rd, tptr):
    th = _table_head(rd, tptr)
    if not th:
        return None, []
    ls, head = th
    alimit = struct.unpack_from("<I", head, 12)[0]
    node = _u64(head, 24)
    n = 1 << ls
    cnt = 0
    if node and 0x10000 < node < _LIMIT and n <= 200000:
        nb = rd.read(node, n * 24)
        if len(nb) == n * 24:
            for i in range(n):
                ktt = nb[i * 24 + 9]
                if ktt != 0x00 and ktt != 0x0B:
                    cnt += 1
    return {"lsizenode": ls, "alimit": alimit, "node": node}, cnt


def _hits_ready(rd, hits):
    """4 类目标表都已有高置信候选时返回 True（用于提前结束 GC 链表遍历）。"""
    if not (hits.get("StaticServerItemMap") and hits.get("AllFinishedTask")
            and hits.get("ObserveCollectionData") and hits.get("UnlockedTeleportPointList")):
        return False
    ok = False
    for tp, f in hits["StaticServerItemMap"]:
        if "CollectionObjList" in f and f["StaticServerItemMap"][0] == 0x45:
            info, cnt = _table_entries_count(rd, f["StaticServerItemMap"][1])
            if info and (cnt + (info.get("alimit") or 0)) > 1000:
                ok = True
                break
    if not ok:
        return False
    ok = False
    for tp, f in hits["AllFinishedTask"]:
        if "AllTask" in f and "TaskInstanceID2Data" in f:
            th = _table_head(rd, tp)
            if th and (1 << th[0]) >= 256:
                ok = True
                break
    if not ok:
        return False
    ok = False
    for tp, f in hits["ObserveCollectionData"]:
        if f["ObserveCollectionData"][0] == 0x45:
            info, cnt = _table_entries_count(rd, f["ObserveCollectionData"][1])
            if info and cnt >= 100:
                ok = True
                break
    if not ok:
        return False
    for tp, f in hits["UnlockedTeleportPointList"]:
        if "TeleportPointInstTable" in f and f["UnlockedTeleportPointList"][0] == 0x45:
            info, cnt = _table_entries_count(rd, f["UnlockedTeleportPointList"][1])
            if info and cnt > 0:
                return True
    return False


def _resolve_hits(rd, hits):
    """从命中的字段表里选出 4 组目标表地址；不完整返回 None。"""
    if not hits.get("StaticServerItemMap") or not hits.get("AllFinishedTask"):
        return None
    res = {}
    best_w = None
    for (tp, f) in hits.get("StaticServerItemMap", []):
        if "CollectionObjList" not in f:
            continue
        vt, vv = f["StaticServerItemMap"]
        if vt != 0x45:
            continue
        info, cnt = _table_entries_count(rd, vv)
        if not info:
            continue
        c = cnt + (info.get("alimit") or 0)
        if best_w is None or c > best_w[0]:
            best_w = (c, tp, vv)
    if best_w and best_w[0] > 1000:
        res["wcs"], res["sitemap"], res["sitemap_count"] = best_w[1], best_w[2], best_w[0]
    for (tp, f) in hits.get("AllFinishedTask", []):
        if "AllTask" in f and "TaskInstanceID2Data" in f:
            th = _table_head(rd, tp)
            if th and (1 << th[0]) >= 256:
                res["tis"] = tp
                break
    for (tp, f) in hits.get("ObserveCollectionData", []):
        vt, vv = f["ObserveCollectionData"]
        if vt == 0x45:
            info, cnt = _table_entries_count(rd, vv)
            if info and cnt >= 100:
                res["obs"], res["observe_data"], res["observe_count"] = tp, vv, cnt
                break
    for (tp, f) in hits.get("UnlockedTeleportPointList", []):
        if "TeleportPointInstTable" not in f:
            continue
        vt, vv = f["UnlockedTeleportPointList"]
        if vt == 0x45:
            info, cnt = _table_entries_count(rd, vv)
            if info and cnt > 0:
                res["tps"], res["unlocked_tp"], res["unlocked_count"] = tp, vv, cnt
                break
    if all(x in res for x in ("wcs", "tis", "obs", "tps")):
        return res
    return None


def _collect_hits_from_table_tree(rd, root, hits, max_tables=180, max_depth=3):
    """从模块表出发做浅层 BFS：对每张表做字段匹配，并下钻其子表（SubSystems / TeleportPoint 等）。"""
    seen = {root}
    queue = [(root, 0)]
    visited = 0
    while queue and visited < max_tables:
        t, depth = queue.pop(0)
        if not _valid_ptr(t):
            continue
        visited += 1
        found = {}
        _match_fields(rd, t, found)
        if found:
            for nm in found:
                hits.setdefault(nm, []).append((t, found))
        if depth >= max_depth:
            continue
        ents = _table_string_entries(rd, t, max_ls=12, max_len=96)
        if not ents:
            continue
        for kb, vtt, vval in ents:
            if vtt in (0x45, 0x05) and _valid_ptr(vval) and vval not in seen:
                seen.add(vval)
                queue.append((vval, depth + 1))
    return visited


def _resolve_from_registry(rd, st, log=None, progress=None, t0=None, dbg=None):
    """经 global_State.l_registry → _LOADED / 全局表 找模块表并解析目标表（毫秒级，无需走 GC 链）。"""
    log = log or (lambda *a: None)
    G = st["G"]
    gb = rd.read(G, 0x120)
    if len(gb) < 0x120:
        if dbg is not None:
            dbg.append("G header read failed")
        return None
    if gb[L_REGISTRY_OFF + 8] not in (0x45, 0x05):
        if dbg is not None:
            dbg.append("l_registry tt=0x%02X not table" % gb[L_REGISTRY_OFF + 8])
        return None
    reg = _u64(gb, L_REGISTRY_OFF)
    if not _table_header_ok(rd, reg):
        if dbg is not None:
            dbg.append("l_registry ptr 0x%X not a table" % reg)
        return None
    return _resolve_from_registry_table(rd, reg, log=log, dbg=dbg)


def _module_base(name):
    """模块键名 → 末段名（去目录、去 .lua 后缀、取末段点号名）。"""
    s = name.replace("\\", "/").split("/")[-1]
    if s.lower().endswith(".lua"):
        s = s[:-4]
    elif "." in s:
        s = s.split(".")[-1]
    if s.lower().endswith("lua") and len(s) > 3:
        s = s[:-3].rstrip(".")
    return s


def _module_match(name, base):
    """是否为目标模块表的键名：精确匹配，或带常见前后缀（如 WorldCollectionSystem_C / xxx.worldcollectionsystem）。"""
    if name in MODULE_NAMES or base in MODULE_NAMES:
        return True
    low = base.lower()
    for mn in MODULE_NAMES:
        m = mn.lower()
        if low.startswith(m) or low.endswith(m):
            return True
    return False


def _resolve_from_registry_table(rd, reg, log=None, dbg=None):
    """从 registry 表地址出发，经 _LOADED / 全局表 找模块表并解析目标表。"""
    log = log or (lambda *a: None)
    module_tables = []
    seen_mods = set()
    loaded = None
    ents = _table_string_entries(rd, reg, max_ls=16)
    if ents:
        for kb, vtt, vval in ents:
            if kb == b"_LOADED" and vtt in (0x45, 0x05):
                loaded = vval
                break
    if dbg is not None:
        dbg.append("registry entries=%d loaded=%s" % (len(ents or []), hex(loaded) if loaded else None))
    if loaded:
        lents = _table_string_entries(rd, loaded, max_ls=18, max_len=200)
        if lents is None:
            lents = []
        if dbg is not None:
            dbg.append("_LOADED entries=%d" % len(lents))
        # 关键词模块（例如 .../SM_BW_WorldCollection/SMC_BW_WorldCollection）：对模块表及其子表做 2 层字段匹配
        kw = ("collect", "worldcollect", "observe", "teleport", "taskinfo", "locationpoint")
        kw_tables = []
        for kb, vtt, vval in lents:
            if vtt not in (0x45, 0x05) or not _valid_ptr(vval):
                continue
            nm2 = kb.decode("utf-8", "ignore")
            low2 = nm2.lower()
            if any(k in low2 for k in kw) and vval not in [p for _, p in kw_tables]:
                kw_tables.append((nm2, vval))
        if dbg is not None:
            dbg.append("_LOADED keyword modules(%d)=%s" % (len(kw_tables), [n for n, _ in kw_tables][:24]))
        if kw_tables:
            hits_kw = {}
            for nm2, ptr2 in kw_tables[:40]:
                _collect_hits_from_table_tree(rd, ptr2, hits_kw, max_tables=80, max_depth=2)
            res = _resolve_hits(rd, hits_kw)
            if res:
                log("fast-locate: resolved via _LOADED keyword modules (%d)" % len(kw_tables))
                return res
        for kb, vtt, vval in lents:
            if vtt not in (0x45, 0x05) or not _valid_ptr(vval):
                continue
            name = kb.decode("utf-8", "ignore")
            if _module_match(name, _module_base(name)):
                if vval not in seen_mods:
                    seen_mods.add(vval)
                    module_tables.append((name, vval))
    # 全局表（registry 数组下标 2）
    th = _table_head(rd, reg)
    if th:
        ls_reg, head_reg = th
        arr = _u64(head_reg, 16)
        alimit = struct.unpack_from("<I", head_reg, 12)[0]
        if _valid_ptr(arr) and alimit >= REG_GLOBALS_IDX:
            ab = rd.read(arr, REG_GLOBALS_IDX * 16)
            off = (REG_GLOBALS_IDX - 1) * 16
            if len(ab) >= off + 16 and ab[off + 8] in (0x45, 0x05):
                glob = _u64(ab, off)
                if _table_header_ok(rd, glob):
                    gents = _table_string_entries(rd, glob, max_ls=16, max_len=200)
                    for kb, vtt, vval in (gents or []):
                        if vtt not in (0x45, 0x05) or not _valid_ptr(vval):
                            continue
                        name = kb.decode("utf-8", "ignore")
                        if _module_match(name, _module_base(name)) and vval not in seen_mods:
                            seen_mods.add(vval)
                            module_tables.append((name, vval))
    if dbg is not None:
        dbg.append("module tables: %s" % ([(n, hex(p)) for n, p in module_tables]))
    hits = {}
    for name, ptr in module_tables:
        _collect_hits_from_table_tree(rd, ptr, hits, max_tables=180, max_depth=3)
    res = _resolve_hits(rd, hits)
    if res:
        log("fast-locate: resolved via registry modules")
        return res
    if dbg is not None:
        dbg.append("registry hits=%s" % (sorted(hits.keys()),))
    # 兜底：遍历 _LOADED 的模块表（有上限），直接匹配字段
    if loaded:
        lents = _table_string_entries(rd, loaded, max_ls=18, max_len=200) or []
        hits2 = {}
        cnt = 0
        for kb, vtt, vval in lents:
            if vtt not in (0x45, 0x05) or not _valid_ptr(vval):
                continue
            cnt += 1
            if cnt > 2500:
                break
            found = {}
            _match_fields(rd, vval, found)
            if found:
                for nm in found:
                    hits2.setdefault(nm, []).append((vval, found))
        res = _resolve_hits(rd, hits2)
        if res:
            log("fast-locate: resolved via _LOADED scan")
            return res
        if dbg is not None:
            dbg.append("loaded-scan(%d) hits=%s" % (cnt, sorted(hits2.keys())))
    return None


def _resolve_state_tables(rd, st, log=None, progress=None, t0=None, dbg=None, allgc_off=None, report=None):
    res = _resolve_from_registry(rd, st, log=log, progress=progress, t0=t0, dbg=dbg)
    if res:
        if report is not None:
            report["via"] = "registry"
        res["_allgc_off"] = ALLGC_OFF if allgc_off is None else allgc_off
        return res
    res, ago = _resolve_tables(rd, st["G"], allgc_off, log=log, progress=progress, t0=t0, dbg=dbg, report=report)
    if res:
        res["_allgc_off"] = ago if isinstance(ago, int) else ALLGC_OFF
        return res
    return None


# ------------------------------------------------------------------ GC walk
def _chain_probe(rd, head, max_steps=400):
    """探测一条 GCObject 链：返回 (步数, 表数, tt 种类数, 字符串数)。"""
    cur = head
    steps = 0
    tables = 0
    strings = 0
    kinds = set()
    seen = set()
    while steps < max_steps and cur and cur not in seen:
        if not _valid_ptr(cur):
            break
        seen.add(cur)
        hd = rd.read(cur, 16)
        if len(hd) < 16:
            break
        tt = hd[8] & 0x7F
        if tt not in VALID_TT:
            break
        kinds.add(tt)
        if tt == 5:
            tables += 1
        elif tt == 4 or tt == 0x14:
            strings += 1
        cur = _u64(hd, 0)
        steps += 1
    return steps, tables, len(kinds), strings


def _allgc_candidates(gb, glen, rd, log=None):
    """在 global_State 里找「像 allgc」的 GC 对象链候选 [(off, steps, tables, kinds, strings)]。

    Lua 5.4 各小版本 global_State 布局略有差异（例如 5.4.0~5.4.2 没有 nilvalue 字段，allgc 更靠前），
    不写死偏移：探测 G 前 0x300 字节里每个对齐指针的链特征——真正的 allgc 混杂字符串/表/闭包（tt 种类多、
    字符串占比高），而 gray/weak/allweak 等链几乎全是表。最像 allgc 的排前面。"""
    cands = []
    seen_head = set()
    max_off = min(glen - 8, 0x300)
    for off in range(0, max_off, 8):
        c = _u64(gb, off)
        if not _valid_ptr(c) or c in seen_head:
            continue
        seen_head.add(c)
        steps, tables, kinds, strings = _chain_probe(rd, c)
        if steps >= 60:
            cands.append((off, steps, tables, kinds, strings))
    cands.sort(key=lambda x: (x[3], x[4], x[1], -x[0]), reverse=True)
    return cands


def _walk_gc_chain(rd, head, hits, log, progress, t0, max_steps=6000000):
    """沿一条 GC 对象链遍历，对表做目标字段匹配；4 类目标表齐了提前结束。
    返回 (遍历步数, 停止原因)：end=链自然走完（世界表确实不存在/未加载）、ready=命中已齐提前结束、
    cycle/badptr/readfail=游戏同时在改 GC 链导致中途断开、maxsteps=达上限。"""
    cur = head
    steps = 0
    last_emit = 0.0
    # 防止链上出现环（GC 进行中对象 next 指针变化）时一直空转到上限：
    # Brent 环检测（O(1) 内存、每步一次比较），避免维护几十万个地址的 seen 集合拖慢遍历/占内存
    reason = "end"
    checkpoint = head
    power = 1
    since = 0
    # 内联页缓存读取对象头（16 字节：next 指针 + tt），避免每个对象走一次方法调用与切片分配
    pages = getattr(rd, "_pages", None)
    raw = getattr(rd, "_raw", None)
    page_sz = getattr(rd, "PAGE", 0)
    max_pages = getattr(rd, "MAX_PAGES", 0)
    unpack_next = struct.Struct("<Q").unpack_from
    while cur and steps < max_steps:
        if steps > 0:
            if cur == checkpoint:
                reason = "cycle"
                break
            since += 1
            if since >= power:
                checkpoint = cur
                power <<= 1
                since = 0
        if (cur & 7) or not (0x10000 < cur < _LIMIT):
            reason = "badptr"
            break
        nxt = None
        tt = -1
        if pages is not None:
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
                reason = "readfail"
                break
            nxt = unpack_next(hd, 0)[0]
            tt = hd[8] & 0x7F
        if tt == 5:
            found = {}
            _match_fields(rd, cur, found)
            if found:
                for nm in found:
                    hits.setdefault(nm, []).append((cur, found))
                if _hits_ready(rd, hits):
                    log("fast-locate: 4 张目标表已全部命中，提前结束遍历（第 %d 个对象，%.2fs）" % (steps, time.time() - t0))
                    reason = "ready"
                    break
        steps += 1
        cur = nxt
        if (steps & 4095) == 0:
            time.sleep(0)   # 让出 GIL（sleep(0) 立即让出时间片；不要 sleep(0.001)，Windows 定时器粒度约 15ms 会拖慢首次扫描）
        if progress and (steps % 20000 == 0):
            now = time.time()
            if now - last_emit >= 0.4:
                last_emit = now
                _pcall(progress, "重新定位中：遍历 Lua 对象", "已遍历 %d 个对象，命中 %d 张表（%.1fs）" % (steps, len(hits), now - t0),
                       min(1.0, steps / 600000.0))
    else:
        if steps >= max_steps:
            reason = "maxsteps"
    return steps, reason


def _hits_report(rd, hits, walked=0, reason=""):
    """解析失败时的诊断：逐项列出命中的候选表、表头 ls 与关联表的条目数（供 locate_debug.txt）。"""
    lines = ["  [hits report] walked=%s stop=%s names=%s" % (walked, reason, sorted(hits.keys()))]
    for nm in ("StaticServerItemMap", "AllFinishedTask", "ObserveCollectionData", "UnlockedTeleportPointList"):
        lst = hits.get(nm) or []
        lines.append("    %s: %d hits" % (nm, len(lst)))
        for tp, f in lst[:4]:
            try:
                th = _table_head(rd, tp)
                ls = th[0] if th else -1
            except Exception:
                ls = -1
            extra = []
            for k in NEED:
                if k in f:
                    vt, vv = f[k]
                    desc = None
                    if vt == 0x45:
                        try:
                            info, cnt = _table_entries_count(rd, vv)
                            desc = ("cnt=%d,al=%d" % (cnt, (info or {}).get("alimit") or 0)) if info else "badtable"
                        except Exception:
                            desc = "err"
                    extra.append("%s%s:%s" % (k, "(%02X)" % vt, desc if desc is not None else hex(vv)))
            lines.append("      tp=0x%X ls=%d keys=%s" % (tp, ls, "; ".join(extra)))
    return lines


def _resolve_tables(rd, G, allgc_off, log=print, progress=None, t0=None, dbg=None, report=None, max_tries=2):
    """沿 GC 对象链找目标表。allgc_off 为 None 时数据驱动挑出最像 allgc 的链并依次尝试（最多 12 条）；
    传了 allgc_off（上次命中的偏移）时先沿它走，走不通（链被 GC 换掉 / 中途截短 / 未命中）再退化为数据驱动候选。
    游戏线程同时在分配/回收 Lua 对象，走链偶尔会中途断开（只走几百个甚至几十万个对象就停）；
    未命中且不是自然走完时，换一份新的读取缓存、重新读链头重试（最多 max_tries 次）。
    实机（2026-12-22 游戏重启后）发现同进程里存在多条 GC 对象链表，真正含世界表的链在 400 步探针里
    可能排到第 6~12 位，且链头在 GC 周期之间会变：所以数据驱动模式尝试更多候选、整轮失败后重读 G 再看一轮。"""
    t0 = t0 or time.time()

    def _read_gb():
        g = rd.read(G, 0x1000)
        if len(g) < 0x80:
            g = rd.read(G, 0x400)  # 跨未提交页被截断时退回小范围读
        return g

    gb = _read_gb()
    if len(gb) < 0x80:
        return None, None
    glen = len(gb)
    hint_off = allgc_off if (isinstance(allgc_off, int) and 0 <= allgc_off <= glen - 8) else None
    best_walk = 0
    best_reason = None
    last_hits = {}

    def _walk_one(off, tries_local):
        """走一条偏移上的链（必要时重试）。命中返回 (res, hits)；未命中返回 (None, hits)。"""
        nonlocal best_walk, best_reason
        hits = {}
        tries = max(1, int(tries_local))
        for att in range(tries):
            rdx = rd
            if att > 0:
                try:
                    rdx = FastReader(k=getattr(rd, "_k", None), rd=getattr(rd, "_rd", None), cache=True)
                    rdx.PAGE = getattr(rd, "PAGE", rdx.PAGE)
                    rdx.MAX_PAGES = getattr(rd, "MAX_PAGES", rdx.MAX_PAGES)
                except Exception:
                    rdx = rd
            # 每次重试都重新读一遍链头（GC 在进行中链头可能已变化）
            gb_now = gb if att == 0 else _read_gb()
            head = _u64(gb_now, off) if len(gb_now) >= off + 8 else 0
            if not _valid_ptr(head):
                return None, hits
            hits_att = {}
            n, reason = _walk_gc_chain(rdx, head, hits_att, log if att == 0 else (lambda *a: None),
                                       progress if att == 0 else None, t0)
            for nm, lst in hits_att.items():
                cur = hits.setdefault(nm, [])
                seen_tp = {x[0] for x in cur}
                for item in lst:
                    if item[0] not in seen_tp:
                        cur.append(item)
                        seen_tp.add(item[0])
            if n > best_walk:
                best_walk, best_reason = n, reason
            log("fast-locate: chain@0x%X walked %d objects in %.1fs (try %d stop=%s); hits=%s" % (
                off, n, time.time() - t0, att + 1, reason, sorted(hits.keys())))
            res = _resolve_hits(rdx, hits)
            if res:
                if report is not None:
                    report["resolved_off"] = off
                    report["walked"] = n
                    report["hits"] = sorted(hits.keys())
                return res, hits
            if reason == "end" and n >= 5000:
                break   # 链自然走完仍不完整：表确实空/未加载，重试无意义
        return None, hits

    def _run_pass(offs, tries_local):
        nonlocal last_hits
        for off in offs:
            res, hits = _walk_one(off, tries_local)
            if res:
                return res, off
            if hits:
                last_hits = hits
            if dbg is not None:
                dbg.extend(_hits_report(rd, hits, best_walk, best_reason or ""))
        return None, None

    # 1) 上次命中的偏移优先（快路径）
    if hint_off is not None:
        res, roff = _run_pass([hint_off], max_tries)
        if res:
            return res, roff
    # 2) 数据驱动候选（最多 12 条）
    cands = []
    try:
        ct = _allgc_candidates(gb, glen, rd)
    except Exception:
        ct = []
    if ct:
        if hint_off is None:
            log("fast-locate: GC 链候选 %s" % (
                ["off=0x%X steps=%d tables=%d kinds=%d strings=%d" % c for c in ct[:6]],))
        cands = [c[0] for c in ct[:12] if c[0] != hint_off]
        res, roff = _run_pass(cands, max_tries)
        if res:
            return res, roff
    # 3) 整轮未命中：重读 G 重新挑链再试一轮（GC 模式切换 / 整轮回收后链表可能已变）
    gb2 = _read_gb()
    if len(gb2) >= 0x80:
        try:
            ct2 = _allgc_candidates(gb2, len(gb2), rd)
        except Exception:
            ct2 = []
        cands2 = [c[0] for c in ct2[:12] if c[0] != hint_off]
        if cands2 and cands2 != cands:
            log("fast-locate: GC 链第一轮未命中，重读 G 后再试一轮（候选 %s）" % (
                ["off=0x%X kinds=%d strings=%d" % (c[0], c[3], c[4]) for c in ct2[:6]],))
            res, roff = _run_pass(cands2, max_tries)
            if res:
                return res, roff
    if report is not None:
        report["walked"] = best_walk
        report["stop"] = best_reason
        report["hits"] = sorted(last_hits.keys())
        report["hits_any"] = bool(last_hits)
        # 记录命中字段的原始 TValue（表地址），冷却期间可快速检查世界数据是否已加载
        probe = []
        for nm2 in ("StaticServerItemMap", "ObserveCollectionData", "UnlockedTeleportPointList", "AllFinishedTask"):
            for tp2, f2 in (last_hits.get(nm2) or [])[:3]:
                if nm2 in f2:
                    try:
                        probe.append([nm2, int(f2[nm2][0]), int(f2[nm2][1])])
                    except Exception:
                        pass
        report["probe"] = probe
    fallback_off = hint_off if hint_off is not None else (cands[0] if cands else None)
    return None, fallback_off

# ------------------------------------------------------------------ debug dump
def _debug_path():
    try:
        cache = R.P.CACHE
    except Exception:
        cache = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cache")
    try:
        os.makedirs(cache, exist_ok=True)
    except Exception:
        pass
    return os.path.join(cache, "locate_debug.txt")


_debug_rej = [0]


def _debug_reset(tag=""):
    _debug_rej[0] = 0
    try:
        with open(_debug_path(), "w", encoding="utf-8") as f:
            f.write("=== locate debug %s %s ===\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), tag))
    except Exception:
        pass


def _vg_detail(rd, gptr, hash_hint=None):
    """给诊断用：说明一个候选 G 指针为何未通过 _validate_G。"""
    try:
        if not _valid_ptr(gptr):
            return "gptr invalid 0x%X" % gptr
        gb = rd.read(gptr, 0x200)
        if len(gb) < 0x200:
            return "gptr read fail len=%d" % len(gb)
        h30 = _u64(gb, 0x30)
        ok30 = _hash_ok(rd, h30) if _valid_ptr(h30) else False
        pass_offs = []
        for off in range(0, 0x200 - 8, 8):
            pp = _u64(gb, off)
            if _valid_ptr(pp) and _hash_ok(rd, pp):
                pass_offs.append(off)
        reg = _u64(gb, L_REGISTRY_OFF)
        reg_tt = gb[L_REGISTRY_OFF + 8]
        reg_ok = _table_header_ok(rd, reg)
        mt = _u64(gb, MAINTHREAD_OFF)
        mt_desc = "mt=0x%X" % mt
        if _valid_ptr(mt):
            mh = rd.read(mt, 32)
            if len(mh) >= 32:
                mt_desc = "mt=0x%X tt=%d mt_lG=0x%X" % (mt, mh[8], _u64(mh, L_G_OFF))
        return ("hash30=0x%X ok30=%s pass_offs=%s reg=0x%X reg_tt=0x%02X reg_ok=%s %s" % (
            h30, ok30, [hex(o) for o in pass_offs[:8]], reg, reg_tt, reg_ok, mt_desc))
    except Exception as e:
        return "detail err %r" % (e,)


def _debug_reject(rd, state):
    """记录未通过校验但像 lua_State 的候选（栈字段合理或 l_G@24 是有效指针），最多 40 个。"""
    try:
        sb = rd.read(state, 0x100)
        if len(sb) < 0x60:
            return
        status = sb[10]
        allowhook = sb[11]
        top = _u64(sb, 16)
        sl = _u64(sb, 40)
        stk = _u64(sb, 48)
        plausible = (status <= 6 and allowhook <= 1 and _valid_ptr(top) and _valid_ptr(sl)
                     and _valid_ptr(stk) and stk <= top <= sl)
        lg = _u64(sb, L_G_OFF)
        if not (plausible or _valid_ptr(lg)):
            return
        if _debug_rej[0] >= 40:
            return
        _debug_rej[0] += 1
        lines = []
        lines.append("\n--- REJECT 0x%X plausible=%s hd_tt=%s ---" % (state, plausible, sb[8]))
        lines.append("status=%d allowhook=%d nci=%d top=0x%X stack_last=0x%X stack=0x%X" % (
            status, allowhook, struct.unpack_from("<H", sb, 12)[0], top, sl, stk))
        lines.append("  l_G@0x18 = 0x%X : %s" % (lg, _vg_detail(rd, lg)))
        for o in (16, 32, 56, 64, 72, 80, 88):
            lines.append("  state+0x%02X = 0x%X" % (o, _u64(sb, o)))
        with open(_debug_path(), "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def _debug_dump(rd, st, modname, slot_off, dbg, note=""):
    try:
        lines = []
        state = st["state"]
        G = st["G"]
        lines.append("\n--- state 0x%X (%s+0x%X) note=%s ---" % (state, modname, slot_off, note))
        lines.append("g_off=0x%X hash_off=0x%X G=0x%X" % (st["g_off"], st["hash_off"], G))
        sb = rd.read(state, 0x100)
        if len(sb) >= 0x60:
            lines.append("state status=%d allowhook=%d nci=%d" % (sb[10], sb[11], struct.unpack_from("<H", sb, 12)[0]))
            lines.append("state qwords 0x10..0x60: " + " ".join("%02X=%X" % (o, _u64(sb, o)) for o in range(0x10, 0x60, 8)))
        gb = rd.read(G, 0x800)
        if len(gb) >= 0x120:
            lines.append("G+0x30(hash)=0x%X nuse=%d size=%d | l_registry ptr=0x%X tt=0x%02X" % (
                _u64(gb, 0x30), struct.unpack_from("<I", gb, 0x38)[0], struct.unpack_from("<I", gb, 0x3C)[0],
                _u64(gb, 0x40), gb[0x48]))
            lines.append("G+0x70(allgc)=0x%X +0x80(finobj)=0x%X +0xB0(tobefnz)=0x%X +0xB8(fixedgc)=0x%X +0x108(mainthread)=0x%X" % (
                _u64(gb, 0x70), _u64(gb, 0x80), _u64(gb, 0xB0), _u64(gb, 0xB8), _u64(gb, 0x108)))
            mt = _u64(gb, 0x108)
            if _valid_ptr(mt):
                mh = rd.read(mt, 32)
                if len(mh) >= 32:
                    lines.append("mainthread tt=%d l_G=0x%X" % (mh[8], _u64(mh, L_G_OFF)))
            h70 = _u64(gb, 0x70)
            if _valid_ptr(h70):
                lines.append("allgc@0x70 head=0x%X probe=%s" % (h70, _chain_probe(rd, h70)))
            cands = []
            for off in range(0, min(0x800, len(gb) - 7), 8):
                c = _u64(gb, off)
                if not _valid_ptr(c):
                    continue
                pr = _chain_probe(rd, c)
                if pr[0] >= 100:
                    cands.append((pr, off))
            cands.sort(key=lambda x: (x[0][2], x[0][3], x[0][0]), reverse=True)
            lines.append("chain candidates: %s" % (
                ["off=0x%X steps=%d tbl=%d kinds=%d str=%d" % (o, pr[0], pr[1], pr[2], pr[3]) for pr, o in cands[:10]],))
        for d in (dbg or []):
            lines.append("  dbg: " + str(d))
        with open(_debug_path(), "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ locate
def _make_hint(mod, modbase, loc, st, allgc_off, state=None):
    h = {"mod": mod, "off": int(loc - modbase), "g_off": int(st["g_off"]),
         "hash_off": int(st["hash_off"]), "allgc_off": int(allgc_off)}
    if state is not None:
        h["state"] = int(state)
    return h


def locate_from_hint(rd, mods, hint, log=print, progress=None, report=None):
    """用上次成功定位的提示直接找 lua_State 并解析 4 张表。

    提示有两种来源：模块槽（mod+off）优先；模块槽缺失/失效时用上次记录的 state 绝对地址
    （堆布局稳定的机器上跨会话仍有效；验证不通过会自动回到完整定位）。
    解析不到时返回 {"_no_tables": True, "_stale": bool, ...}：_stale=True 表示该状态机的 GC 链里
    能找到目标字段名的表（但数据为空/不完整）——通常是回标题/重登后世界数据被清空或重建到了新的
    Lua 状态机，需要重新定位；_stale=False 表示连目标表字段都不存在（世界尚未加载，可快速跳过）。"""
    if not isinstance(hint, dict):
        return None
    rep = report if report is not None else {}
    nm = hint.get("mod")
    off = hint.get("off")
    t0 = time.time()
    base = None
    slot = None
    state = None
    if nm and isinstance(off, int):
        for m, b, s in mods:
            if m.lower() == str(nm).lower():
                base = b
                break
        if base is not None:
            slot = base + off
            ptr = rd.read(slot, 8)
            if len(ptr) >= 8:
                state = struct.unpack("<Q", ptr)[0]
    if state is None and isinstance(hint.get("state"), int):
        state = hint["state"]
        log("fast-locate: 尝试上次记录的状态机地址 0x%X" % state)
    if state is None:
        return None
    if progress:
        progress("重新定位中：使用上次定位信息", "验证内存地址（通常 1~3 秒）")
    st = _validate_state(rd, state, hint.get("g_off"), hint.get("hash_off"))
    if not st:
        # 标准校验未过：按数据驱动再试一次（G / registry 偏移与默认布局不同时也能用）
        ev = _probe_state_datadriven(rd, state)
        if not ev:
            return None
        res = _resolve_from_registry_table(rd, ev["reg_table"], log=log)
        if not res:
            # registry 里没有目标模块（例如该 Lua 版本的全局表/模块注册方式不同）→ 走 GC 对象链
            ago_h = hint.get("allgc_off") if isinstance(hint.get("allgc_off"), int) else None
            res, ago2 = _resolve_tables(rd, ev["G"], ago_h, log=log, progress=progress, t0=t0)
            if res:
                h2 = {"state": int(state), "g_off": int(ev["g_off"]),
                      "hash_off": int(hint.get("hash_off", STRT_HASH_OFF)),
                      "allgc_off": int(ago2 if isinstance(ago2, int) else ALLGC_OFF)}
                if nm and base is not None and slot is not None:
                    h2["mod"] = nm
                    h2["off"] = int(slot - base)
                res["hint"] = h2
                log("fast-locate: RESOLVED (hint/gc-walk) in %.1fs" % (time.time() - t0))
                return res
        if not res:
            return {"_no_tables": True, "_stale": False, "_hits": [], "_walked": 0, "_state": int(state), "_probe": []}
        res["hint"] = hint
        log("fast-locate: RESOLVED (hint/datadriven) in %.1fs" % (time.time() - t0))
        return res
    log("fast-locate: hint state validated 0x%X (%.2fs)" % (state, time.time() - t0))
    _pcall(progress, "重新定位中：遍历 Lua 对象", "正在沿 Lua 对象链查找目标数据表…", 0.0)
    dbg = []
    res = _resolve_state_tables(rd, st, log=log, progress=progress, t0=t0, dbg=dbg,
                                allgc_off=hint.get("allgc_off") if isinstance(hint.get("allgc_off"), int) else None,
                                report=rep)
    if not res:
        _debug_dump(rd, st, nm or "state-hint", (slot - base) if (slot is not None and base is not None) else 0, dbg,
                    "hint: no target tables")
        # lua_State 校验通过但 4 张目标表尚未出现在注册表/GC 链表中：
        # 命中过目标字段名（hits 非空）但条目数不达标 → 可能是旧世界空表 / 世界数据重建到了新的状态机（stale）
        hits = rep.get("hits") or []
        stale = bool(hits)
        log("fast-locate: hint 状态机解析失败：hits=%s walked=%s stop=%s → 视为%s" % (
            hits, rep.get("walked", 0), rep.get("stop"), "世界数据已重建（需重新定位）" if stale else "世界未加载"))
        return {"_no_tables": True, "_stale": stale, "_hits": hits, "_walked": rep.get("walked", 0),
                "_stop": rep.get("stop"), "_state": int(state), "_probe": rep.get("probe") or []}
    allgc_off = res.pop("_allgc_off", ALLGC_OFF)
    if slot is not None and base is not None:
        res["hint"] = _make_hint(nm, base, slot, st, allgc_off, state=state)
    else:
        res["hint"] = {"state": int(state), "g_off": int(st["g_off"]), "hash_off": int(st["hash_off"]),
                       "allgc_off": int(allgc_off), "noslot": True}
    log("fast-locate: RESOLVED (hint) in %.1fs" % (time.time() - t0))
    return res


def _clone_reader(rd):
    """给并行工作线程用的独立读取器（不使用共享缓冲区 / 页缓存）。"""
    return FastReader(k=getattr(rd, "_k", None), rd=getattr(rd, "_rd", None), cache=False)


def _scan_and_validate(rd, k, h, regions, bm, hint, log, progress, exclude=None, resolver=None):
    """分区并列扫描模块可写数据 → 位图过滤 → 验证候选 lua_State。

    把各模块可写区切成 4MB 分块，用多个工作线程并行扫描：每块用 NumPy 向量化筛出
    落在私有内存位图内的对齐指针（NumPy 运算与 ReadProcessMemory 都会释放 GIL，可真正并行），
    再逐个验证。
    · resolver 为 None：找到第一个合法 lua_State 即停，返回 (st, loc, modname, modbase)（单测用）；
    · resolver 非 None：把每个合法 lua_State 交给 resolver(st, loc, modname, modbase) 解析目标表，
      resolver 返回结果即停并返回该结果；返回 None 则继续扫剩余分块，避免逐个重扫整片内存。
    NumPy 不可用时退回单线程逐块扫描（纯 Python，行为与旧版一致）。
    """
    t0 = time.time()
    total = sum(r[1] for r in regions) or 1
    g_hint = hint.get("g_off") if isinstance(hint, dict) else None
    hash_hint = hint.get("hash_off") if isinstance(hint, dict) else None
    CHUNK = 4 * 1024 * 1024
    jobs = []
    for rb, rs, modname, modbase in regions:
        if rs <= 0:
            continue
        off = 0
        while off < rs:
            n = min(CHUNK, rs - off)
            jobs.append((rb + off, n, modname, modbase))
            off += n
    if not jobs:
        return None
    np = None
    try:
        import numpy as _np
        if _np.frombuffer(bm, dtype=_np.uint8) is not None:
            np = _np
    except Exception:
        np = None
    bm_np = np.frombuffer(bm, dtype=np.uint8) if np is not None else None

    lock = threading.Lock()
    stop = threading.Event()
    shared = {"idx": 0, "done": 0, "found": None, "seen": set(), "last_emit": 0.0,
              "cands": 0, "b8": 0, "vok": 0}

    def report():
        if not progress:
            return
        now = time.time()
        with lock:
            if now - shared["last_emit"] < 0.5:
                return
            shared["last_emit"] = now
            done = shared["done"]
        _pcall(progress, "重新定位中：扫描模块数据", "已扫描 %.0f / %.0f MB（%.1fs）" % (
            done / 1048576.0, total / 1048576.0, now - t0), (done / total) if total else 1.0)

    def try_candidate(nd, v, base, idx0, modname, modbase, pages):
        if exclude and v in exclude:
            return None
        pg = v & ~0xFFF
        buf = pages.get(pg)
        if buf is None:
            buf = nd.read(pg, 4096)
            if len(pages) >= 1200:
                pages.clear()
            pages[pg] = buf
        o = v & 0xFFF
        if o + 16 <= len(buf):
            if buf[o + 8] != 8:
                return None
        else:
            hd = nd.read(v, 16)
            if len(hd) < 16 or hd[8] != 8:
                return None
        with lock:
            shared["b8"] += 1
        st = _validate_state(nd, v, g_hint, hash_hint)
        if not st:
            _debug_reject(nd, v)
            return None
        with lock:
            shared["vok"] += 1
        loc = base + idx0 * 8
        if resolver is None:
            return {"st": st, "loc": loc, "modname": modname, "modbase": modbase, "addr": v}
        try:
            res = resolver(st, loc, modname, modbase)
        except Exception as e:
            log("fast-locate: resolver error %r" % (e,))
            res = None
        if res:
            return {"result": res, "addr": v}
        return None

    def scan_one(nd, data, base, modname, modbase, pages):
        if np is not None:
            m = (len(data) // 8) * 8
            if m < 8:
                return None
            arr = np.frombuffer(data[:m], dtype=np.uint64)
            mask = (arr > np.uint64(0x10000)) & (arr < np.uint64(_LIMIT)) & ((arr & np.uint64(7)) == 0)
            idxs = np.flatnonzero(mask)
            if idxs.size == 0:
                return None
            cand = arr[idxs]
            keep = bm_np[(cand >> np.uint64(_BM_SHIFT)).astype(np.intp)] != 0
            idxs = idxs[keep]
            cand = cand[keep]
            for i0, v in zip(idxs.tolist(), cand.tolist()):
                if not (0x10000 < v < _LIMIT):
                    continue
                with lock:
                    if v in shared["seen"]:
                        continue
                    shared["seen"].add(v)
                    shared["cands"] += 1
                got = try_candidate(nd, v, base, i0, modname, modbase, pages)
                if got:
                    return got
            return None
        # 纯 Python 兜底
        a = array.array("Q")
        a.frombytes(data[:len(data) // 8 * 8])
        for i, v in enumerate(a):
            if not (0x10000 < v < _LIMIT) or (v & 7):
                continue
            if not bm[v >> _BM_SHIFT]:
                continue
            with lock:
                if v in shared["seen"]:
                    continue
                shared["seen"].add(v)
                shared["cands"] += 1
            got = try_candidate(nd, v, base, i, modname, modbase, pages)
            if got:
                return got
        return None

    def worker():
        nd = _clone_reader(rd)
        pages = {}
        while not stop.is_set():
            with lock:
                if shared["idx"] >= len(jobs):
                    break
                base, n, modname, modbase = jobs[shared["idx"]]
                shared["idx"] += 1
            data = nd.read(base, n)
            got = None
            if data:
                try:
                    got = scan_one(nd, data, base, modname, modbase, pages)
                except Exception:
                    got = None
            with lock:
                shared["done"] += n
                if got:
                    if shared["found"] is None:
                        shared["found"] = got
                        stop.set()
            report()
            if stop.is_set():
                break

    try:
        cpus = os.cpu_count() or 4
    except Exception:
        cpus = 4
    workers_n = 1
    if np is not None and len(jobs) > 1 and cpus > 1:
        workers_n = max(2, min(8, cpus, len(jobs)))
    if workers_n > 1:
        log("fast-locate: 分区并行扫描 %d 个分块 / %d 线程（共 %.1f MB，NumPy 向量化）" % (
            len(jobs), workers_n, total / 1048576.0))
        threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers_n)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=45.0)
    else:
        log("fast-locate: 扫描 %d 个分块（共 %.1f MB，单线程%s）" % (
            len(jobs), total / 1048576.0, "" if np is not None else "，无 NumPy"))
        worker()
    log("fast-locate: scan stats cands=%d byte8=%d validated=%d (%.2fs)" % (
        shared["cands"], shared["b8"], shared["vok"], time.time() - t0))
    found = shared["found"]
    dt = time.time() - t0
    if found:
        if resolver is not None:
            return found
        log("fast-locate: lua_State validated 0x%X at %s+0x%X (%.2fs, %d 线程)" % (
            found["addr"], found["modname"], found["loc"] - found["modbase"], dt, workers_n))
        return found["st"], found["loc"], found["modname"], found["modbase"]
    if resolver is not None:
        return None
    return None, None, None, None


# ------------------------------------------------------------------ full-memory hunt
def _private_regions(k, h):
    """枚举全部可读的私有已提交区（堆等）：[(base, size), ...]"""
    regs = []
    mbi = R.MBI()
    addr = 0x10000
    while addr < _LIMIT:
        if not k.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break  # 超过进程最大用户地址：枚举结束
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if size == 0:
            break
        prot = mbi.Protect & 0xFF
        if (mbi.State == 0x1000 and mbi.Type == 0x20000
                and prot in (0x04, 0x08, 0x40, 0x80)  # 只要可写区：lua_State 必在可写内存里
                and not (mbi.Protect & 0x300) and size <= 0x400000000):
            regs.append((base, size))
        nxt = base + size
        if nxt <= addr:
            break
        addr = nxt
    return regs


def _filter_state_chunk(np, u8, state_limit):
    """在内存块（uint8 视图）里筛 lua_State 候选：返回 (strong_offsets, half_offsets)。

    strong：tt==8、status/allowhook/nci 合理，且 top/stack_last/stack/l_G 都是合法的 8 对齐指针，
            并满足 stack <= top <= stack_last、栈长度合理；
    half：其余 l_G 有效且栈指针至少有一个有效的候选（仅作诊断统计）。
    """
    n = int(u8.shape[0])
    if n < 0x100:
        return [], []
    ks = np.flatnonzero(u8[8::8] == 8)
    if ks.size == 0:
        return [], []
    s = ks.astype(np.int64) * 8
    s = s[s <= n - 0x80]
    if s.size == 0:
        return [], []
    keep = (u8[s + 10] <= 6) & (u8[s + 11] <= 1)
    s = s[keep]
    if s.size == 0:
        return [], []
    nci = u8[s + 12].astype(np.uint16) | (u8[s + 13].astype(np.uint16) << 8)
    s = s[nci < 0x8000]
    if s.size == 0:
        return [], []
    mm = (n // 8) * 8
    u64 = u8[:mm].view(np.uint64)
    bi = s // 8
    top = u64[bi + 2]
    lg = u64[bi + 3]
    sl = u64[bi + 5]
    stk = u64[bi + 6]
    lo = np.uint64(0x10000)
    hi = np.uint64(state_limit)
    top_ok = (top > lo) & (top < hi) & ((top & np.uint64(7)) == 0)
    sl_ok = (sl > lo) & (sl < hi) & ((sl & np.uint64(7)) == 0)
    stk_ok = (stk > lo) & (stk < hi) & ((stk & np.uint64(7)) == 0)
    lg_ok = (lg > lo) & (lg < hi) & ((lg & np.uint64(7)) == 0)
    span = sl - stk
    strong = top_ok & sl_ok & stk_ok & lg_ok & (stk <= top) & (top <= sl) & (span >= 20) & (span <= 0x400000)
    half = (~strong) & lg_ok & (top_ok | sl_ok | stk_ok)
    return s[strong].tolist(), s[half].tolist()


def _dbg_append(lines):
    try:
        with open(_debug_path(), "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception:
        pass


def _pcall(progress, msg, detail="", frac=None):
    """进度回调（兼容只接收 (msg, detail) 的旧回调；frac 为 0~1 的当前阶段进度）。"""
    if not progress:
        return
    try:
        progress(msg, detail, frac)
    except TypeError:
        try:
            progress(msg, detail)
        except Exception:
            pass
    except Exception:
        pass


def _merge_regions(regs):
    """合并地址相邻/重叠的可读区（保护属性不同也可合并：中间没有不可读的洞就能一次大块读）。"""
    out = []
    for b, s in sorted(regs):
        if out and b <= out[-1][0] + out[-1][1]:
            end = max(out[-1][0] + out[-1][1], b + s)
            out[-1] = (out[-1][0], end - out[-1][0])
        else:
            out.append((b, s))
    return out


def _hunt_jobs(regs, chunk):
    """把私有区切成读取任务：大区按 chunk 切块单独读；小区拼进同一块缓冲（减少 NumPy 调用开销）。
    每个 job 是 [(va, n, boff), ...]，boff 为片段在缓冲中的偏移。"""
    jobs = []
    cur = []
    cur_sz = 0
    for b, s in regs:
        off = 0
        while off < s:
            n = min(chunk, s - off)
            if n >= chunk // 2:
                jobs.append([(b + off, n, 0)])
            else:
                if cur_sz + n > chunk:
                    jobs.append(cur)
                    cur = []
                    cur_sz = 0
                cur.append((b + off, n, cur_sz))
                cur_sz += n
            off += n
    if cur:
        jobs.append(cur)
    return jobs


def _hunt_states_full(k, h, log, progress, t0, validate_batch=None, batch_bytes=1024 * 1024 * 1024,
                      max_workers=3, max_batches=None):
    """全内存猎取 lua_State：只扫私有可读区，返回 (strong_states, half_samples, stats)。

    低占用改造（之前 8 线程扫十几 GB 会把整机拖到鼠标都卡）：
      · 线程数最多 3 个且线程优先级降到 BELOW_NORMAL，读取/扫描让出 CPU 给游戏与界面；
      · 按地址从小到大分批（默认每批约 1GB）：每批结束把新发现的 strong 候选交给 validate_batch 验证，
        命中真正的游戏 lua_State 就提前结束，不必把十几 GB 全部扫完（真实状态机通常在较低地址的堆区）。
    """
    try:
        import numpy as _np
    except Exception:
        log("fast-locate: numpy 不可用，跳过全内存猎取")
        return [], [], {"regions": 0, "mb": 0.0, "half_n": 0, "jobs": 0}
    regs = _merge_regions(_private_regions(k, h))
    total = sum(s for _, s in regs)
    CHUNK = 16 * 1024 * 1024  # 16MB/线程（3 线程峰值约 48MB 缓冲），兼顾低内存机器
    jobs = _hunt_jobs(regs, CHUNK)
    log("fast-locate: 全内存猎取 %d 个可写内存段 / %.0f MB / %d 个读取任务（分批提前校验，最多 3 线程低优先级）" % (
        len(regs), total / 1048576.0, len(jobs)))
    lock = threading.Lock()
    stop = threading.Event()
    shared = {"idx": 0, "done": 0, "strong": [], "half": [], "half_n": 0, "last_emit": 0.0}
    rpm = k.ReadProcessMemory
    try:
        rpm.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                        ctypes.POINTER(ctypes.c_size_t)]
        rpm.restype = w.BOOL
    except Exception:
        pass

    def report():
        if not progress:
            return
        now = time.time()
        with lock:
            if now - shared["last_emit"] < 0.5:
                return
            shared["last_emit"] = now
            done = shared["done"]
        _pcall(progress, "重新定位中：全内存检索 Lua 状态机",
               "已扫描 %.0f / %.0f MB（%.1fs）" % (done / 1048576.0, total / 1048576.0, now - t0),
               (done / total) if total else 1.0)

    def run_batch(start_idx, end_idx):
        def worker():
            try:  # 低于正常线程优先级：不抢游戏 / 界面 / 浏览器
                k32 = ctypes.windll.kernel32
                k32.SetThreadPriority(k32.GetCurrentThread(), -1)
            except Exception:
                pass
            buf = ctypes.create_string_buffer(CHUNK + 128)
            base_addr = ctypes.addressof(buf)
            while not stop.is_set():
                with lock:
                    i = shared["idx"]
                    if i >= end_idx:
                        break
                    shared["idx"] = i + 1
                segs = jobs[i]
                ok_segs = []
                for (va, n, boff) in segs:
                    got = ctypes.c_size_t(0)
                    ok = rpm(R.H, ctypes.c_void_p(va), ctypes.c_void_p(base_addr + boff), n, ctypes.byref(got))
                    if ok and got.value > 0:
                        ok_segs.append((va, min(got.value, n), boff))
                total_len = 0
                for (va, n, boff) in ok_segs:
                    if boff + n > total_len:
                        total_len = boff + n
                strong, half = [], []
                if ok_segs and total_len >= 0x100:
                    try:
                        u8 = _np.frombuffer(buf, dtype=_np.uint8, count=total_len)
                        strong, half = _filter_state_chunk(_np, u8, _LIMIT)
                    except Exception:
                        strong, half = [], []
                if strong or half:
                    ok_segs.sort(key=lambda t: t[2])
                    boffs = [t[2] for t in ok_segs]

                    def to_va(o):
                        j = bisect.bisect_right(boffs, o) - 1
                        if j < 0:
                            return None
                        va, n, boff = ok_segs[j]
                        if o + 0x80 <= boff + n:
                            return va + (o - boff)
                        return None

                    with lock:
                        for o in strong:
                            v = to_va(o)
                            if v is not None and v not in shared["strong"]:
                                shared["strong"].append(v)
                        shared["half_n"] += len(half)
                        if len(shared["half"]) < 24:
                            for o in half:
                                if len(shared["half"]) >= 24:
                                    break
                                v = to_va(o)
                                if v is not None:
                                    shared["half"].append(v)
                with lock:
                    shared["done"] += sum(t[1] for t in segs)
                report()

        n_th = max(1, min(workers_n, end_idx - start_idx))
        ths = [threading.Thread(target=worker, daemon=True) for _ in range(n_th)]
        for th in ths:
            th.start()
        return ths

    try:
        cpus = os.cpu_count() or 4
    except Exception:
        cpus = 4
    workers_n = max(1, min(max_workers, cpus, max(1, len(jobs))))
    # 切批：按读取字节数累计，每批约 batch_bytes
    batches = []
    acc = 0
    cnt = 0
    for jb in jobs:
        acc += sum(t[1] for t in jb)
        cnt += 1
        if acc >= batch_bytes:
            batches.append(cnt)
            acc = 0
            cnt = 0
    if cnt:
        batches.append(cnt)

    deadline = time.time() + 300.0  # 总时限：给低配 / 大内存机器留足余量
    pos = 0
    checked_n = 0
    early = False
    budget_stop = False
    for bi, bcnt in enumerate(batches):
        if stop.is_set() or time.time() >= deadline:
            break
        if max_batches is not None and bi >= int(max_batches):
            budget_stop = True
            log("fast-locate: 全内存猎取达到上限（%d 批 / 约 %.0f MB），停止继续扫描" % (
                bi, shared["done"] / 1048576.0))
            break
        ths = run_batch(pos, pos + bcnt)
        pos += bcnt
        for th in ths:
            th.join(timeout=max(0.05, deadline - time.time()))
        if time.time() >= deadline:
            stop.set()
            break
        if validate_batch is not None:
            with lock:
                new_states = shared["strong"][checked_n:]
                checked_n = len(shared["strong"])
            if new_states:
                try:
                    if validate_batch(new_states):
                        early = True
                        stop.set()
                        log("fast-locate: 全内存猎取在第 %d/%d 批（约 %.0f MB）命中有效状态机，提前结束（%.1fs）" % (
                            bi + 1, len(batches), shared["done"] / 1048576.0, time.time() - t0))
                        break
                except Exception:
                    pass
    stop.set()
    log("fast-locate: 全内存猎取完成 strong=%d half=%d (%.1fs%s)" % (
        len(shared["strong"]), shared["half_n"], time.time() - t0,
        "，提前结束，已扫 %.0f MB" % (shared["done"] / 1048576.0) if early else
        ("，达到批次上限，已扫 %.0f MB" % (shared["done"] / 1048576.0) if budget_stop else "")))
    stats = {"regions": len(regs), "mb": total / 1048576.0, "half_n": shared["half_n"],
             "jobs": len(jobs), "early": early, "budget_stop": budget_stop,
             "scanned_mb": shared["done"] / 1048576.0}
    return shared["strong"], shared["half"], stats


def _table_has_string_key(rd, tptr, key, max_ls=16):
    """表的字符串键里查 key：命中返回 (vtt, vval)，未命中/读失败返回 None。"""
    try:
        ents = _table_string_entries(rd, tptr, max_ls=max_ls, max_len=120)
    except Exception:
        return None
    if not ents:
        return None
    for kb, vtt, vval in ents:
        if kb == key:
            return (vtt, vval)
    return None


def _probe_state_datadriven(rd, state, lines=None):
    """不依赖版本偏移：在候选 lua_State 的指针字段里找 global_State，再在 G 里找 l_registry
    （值为 Table 的 TValue）。优先返回含 _LOADED 键的那个；否则返回首个看起来像 registry 的表。"""
    sb = rd.read(state, 0x100)
    if len(sb) < 0x100:
        return None
    if lines is not None:
        lines.append("\n[HUNT-DETAIL state 0x%X]" % state)
        lines.append("  tt=%d status=%d allowhook=%d nci=%d" % (
            sb[8], sb[10], sb[11], struct.unpack_from("<H", sb, 12)[0]))
        lines.append("  qwords 0x10..0x70: " + " ".join("%02X=%X" % (o, _u64(sb, o)) for o in range(0x10, 0x70, 8)))
    weak = None
    for g_off in range(0x10, 0x100, 8):
        gptr = _u64(sb, g_off)
        if not _valid_ptr(gptr):
            continue
        gb = rd.read(gptr, 0x600)
        if len(gb) < 0x200:
            continue
        for off in range(0, len(gb) - 16, 8):
            p = _u64(gb, off)
            if not _valid_ptr(p) or gb[off + 8] not in (0x45, 0x05):
                continue
            if not _table_header_ok(rd, p):
                continue
            hv = _table_has_string_key(rd, p, b"_LOADED", max_ls=16)
            ev = {"g_off": g_off, "G": gptr, "reg_off": off, "reg_table": p,
                  "loaded": hv[1] if hv is not None else None, "state": state}
            if lines is not None:
                lines.append("  EVIDENCE G@state+0x%X=0x%X reg@G+0x%X=0x%X loaded=%s" % (
                    g_off, gptr, off, p, hex(ev["loaded"]) if ev["loaded"] else None))
            if ev["loaded"]:
                return ev
            if weak is None:
                weak = ev
    return weak


def _vm_report(rd, ev, lines):
    """诊断：打印该 Lua VM 的 registry / _LOADED / 全局表键名样本，帮助确认它是不是游戏主状态机。"""
    keys = ("world", "collect", "task", "teleport", "observe", "urban", "location", "poi",
            "module", "system", "logic")
    try:
        reg = ev["reg_table"]
        r_ents = _table_string_entries(rd, reg, max_ls=16, max_len=200) or []
        r_names = [kb.decode("utf-8", "ignore") for kb, _, _ in r_ents]
        lines.append("    VM registry 0x%X: %d str keys, sample=%s" % (reg, len(r_names), r_names[:28]))
        loaded = ev.get("loaded")
        if loaded:
            l_ents = _table_string_entries(rd, loaded, max_ls=18, max_len=200)
            if l_ents is None:
                lines.append("    VM _LOADED 0x%X: too large or unreadable" % loaded)
            else:
                l_names = [kb.decode("utf-8", "ignore") for kb, vtt, _ in l_ents if vtt in (0x45, 0x05)]
                ev["loaded_count"] = len(l_names)
                lines.append("    VM _LOADED 0x%X: %d modules, sample=%s" % (loaded, len(l_names), l_names[:48]))
                hits = [n for n in l_names if any(k in n.lower() for k in keys)]
                lines.append("    VM _LOADED keyword hits(%d)=%s" % (len(hits), hits[:80]))
        else:
            lines.append("    VM _LOADED: none")
        glob = None
        gls = None
        th = _table_head(rd, reg)
        if th:
            ls_reg, head_reg = th
            arr = _u64(head_reg, 16)
            alimit = struct.unpack_from("<I", head_reg, 12)[0]
            if _valid_ptr(arr) and alimit >= REG_GLOBALS_IDX:
                ab = rd.read(arr, REG_GLOBALS_IDX * 16)
                off = (REG_GLOBALS_IDX - 1) * 16
                if len(ab) >= off + 16 and ab[off + 8] in (0x45, 0x05):
                    g2 = _u64(ab, off)
                    if _table_header_ok(rd, g2):
                        glob = g2
                        gls = _table_head(rd, g2)[0]
        if glob:
            g_ents = _table_string_entries(rd, glob, max_ls=18, max_len=200)
            if g_ents is None:
                lines.append("    VM globals 0x%X ls=%s: too large or unreadable" % (glob, gls))
            else:
                g_names = [kb.decode("utf-8", "ignore") for kb, _, _ in g_ents]
                lines.append("    VM globals 0x%X ls=%s: %d str keys, sample=%s" % (
                    glob, gls, len(g_names), g_names[:48]))
                hits = [n for n in g_names if any(k in n.lower() for k in keys)]
                lines.append("    VM globals keyword hits(%d)=%s" % (len(hits), hits[:80]))
                for kb, vtt, vval in g_ents:
                    nm = kb.decode("utf-8", "ignore")
                    if nm in ("WorldCollectionSystem", "TaskInfoSystem", "ObserveCollection", "UrbanMemory"):
                        lines.append("    VM globals[%s] tt=0x%02X val=0x%X" % (nm, vtt, vval))
        else:
            lines.append("    VM globals: n/a")
    except Exception as e:
        lines.append("    VM report err %r" % (e,))


def _find_state_slot(rd, mods, state, k, h):
    """在模块可写数据区里找存有 state 指针的槽：返回 (modname, modbase, slot) 或 None。
    大块读取失败（跨未提交页）时退回小块扫描，只跳过真正读不出的页，避免漏掉指针槽导致下次又要全内存猎取。"""
    pat = struct.pack("<Q", state)

    def _scan(data, base):
        pos = data.find(pat)
        while pos >= 0:
            if ((base + pos) & 7) == 0:
                return base + pos
            pos = data.find(pat, pos + 1)
        return None

    for nm, mb, ms in mods:
        for rb, rs, _nm, _mb in _writable_regions(k, h, [(nm, mb, ms)]):
            off = 0
            step = 1024 * 1024
            small = 64 * 1024
            while off < rs:
                n = min(step, rs - off)
                data = rd.read(rb + off, n)
                if len(data) >= n:
                    hit = _scan(data, rb + off)
                    if hit is not None:
                        return nm, mb, hit
                    off += n
                    continue
                if data:
                    hit = _scan(data, rb + off)
                    if hit is not None:
                        return nm, mb, hit
                    # 读取被截断：从已读到的位置继续（不整体丢弃这一段；按 8 字节对齐，避免把指针切成两半）
                    off += max(len(data) & ~7, 8)
                    continue
                # 大块读取失败：按 64KB 小块扫描，读不出的块只跳过自身（4KB 对齐）
                pos0 = 0
                while pos0 < n:
                    m = min(small, n - pos0)
                    d2 = rd.read(rb + off + pos0, m)
                    if len(d2) >= m:
                        hit = _scan(d2, rb + off + pos0)
                        if hit is not None:
                            return nm, mb, hit
                        pos0 += m
                    elif d2:
                        hit = _scan(d2, rb + off + pos0)
                        if hit is not None:
                            return nm, mb, hit
                        pos0 += max(len(d2) & ~7, 4096)
                    else:
                        pos0 += 4096
                off += n
    return None


def _finish_hunt(res, k, h, mods, rd, st, allgc_off, st_addr, log, t0):
    state = st.get("state", st_addr)
    slot = _find_state_slot(rd, mods, state, k, h)
    if slot:
        nm, mb, loc = slot
        res["hint"] = _make_hint(nm, mb, loc, st, allgc_off, state=state)
        log("fast-locate: 已记录状态机指针槽 %s+0x%X" % (nm, loc - mb))
    else:
        # 没有模块槽可存：把状态机绝对地址记入提示，下次会话先验证该地址（失效会自动回退完整定位）
        res["hint"] = {"state": int(state), "g_off": int(st.get("g_off", L_G_OFF)),
                       "hash_off": int(st.get("hash_off", STRT_HASH_OFF)), "allgc_off": int(allgc_off),
                       "noslot": True}
        log("fast-locate: 未找到模块指针槽，已记录状态机地址 0x%X 作为下次定位提示" % state)
    log("fast-locate: RESOLVED via full-memory hunt (state=0x%X) in %.2fs" % (state, time.time() - t0))
    return res


def _accepts_param(fn, name):
    try:
        import inspect
        return name in inspect.signature(fn).parameters
    except Exception:
        return False


def _accepts_validate_batch(fn):
    return _accepts_param(fn, "validate_batch")


def _locate_via_hunt(k, h, mods, log, progress, t0, rd=None, exclude=None, max_batches=None):
    """全内存兜底：私有可读区低占用分批猎取 lua_State → 数据驱动找 G/registry → registry 解析；
    失败则对「完整 Lua VM」（registry 含大量 _LOADED 模块）沿 GC 对象链遍历目标表。
    每批结束就地验证新发现的候选状态机，命中即提前结束（不必扫完整机十几 GB 内存）。
    exclude: 已知失效的状态机地址集合（跳过）；max_batches: 最多扫几批（每批约 1GB），用于有上限的重新定位。"""
    _pcall(progress, "重新定位中：全内存检索 Lua 状态机", "准备扫描游戏私有内存…", 0.0)
    rd = rd or FastReader(k)
    body = []
    state = {"checked": set(), "n_vm": 0, "res": None}
    skip = set(int(x) for x in (exclude or ()) if x)

    def try_states(states):
        for st_addr in states:
            if state["res"] is not None:
                return True
            if st_addr in state["checked"]:
                continue
            state["checked"].add(st_addr)
            if st_addr in skip:
                continue
            ev = _probe_state_datadriven(rd, st_addr)
            if not ev:
                continue
            state["n_vm"] += 1
            n_vm = state["n_vm"]
            _pcall(progress, "重新定位中：解析游戏数据",
                   "发现 Lua 状态机 0x%X（G=0x%X），正在解析第 %d 个…" % (st_addr, ev["G"], n_vm), 0.4)
            body.append("\n  [VM #%d] state=0x%X g_off=0x%X G=0x%X reg=0x%X loaded=%s" % (
                n_vm, st_addr, ev["g_off"], ev["G"], ev["reg_table"],
                hex(ev["loaded"]) if ev.get("loaded") else None))
            dbg = []
            try:
                res = _resolve_from_registry_table(rd, ev["reg_table"], log=log, dbg=dbg)
            except Exception:
                res = None
            body.append("    resolve(registry): %s dbg=%s" % (
                "OK" if res else "None", [str(x)[:160] for x in (dbg or [])[:8]]))
            if res:
                fake_st = {"state": st_addr, "G": ev["G"], "g_off": ev["g_off"], "hash_off": 0x30}
                state["res"] = _finish_hunt(res, k, h, mods, rd, fake_st, ALLGC_OFF, st_addr, log, t0)
                return True
            _vm_report(rd, ev, body)
            # 看起来是完整的游戏 Lua VM（_LOADED 有大量模块）→ 沿 GC 对象链遍历，直接匹配目标表
            if ev.get("loaded") and ev.get("loaded_count", 0) >= 200:
                log("fast-locate: 状态机 0x%X 的 _LOADED 有 %d 个模块但注册表路径未命中，开始遍历 GC 对象链…" % (
                    st_addr, ev["loaded_count"]))
                rep2 = {}
                try:
                    res2, ago = _resolve_tables(rd, ev["G"], None, log=log, progress=progress, t0=t0, report=rep2)
                except Exception:
                    res2, ago = None, None
                body.append("    gc-walk: %s allgc_off=%s" % ("OK" if res2 else "None", ago))
                if res2:
                    fake_st = {"state": st_addr, "G": ev["G"], "g_off": ev["g_off"], "hash_off": 0x30}
                    state["res"] = _finish_hunt(res2, k, h, mods, rd, fake_st, ago or ALLGC_OFF, st_addr, log, t0)
                    return True
                # 记录：游戏 VM 已找到但世界表未就绪（标题/加载中），下次重试前进入自适应冷却
                same = (_HUNT_VM_FAIL.get("state") == int(st_addr))
                _HUNT_VM_FAIL.update({"state": int(st_addr), "ts": time.time(),
                                      "n": (int(_HUNT_VM_FAIL.get("n", 0)) + 1) if same else 1,
                                      "probe": rep2.get("probe") or []})
        return False

    if _accepts_validate_batch(_hunt_states_full):
        kw = {"validate_batch": try_states}
        if max_batches is not None and _accepts_param(_hunt_states_full, "max_batches"):
            kw["max_batches"] = max_batches
        strong, half, stats = _hunt_states_full(k, h, log, progress, t0, **kw)
    else:
        strong, half, stats = _hunt_states_full(k, h, log, progress, t0)
    if state["res"] is None and strong:
        try_states(strong)
    lines = ["\n--- HUNT SUMMARY %s strong=%d half=%d regions=%d mb=%.0f jobs=%d%s ---" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), len(strong), stats.get("half_n", 0),
        stats.get("regions", 0), stats.get("mb", 0.0), stats.get("jobs", 0),
        (" early=1 scanned_mb=%.0f" % stats.get("scanned_mb", 0.0)) if stats.get("early") else "")]
    lines.append("  strong: %s" % [hex(x) for x in strong[:24]])
    lines.append("  half samples: %s" % [hex(x) for x in half[:24]])
    lines.append("  VMs checked: %d" % state["n_vm"])
    lines.extend(body)
    if state["res"] is not None:
        lines.append("\n  HUNT: resolved (%d VMs checked)" % state["n_vm"])
        _dbg_append(lines)
        return state["res"]
    lines.append("\n  HUNT: unresolved (%d VMs checked)" % state["n_vm"])
    _dbg_append(lines)
    return None


# 最近一次「hint 状态机里世界表为空/不完整」记录：state 地址 + 时间 + 连续次数（自适应冷却）+ 命中表探针
_STALE_STATE = {"state": None, "ts": 0.0, "n": 0, "probe": [], "bypass_ts": 0.0}
_STALE_RELOC = {"next": 0.0}
# 全内存猎取找到了游戏 Lua VM（_LOADED 大量模块）但世界表尚未就绪（停在标题界面/加载中）时的记录：
# 下次重试前按自适应冷却等待（21/28/35s），避免猎取失败后几秒内又重扫十几 GB；探针发现世界表出现立即重试。
_HUNT_VM_FAIL = {"state": None, "ts": 0.0, "n": 0, "probe": []}
LAST_REASON = ""      # 最近一次 locate_live 返回 None 的原因：cooldown / stale / not_loaded / failed / ok


def _set_reason(r):
    global LAST_REASON
    LAST_REASON = r


def _stale_wait(n):
    """世界未加载/目标表为空时，两次长遍历之间的等待秒数（自适应 21s → 28s → 35s 封顶）。"""
    return min(35.0, 14.0 + 7.0 * min(int(n or 0), 3))


def _stale_probe_ready(rd, probe):
    """冷却期间快速检查上次命中的目标表是否已经有数据：
    世界加载/切换完成后立即结束冷却，不必白等 20~35 秒。"""
    if not probe:
        return False
    for item in probe[:12]:
        try:
            nm, vtt, vval = str(item[0]), int(item[1]), int(item[2])
        except Exception:
            continue
        if vtt not in (0x45, 0x05) or not _valid_ptr(vval):
            continue
        try:
            info, cnt = _table_entries_count(rd, vval)
        except Exception:
            info, cnt = None, 0
        if not info:
            continue
        if nm == "StaticServerItemMap" and (cnt + (info.get("alimit") or 0)) > 1000:
            return True
        if nm == "ObserveCollectionData" and cnt >= 100:
            return True
        if nm == "UnlockedTeleportPointList" and (cnt + (info.get("alimit") or 0)) >= 20:
            return True
    return False


def _relocate_after_stale(k, h, mods, log, progress, t0, rd, info):
    """旧状态机的世界表持续为空：可能世界数据已重建到新的 lua_State（回标题重进/重登/切场景）。
    做一次有上限的低地址分批检索（最多 2 批 ≈ 2GB，排除旧状态机），找到新的可用状态机就恢复读取。"""
    old_state = info.get("_state")
    log("fast-locate: 旧状态机世界表持续为空，尝试在低地址堆区查找新的可用 Lua 状态机（上限约 2GB）…")
    _pcall(progress, "重新定位中：查找新的游戏 Lua 状态机",
           "旧地址对应的世界数据为空，正在有限范围内重新检索（约 10~30 秒）…", 0.05)
    res = None
    try:
        res = _locate_via_hunt(k, h, mods, log, progress, t0, rd=rd,
                               exclude={old_state} if old_state else None, max_batches=2)
    except Exception as e:
        log("fast-locate: 查找新状态机异常：%r" % (e,))
        res = None
    if res:
        _HUNT_VM_FAIL.update({"state": None, "ts": 0.0, "n": 0, "probe": []})
        log("fast-locate: 已找到新的 Lua 状态机并恢复读取（%.1fs）" % (time.time() - t0))
        return res
    log("fast-locate: 未找到新的可用世界数据（可能仍在标题界面/加载中），稍后自动重试")
    return None


def locate_live(k, h, pid, log=None, progress=None, hint=None, allow_hunt=True):
    """Return dict(tis,wcs,obs,tps,sitemap,unlocked_tp,...,hint) or None. R.H must already be set.
    allow_hunt=False：后台自动同步禁用全内存猎取（需要时置 LAST_REASON='need_manual'，由用户手动触发定位）。"""
    log = log or (lambda *a: None)
    t0 = time.time()
    _set_reason("failed")
    _debug_reset("pid=%s" % pid)
    mods = _modules(k, h, pid)
    if not mods:
        log("no modules")
        return None
    rd = FastReader(k)
    # 1) 跨会话提示（上次成功定位的全局指针槽偏移，ASLR 下仍然有效；没有槽时用上次的状态机地址）
    if hint:
        hs = hint.get("state")
        # 冷却中：上次已确认这个状态机里世界表为空/不完整（如在标题界面/加载中），短时间内不重复长遍历；
        # 但每轮先用上次命中的表地址探一下数据量，若世界已加载则立刻结束冷却去解析（否则进/回城要白等 20~35 秒）。
        if hs is not None and _STALE_STATE["state"] == hs:
            if (_stale_probe_ready(rd, _STALE_STATE.get("probe"))
                    and time.time() - float(_STALE_STATE.get("bypass_ts", 0.0) or 0.0) >= 8.0):
                # 每次「探针通过 → 立即重试」至少间隔 8 秒：避免表只加载了一部分时每 2.5 秒就整链遍历一次
                _STALE_STATE["bypass_ts"] = time.time()
                log("fast-locate: 检测到世界数据已加载，立即重新解析（跳过冷却等待）…")
                _STALE_STATE.update({"state": None, "n": 0, "probe": []})
            else:
                wait = _stale_wait(_STALE_STATE["n"])
                elapsed = time.time() - _STALE_STATE["ts"]
                if elapsed < wait:
                    log("fast-locate: 世界数据尚未就绪（约 %d 秒后自动重试；进入城内并活动几步后会自动同步）" % int(wait - elapsed + 0.999))
                    _set_reason("cooldown")
                    return None
        res = locate_from_hint(rd, mods, hint, log=log, progress=progress)
        if res:
            if not res.get("_no_tables"):
                _STALE_STATE.update({"state": None, "n": 0, "probe": []})
                _STALE_RELOC["next"] = 0.0
                _HUNT_VM_FAIL.update({"state": None, "ts": 0.0, "n": 0, "probe": []})
                _set_reason("ok")
                return res
            _STALE_STATE["probe"] = res.get("_probe") or []
            if hs is not None:
                if _STALE_STATE["state"] == hs:
                    _STALE_STATE["n"] = int(_STALE_STATE.get("n", 0)) + 1
                else:
                    _STALE_STATE["n"] = 1
                    _STALE_RELOC["next"] = 0.0
                _STALE_STATE["state"] = hs
                _STALE_STATE["ts"] = time.time()
            if res.get("_stale"):
                log("fast-locate: 目标表存在但世界数据为空（停在标题界面/加载中/正在切换场景），进入城内后会自动继续同步")
                _set_reason("stale")
                # 连续确认仍为空：旧状态机可能已不是承载世界数据的那一个 → 每 90 秒最多做一次有上限的新状态机检索
                nowt = time.time()
                if int(_STALE_STATE.get("n", 0)) >= 2 and nowt >= _STALE_RELOC["next"]:
                    if not allow_hunt:
                        _set_reason("need_manual")
                        log("fast-locate: 旧状态机世界表持续为空；后台不自动做内存检索（点「立即读取并同步」可手动重新定位）")
                        return None
                    _STALE_RELOC["next"] = nowt + 90.0
                    rr = _relocate_after_stale(k, h, mods, log, progress, t0, rd, res)
                    if rr:
                        _STALE_STATE.update({"state": None, "n": 0, "probe": []})
                        _STALE_RELOC["next"] = 0.0
                        _set_reason("ok")
                        return rr
            else:
                log("fast-locate: lua_State 有效但目标表尚未加载（世界未加载），跳过全量扫描（%.2fs）" % (time.time() - t0))
                _set_reason("not_loaded")
            return None
        log("fast-locate: 上次定位提示已失效，改为完整定位")
        if not hint.get("mod"):   # 只有状态机地址、没有模块指针槽（含旧版缓存）：都跳过模块扫描
            # 上次已经确认状态机指针不在任何模块数据里（全内存猎取找到的）：跳过 8 秒的模块数据扫描，
            # 直接按低地址分批检索 + 每批就地校验，命中即停（重开游戏后的第一次扫描走这里）
            hv = _HUNT_VM_FAIL
            if hv.get("state") and not _stale_probe_ready(rd, hv.get("probe")):
                wait = _stale_wait(hv.get("n", 1))
                elapsed = time.time() - float(hv.get("ts", 0.0) or 0.0)
                if elapsed < wait:
                    log("fast-locate: 世界数据尚未就绪（状态机 0x%X，约 %d 秒后自动重试；进入城内并活动几步后会自动同步）" % (
                        hv["state"], int(wait - elapsed + 0.999)))
                    _set_reason("cooldown")
                    return None
            log("fast-locate: 上次已知状态机不在模块数据中，跳过模块扫描，直接分批低占用检索（命中即停）…")
            if not allow_hunt:
                log("fast-locate: 需要全内存检索定位，但后台自动扫描已禁用（点「立即读取并同步」可手动定位）")
                _set_reason("need_manual")
                return None
            res = _locate_via_hunt(k, h, mods, log, progress, t0, rd=rd)
            if res:
                _STALE_STATE.update({"state": None, "n": 0, "probe": []})
                _STALE_RELOC["next"] = 0.0
                _HUNT_VM_FAIL.update({"state": None, "ts": 0.0, "n": 0, "probe": []})
                _set_reason("ok")
            return res
    # 2) 完整定位：模块可写数据 → 私有内存位图过滤 → 候选状态机验证 → 立即解析目标表
    regions = _writable_regions(k, h, mods)
    tot = sum(r[1] for r in regions) / 1048576.0
    log("fast-locate: %d modules, writable data regions=%d (%.1fMB)" % (len(mods), len(regions), tot))
    _pcall(progress, "重新定位中：扫描模块数据", "共 %.0f MB 可写数据（首次定位通常需要数秒）" % tot, 0.0)
    bm = _private_bitmap(k, h)
    tried = set()
    tried_lock = threading.Lock()

    def resolver(st, loc, modname, modbase):
        with tried_lock:
            if st["state"] in tried:
                return None
            tried.add(st["state"])
            cur_try = len(tried)
        log("fast-locate: lua_State validated 0x%X at %s+0x%X (%.2fs, try %d)" % (
            st["state"], modname, loc - modbase, time.time() - t0, cur_try))
        if progress:
            try:
                progress("重新定位中：解析游戏数据", "已找到 Lua 状态机，正在查找目标数据表…")
            except Exception:
                pass
        r2 = FastReader(k)
        dbg = []
        res = _resolve_state_tables(r2, st, log=log, progress=progress, t0=t0, dbg=dbg)
        if res:
            allgc_off = res.pop("_allgc_off", ALLGC_OFF)
            res["hint"] = _make_hint(modname, modbase, loc, st, allgc_off)
            log("fast-locate: RESOLVED in %.1fs %s" % (time.time() - t0,
                {a: (hex(b) if isinstance(b, int) and b > 0xFFFF else b) for a, b in res.items() if a != "hint"}))
            return res
        _debug_dump(r2, st, modname, loc - modbase, dbg, "no target tables")
        # 兼容旧日志措辞
        log("fast-locate: state 0x%X has no target tables (try %d)" % (st["state"], cur_try))
        return None

    res = _scan_and_validate(rd, k, h, regions, bm, hint or {}, log, progress, resolver=resolver)
    if res:
        _STALE_STATE.update({"state": None, "n": 0, "probe": []})
        _STALE_RELOC["next"] = 0.0
        _HUNT_VM_FAIL.update({"state": None, "ts": 0.0, "n": 0, "probe": []})
        _set_reason("ok")
        return res
    log("fast-locate: tables not resolved after %d states (%.1fs)" % (len(tried), time.time() - t0))
    # 3) 兜底：全内存并行猎取（模块可写区没有指向 lua_State 的指针时，例如状态机只被堆对象引用）
    if not allow_hunt:
        log("fast-locate: 模块扫描未找到目标表；后台不自动做全内存扫描（点「立即读取并同步」可手动定位）")
        _set_reason("need_manual")
        return None
    res = _locate_via_hunt(k, h, mods, log, progress, t0)
    if res:
        _STALE_STATE.update({"state": None, "probe": []})
        _STALE_STATE["n"] = 0
        _STALE_RELOC["next"] = 0.0
        _set_reason("ok")
    return res
