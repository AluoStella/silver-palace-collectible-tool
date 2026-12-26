# -*- coding: utf-8 -*-
"""白银之城 · 收集状态工具 —— 导出核心（quick_export.py）：
只读读取游戏世界中的收集状态，按 master_map.json 生成 Gucia Library 可导入的进度文件。

用法（需管理员权限，因为要 OpenProcess 读游戏内存；只读、不写内存、不发键鼠）：
    python app/quick_export.py            # 正常导出（通常由 exe 图形界面/命令行调用）

输出（exports/，按导出时间命名）：
    exports/gucia_progress_YYYY-MM-DD_HH-MM-SS.json  ← 【导入用】Gucia 网站「设置 → 进度管理 → 导入进度」直接选它
    exports/gucia_progress_latest.json               ← 最新一份的固定别名（脚本/自动同步内部读取用）
    （最多保留最近 KEEP_EXPORTS=10 份时间文件，更早的自动清理）
运行缓存/日志在 cache/（自动生成，可随时删）。
"""
import glob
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
import version as V  # noqa: E402
import paths as P  # noqa: E402

J = P.code_file
CACHE = P.CACHE
EXPORTS = P.EXPORTS
DOCS = P.DOCS
for _d in (CACHE, EXPORTS):
    os.makedirs(_d, exist_ok=True)
LATEST_NAME = "gucia_progress_latest.json"
KEEP_EXPORTS = 10  # 本地按时间命名的导出文件最多保留 10 份（不含 latest 别名）
_WRITE_LOCK = threading.Lock()  # 导出写文件串行化（自动同步线程与关闭时的最终导出可能同时发生）
TIME_RE = re.compile(r"^gucia_progress_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})(?:_(\d+))?\.json$")

# 只读取 master 判定需要的 loot 物品（不再把 StaticServerItemMap 的 3531 个子表全读一遍，减少对游戏进程的读内存次数）
_LOOT_NEEDED = {"key": None, "ids": None}


def _loot_needed_ids():
    """master_map.json 中 loot 规则用到的全部 gameId 集合（按文件路径缓存）。读取失败返回 None（调用方回退为全量读取）。"""
    c = _LOOT_NEEDED
    try:
        p = P.resource("master_map.json")
        if c["key"] == p and c["ids"]:
            return c["ids"]
        with open(p, encoding="utf-8") as f:
            m = json.load(f)
        ids = set()
        for r in (m or {}).values():
            if isinstance(r, dict) and r.get("rule") == "loot":
                try:
                    ids.add(int(r["gameId"]))
                except Exception:
                    pass
        if not ids:
            return None
        c["key"] = p
        c["ids"] = ids
        return ids
    except Exception:
        return None


def _sm_count(live):
    """静态收集物父表条目总数（world_ok 等判断用；sitemap 过滤后 len 只有 718 个需要项）。"""
    try:
        v = live.get("sitemap_total")
        return int(v) if v is not None else len(live.get("sitemap") or ())
    except Exception:
        return 0


