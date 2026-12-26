# -*- coding: utf-8 -*-
"""玩家位置诊断（只读，排查 / 校准用）：枚举 Lua 对象里的坐标候选与 RoleManager 模块表，并连续采样变化。

用法（需要管理员权限，由工具 exe 提供）：
    白银之城收集状态工具.exe --player-diag 90

流程：
  1. 读 cache/live_addrs.json 的 lua_hint，沿 Lua GC 链遍历一次；
  2. 收集“含两个能映射进地图的数字字段”的候选小表（与 player_track 同一套初筛）；
  3. 按本游戏 UnLua 的 RoleManager 方法名（GetCharacterLocation / GetCharacterRotation 等）定位模块表 / 元表，
     导出它们的字段（数值、字符串、函数、子表与子表一层内容）；
  4. 在指定秒数内连续采样候选表坐标槽位与模块表数值字段，统计变化量，找出随角色移动的表；
  5. 结果写入 cache/player_diag.json 与 cache/player_diag.txt。
"""
import ctypes
import json
import math
import os
import struct
import sys
import time

import paths as P
import rediscover as R
import quick_export as Q
import lua_locate as L
import player_track as PT

_U64 = struct.Struct("<Q").unpack_from
_U32 = struct.Struct("<I").unpack_from


def _msgbox(text, title="白银之城 · 玩家位置诊断", icon=0x40):
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, icon | 0x40000 | 0x1000)
    except Exception:
        pass


def _out_paths():
    d = P.CACHE
    return os.path.join(d, "player_diag.txt"), os.path.join(d, "player_diag.json")


class _Log(object):
    def __init__(self, path):
        self.path = path
        self.t0 = time.time()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("")
        except Exception:
            pass

    def __call__(self, msg):
        line = "%6.1fs  %s" % (time.time() - self.t0, msg)
        try:
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            print(line, flush=True)
        except Exception:
            pass


def _iter_objects(rd, head):
    """沿 GC 链产出 (addr, tt, next)；使用页缓存读对象头。"""
    pages = rd._pages
    raw = rd._raw
    page_sz = rd.PAGE
    max_pages = rd.MAX_PAGES
    cur = head
    seen = set()
    steps = 0
    while cur and steps < 4000000:
        if cur in seen:
            break
        seen.add(cur)
        if (cur & 7) or not (0x10000 < cur < L._LIMIT):
            break
        pg = cur & ~(page_sz - 1)
        off = cur - pg
        buf = pages.get(pg)
        if buf is None:
            buf = raw(pg, page_sz)
            if len(pages) >= max_pages:
                pages.clear()
            pages[pg] = buf
        if off + 16 <= len(buf):
            nxt = _U64(buf, off)[0]
            tt = buf[off + 8] & 0x7F
            yield cur, tt, buf, off
        else:
            hd = rd.read(cur, 16)
            if len(hd) < 16:
                break
            nxt = _U64(hd, 0)[0]
            tt = hd[8] & 0x7F
            yield cur, tt, None, 0
        cur = nxt
        steps += 1


def _str_bytes(rd, ptr, limit=80):
    try:
        b = L._read_tstring_bytes(rd, ptr)
        if b is None:
            return None
        return b[:limit].decode("utf-8", "ignore")
    except Exception:
        return None


def _val_kind(vtt, vraw, rd):
    t = vtt & 0x3F  # 去掉 collectable 标记位（0x40）
    if t == 0x00:
        return None
    if t == 0x01:
        return "bool", bool(vtt & 0x10), vraw
    if t == 0x03:
        return "int", PT._i64(vraw), vraw
    if t == 0x13:
        return "float", PT._f64(vraw), vraw
    if t in (0x04, 0x14):
        return "str", _str_bytes(rd, vraw), vraw
    if t == 0x05:
        return "table", hex(vraw), vraw
    if t == 0x06:
        return "func", hex(vraw), vraw
    if t == 0x16:
        return "cfunc", hex(vraw), vraw
    if t == 0x07:
        return "userdata", hex(vraw), vraw
    if t == 0x02:
        return "lightud", hex(vraw), vraw
    return "tt%02X" % vtt, hex(vraw), vraw


