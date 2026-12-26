# -*- coding: utf-8 -*-
"""Re-discover Lua addresses for a restarted game process (new PID) and export
the state tables we need (teleport points / puzzle manager) in one run.

Stage 1: full memory scan for Lua 5.4.3 TString headers of anchor names.
Stage 2: full memory scan for pointer references (hash-node key slots).
Stage 3: POITaskModule -> MainModule -> SubModules map -> walk to
         LocationPointModule / PuzzleModule / MapExplorationManger and export:
           teleport_state2.json  (TeleportPointInstTable + UnlockedTeleportPointList)
           puzzle_state2.json    (PuzzleManager.CurrentPuzzleInstanceList etc.)
           session2.json         (address book for this session)

Read-only: OpenProcess(VM_READ|QUERY), VirtualQueryEx, ReadProcessMemory.
"""
import ctypes
import ctypes.wintypes as w
import json
import os
import re
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths as P  # noqa: E402


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", w.DWORD),
                ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                ("szExeFile", w.WCHAR * 260)]


class _L(object):
    PROCESSENTRY32W = PROCESSENTRY32W

    @staticmethod
    def key_desc(ktt, kval):
        if ktt == 0x03:
            return "int %d" % struct.unpack("<q", struct.pack("<Q", kval))[0]
        if ktt in (0x44, 0x54):
            return "str %r" % (read_tstring(kval),)
        return "k%02X" % ktt

    @staticmethod
    def clean(s, n=60):
        s = str(s)
        return s if len(s) <= n else s[:n] + "..."

    @staticmethod
    def val_desc(vtt, vval):
        return val_desc(vtt, vval)


L = _L

os.makedirs(P.CACHE, exist_ok=True)
OUT = os.path.join(P.CACHE, "rediscover_result.txt")
PROG = os.path.join(P.CACHE, "rediscover_progress.txt")
EXE = "SilverPalaceClient-Win64-Shipping.exe"
CHUNK = 8 * 1024 * 1024
DEADLINE = 1500.0

NAMES = [
    "POITaskModule", "POITask", "TaskInfoSystem", "UnlockPOITaskTable",
    "WorldCollectionSystem", "StaticServerItemMap", "WorldCollectObjTable",
    "CollectionObjectSystem", "LocationPointModule", "TeleportPoint",
    "PuzzleModule", "PuzzleManager", "MapExplorationManger", "WorldRegionModule",
    "SafeModule", "DuctSystem", "ObserveCollection", "UrbanMemory", "SubModules",
    "TaskInstanceID2Data", "AllFinishedTask", "WorldSubRegionManager",
]
NAME_PATS = sorted({n.encode("ascii") for n in NAMES}, key=len, reverse=True)

k = ctypes.WinDLL("kernel32", use_last_error=True)
H = None
out = []


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", w.DWORD), ("__alignment1", w.DWORD),
                ("RegionSize", ctypes.c_size_t), ("State", w.DWORD), ("Protect", w.DWORD),
                ("Type", w.DWORD), ("__alignment2", w.DWORD)]


def log(s=""):
    print(s, flush=True)
    out.append(s)


def heartbeat(s):
    try:
        with open(PROG, "w", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), s))
    except OSError:
        pass


_MEM_TLS = threading.local()


def read_mem(addr, size):
    if addr is None or addr <= 0 or addr > 0x7FFFFFFF0000 or size <= 0 or size > 16 * 1024 * 1024:
        return b""
    # 小对象读取（探测轮询里大量 16~56 字节的槽位读取）复用线程内缓冲，减少反复分配
    if size <= 4096:
        bufs = getattr(_MEM_TLS, "bufs", None)
        if bufs is None:
            bufs = _MEM_TLS.bufs = {}
        buf = bufs.get(size)
        if buf is None:
            buf = bufs[size] = ctypes.create_string_buffer(size)
    else:
        buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    ok = k.ReadProcessMemory(H, ctypes.c_void_p(addr), buf, size, ctypes.byref(got))
    if not ok or got.value == 0:
        return b""
    return ctypes.string_at(buf, got.value)


