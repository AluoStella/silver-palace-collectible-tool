#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开源版基础自检（无需游戏 / 网络 / 实机截图，可用于 GitHub Actions CI）：
1) master_map 规则计数与点位 ID 覆盖、loot.unlocked 18/4 分布；
2) quick_export.evaluate 的 loot / loot.unlocked / pin / task / observe 判定语义；
3) 设计初衷段落、产品名 / 作者一致性；
4) 仓库文本隐私扫描（禁止本机用户名 / 私人路径 / AI 工具痕迹）。
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
DOCS = os.path.join(ROOT, "docs")
if APP not in sys.path:
    sys.path.insert(0, APP)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DESIGN = ("白银之城这款游戏在我眼中是一款很适合静下心来游玩、代入剧情体验世界观和思考的游戏，可收集党和强迫症患者往往会因此烦恼。"
          "跟视频收集固然效率高，但有几个能忍住过剧情时或突然发现宝箱不开呢？（查漏简直是地狱）这样也破坏了本该有的惊喜感，"
          "为了解决这些问题，加之地图工具的成熟（十分感谢）就干脆补上这个功能吧，希望各位玩家也能不焦虑地体验收集元素，"
          "慢下来体验游戏本身和探索本该有的快感，等想全收集了随便就能补上。")

PRIVACY_RE = re.compile("|".join([
    "Hin" + "ata",
    "Us" + "ers" + r"\\",
    "Work" + "Buddy",
    "work" + "buddy",
    "chat" + "gpt",
    "open" + "ai",
    "clau" + "de",
    "deep" + "seek",
]), re.I)
SKIP_DIRS = {".git", "__pycache__", "build", "dist", "cache", "exports", "gucia_map", "node_modules", "tests", "sec_pack"}
SKIP_PATH_PARTS = (os.path.join("docs", "images"), os.path.join("app", "toggle"), "docs/licenses")


def _read(p):
    return open(p, encoding="utf-8", errors="replace").read()


def test_master_map():
    master = json.load(open(os.path.join(APP, "master_map.json"), encoding="utf-8"))
    assert len(master) == 1218, len(master)
    from collections import Counter
    c = Counter(v.get("rule") for v in master.values())
    assert c == {"loot": 736, "task": 318, "pin": 35, "observe": 129}, c
    raw = _read(os.path.join(DOCS, "data.js"))
    m = re.search(r"const markersData = (\[.*?\]);", raw, re.S)
    assert m, "docs/data.js missing markersData"
    pts = json.loads(m.group(1))
    ids = {p.get("id") for p in pts if isinstance(p, dict)}
    assert len(pts) == 1629, len(pts)
    missing = [k for k in master if k not in ids]
    assert not missing, missing[:10]
    loot = [(k, v) for k, v in master.items() if v.get("rule") == "loot"]
    gids = {int(v["gameId"]) for _, v in loot}
    assert len(gids) == 718, len(gids)
    unlocked = [k for k, v in master.items() if v.get("rule") == "loot" and v.get("unlocked")]
    assert len(unlocked) == 18, unlocked
    suspect = [k for k, v in master.items() if v.get("itemId") == "explore_suspect"]
    assert len(suspect) == 22 and len(set(unlocked) & set(suspect)) == 18
    # 收录 / 不收录范围表（README / 使用教程 / docs）：类别数量必须与数据一致
    inc_cat = Counter(p.get("categoryId") for p in pts if p["id"] in master)
    exc_cat = Counter(p.get("categoryId") for p in pts if p["id"] not in master)
    assert inc_cat == {"chest": 512, "collect": 90, "explore": 577, "errand": 22, "anecdote": 17}, inc_cat
    assert exc_cat == {"gather": 403, "collect": 8}, exc_cat
    exc_gather = Counter(p.get("itemId") for p in pts if p["id"] not in master and p.get("categoryId") == "gather")
    assert exc_gather == {"gather_mistletoe": 133, "gather_snail": 115, "gather_whitesand": 81, "gather_electrocore": 74}, exc_gather
    print("  master_map: 1218 points (512 chest+mail / 90 collect / 577 explore / 39 task) + excluded 403 gather + 8 sewer; 18 unlocked SZ OK")


