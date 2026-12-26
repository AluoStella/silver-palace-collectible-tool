# -*- coding: utf-8 -*-
"""重新定位实时状态表 v2（只读，加速版）：
  · Stage1：多线程扫所有 MEM_PRIVATE 可读内存，找 10 个锚点 TString（6 线程，16MB 大块；跳过 exe/dll 映像）
  · Stage2：只扫「出现过锚点 TString 的内存区域」（Lua 堆所在区域）找引用节点；
            若解析不成功再退回全量扫描。
  · 解析出 TaskInfoSystem / WorldCollectionSystem / ObserveCollection / TeleportPoint 当前实例，
    写入 live_addrs.json（并合并 nodehits 进 session2.json）。
进度写在 rescan_progress.txt（不向控制台刷屏，避免 QuickEdit 误点卡住）。"""
import json, os, re, struct, sys, threading, time, queue
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths as P  # noqa: E402
CACHE = P.CACHE
os.makedirs(CACHE, exist_ok=True)


def C(n):
    return os.path.join(CACHE, n)
import rediscover as R

import ctypes
import ctypes.wintypes as w

OUT = C("rescan_result.txt")
PROG = C("rescan_progress.txt")
CHUNK = 16 * 1024 * 1024
THREADS = 6
DEADLINE = 900.0
NAMES = ["WorldCollectionSystem", "StaticServerItemMap", "WorldCollectObjTable", "TaskInfoSystem",
         "AllFinishedTask", "ObserveCollection", "ObserveCollectionData", "TeleportPoint",
         "UnlockedTeleportPointList", "SubModules"]
lines = []
lock = threading.Lock()
t0 = time.time()
st = {"mb": 0.0, "hits2": 0}


def log(s=""):
    with lock:
        lines.append(str(s))
        try:
            open(OUT, "w", encoding="utf-8").write("\n".join(lines) + "\n")
        except OSError:
            pass


def ph(s):
    try:
        open(PROG, "w").write(s + "\n")
    except OSError:
        pass


def tcount(ptr):
    info, ents = R.entries_of(ptr)
    if not info:
        return None
    return len(ents) if not (info.get("alimit") or 0) else max(len(ents), info.get("alimit") or 0)