def u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def u64(b, o):
    return struct.unpack_from("<Q", b, o)[0]


def read_tstring(tptr, limit=200):
    if not (0x10000 < tptr < 0x7FFFFFFF0000):
        return None
    head = read_mem(tptr, 24)
    if len(head) < 24:
        return None
    tt = head[8]
    if tt == 0x04:
        ln = head[11]
    elif tt == 0x14:
        ln = u64(head, 16)
    else:
        return None
    if ln == 0 or ln > 16384:
        return ""
    raw = read_mem(tptr + 24, min(ln, limit))
    return raw.decode("utf-8", errors="replace")


def val_desc(vtt, vval):
    if vtt == 0x00:
        return "nil"
    if vtt == 0x01:
        return "false"
    if vtt == 0x11:
        return "true"
    if vtt == 0x03:
        return "int %d" % struct.unpack("<q", struct.pack("<Q", vval))[0]
    if vtt == 0x13:
        return "flt %g" % struct.unpack("<d", struct.pack("<Q", vval))[0]
    if vtt in (0x44, 0x54):
        s = read_tstring(vval)
        return "str %r" % (s,)
    if vtt in (0x05, 0x45):
        return "table 0x%X" % vval
    if vtt in (0x06, 0x16, 0x26, 0x46, 0x56, 0x66):
        return "func 0x%X" % vval
    if vtt in (0x07, 0x47):
        return "userdata 0x%X" % vval
    return "tt=0x%02X v=0x%X" % (vtt, vval)


def entries_of(tptr):
    if not (0x10000 < tptr < 0x7FFFFFFF0000) or (tptr & 7):
        return None, []
    head = read_mem(tptr, 56)
    if len(head) < 56 or head[8] != 5:
        return None, []
    ls = head[11]
    if ls > 24:
        return None, []
    info = {"lsizenode": ls, "alimit": u32(head, 12), "array": u64(head, 16),
            "node": u64(head, 24), "meta": u64(head, 40)}
    n = 1 << ls
    ents = []
    if n <= 500000:
        nb = read_mem(info["node"], n * 24)
        if len(nb) == n * 24:
            for i in range(n):
                nd = nb[i * 24:(i + 1) * 24]
                ktt = nd[9]
                if ktt == 0x00 or ktt == 0x0B:
                    continue
                ents.append((i, ktt, u64(nd, 16), nd[8], u64(nd, 0)))
    return info, ents


def field_map(tptr):
    """string-field -> (vtt, vval)"""
    d = {}
    for (i, ktt, kval, vtt, vval) in entries_of(tptr)[1]:
        fn = read_tstring(kval) if ktt in (0x44, 0x54) else None
        if fn is not None:
            d[fn] = (vtt, vval)
    return d


def simple_fields(tptr, names):
    outd = {}
    for (i, ktt, kval, vtt, vval) in entries_of(tptr)[1]:
        fn = read_tstring(kval) if ktt in (0x44, 0x54) else None
        if fn is None or fn not in names:
            continue
        if vtt == 0x03:
            outd[fn] = struct.unpack("<q", struct.pack("<Q", vval))[0]
        elif vtt == 0x13:
            outd[fn] = struct.unpack("<d", struct.pack("<Q", vval))[0]
        elif vtt in (0x44, 0x54):
            outd[fn] = read_tstring(vval)
        elif vtt == 0x11:
            outd[fn] = True
        elif vtt == 0x01:
            outd[fn] = False
        elif vtt == 0x45:
            outd[fn] = {"__table__": vval}
        elif vtt in (0x06, 0x16, 0x26, 0x46, 0x56, 0x66):
            outd[fn] = "func"
        else:
            outd[fn] = val_desc(vtt, vval)
    return outd


