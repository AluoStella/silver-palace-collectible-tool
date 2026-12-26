# -*- coding: utf-8 -*-
"""点位查询（图形界面、exe --query 与 app/query.py 共用）：返回某个点位的状态、判定依据与明细。"""
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
import paths as P  # noqa: E402

_BRIEF_KEYS = ("title", "gameTitle", "observeId", "observeIds", "state", "task", "tasks",
               "finishedTasks", "tp", "unlocked", "dist", "gx", "gy", "pos", "collected",
               "source", "note", "gameId", "status")


def load_all():
    data = open(P.resource("docs", "data.js"), encoding="utf-8").read()
    pts = json.loads(re.search(r"const markersData = (\[.*?\]);\n", data, re.S).group(1))
    mm = json.load(open(P.resource("master_map.json"), encoding="utf-8"))
    sync_path = os.path.join(P.EXPORTS, "gucia_progress_latest.json")
    if not os.path.exists(sync_path):
        import glob
        cands = sorted(glob.glob(os.path.join(P.EXPORTS, "gucia_progress_????-??-??_??-??-??*.json")), reverse=True)
        if cands:
            sync_path = cands[0]
    sync = {}
    if os.path.exists(sync_path):
        try:
            sync = json.load(open(sync_path, encoding="utf-8"))
        except Exception:
            sync = {}
    aud = json.load(open(P.resource("docs", "audit_details.json"), encoding="utf-8"))
    return pts, mm, sync, aud


def search(q, limit=30):
    """返回 (匹配总数, 结果列表)。结果项含 id/name/title/pos/status/status_text/lines/details。"""
    q = (q or "").strip().upper()
    if not q:
        return 0, []
    pts, mm, sync, aud = load_all()
    sel = [p for p in pts if p["id"].upper() == q]
    if not sel:
        sel = [p for p in pts if q in p["id"].upper() or q in (p.get("name") or "").upper()
               or q in (p.get("title") or "").upper()]
    out = []
    for p in sel[:limit]:
        mid = p["id"]
        rule = mm.get(mid)
        st = sync.get(mid)
        status = True if st is True else (False if st is False else None)
        status_text = "已收集/完成" if status is True else ("未收集/未完成" if status is False else "未写入（未知）")
        lines = []
        if not rule:
            lines.append("该点不在导出文件里（未同步街区采集，或下水道室内阅读物）")
        else:
            r = rule["rule"]
            if r == "loot":
                if rule.get("unlocked"):
                    lines.append("依据：关联事件奖励宝箱 ID=%s（宝箱解锁或开启即该调查事件已完成；status=0 为未解锁）" % rule["gameId"])
                else:
                    lines.append("依据：世界收集物 ID=%s（游戏中该条目已消失或 status>=2 即已收集）" % rule["gameId"])
            elif r == "pin":
                lines.append("依据：传送点 ID=%s 是否在已解锁列表" % rule["tp"])
            elif r == "task":
                lines.append("依据：任务 %s 是否在已完成集合（%s）" % (
                    rule["tasks"], "POI任务" if rule["set"] == "fin2" else "主线/差事/轶闻任务"))
            elif r == "observe":
                oid = rule["observeId"]
                state = (aud.get("observe_text", {}).get("data", {}).get("states", {}) or {}).get(str(oid))
                lines.append("依据：观察收集条目 %s，状态=%s（4=已观察，3=已到达未观察）" % (oid, state))
        details = []
        for sec in ("rumor", "doorlock", "safe", "safe_extra", "pin", "explore_poi", "errand_anecdote"):
            d = ((aud.get(sec, {}) or {}).get("data", {}) or {}).get(mid)
            if d:
                brief = {k: d[k] for k in d if k in _BRIEF_KEYS}
                details.append("明细[%s]：%s" % (sec, json.dumps(brief, ensure_ascii=False)))
        out.append({"id": mid, "name": p.get("name", ""), "title": p.get("title", ""), "pos": p.get("pos"),
                    "status": status, "status_text": status_text, "lines": lines, "details": details})
    return len(sel), out


def format_result(r):
    head = "%s  %s%s  @ %s  [%s]" % (
        r["id"], r["name"], (" · " + r["title"]) if r.get("title") else "", r.get("pos"), r["status_text"])
    rows = [head]
    for x in r["lines"]:
        rows.append("  " + x)
    for x in r["details"]:
        rows.append("  " + x)
    return "\n".join(rows)