def list_regions(k, include_image=False):
    regs = []
    mbi = R.MBI()
    addr = 0
    while addr < 0x7FFFFFFF0000:
        if not k.VirtualQueryEx(R.H, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            addr += 0x10000
            continue
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if size == 0:
            break
        prot = mbi.Protect
        readable = (mbi.State == 0x1000) and (prot & 0xFF) in (0x02, 0x04, 0x08, 0x20, 0x40, 0x80) and not (prot & 0x300)
        if readable and mbi.Type == 0x40000:
            readable = False
        if readable and mbi.Type == 0x1000000 and not include_image:
            readable = False
        if readable:
            regs.append((base, min(size, 512 * 1024 * 1024)))
        addr = base + size
        if addr == 0:
            break
    return regs


def run_parallel(k, regs, worker, label):
    q = queue.Queue()
    for r in regs:
        q.put(r)
    workers = max(1, min(THREADS, len(regs)))

    def th():
        while True:
            try:
                base, size = q.get_nowait()
            except queue.Empty:
                return
            off = 0
            while off < size:
                if time.time() - t0 > DEADLINE * 2:
                    return
                n = min(CHUNK, size - off)
                data = R.read_mem(base + off, n)
                if data:
                    with lock:
                        st["mb"] += len(data) / 1048576.0
                    worker(data, base + off, base)
                off += n

    ts = [threading.Thread(target=th) for _ in range(workers)]
    for t in ts:
        t.start()
    lastp = [0.0]
    while any(t.is_alive() for t in ts):
        time.sleep(2.0)
        msg = "%s %.0fMB %.0fs" % (label, st["mb"], time.time() - t0)
        ph(msg)
        if time.time() - lastp[0] >= 8.0:
            lastp[0] = time.time()
            try:
                print(msg, flush=True)
            except Exception:
                pass
    for t in ts:
        t.join()


def main():
    log("rescan v3 started=%s" % time.strftime("%H:%M:%S"))
    pid = R.find_pid()
    log("game pid=%s threads=%d chunk=%dMB" % (pid, THREADS, CHUNK // 1048576))
    if not pid:
        log("RESULT: game_not_running"); return 2
    k = R.k
    k.OpenProcess.restype = R.w.HANDLE
    k.OpenProcess.argtypes = [R.w.DWORD, R.w.BOOL, R.w.DWORD]
    h = k.OpenProcess(0x0010 | 0x0400, False, pid)
    if not h:
        log("RESULT: open_denied"); return 3
    R.H = h
    k.VirtualQueryEx.argtypes = [R.w.HANDLE, R.ctypes.c_void_p, R.ctypes.POINTER(R.MBI), R.ctypes.c_size_t]
    k.VirtualQueryEx.restype = R.ctypes.c_size_t
    k.ReadProcessMemory.argtypes = [R.w.HANDLE, R.ctypes.c_void_p, R.ctypes.c_void_p,
                                    R.ctypes.c_size_t, R.ctypes.POINTER(R.ctypes.c_size_t)]
    k.ReadProcessMemory.restype = R.w.BOOL

    pats = [n.encode("ascii") for n in NAMES]
    tstrings = {}
    hit_regions = {}

    def w1(data, addr0, rbase=None):
        n = len(data)
        for p in pats:
            start = 0
            while True:
                pos = data.find(p, start)
                if pos < 0:
                    break
                start = pos + 1
                if pos < 24:
                    continue
                hb = data[pos - 24:pos]
                if hb[8] == 0x04 and hb[11] == len(p):
                    obj = addr0 + pos - 24
                    nm = p.decode("ascii")
                    s = tstrings.setdefault(nm, set())
                    if obj not in s:
                        s.add(obj)
                        if rbase is not None:
                            hit_regions[rbase] = True

    regs = list_regions(k, include_image=False)
    log("stage1: %d regions, %.1f GB" % (len(regs), sum(s for _, s in regs) / 1073741824.0))
    run_parallel(k, regs, w1, "stage1")
    log("stage1 done %.0fs %.0fMB" % (time.time() - t0, st["mb"]))
    for nm in NAMES:
        log("  TSTRING %-24s %s" % (nm, [hex(x) for x in sorted(tstrings.get(nm, []))]))
    if not any(tstrings.values()):
        log("RESULT: no_tstrings"); return 4

    ptr_map = {}
    for nm, adset in tstrings.items():
        for obj in adset:
            ptr_map.setdefault(struct.pack("<Q", obj), []).append(nm)
    pat_list = list(ptr_map.keys())
    nh = {}

    def w2(data, addr0, rbase=None):
        n = len(data)
        for pat in pat_list:
            start = 0
            while True:
                pos = data.find(pat, start)
                if pos < 0:
                    break
                start = pos + 1
                if pos < 16 or pos + 8 > n:
                    continue
                nd = pos - 16
                if data[nd + 9] not in (0x44, 0x54):
                    continue
                vt = data[nd + 8]
                vp = struct.unpack("<Q", data[nd:nd + 8])[0]
                for nm in ptr_map[pat]:
                    lst = nh.setdefault(nm, [])
                    key = (addr0 + nd, vt, vp)
                    if key not in lst and len(lst) < 120:
                        lst.append(key)
                        st["hits2"] += 1

    allregs = list_regions(k, include_image=False)
    fast_regs = [(b, s) for (b, s) in allregs if b in hit_regions]
    log("stage2 fast: %d/%d regions, %.2f GB" % (len(fast_regs), len(allregs), sum(s for _, s in fast_regs) / 1073741824.0))
    st["mb"] = 0.0
    run_parallel(k, fast_regs, w2, "stage2")
    log("stage2 fast done %.0fs %.0fMB hits=%d" % (time.time() - t0, st["mb"], st["hits2"]))

    def resolve():
        res = {}

        def cands(name):
            outp = []
            for (vt, vp) in {(v[1], v[2]) for v in nh.get(name, [])}:
                if vt == 0x45 and vp not in outp:
                    outp.append(vp)
            return outp

        for a in cands("TaskInfoSystem"):
            fm = R.field_map(a)
            if "AllFinishedTask" in fm and "AllTask" in fm and len(fm) > 150:
                res.setdefault("tis", a)
        best = None
        for a in cands("WorldCollectionSystem"):
            fm = R.field_map(a)
            if "StaticServerItemMap" in fm and fm["StaticServerItemMap"][0] == 0x45:
                sm = fm["StaticServerItemMap"][1]
                c = tcount(sm)
                if c and (best is None or c > best[0]):
                    best = (c, a, sm)
        vals2 = []
        for vp in cands("StaticServerItemMap"):
            c = tcount(vp)
            if c and c > 100:
                vals2.append((c, vp))
        if best and best[0] > 100:
            res["wcs"], res["sitemap"], res["sitemap_count"] = best[1], best[2], best[0]
        elif vals2:
            vals2.sort(reverse=True)
            res["sitemap"], res["sitemap_count"] = vals2[0][1], vals2[0][0]
            for a in cands("WorldCollectionSystem"):
                fm = R.field_map(a)
                if "StaticServerItemMap" in fm and fm["StaticServerItemMap"][1] == vals2[0][1]:
                    res["wcs"] = a
        for a in cands("ObserveCollection"):
            fm = R.field_map(a)
            if "ObserveCollectionData" in fm and fm["ObserveCollectionData"][0] == 0x45:
                c = tcount(fm["ObserveCollectionData"][1])
                if c and c >= 100 and "obs" not in res:
                    res["obs"], res["observe_data"], res["observe_count"] = a, fm["ObserveCollectionData"][1], c
        if "obs" not in res:
            for vp in cands("ObserveCollectionData"):
                c = tcount(vp)
                if c and c >= 100 and "obs" not in res:
                    res["observe_data"], res["observe_count"] = vp, c
        for a in cands("TeleportPoint"):
            fm = R.field_map(a)
            if "UnlockedTeleportPointList" in fm and fm["UnlockedTeleportPointList"][0] == 0x45 and "TeleportPointInstTable" in fm:
                c = tcount(fm["UnlockedTeleportPointList"][1])
                if c and c > 0 and "tps" not in res:
                    res["tps"], res["unlocked_tp"], res["unlocked_count"] = a, fm["UnlockedTeleportPointList"][1], c
        return res

    def okof(res):
        return all(x in res for x in ("wcs", "tis", "obs", "tps")) and res.get("sitemap_count", 0) > 1000

    res = resolve()
    if not okof(res):
        log("fast stage2 not enough -> full stage2 fallback")
        st["mb"] = 0.0
        run_parallel(k, allregs, w2, "stage2-full")
        res = resolve()
    ok = okof(res)
    log("RESOLVED: %s" % json.dumps({k2: (hex(v) if isinstance(v, int) and v > 0xFFFF else v) for k2, v in res.items()}, ensure_ascii=False))
    out = {"pid": pid, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "resolved": res}
    try:
        old = json.load(open(C("live_addrs.json"), encoding="utf-8"))
        if isinstance(old.get("lua_hint"), dict):
            out["lua_hint"] = old["lua_hint"]
    except Exception:
        pass
    if ok:
        json.dump(out, open(C("live_addrs.json"), "w", encoding="utf-8"), indent=1)
        log("wrote live_addrs.json")
    else:
        json.dump(out, open(C("live_addrs_partial.json"), "w", encoding="utf-8"), indent=1)
        log("NOT ok -> live_addrs_partial.json")
    try:
        sess = json.load(open(C("session2.json"), encoding="utf-8"))
        if str(sess.get("pid")) != str(pid):
            sess = {"pid": pid, "time": time.strftime("%Y-%m-%d %H:%M:%S"), "tstrings": {}, "nodehits": {}}
        sess["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        for n in NAMES:
            if nh.get(n):
                sess.setdefault("nodehits", {})[n] = [[hex(a), vt, hex(vp)] for (a, vt, vp) in nh[n]]
        json.dump(sess, open(C("session2.json"), "w", encoding="utf-8"))
        log("session2.json nodehits merged")
    except Exception as e:
        log("merge session2 failed: %r" % (e,))
    k.CloseHandle(h)
    log("RESULT: rescan_done ok=%s elapsed=%.0fs" % (ok, time.time() - t0))
    return 0 if ok else 5


if __name__ == "__main__":
    code = 9
    try:
        code = main()
    except Exception as e:
        import traceback
        log("EXCEPTION %r" % (e,)); log(traceback.format_exc())
    log("[exit=%s at %s]" % (code, time.strftime("%H:%M:%S")))
    sys.exit(code)