def test_evaluate():
    import quick_export as Q
    master = {
        "U1": {"rule": "loot", "gameId": "100", "unlocked": True},
        "N1": {"rule": "loot", "gameId": "101"},
        "P1": {"rule": "pin", "tp": "7"},
        "T1": {"rule": "task", "set": "fin2", "tasks": ["55"]},
        "O1": {"rule": "observe", "observeId": "9"},
    }
    base = dict(fin1=set(), fin2={55}, sitemap={100: 0, 101: 2}, observe={9: 4}, unlocked_tp={7})
    st = Q.evaluate(base, master)
    assert st == {"U1": False, "N1": True, "P1": True, "T1": True, "O1": True}, st
    for val, exp in ((0, False), (1, True), (2, True), (None, True)):
        live = dict(base, sitemap={100: val, 101: 1})
        st = Q.evaluate(live, {"U1": {"rule": "loot", "gameId": "100", "unlocked": True},
                               "N1": {"rule": "loot", "gameId": "101"}})
        assert st["U1"] is exp, (val, st)
        assert st["N1"] is False, st
    st = Q.evaluate(dict(base, sitemap={101: 2}), {"U1": {"rule": "loot", "gameId": "100", "unlocked": True}})
    assert st["U1"] is True, st  # 条目缺失视为已开启
    print("  evaluate: loot / loot.unlocked / pin / task / observe semantics OK")


def test_design_and_naming():
    files = [
        os.path.join(APP, "gui.py"),
        os.path.join(DOCS, "README.md"),
        os.path.join(DOCS, "使用教程.md"),
        os.path.join(DOCS, "使用教程.html"),
        os.path.join(APP, "make_tutorial_html.py"),
    ]
    for p in files:
        assert DESIGN in _read(p), "design paragraph missing in %s" % os.path.relpath(p, ROOT)
    import version as V
    assert V.AUTHOR == "日向可一"
    assert "白银之城" in V.APP_NAME and V.APP_VERSION
    print("  design paragraph & naming/author OK")


def test_donate_link():
    import version as V
    assert V.AFDIAN_URL == "https://ifdian.net/a/hinata114514", V.AFDIAN_URL
    gui = _read(os.path.join(APP, "gui.py"))
    assert "打赏作者" in gui and "_open_afdian" in gui
    print("  donate link: 设置页蓝色下划线「打赏作者」-> 爱发电主页 OK")


def test_privacy_scan():
    exts = (".py", ".md", ".html", ".txt", ".json", ".spec", ".yml", ".yaml", ".toml", ".cfg", ".ini")
    n = 0
    hits = []
    for root, dirs, fns in os.walk(ROOT):
        rel_root = os.path.relpath(root, ROOT)
        if any(part in SKIP_DIRS for part in rel_root.split(os.sep)):
            dirs[:] = []
            continue
        if any(rel_root == sp or rel_root.startswith(sp + os.sep) for sp in SKIP_PATH_PARTS):
            dirs[:] = []
            continue
        for fn in fns:
            p = os.path.join(root, fn)
            low = fn.lower()
            if not (low.endswith(exts) or fn == ".gitignore"):
                continue
            n += 1
            s = _read(p)
            # 作者公开的爱发电主页链接含其公开昵称，属于允许公开的链接，不视为隐私泄露
            s_scan = s.replace("ifdian.net/a/hinata114514", "")
            for mm in PRIVACY_RE.finditer(s_scan):
                hits.append((os.path.relpath(p, ROOT), mm.group(0)))
    assert not hits, hits[:10]
    assert n >= 20, n
    print("  privacy scan: %d text files, 0 hits OK" % n)


def main():
    print("== basic tests ==")
    test_master_map()
    test_evaluate()
    test_design_and_naming()
    test_donate_link()
    test_privacy_scan()
    print("ALL BASIC TESTS PASSED")


if __name__ == "__main__":
    main()