def read_full_table(rd, tptr, max_ls=8, max_entries=96):
    """导出表的所有字段（字符串键解码；保留数值 / 字符串 / 表引用 / 函数类型）与元表指针。"""
    try:
        th = L._table_head(rd, tptr)
    except Exception:
        th = None
    if not th:
        return None
    ls, head = th
    if ls > max_ls:
        return {"addr": hex(tptr), "too_big": True, "ls": ls}
    alimit = _U32(head, 12)[0]
    array = _U64(head, 16)[0]
    node = _U64(head, 24)[0]
    meta = _U64(head, 40)[0]
    fields = []
    n = 1 << ls
    if n and node and 0x10000 < node < L._LIMIT:
        try:
            nb = rd.read(node, n * 24)
        except Exception:
            nb = b""
        for i in range(min(n, len(nb) // 24)):
            o = i * 24
            ktt = nb[o + 9]
            if ktt == 0x00 or ktt == 0x0B:
                continue
            vtt = nb[o + 8]
            vraw = _U64(nb, o)[0]
            key = PT._key_text(rd, ktt, _U64(nb, o + 16)[0])
            kind = _val_kind(vtt, vraw, rd)
            if kind is None:
                continue
            fields.append({"k": key, "t": kind[0], "v": kind[1], "raw": hex(kind[2])})
            if len(fields) >= max_entries:
                break
    if alimit and array and 0x10000 < array < L._LIMIT and len(fields) < max_entries:
        cnt = min(int(alimit), 24)
        try:
            ab = rd.read(array, cnt * 16)
        except Exception:
            ab = b""
        for j in range(len(ab) // 16):
            vtt = ab[j * 16 + 8]
            vraw = _U64(ab, j * 16)[0]
            kind = _val_kind(vtt, vraw, rd)
            if kind is None:
                continue
            fields.append({"k": str(j + 1), "t": kind[0], "v": kind[1], "raw": hex(kind[2])})
            if len(fields) >= max_entries:
                break
    return {"addr": hex(tptr), "ls": ls, "alimit": alimit, "meta": hex(meta) if meta else None, "fields": fields}


def _dump_table(rd, tptr, depth=1, seen=None):
    seen = seen if seen is not None else set()
    d = read_full_table(rd, tptr)
    if d is None:
        return None
    if tptr in seen:
        return d
    seen.add(tptr)
    if depth > 0:
        sub = []
        for f in d.get("fields") or []:
            if f.get("t") == "table":
                try:
                    ptr = int(f["raw"], 16)
                except Exception:
                    continue
                if ptr in seen:
                    continue
                child = read_full_table(rd, ptr)
                if child is not None:
                    sub.append(child)
                if len(sub) >= 14:
                    break
        d["children"] = sub
    return d


def _find_role_tables(rd, head, log):
    """按方法名定位 RoleManager 相关表：先找同名 TString，再找用它作键的表（含元表）。"""
    want = {n.encode("ascii"): n for n in PT.ROLE_METHODS}
    lens = set(len(k) for k in want)
    str_addrs = {}
    for cur, tt, buf, off in _iter_objects(rd, head):
        if tt not in (0x04, 0x14):
            continue
        ln = None
        if buf is not None and off + 24 <= len(buf):
            ln = buf[off + 11] if tt == 0x04 else _U64(buf, off + 16)[0]
        if ln is None:
            hd = rd.read(cur, 24)
            if len(hd) < 24:
                continue
            ln = hd[11] if tt == 0x04 else _U64(hd, 16)[0]
        if ln not in lens:
            continue
        try:
            sb = rd.read(cur + 24, ln)
        except Exception:
            continue
        if len(sb) == ln and sb in want:
            str_addrs[cur] = want[sb]
    log("RoleManager 方法名字符串命中：%s" % {v: hex(k) for k, v in str_addrs.items()})
    hits = []
    seen_owner = set()
    if not str_addrs:
        return hits, {}
    for cur, tt, buf, off in _iter_objects(rd, head):
        if tt != 5:
            continue
        try:
            hd = rd.read(cur, 56)
        except Exception:
            continue
        if len(hd) < 56 or hd[8] != 5:
            continue
        ls = hd[11]
        if ls > 8:
            continue
        alimit = _U32(hd, 12)[0]
        array = _U64(hd, 16)[0]
        node = _U64(hd, 24)[0]
        meta = _U64(hd, 40)[0]
        n = 1 << ls
        matched = []
        if n and node and 0x10000 < node < L._LIMIT:
            try:
                nb = rd.read(node, n * 24)
            except Exception:
                nb = b""
            for i in range(min(n, len(nb) // 24)):
                o = i * 24
                if nb[o + 9] in (0x44, 0x54):
                    kval = _U64(nb, o + 16)[0]
                    if kval in str_addrs:
                        matched.append((str_addrs[kval], "own"))
        if meta and 0x10000 < meta < L._LIMIT:
            try:
                mh = rd.read(meta, 56)
            except Exception:
                mh = b""
            if len(mh) >= 56 and mh[8] == 5 and mh[11] <= 8:
                mls = mh[11]
                mnode = _U64(mh, 24)[0]
                mn = 1 << mls
                if mn and mnode and 0x10000 < mnode < L._LIMIT:
                    try:
                        mnb = rd.read(mnode, mn * 24)
                    except Exception:
                        mnb = b""
                    for i in range(min(mn, len(mnb) // 24)):
                        o = i * 24
                        if mnb[o + 9] in (0x44, 0x54):
                            kval = _U64(mnb, o + 16)[0]
                            if kval in str_addrs:
                                matched.append((str_addrs[kval], "meta"))
        if matched:
            if cur not in seen_owner:
                seen_owner.add(cur)
                hits.append({"owner": hex(cur), "methods": sorted(set(m[0] for m in matched)),
                             "where": sorted(set(m[1] for m in matched)), "meta": hex(meta) if meta else None,
                             "dump": _dump_table(rd, cur, depth=1), "meta_dump": _dump_table(rd, meta, depth=1) if meta else None})
        if len(hits) >= 24:
            break
    log("RoleManager 相关表命中：%d 个" % len(hits))
    return hits, {v: hex(k) for k, v in str_addrs.items()}


def main(seconds=90, notify=True):
    log_path, json_path = _out_paths()
    log = _Log(log_path)
    try:
        seconds = float(seconds)
    except Exception:
        seconds = 90.0
    seconds = max(10.0, min(300.0, seconds))
    log("=== 玩家位置诊断开始 seconds=%.0f admin=%s pid=%s" % (seconds, bool(ctypes.windll.shell32.IsUserAnAdmin()), os.getpid()))
    if not ctypes.windll.shell32.IsUserAnAdmin():
        if notify:
            _msgbox("需要管理员权限：请通过工具 exe 运行本诊断（会请求 UAC）。", icon=0x30)
        return 1
    if notify:
        _msgbox("玩家位置诊断将运行约 %d 秒。\n\n请切回游戏，在主城内持续走动、并转几次身（不要站着不动）。\n诊断结束后会再次提示。" % int(seconds))
    # ---------- 读 live_addrs / GC 头 ----------
    la = None
    try:
        la = json.load(open(os.path.join(P.CACHE, "live_addrs.json"), encoding="utf-8"))
    except Exception:
        la = None
    if not la or not la.get("pid") or not la.get("lua_hint"):
        log("没有可用的 cache/live_addrs.json（请先打开一次工具并等它读取进度成功）")
        if notify:
            _msgbox("没有找到 cache/live_addrs.json。\n请先打开一次工具并等首页读取到进度，再运行本诊断。", icon=0x30)
        return 2
    pid = int(la["pid"])
    kh = la["lua_hint"]
    _p, h = Q.open_proc(pid)
    if not h:
        log("OpenProcess 失败 pid=%d err=%s" % (pid, R.k.GetLastError()))
        if notify:
            _msgbox("无法打开游戏进程（pid=%d）。请确认游戏仍在运行。" % pid, icon=0x30)
        return 3
    rd = L.FastReader(R.k)
    rd.PAGE = 32768
    rd.MAX_PAGES = 8192
    st = int(kh["state"])
    g_off = int(kh.get("g_off", 24) or 24)
    allgc_off = int(kh.get("allgc_off", 0xE8) or 0)
    gb_ = rd.read(st + g_off, 8)
    G = _U64(gb_, 0)[0] if len(gb_) >= 8 else 0
    gb = rd.read(G, max(0x400, allgc_off + 8))
    head = _U64(gb, allgc_off)[0] if len(gb) >= allgc_off + 8 else 0
    log("pid=%d lua_hint=%s G=0x%X head=0x%X" % (pid, kh, G, head))
    if not (0x10000 < head < L._LIMIT):
        log("GC 链头无效")
        if notify:
            _msgbox("读取 Lua 状态机失败，请确认游戏仍在城内。", icon=0x30)
        return 4
    # ---------- 1) 候选扫描 ----------
    t0 = time.time()
    cands, parents, children, stats = PT.scan_candidates(rd, head, log=log)
    scan_s = time.time() - t0
    log("候选扫描完成：%d 个对象，候选表 %d 个，用时 %.1fs" % (stats.get("steps", 0), len(cands), scan_s))
    # ---------- 1b) 运行时模块树直达（角色子系统缓存表：位置 / 朝向 yaw） ----------
    try:
        pm = PT.probe_player_module(rd, kh)
    except Exception as e:
        pm = {"ok": False, "reason": "error", "lines": ["probe_player_module 异常：%r" % (e,)]}
    log("模块树直达角色子系统：ok=%s reason=%s" % (pm.get("ok"), pm.get("reason")))
    for ln in pm.get("lines") or []:
        log("  " + str(ln))
    pm_out = {k: pm.get(k) for k in ("ok", "reason", "path", "yaw", "dir", "lines")}
    if pm.get("pos"):
        pm_out["pos"] = {k: v for k, v in pm["pos"].items() if k != "fields"}
    # ---------- 2) RoleManager 模块表 ----------
    try:
        role_hits, str_map = _find_role_tables(rd, head, log)
    except Exception as e:
        role_hits, str_map = [], {}
        log("RoleManager 定位异常：%r" % (e,))
    for rh in role_hits[:8]:
        log("Role 表 %s 方法=%s where=%s meta=%s" % (rh["owner"], rh["methods"], rh["where"], rh["meta"]))
    # ---------- 3) 组装采样对象 ----------
    def prio(c):
        nf = len(c.get("fields") or [])
        return ((6 if c.get("named") else 0) + (3 if 2 <= nf <= 5 else 0) +
                (2 if any(PT.YAW_RE.search(f[0] or "") for f in c.get("fields") or []) else 0) + (1 if nf >= 3 else 0))
    cands_sorted = sorted(cands, key=lambda c: -prio(c))
    sampled = cands_sorted[:1600]
    log("候选采样：%d（候选共 %d）" % (len(sampled), len(cands)))
    # 组装候选的槽位对
    watch = []
    for c in sampled:
        watch.append({"kind": "pair", "c": c, "table": c["table"], "xkey": c["x"][0], "ykey": c["y"][0],
                      "xf": c["x"], "yf": c["y"], "named": bool(c.get("named"))})
    # 模块表数值槽：重新读表，保存槽位地址
    role_slots = []
    rseen = set()
    for rh in role_hits[:16]:
        for d in [rh.get("dump"), rh.get("meta_dump")] + list((rh.get("dump") or {}).get("children") or []):
            if not d or not d.get("addr"):
                continue
            try:
                tp = int(d["addr"], 16)
            except Exception:
                continue
            if tp in rseen:
                continue
            rseen.add(tp)
            res = PT._raw_fields(rd, tp, max_ls=8)
            if not res:
                continue
            for ktt, kval, vtt, slot, val in res[0]:
                role_slots.append({"table": tp, "key": PT._key_text(rd, ktt, kval), "tt": vtt, "slot": slot,
                                   "val": val, "first": val, "last": val, "min": val, "max": val,
                                   "changes": 0, "max_step": 0.0, "path": 0.0})
    log("模块表数值槽：%d 个（%d 张表）" % (len(role_slots), len(rseen)))
    rr = PT.RawReader(R.k)
    for i, w in enumerate(watch):
        w.update({"n": 0, "moves": 0, "path_px": 0.0, "max_px": 0.0, "lx": None, "ly": None,
                  "first": None, "last": None, "first_xy": None, "samples": [], "dead": False})
    # ---------- 4) 连续采样 ----------
    t_start = time.time()
    cycles = 0
    last_report = t_start
    while time.time() - t_start < seconds:
        cyc_t = time.time()
        cycles += 1
        for w in watch:
            if w["dead"]:
                continue
            xf, yf = w["xf"], w["yf"]
            vx = PT._slot_read(None, xf[2], xf[1], raw16=rr.read16)
            vy = PT._slot_read(None, yf[2], yf[1], raw16=rr.read16)
            if vx is None or vy is None:
                w["dead"] = True
                continue
            w["n"] += 1
            if w["first"] is None:
                w["first"] = (vx, vy)
                w["first_xy"] = cyc_t
            if w["lx"] is not None:
                chx = abs(vx - w["lx"]); chy = abs(vy - w["ly"])
                if chx >= 0.25 or chy >= 0.25:
                    try:
                        gx, gy = PT.world_to_map(vx, vy); ox, oy = PT.world_to_map(w["lx"], w["ly"])
                        dpx = math.hypot(gx - ox, gy - oy)
                    except Exception:
                        dpx = 0.0
                    if dpx <= 600 and chx <= 8000 and chy <= 8000:
                        w["moves"] += 1
                        w["path_px"] += dpx
                        if dpx > w["max_px"]:
                            w["max_px"] = dpx
                        if len(w["samples"]) < 24:
                            w["samples"].append([round(cyc_t - t_start, 2), vx, vy, round(dpx, 2)])
            w["lx"], w["ly"] = vx, vy
            w["last"] = (vx, vy)
        for s in role_slots:
            v = PT._slot_read(None, s["slot"], s["tt"], raw16=rr.read16)
            if v is None:
                continue
            d = abs(v - s["last"])
            if d >= 1e-9:
                s["changes"] += 1
                s["path"] += d
                if d > s["max_step"]:
                    s["max_step"] = d
                if v < s["min"]:
                    s["min"] = v
                if v > s["max"]:
                    s["max"] = v
                s["last"] = v
        now = time.time()
        if now - last_report >= 3.0:
            last_report = now
            top = sorted(watch, key=lambda w: (-w["path_px"], -w["moves"]))[:3]
            ts = " | ".join("%s(%s,%s) moves=%d path=%.1fpx" % (hex(w["table"]), w["xkey"], w["ykey"], w["moves"], w["path_px"]) for w in top if w["moves"] > 0)
            log("采样 %.0fs/%ds 轮次=%d 活跃=%d 前3：%s" % (now - t_start, int(seconds), cycles, sum(1 for w in watch if not w["dead"]), ts or "-"))
        time.sleep(max(0.0, 0.11 - (time.time() - cyc_t)))
    sample_s = time.time() - t_start
    log("采样结束：%.1fs，轮次=%d" % (sample_s, cycles))
    # ---------- 5) 输出 ----------
    movers = sorted(watch, key=lambda w: (-w["path_px"], -w["moves"]))
    out_m = []
    for w in movers[:60]:
        if w["moves"] <= 0 and len(out_m) >= 20:
            break
        c = w["c"]
        out_m.append({
            "table": hex(w["table"]), "xkey": w["xkey"], "ykey": w["ykey"], "named": w["named"],
            "fields": [f[0] for f in (c.get("fields") or [])],
            "fields_val": c.get("fields_val"),
            "n": w["n"], "moves": w["moves"], "path_px": round(w["path_px"], 3), "max_px": round(w["max_px"], 3),
            "first": w["first"], "last": w["last"], "samples": w["samples"],
            "in_map": [round(v, 1) for v in PT.world_to_map(w["first"][0], w["first"][1])] if w["first"] else None,
        })
    rs_out = sorted(role_slots, key=lambda s: (-s["path"], -abs(s["last"] - s["first"])))[:120]
    data = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "pid": pid, "lua_hint": kh, "seconds": sample_s,
        "scan_seconds": round(scan_s, 2), "steps": stats.get("steps"), "cands_total": len(cands),
        "module_probe": pm_out,
        "sampled": len(watch), "dead": sum(1 for w in watch if w["dead"]),
        "role_hits": role_hits[:12],
        "role_slots": [{"table": hex(s["table"]), "key": s["key"], "first": s["first"], "last": s["last"],
                        "min": s["min"], "max": s["max"], "changes": s["changes"], "path": s["path"],
                        "max_step": s["max_step"]} for s in rs_out],
        "top_movers": out_m,
        "cands_head": [{"table": hex(c["table"]), "x": c["x"][0], "y": c["y"][0], "named": bool(c.get("named")),
                        "keys": [f[0] for f in (c.get("fields") or [])], "vals": c.get("fields_val")}
                       for c in cands_sorted[:40]],
    }
    try:
        with open(json_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, default=str)
        sz = os.path.getsize(json_path)
        log("结果已写入：%s（%.0f KB）" % (json_path, sz / 1024.0))
    except Exception as e:
        log("写入结果失败：%r" % (e,))
    if notify:
        _msgbox("玩家位置诊断完成。\n结果已保存到 cache/player_diag.json，请把它发给开发者分析。")
    return 0


if __name__ == "__main__":
    secs = 90
    if len(sys.argv) > 1:
        try:
            secs = float(sys.argv[1])
        except Exception:
            pass
    sys.exit(main(secs, notify=False))