def _write_json_atomic(path, obj, **kw):
    """先写临时文件再原子替换：避免其他线程/页面读到写了一半的 JSON，也避免崩溃时留下损坏文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, **kw)
        try:
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, path)


def C(n):
    return os.path.join(CACHE, n)


def E(n):
    return os.path.join(EXPORTS, n)


def export_files():
    """返回 exports/ 下按时间命名的导出文件列表（新→旧）：[(时间标签, 文件名), ...]"""
    res = []
    try:
        for fn in os.listdir(EXPORTS):
            m = TIME_RE.match(fn)
            if m:
                label = "%s %s:%s:%s" % (m.group(1), m.group(2), m.group(3), m.group(4))
                res.append((label, fn))
    except OSError:
        pass
    res.sort(key=lambda x: x[1], reverse=True)
    return res


def prune_exports(keep=KEEP_EXPORTS):
    """只保留最近 keep 份时间命名的导出文件（默认 10 份）。"""
    try:
        files = [fn for _, fn in export_files()]
        for fn in files[keep:]:
            try:
                os.remove(E(fn))
            except OSError:
                pass
    except Exception:
        pass


import rediscover as R  # noqa: E402


# ------------------------------------------------------------------ readers
_PROC = {"pid": None, "h": None}  # 复用的进程句柄：轻量探测 / 后续读取共用同一句柄


def open_proc(pid=None):
    if not pid:
        pid = R.find_pid()
    if not pid:
        return None, None
    k = R.k
    if _PROC["h"] and _PROC["pid"] == pid:
        R.H = _PROC["h"]
        return pid, _PROC["h"]
    if _PROC["h"]:
        try:
            k.CloseHandle(_PROC["h"])
        except Exception:
            pass
        _PROC["h"] = None
        _PROC["pid"] = None
    k.OpenProcess.restype = R.w.HANDLE
    k.OpenProcess.argtypes = [R.w.DWORD, R.w.BOOL, R.w.DWORD]
    h = k.OpenProcess(0x0010 | 0x0400, False, pid)
    if not h:
        return pid, None
    R.H = h
    _PROC["pid"] = pid
    _PROC["h"] = h
    k.ReadProcessMemory.argtypes = [R.w.HANDLE, R.ctypes.c_void_p, R.ctypes.c_void_p,
                                    R.ctypes.c_size_t, R.ctypes.POINTER(R.ctypes.c_size_t)]
    k.ReadProcessMemory.restype = R.w.BOOL
    return pid, h


def arr_elem(tptr, idx0):
    """Lua table array part element idx0 (0-based) -> (tt, val)"""
    info, _ = R.entries_of(tptr)
    if not info:
        return None
    al = info.get("alimit") or 0
    ap = info.get("array") or 0
    if not (al and ap) or idx0 >= al:
        return None
    ab = R.read_mem(ap + idx0 * 16, 16)
    if len(ab) < 16:
        return None
    return ab[8], R.u64(ab, 0)


def keyset(tptr):
    info, ents = R.entries_of(tptr)
    if not info:
        return None
    s = set()
    for (i, ktt, kval, vtt, vval) in ents:
        if ktt == 0x03:
            s.add(struct.unpack("<q", struct.pack("<Q", kval))[0])
        elif ktt in (0x44, 0x54):
            kx = R.read_tstring(kval)
            if kx and kx.lstrip("-").isdigit():
                s.add(int(kx))
    if info.get("alimit") and info.get("array"):
        al = info["alimit"]
        if al <= 20000:
            ab = R.read_mem(info["array"], al * 16)
            for j in range(len(ab) // 16):
                if ab[j * 16 + 8] != 0:
                    s.add(j + 1)
    return s


def int_to_int(tptr):
    info, ents = R.entries_of(tptr)
    out = {}
    if not info:
        return out
    for (i, ktt, kval, vtt, vval) in ents:
        if ktt == 0x03 and vtt == 0x03:
            out[struct.unpack("<q", struct.pack("<Q", kval))[0]] = struct.unpack("<q", struct.pack("<Q", vval))[0]
    return out


def _tstring_eq(tptr, want):
    """Lua 字符串与字节串比较（短/长字符串统一按内容比较）。"""
    if not (0x10000 < tptr < 0x7FFFFFFF0000):
        return False
    hd = R.read_mem(tptr, 24)
    if len(hd) < 24:
        return False
    tt = hd[8]
    if tt == 0x04:
        ln = hd[11]
    elif tt == 0x14:
        ln = R.u64(hd, 16)
    else:
        return False
    if ln != len(want):
        return False
    return R.read_mem(tptr + 24, ln) == want


def sitemap_status(tptr, needed=None, count_out=None):
    """StaticServerItemMap: int id -> status int (absences mean collected).
    性能：每个子表只读表头 + 节点数组，键名用「status」tstring 指针直接匹配
    （Lua 5.4 短字符串全局驻留，同一状态机里所有 "status" 键指向同一地址，只探测一次内容确认），
    不再对 3500+ 子表的每个键逐个读字符串——实机 3531 条目 0.6s → ~0.05s，开宝箱后同步更跟手。
    needed：只读取这些整数 ID 的子表（None=全部）；父表节点数组仍只读一次并统计条目总数（写入 count_out[0]）。
    结构不符（子表节点指针变化 / 键不是 status）时该项按无状态处理，与旧实现语义一致。"""
    info, ents = R.entries_of(tptr)
    out = {}
    if not info:
        return out
    kptr = None
    total = 0
    for (i, ktt, kval, vtt, vval) in ents:
        if ktt != 0x03:
            continue
        total += 1
        iid = struct.unpack("<q", struct.pack("<Q", kval))[0]
        if needed is not None and iid not in needed:
            continue
        st = None
        if vtt == 0x45 and 0x10000 < vval < 0x7FFFFFFF0000:
            hd = R.read_mem(vval, 56)
            if len(hd) >= 56 and hd[8] == 5 and hd[11] <= 24:
                cn = 1 << hd[11]
                cnodes = R.u64(hd, 24)
                if 0x10000 < cnodes < 0x7FFFFFFF0000 and cn <= 500000:
                    cb = R.read_mem(cnodes, cn * 24)
                    if len(cb) == cn * 24:
                        for j in range(cn):
                            co = j * 24
                            cktt = cb[co + 9]
                            if cktt != 0x44 and cktt != 0x54:
                                continue
                            kva = R.u64(cb, co + 16)
                            if kptr is None:
                                if _tstring_eq(kva, b"status"):
                                    kptr = kva
                                else:
                                    continue
                            elif kva != kptr:
                                continue
                            if cb[co + 8] == 0x03:
                                st = struct.unpack_from("<q", cb, co)[0]
                            break
        out[iid] = st
    if count_out is not None:
        try:
            count_out.append(total)
        except Exception:
            pass
    return out


# ------------------------------------------------------------------ resolver
def candidates(nh, anchor):
    vals = []
    for h in nh.get(anchor, []):
        if len(h) >= 3 and h[1] == 0x45 and h[2] not in vals:
            vals.append(h[2])
    return [int(v, 16) for v in vals]


def find_table(nh, anchor, need_keys):
    for addr in candidates(nh, anchor):
        try:
            fm = R.field_map(addr)
        except Exception:
            continue
        if all(k in fm for k in need_keys):
            return addr
    return None


def read_with(addrs, needed=None):
    """addrs: dict with tis/wcs/obs/tps addresses -> dict of live sets。
    sitemap 只读取 master 判定需要的 loot gameId（needed；默认按 master_map 计算），并返回父表条目总数 sitemap_total。"""
    fm = R.field_map(addrs["tis"])
    aft = fm["AllFinishedTask"][1]
    e1 = arr_elem(aft, 0); e2 = arr_elem(aft, 1)
    fin1 = keyset(e1[1]) if e1 and e1[0] == 0x45 else set()
    fin2 = keyset(e2[1]) if e2 and e2[0] == 0x45 else set()
    wf = R.field_map(addrs["wcs"])
    if needed is None:
        needed = _loot_needed_ids()
    _cnt = []
    sitemap = sitemap_status(wf["StaticServerItemMap"][1], needed=needed, count_out=_cnt)
    sitemap_total = _cnt[0] if _cnt else len(sitemap)
    of = R.field_map(addrs["obs"])
    observe = int_to_int(of["ObserveCollectionData"][1])
    unlocked_tp = set()
    if addrs.get("tps"):
        tf = R.field_map(addrs["tps"])
        u = tf.get("UnlockedTeleportPointList")
        if u and u[0] == 0x45:
            unlocked_tp = keyset(u[1]) or set()
    return {"fin1": fin1, "fin2": fin2, "sitemap": sitemap, "sitemap_total": sitemap_total,
            "observe": observe, "unlocked_tp": unlocked_tp}


def resolve_from_nodehits(nh):
    tis = find_table(nh, "TaskInfoSystem", ["AllFinishedTask", "TaskInstanceID2Data", "AllTask"])
    wcs = find_table(nh, "WorldCollectionSystem", ["StaticServerItemMap", "CollectionObjList"])
    obs = find_table(nh, "ObserveCollection", ["ObserveCollectionData"])
    tps = find_table(nh, "TeleportPoint", ["UnlockedTeleportPointList", "TeleportPointInstTable"])
    return {"tis": tis, "wcs": wcs, "obs": obs, "tps": tps}


def _load_lua_hint():
    """读取上次成功定位留下的跨会话提示（模块名+槽偏移+结构偏移）。"""
    try:
        la = json.load(open(C("live_addrs.json"), encoding="utf-8"))
        h = la.get("lua_hint")
        return h if isinstance(h, dict) else None
    except Exception:
        return None


def read_live(log=print, progress=None, allow_hunt=True):
    """Return dict(fin1, fin2, sitemap, observe, unlocked_tp, resolved) or raise RuntimeError.

    progress(msg, detail): 可选进度回调（用于界面/日志显示当前定位阶段）。
    allow_hunt=False：禁用全内存猎取（用于未开启自动同步的单次读取 / 自动同步退避冷却期间；需要时抛出「需要手动定位」提示，由用户点「立即读取并同步」手动定位）。
    """
    def _p(msg, detail=""):
        if progress:
            try:
                progress(msg, detail)
            except Exception:
                pass
    try:
        sess = json.load(open(C("session2.json"), encoding="utf-8"))
    except Exception:
        sess = {}
    pid, h = open_proc()
    if not pid:
        raise RuntimeError("找不到游戏进程（SilverPalaceClient-Win64-Shipping.exe 未运行）")
    if h is None:
        raise RuntimeError("OpenProcess 被拒绝——读取游戏世界数据需要管理员权限，请以管理员身份运行本工具（双击 白银之城收集状态工具.exe 并在 UAC 点「是」；命令行请在管理员终端运行）")
    same_sess = (str(sess.get("pid")) == str(pid))
    nh = sess.get("nodehits", {})
    tried = []
    trusted_addrs = None
    # 同一游戏进程内，上次成功读取/定位得到的表地址直接可用（跨会话的 lua_hint / 全内存定位结束后也会写入这里）
    try:
        la = json.load(open(C("live_addrs.json"), encoding="utf-8"))
        if str(la.get("pid")) == str(pid) and all(la.get("resolved", {}).get(k) for k in ("tis", "wcs", "obs", "tps")):
            trusted_addrs = dict(la["resolved"])
    except Exception:
        pass
    if same_sess:
        tried.append(resolve_from_nodehits(nh))
    best = [None]

    def _try(addrs, trusted=False):
        if not all(addrs.get(k) for k in ("tis", "wcs", "obs")):
            return None
        try:
            live = read_with(addrs)
        except Exception:
            return None
        live["resolved"] = addrs
        if best[0] is None or _sm_count(live) > _sm_count(best[0]):
            best[0] = live
        if _sm_count(live) >= 1000:
            try:
                data = {"pid": pid, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "resolved": {k: v for k, v in addrs.items() if k != "hint"}}
                hint = addrs.get("hint") or _load_lua_hint()
                if hint:
                    data["lua_hint"] = hint
                _write_json_atomic(C("live_addrs.json"), data, indent=1)
            except Exception:
                pass
            return live
        if trusted:
            # 同一会话的缓存地址仍可读取（只是游戏世界数据尚未加载完）：直接返回小幅结果，
            # 由调用方显示「等待进入游戏世界」，避免反复做耗时的内存定位。
            return live
        return None

    if trusted_addrs is not None:
        # 只有旧版同会话（session2 同 pid）才允许接受「表还在但世界未加载完」的小幅结果；
        # 其余情况地址读不满 1000 条视为地址失效，继续走定位提示重新解析。
        live = _try(trusted_addrs, trusted=bool(same_sess))
        if live:
            return live
    for addrs in tried:
        live = _try(addrs)
        if live:
            return live
    # fast path: locate Lua state via cached slot offset (cross-session) or module data + GC list
    hint = _load_lua_hint()
    res = None
    ll = None
    try:
        import lua_locate as ll
        if progress:
            if hint:
                _p("正在定位游戏内存地址", "使用上次定位信息验证中（通常 1~3 秒）")
            else:
                _p("正在定位游戏内存地址", "首次定位需要扫描模块数据（通常数秒）")
        log("缓存地址无效，尝试极速定位（Lua 状态机%s）..." % ("，优先使用上次定位信息" if hint else ""))
        res = ll.locate_live(R.k, h, pid, log=log, progress=progress, hint=hint, allow_hunt=bool(allow_hunt))
    except Exception as e:
        log("极速定位异常: %r" % (e,))
        res = None
    if res:
        live = _try(res)
        if live:
            return live
        log("极速定位拿到地址但读取为空: %s" % ({k: v for k, v in res.items() if k != "hint"},))
    if ll is not None and getattr(ll, "LAST_REASON", "") == "need_manual":
        raise RuntimeError("需要手动定位：后台不自动扫描全内存，请点击「立即读取并同步」完成定位")
    if ll is not None and getattr(ll, "LAST_REASON", "") in ("cooldown", "stale", "not_loaded"):
        # 状态机还在但世界表为空（标题界面 / 加载中 / 切场景）：用独立文案让自动同步改为约 2.5 秒快速重试，
        # 而不是按失败指数退避到 30 秒（进入城内后会立刻检测到并开始读取）。
        raise RuntimeError("世界数据尚未就绪（角色进入城内并活动几步后会自动继续同步）")
    if best[0] is not None:
        return best[0]
    raise RuntimeError("未能定位到游戏收集数据表（若仍在标题界面或加载中，进入游戏世界后会自动读取；若已在城内，请点击「立即读取并同步」重试；如多次出现，请保留 cache/locate_debug.txt 以便排查）")


# ------------------------------------------------------------------ evaluate
def evaluate(live, master):
    fin1, fin2 = live["fin1"], live["fin2"]
    sitemap = live["sitemap"]
    observe = live["observe"]
    utp = live["unlocked_tp"]
    st = {}
    for mid, rule in master.items():
        r = rule["rule"]
        if r == "loot":
            gid = int(rule["gameId"])
            if rule.get("unlocked"):
                # 事件解锁型（调查可疑区域 → 奖励宝箱）：status 0=尚未解锁(事件未完成)；1=已解锁未开、>=2 或条目为空/被删=已开启(事件已完成)
                st[mid] = (sitemap.get(gid) != 0)
            elif gid in sitemap and sitemap[gid] is not None:
                st[mid] = (sitemap[gid] >= 2)
            else:
                st[mid] = True  # 条目被删或为空 = 已领取
        elif r == "pin":
            st[mid] = int(rule["tp"]) in utp
        elif r == "task":
            pool = fin1 if rule.get("set") == "fin1" else fin2
            st[mid] = any(int(t) in pool for t in rule["tasks"])
        elif r == "observe":
            st[mid] = observe.get(int(rule["observeId"])) == 4
        else:
            raise RuntimeError("unknown rule %r" % r)
    return st


def write_outputs(st, tag="", master=None):
    with _WRITE_LOCK:
        return _write_outputs_locked(st, tag=tag, master=master)


def _write_outputs_locked(st, tag="", master=None):
    sync = {"__idScheme": "region-blocks-v1"}
    for k in sorted(st):
        sync[k] = bool(st[k])
    collected = {"__idScheme": "region-blocks-v1"}
    for k in sorted(st):
        if st[k]:
            collected[k] = True
    old = {}
    try:
        old = json.load(open(E(LATEST_NAME), encoding="utf-8"))
    except Exception:
        pass
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    base = "gucia_progress_%s%s" % (stamp, tag)
    fn = base + ".json"
    i = 2
    while os.path.exists(E(fn)):
        fn = "%s_%d.json" % (base, i)
        i += 1
    out_path = E(fn)
    _write_json_atomic(out_path, sync, ensure_ascii=False, indent=0)
    _write_json_atomic(E(LATEST_NAME), sync, ensure_ascii=False, indent=0)
    prune_exports()
    # diff
    nt = sorted(k for k in st if st[k] and old.get(k) is not True)
    nf = sorted(k for k in st if not st[k] and old.get(k) is True)
    print("导出完成：%d 个点位（已收集 true=%d / 未收集 false=%d）" % (
        len(st), sum(1 for v in st.values() if v), sum(1 for v in st.values() if not v)))
    print("导出文件：exports/%s（同时更新 exports/%s）" % (fn, LATEST_NAME))
    # 分类小计
    from collections import defaultdict
    cat = defaultdict(lambda: [0, 0])
    for k, v in st.items():
        iid = ((master or {}).get(k) or {}).get("itemId", "?")
        cat[iid][0 if v else 1] += 1
    print("分类小计（已收集/未收集）：")
    for iid in sorted(cat):
        print("   %-20s %d / %d" % (iid, cat[iid][0], cat[iid][1]))
    if old and not tag:
        print("与上次导出相比：新增已收集 %d 个%s；变为未收集 %d 个%s" % (
            len(nt), (" " + ",".join(nt[:12])) if nt else "", len(nf), (" " + ",".join(nf[:12])) if nf else ""))
    return sync, collected, out_path


def _run_rescan():
    import runpy
    print("正在进行全量重定位（rescan_state.py，约 2~3 分钟；请保持游戏在城里，不要用鼠标点黑窗）...")
    try:
        runpy.run_path(P.code_file("rescan_state.py"), run_name="__main__")
    except SystemExit:
        pass


def main():
    print("%s v%s ｜ 最后测试 %s ｜ 适配游戏 %s" % (V.APP_NAME, V.APP_VERSION, V.RELEASE_DATE, V.GAME_VERSION_FULL))
    master = json.load(open(P.resource("master_map.json"), encoding="utf-8"))
    auto = "--auto" in sys.argv
    try:
        live = read_live()
    except RuntimeError as e:
        msg = str(e)
        if auto and ("未能定位" in msg or "游戏已重启" in msg):
            print(msg)
            _run_rescan()
            try:
                live = read_live()
            except RuntimeError as e2:
                print("ERROR: 重定位后仍失败：%s" % e2)
                return 2
        else:
            print("ERROR: %s" % msg)
            return 2
    if auto and _sm_count(live) < 1000:
        print("实时收集物表为空（可能世界尚未加载完或表实例又变了）")
        _run_rescan()
        try:
            live = read_live()
        except RuntimeError as e2:
            print("ERROR: 重定位后仍失败：%s" % e2)
            return 2
    # sanity: world must be loaded
    if _sm_count(live) < 1000 or len(live["fin2"]) < 20 or len(live["observe"]) < 100 or len(live["unlocked_tp"]) < 10:
        print("ERROR: 游戏世界数据未加载（静态收集物=%d 传送点=%d）——请先进入游戏世界（角色出现在城里、能走动），再运行本脚本。" % (
            _sm_count(live), len(live["unlocked_tp"])))
        return 3
    print("实时数据：静态收集物 %d 条，POI完成 %d，主线完成 %d，观察收集 %d，已解锁传送点 %d" % (
        _sm_count(live), len(live["fin2"]), len(live["fin1"]), len(live["observe"]), len(live["unlocked_tp"])))
    st = evaluate(live, master)
    _, _, out_path = write_outputs(st, master=master)
    print("现在可打开 Gucia Library 地图（https://gucia-library.pages.dev/）→ 设置 → 进度管理 → 导入进度 → 选择 exports\\%s" % os.path.basename(out_path))
    return 0


class _Tee(object):
    def __init__(self, *fs):
        self.fs = fs

    def write(self, s):
        for f in self.fs:
            try:
                f.write(s)
            except Exception:
                pass

    def flush(self):
        for f in self.fs:
            try:
                f.flush()
            except Exception:
                pass


if __name__ == "__main__":
    _logf = open(C("export_last.log"), "w", encoding="utf-8")
    sys.stdout = _Tee(sys.stdout, _logf)
    sys.stderr = _Tee(sys.stderr, _logf)
    code = 9
    try:
        code = main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    except Exception as e:
        import traceback
        print("EXCEPTION %r" % (e,))
        print(traceback.format_exc())
    finally:
        try:
            _logf.write("\n[exit=%s at %s]\n" % (code, time.strftime("%Y-%m-%d %H:%M:%S")))
            _logf.flush()
            _logf.close()
        except Exception:
            pass
    sys.exit(code)