def intkey_table(tptr):
    """table int -> int/bool flattened"""
    d = {}
    for (i, ktt, kval, vtt, vval) in entries_of(tptr)[1]:
        if ktt != 0x03:
            d[str(L.key_desc(ktt, kval))] = L.clean(L.val_desc(vtt, vval), 40)
            continue
        kk = struct.unpack("<q", struct.pack("<Q", kval))[0]
        if vtt == 0x03:
            d[str(kk)] = struct.unpack("<q", struct.pack("<Q", vval))[0]
        elif vtt == 0x11:
            d[str(kk)] = True
        elif vtt == 0x01:
            d[str(kk)] = False
        elif vtt == 0x45:
            d[str(kk)] = "tbl"
        else:
            d[str(kk)] = L.clean(val_desc(vtt, vval), 40)
    return d


def walk_regions(handler):
    mbi = MBI()
    addr = 0
    total = 0
    while addr < 0x7FFFFFFF0000:
        if not k.VirtualQueryEx(H, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            addr += 0x10000
            continue
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if size == 0:
            break
        prot = mbi.Protect
        readable = (mbi.State == 0x1000) and (prot & 0xFF) in (0x02, 0x04, 0x08, 0x20, 0x40, 0x80) \
            and not (prot & 0x300)
        if readable and mbi.Type == 0x40000:
            readable = False
        if readable:
            size_scan = min(size, 1024 * 1024 * 1024)
            off = 0
            while off < size_scan:
                n = min(CHUNK, size_scan - off)
                data = read_mem(base + off, n)
                if data:
                    total += len(data)
                    if handler(data, base + off, prot, mbi.Type, total):
                        return
                off += n
        addr = base + size
        if addr == 0:
            break


def find_pid():
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)
    k.Process32FirstW.argtypes = [w.HANDLE, ctypes.POINTER(L.PROCESSENTRY32W)]
    k.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(L.PROCESSENTRY32W)]
    pid = None
    if snap and snap != w.HANDLE(-1).value:
        pe = L.PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        ok = k.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == EXE.lower():
                pid = pe.th32ProcessID
                break
            ok = k.Process32NextW(snap, ctypes.byref(pe))
        k.CloseHandle(snap)
    return pid


def _query_exe_path(pid):
    """取进程的可执行文件完整路径（PROCESS_QUERY_LIMITED_INFORMATION 即可，不需要读内存权限）。"""
    try:
        k = ctypes.windll.kernel32
        k.OpenProcess.restype = w.HANDLE
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.CloseHandle.argtypes = [w.HANDLE]
        h = k.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            k.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
            k.QueryFullProcessImageNameW.restype = w.BOOL
            buf = ctypes.create_unicode_buffer(1024)
            size = w.DWORD(1024)
            if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            k.CloseHandle(h)
    except Exception:
        return ""


def _file_version(path):
    """读 PE 文件的 FileVersion（如 1.0.0.36），失败返回空串。"""
    try:
        ver = ctypes.windll.version
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        ln = w.UINT(0)
        ver.VerQueryValueW.argtypes = [ctypes.c_void_p, w.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(w.UINT)]
        ver.VerQueryValueW.restype = w.BOOL
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(ln)) or not ptr.value:
            return ""
        # VS_FIXEDFILEINFO：dwSignature(0) dwStrucVersion(4) dwFileVersionMS(8) dwFileVersionLS(12)
        vals = (ctypes.c_uint32 * 2).from_address(ptr.value + 8)
        ms, ls = int(vals[0]), int(vals[1])
        return "%d.%d.%d.%d" % ((ms >> 16) & 0xFFFF, ms & 0xFFFF, (ls >> 16) & 0xFFFF, ls & 0xFFFF)
    except Exception:
        return ""


def game_exe_info(pid):
    """当前游戏进程的可执行文件指纹：路径 / 大小 / 修改时间 / 文件版本（用于感知游戏更新；只读文件元数据）。"""
    out = {"path": "", "size": 0, "mtime": 0, "version": ""}
    try:
        path = _query_exe_path(pid)
        if not path:
            return out
        out["path"] = path
        try:
            st = os.stat(path)
            out["size"] = int(st.st_size)
            out["mtime"] = int(st.st_mtime)
        except OSError:
            pass
        out["version"] = _file_version(path)
    except Exception:
        pass
    return out


def main():
    global H
    pid = find_pid()
    log("rediscover started=%s game pid=%s" % (time.strftime("%H:%M:%S"), pid))
    if not pid:
        log("RESULT: game_not_running")
        return
    k.OpenProcess.restype = w.HANDLE
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.CloseHandle.argtypes = [w.HANDLE]
    H = k.OpenProcess(0x0010 | 0x0400, False, pid)
    if not H:
        log("RESULT: open_denied err=%d" % ctypes.get_last_error())
        return
    k.VirtualQueryEx.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
    k.VirtualQueryEx.restype = ctypes.c_size_t
    k.ReadProcessMemory.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                    ctypes.POINTER(ctypes.c_size_t)]
    k.ReadProcessMemory.restype = w.BOOL

    t0 = time.time()
    last_hb = [0.0]
    rx1 = re.compile(b"|".join(re.escape(p) for p in NAME_PATS))
    tstrings = {}
    st1 = {"mb": 0.0}

    def h1(data, addr0, prot, typ, total):
        st1["mb"] = total / 1048576.0
        now = time.time()
        if now - last_hb[0] >= 2.0:
            last_hb[0] = now
            heartbeat("stage1 %.0fMB %.0fs found=%s" % (st1["mb"], now - t0, {kk: len(v) for kk, v in tstrings.items() if v}))
        for m in rx1.finditer(data):
            raw = m.group(0)
            pos = m.start()
            if pos < 24:
                continue
            hb = data[pos - 24:pos]
            if hb[8] != 0x04 or hb[11] != len(raw):
                continue
            name = raw.decode("ascii")
            obj = addr0 + pos - 24
            tstrings.setdefault(name, set()).add(obj)
        return (time.time() - t0) > DEADLINE

    log("Stage1: scanning for TString headers ...")
    walk_regions(h1)
    log("Stage1 done %.0fs scanned %.0fMB" % (time.time() - t0, st1["mb"]))
    for n in NAMES:
        log("  TSTRING %-22s %s" % (n, [hex(x) for x in sorted(tstrings.get(n, []))]))
    if not tstrings:
        log("RESULT: no_tstrings_found (game not in world?)")
        return

    # Stage 2: pointer references
    ptr_map = {}
    for n, adset in tstrings.items():
        for obj in adset:
            ptr_map.setdefault(struct.pack("<Q", obj), []).append((n, obj))
    rx2 = re.compile(b"|".join(re.escape(p) for p in sorted(ptr_map, key=len, reverse=True)))
    node_hits = {}
    st2 = {"mb": 0.0}
    t1 = time.time()

    def h2(data, addr0, prot, typ, total):
        st2["mb"] = total / 1048576.0
        now = time.time()
        if now - last_hb[0] >= 2.0:
            last_hb[0] = now
            heartbeat("stage2 %.0fMB %.0fs hits=%d" % (st2["mb"], now - t0, sum(len(v) for v in node_hits.values())))
        for m in rx2.finditer(data):
            i = m.start()
            A = addr0 + i
            if i >= 16:
                vt = data[i - 8]
                kt = data[i - 7]
                vptr = u64(data, i - 16)
            else:
                ctx = read_mem(A - 16, 16)
                if len(ctx) < 16:
                    continue
                vt = ctx[8]
                kt = ctx[9]
                vptr = u64(ctx, 0)
            if kt not in (0x44, 0x54):
                continue
            for (n, obj) in ptr_map[m.group(0)]:
                lst = node_hits.setdefault(n, [])
                key = (A - 16, vt, vptr)
                if key not in lst and len(lst) < 80:
                    lst.append(key)
        return (time.time() - t0) > DEADLINE

    log("Stage2: scanning for pointer references ...")
    walk_regions(h2)
    log("Stage2 done %.0fs scanned %.0fMB" % (time.time() - t1, st2["mb"]))
    for n in NAMES:
        lst = node_hits.get(n, [])
        tabs = [hex(vp) for (_, vt, vp) in lst if vt == 0x45]
        log("  NODEHITS %-22s count=%d tables=%s" % (n, len(lst), tabs[:12]))

    session = {"pid": pid, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "tstrings": {n: [hex(x) for x in sorted(s)] for n, s in tstrings.items()},
               "nodehits": {n: [[hex(nb), vt, hex(vp)] for (nb, vt, vp) in lst] for n, lst in node_hits.items()}}

    # Stage 3: POITaskModule -> MainModule -> SubModules
    def cand_tables(name):
        return [vp for (_, vt, vp) in node_hits.get(name, []) if vt == 0x45]

    mod = None
    for cand in cand_tables("POITaskModule"):
        fm = field_map(cand)
        if "SubModules" in fm or "SubSystemName" in fm or ("MainModule" in fm and fm["MainModule"][0] == 0x45):
            mod = cand
            break
    log("POITaskModule candidates=%s -> picked=%s" % ([hex(x) for x in cand_tables("POITaskModule")][:6], hex(mod) if mod else None))
    submap = {}
    mainmod = None
    if mod:
        fm = field_map(mod)
        if "MainModule" in fm and fm["MainModule"][0] == 0x45:
            mainmod = fm["MainModule"][1]
            log("MainModule = 0x%X" % mainmod)
            mm = field_map(mainmod)
            if "SubModules" in mm and mm["SubModules"][0] == 0x45:
                subs = mm["SubModules"][1]
                for (i, ktt, kval, vtt, vval) in entries_of(subs)[1]:
                    nm = read_tstring(kval) if ktt in (0x44, 0x54) else None
                    if nm and vtt == 0x45:
                        submap[nm] = vval
                log("SubModules: %d entries (e.g. LocationPointModule=%s PuzzleModule=%s)" % (
                    len(submap), hex(submap.get("LocationPointModule", 0)), hex(submap.get("PuzzleModule", 0))))
    session["main_module"] = hex(mainmod) if mainmod else None
    session["submodules"] = {k2: hex(v2) for k2, v2 in sorted(submap.items())}

    def get_subsystem(module_name, sub_key_candidates):
        mptr = submap.get(module_name)
        if not mptr:
            log("  ! module %s not in SubModules" % module_name)
            return None
        fm = field_map(mptr)
        if "SubSystems" not in fm or fm["SubSystems"][0] != 0x45:
            log("  ! module %s has no SubSystems" % module_name)
            return None
        subs = fm["SubSystems"][1]
        for (i, ktt, kval, vtt, vval) in entries_of(subs)[1]:
            nm = read_tstring(kval) if ktt in (0x44, 0x54) else None
            if nm in sub_key_candidates and vtt == 0x45:
                return vval
        return None

    # ---------- TeleportPoint ----------
    tp = get_subsystem("LocationPointModule", ("TeleportPoint",))
    log("TeleportPoint subsystem = %s" % (hex(tp) if tp else None))
    if tp:
        fm = field_map(tp)
        for fn in ("TeleportPointInstTable", "UnlockedTeleportPointList", "TeleportPointTransTable", "TeleportPointTemplateTable"):
            log("   TP.%s = %s" % (fn, hex(fm[fn][1]) if fn in fm and fm[fn][0] == 0x45 else fm.get(fn)))
        inst_ptr = fm.get("TeleportPointInstTable", (0, 0))[1]
        unl_ptr = fm.get("UnlockedTeleportPointList", (0, 0))[1]
        result = {"inst": [], "unlocked": [], "pid": pid}
        for (i, ktt, kval, vtt, vval) in entries_of(inst_ptr)[1]:
            tk = struct.unpack("<q", struct.pack("<Q", kval))[0] if ktt == 0x03 else None
            if vtt != 0x45:
                result["inst"].append({"key": tk, "raw": val_desc(vtt, vval)})
                continue
            f = simple_fields(vval, ("ID", "MapID", "TemplateID", "POITaskID", "Type", "NPCInfoID", "ImportantNPC", "ExtraInfo"))
            pos = None
            f2 = field_map(vval)
            if "Position" in f2 and f2["Position"][0] == 0x45:
                pos = simple_fields(f2["Position"][1], ("x", "y", "z"))
            result["inst"].append({"key": tk, "ID": f.get("ID"), "MapID": f.get("MapID"), "TemplateID": f.get("TemplateID"),
                                   "POITaskID": f.get("POITaskID"), "Type": f.get("Type"), "NPCInfoID": f.get("NPCInfoID"),
                                   "ImportantNPC": f.get("ImportantNPC"), "ExtraInfo": f.get("ExtraInfo"), "pos": pos})
        result["unlocked"] = list(intkey_table(unl_ptr).keys())
        with open(os.path.join(P.CACHE, "teleport_state2.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        log("   wrote teleport_state2.json: inst=%d unlocked=%d" % (len(result["inst"]), len(result["unlocked"])))

    # ---------- PuzzleManager ----------
    pm = get_subsystem("PuzzleModule", ("PuzzleManager",))
    log("PuzzleManager subsystem = %s" % (hex(pm) if pm else None))
    pz = {"pid": pid, "instances": [], "fields": {}}
    if pm:
        for fn in ("CurrentPuzzleInstanceList", "TaskPuzzleStateList", "CurrentPuzzleExternalStateList",
                   "DynamicPuzzleHoldOnEndList", "DynamicInstanceID2PuzzleID", "CachedDynamicInstanceStateList",
                   "PendingFinishPuzzleIDByInstanceUID", "ActivePuzzles"):
            v = field_map(pm).get(fn)
            if v and v[0] == 0x45:
                pz["fields"][fn] = intkey_table(v[1])
                log("   PM.%s live=%d" % (fn, len(pz["fields"][fn])))
        pz["detail_fields"] = {kk: vv for kk, vv in field_map(pm).items() if kk in (
            "CurrentPuzzleInstanceList", "TaskPuzzleStateList", "DynamicPuzzleHoldOnEndList")}
        cur = field_map(pm).get("CurrentPuzzleInstanceList")
        if cur and cur[0] == 0x45:
            for (i, ktt, kval, vtt, vval) in entries_of(cur[1])[1]:
                key = struct.unpack("<q", struct.pack("<Q", kval))[0] if ktt == 0x03 else L.key_desc(ktt, kval)
                if vtt != 0x45:
                    pz["instances"].append({"key": key, "raw": val_desc(vtt, vval)})
                    continue
                f = simple_fields(vval, ("PuzzleID", "PuzzleState", "bValid", "PuzzleInitState", "InstanceUID",
                                         "bBoundWithPOIBox", "SpawnType", "NestedDepth", "LimitTime", "PlayedCheckType",
                                         "bPuzzleObjectsFinished", "bLastLayer", "bRealDestroy", "PauseReasons", "DisableReasons"))
                loc = None
                f2 = field_map(vval)
                if "FirstPuzzleObjectLocation" in f2 and f2["FirstPuzzleObjectLocation"][0] == 0x45:
                    loc = simple_fields(f2["FirstPuzzleObjectLocation"][1], ("X", "Y", "Z", "x", "y", "z"))
                # strip unpicklable entries
                f = {kk: vv for kk, vv in f.items() if not isinstance(vv, dict)}
                pz["instances"].append({"key": key, "f": f, "loc": loc})
        with open(os.path.join(P.CACHE, "puzzle_state2.json"), "w", encoding="utf-8") as f:
            json.dump(pz, f, ensure_ascii=False, indent=1)
        log("   wrote puzzle_state2.json: instances=%d" % len(pz["instances"]))

    # ---------- other useful anchors ----------
    for name in ("MapExplorationManger", "WorldRegionModule", "SafeModule", "DuctSystem", "ObserveCollection", "UrbanMemory", "WorldCollectionSystem"):
        log("   anchor %-20s tables=%s" % (name, [hex(x) for x in cand_tables(name)][:5]))

    with open(os.path.join(P.CACHE, "session2.json"), "w", encoding="utf-8") as f:
        json.dump(session, f, ensure_ascii=False, indent=1)
    k.CloseHandle(H)
    log("RESULT: rediscover_done pid=%s elapsed=%.0fs" % (pid, time.time() - t0))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa
        import traceback
        log("EXCEPTION: %r" % (e,))
        log(traceback.format_exc())
    try:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
    except OSError:
        pass
