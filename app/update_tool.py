# -*- coding: utf-8 -*-
"""跟进 Gucia Library 地图更新 / 自动覆盖发布版本（update_tool.py）。

常用命令（在工具根目录或任意目录用带 PyInstaller 的 Python 运行本脚本）：
  python app/update_tool.py
      拉取上游 data.js → 更新 docs/data.js 与本地站点数据 → 剔除已删除点位 →
      生成 docs/update_report.md 和 app/pending_map.json → 重新打包 exe 并自动覆盖旧 exe。
  python app/update_tool.py --no-build
      只做数据更新与报告，不打包。
  python app/update_tool.py --apply app/pending_map.json
      合并人工填好的新增点位映射（写入 master_map.json 与 audit_details.json）→ 重新打包并覆盖 exe。
  python app/update_tool.py --apply app/pending_map.json --fetch
      先拉取最新数据，再合并映射并打包。
  python app/update_tool.py --build-only
      只重新打包并覆盖 exe。
  python app/update_tool.py --source 本地data.js 或 URL
      指定数据来源（默认依次尝试 GitHub raw 与 jsDelivr 的 main 分支 data.js）。
  其它选项：--deploy-to 目录（把新 exe 额外覆盖到另一个工具目录） / --bump（版本号末位 +1） /
            --version X.Y.Z / --root 目录

说明：
  · 上游新增点位若属于现有的 loot / task / observe / pin 四类，脚本会按同 itemId 生成填空骨架；
    点位对应的 gameId / 任务 ID / observeId / 传送点 ID 需要人工对照游戏数据确认后填入 pending_map.json；
  · 已删除的点位会自动从 master_map.json 移除；点位总数与已映射数由 version.py 动态计算；
  · 每次修改前会把旧 data.js / master_map.json / audit_details.json / version.py 备份到 cache/update_backup/。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths as P  # noqa: E402

DEFAULT_URLS = [
    "https://raw.githubusercontent.com/Mercynuonuo/gucia-library-map/main/data.js",
    "https://cdn.jsdelivr.net/gh/Mercynuonuo/gucia-library-map@main/data.js",
]
MAX_DATA_BYTES = 20 * 1024 * 1024
MARKERS_RE = re.compile(r"const markersData = (\[.*?\]);", re.S)
EXE_NAME = "白银之城收集状态工具.exe"
SPEC_EXE = "白银之城收集状态工具.exe"


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _today():
    return time.strftime("%Y-%m-%d")


def _rel(root, path):
    try:
        return os.path.relpath(path, root).replace("\\", "/")
    except Exception:
        return path


def _read_text(path):
    return open(path, "r", encoding="utf-8").read()


def _write_text(path, text):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _write_json(path, obj, indent=1):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent, sort_keys=True)
        f.write("\n")


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------ data.js 读取
def parse_markers(text):
    """解析 Gucia Library data.js 中的点位列表并做基本校验。"""
    if not isinstance(text, str) or len(text) > MAX_DATA_BYTES:
        raise RuntimeError("data.js 内容异常（为空或过大）")
    m = MARKERS_RE.search(text)
    if not m:
        raise RuntimeError("data.js 格式无法识别：没有找到 const markersData = [...]")
    try:
        pts = json.loads(m.group(1))
    except Exception as e:
        raise RuntimeError("data.js 解析失败：%s" % e)
    if not isinstance(pts, list) or not pts:
        raise RuntimeError("data.js 中没有点位数据")
    seen = set()
    for p in pts:
        if not isinstance(p, dict):
            raise RuntimeError("data.js 点位条目格式异常")
        mid = p.get("id")
        if not isinstance(mid, str) or not mid.strip():
            raise RuntimeError("data.js 存在缺少 id 的点位")
        if mid in seen:
            raise RuntimeError("data.js 存在重复点位 ID：%s" % mid)
        seen.add(mid)
    return pts


def _http_get(url, timeout=30.0):
    req = urllib.request.Request(url, headers={"User-Agent": "GuciaExporter/1.0"})
    try:
        resp = urllib.request.build_opener().open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise RuntimeError("HTTP %s" % e.code)
    except urllib.error.URLError as e:
        raise RuntimeError(str(e.reason))
    except (socket.timeout, TimeoutError):
        raise RuntimeError("连接超时")
    except Exception as e:
        raise RuntimeError(str(e))
    try:
        chunks = []
        got = 0
        while True:
            try:
                buf = resp.read(65536)
            except (socket.timeout, TimeoutError):
                raise RuntimeError("读取超时")
            if not buf:
                break
            got += len(buf)
            if got > MAX_DATA_BYTES:
                raise RuntimeError("data.js 超过大小上限")
            chunks.append(buf)
        data = b"".join(chunks)
        if not data:
            raise RuntimeError("返回内容为空")
        return data.decode("utf-8")
    finally:
        try:
            resp.close()
        except Exception:
            pass


def fetch_source(source=None, log=print):
    """返回 (data.js 文本, 来源说明)。source 可为本地路径、URL 或 None（默认上游）。"""
    if source:
        if source.startswith("http://") or source.startswith("https://"):
            urls = [source]
        else:
            if not os.path.isfile(source):
                raise RuntimeError("找不到指定的数据文件：%s" % source)
            return _read_text(source), os.path.basename(source)
    else:
        env = os.environ.get("GUCIA_DATA_SOURCE", "").strip()
        if env:
            return fetch_source(env, log=log)
        urls = list(DEFAULT_URLS)
    errs = []
    for url in urls:
        try:
            if log:
                log("读取点位数据：%s" % url)
            return _http_get(url), url
        except Exception as e:
            errs.append("%s（%s）" % (url, e))
            if log:
                log("读取失败，尝试下一个来源：%s" % e)
    raise RuntimeError("无法获取上游 data.js：\n" + "\n".join(errs) + "\n请检查网络/代理，或用 --source 指定本地 data.js 文件")


# ------------------------------------------------------------------ 备份 / 版本号
def backup_files(root):
    items = [("docs/data.js", "data.js"), ("app/master_map.json", "master_map.json"),
             ("app/version.py", "version.py"), ("docs/audit_details.json", "audit_details.json"),
             ("gucia_map/data.js", "gucia_map_data.js")]
    dest = os.path.join(root, "cache", "update_backup", time.strftime("%Y%m%d-%H%M%S"))
    n = 0
    for rel, name in items:
        src = os.path.join(root, *rel.split("/"))
        if os.path.isfile(src):
            try:
                os.makedirs(dest, exist_ok=True)
                shutil.copy2(src, os.path.join(dest, name))
                n += 1
            except Exception:
                pass
    return dest if n else None


def patch_version(root, snapshot_date=None, release_date=None, app_version=None):
    p = os.path.join(root, "app", "version.py")
    if not os.path.isfile(p):
        return False
    s = _read_text(p)
    orig = s
    if snapshot_date:
        s = re.sub(r'(MAP_DATA\s*=\s*)"[^"]*"',
                   lambda m: m.group(1) + '"Gucia Library · data.js 快照（%s）"' % snapshot_date, s, count=1)
    if release_date:
        s = re.sub(r'(RELEASE_DATE\s*=\s*)"[^"]*"',
                   lambda m: m.group(1) + '"%s"' % release_date, s, count=1)
    if app_version:
        s = re.sub(r'(APP_VERSION\s*=\s*)"[^"]*"',
                   lambda m: m.group(1) + '"%s"' % app_version, s, count=1)
    if s != orig:
        _write_text(p, s)
        return True
    return False


def bump_version(root):
    """把 version.py 里的 APP_VERSION 末位 +1（如 1.0.0 → 1.0.1），返回新版本号。"""
    p = os.path.join(root, "app", "version.py")
    if not os.path.isfile(p):
        raise RuntimeError("找不到 app/version.py")
    s = _read_text(p)
    m = re.search(r'APP_VERSION\s*=\s*"(\d+)\.(\d+)\.(\d+)"', s)
    if not m:
        raise RuntimeError("无法解析 APP_VERSION（需要形如 1.0.0）")
    new = "%s.%s.%d" % (m.group(1), m.group(2), int(m.group(3)) + 1)
    patch_version(root, app_version=new)
    return new


# ------------------------------------------------------------------ 文档数字 / 日期 / 版本同步
def _docs_snapshot(root):
    """采集文档里写死的动态值：版本号、日期、点位总数 / 可判定数 / 未写入数 / 采集物数。"""
    snap = {"app_version": "", "release_date": "", "map_date": "",
            "total": None, "covered": None, "gather": None, "unwritten": None}
    try:
        vs = _read_text(os.path.join(root, "app", "version.py"))
        m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', vs)
        snap["app_version"] = m.group(1) if m else ""
        m = re.search(r'RELEASE_DATE\s*=\s*"([^"]+)"', vs)
        snap["release_date"] = m.group(1) if m else ""
        m = re.search(r'MAP_DATA\s*=\s*"[^"]*?(\d{4}-\d{2}-\d{2})', vs)
        snap["map_date"] = m.group(1) if m else ""
    except Exception:
        pass
    try:
        pts = parse_markers(_read_text(os.path.join(root, "docs", "data.js")))
        ids = {p["id"] for p in pts}
        snap["total"] = len(pts)
        snap["gather"] = sum(1 for p in pts if str(p.get("categoryId") or "") == "gather")
        master = json.load(open(os.path.join(root, "app", "master_map.json"), encoding="utf-8"))
        cov = sum(1 for k in master if k in ids)
        snap["covered"] = cov
        snap["unwritten"] = snap["total"] - cov
    except Exception:
        pass
    return snap


def _sync_docs(root, old, new, log=print):
    """把 README / 使用教程 md / 教程模板 里的动态数字、日期、版本号从旧快照替换为新快照，并重新生成 使用教程.html。
    返回是否有文档被修改。只做整词替换（数字前后不能紧邻其它数字），避免误改游戏版本号（1.0.0.36 不带 v）。"""
    if not old or not new:
        return False
    pairs = []
    for k in ("total", "covered", "unwritten", "gather"):
        o, n = old.get(k), new.get(k)
        if isinstance(o, int) and isinstance(n, int) and o != n:
            pairs.append((str(o), str(n)))
    for k in ("map_date", "release_date"):
        o, n = old.get(k) or "", new.get(k) or ""
        if len(o) == 10 and len(n) == 10 and o != n:
            pairs.append((o, n))
    o, n = old.get("app_version") or "", new.get("app_version") or ""
    if o and n and o != n:
        pairs.append(("v" + o, "v" + n))
    if not pairs:
        return False
    # 先做数字（带整词边界），再做字符串 token；替换结果不会被后续规则二次替换（新值通常不在 old 集合里）
    num_pairs = [(o, n) for o, n in pairs if o.isdigit()]
    str_pairs = [(o, n) for o, n in pairs if not o.isdigit()]

    def repl(text):
        cnt = 0
        for o, n in num_pairs:
            text, k = re.subn(r"(?<!\d)" + re.escape(o) + r"(?!\d)", n, text)
            cnt += k
        for o, n in str_pairs:
            pat = re.escape(o) + (r"(?![\d.])" if re.match(r"v\d", o) else r"")
            text, k = re.subn(pat, n, text)
            cnt += k
        return text, cnt

    changed_files = []
    for rel in ("docs/README.md", "docs/使用教程.md", "app/make_tutorial_html.py"):
        p = os.path.join(root, *rel.split("/"))
        if not os.path.isfile(p):
            continue
        s = _read_text(p)
        s2, k = repl(s)
        if k and s2 != s:
            _write_text(p, s2)
            changed_files.append((rel, k))
    gen = os.path.join(root, "app", "make_tutorial_html.py")
    if os.path.isfile(gen):
        try:
            env = dict(os.environ)
            env["GUCIA_DOCS_DIR"] = os.path.join(root, "docs")
            env.setdefault("PYTHONIOENCODING", "utf-8")
            r = subprocess.run([sys.executable, gen], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding="utf-8", errors="replace", timeout=180)
            if r.returncode == 0:
                changed_files.append(("docs/使用教程.html", 1))
            else:
                log("提示：使用教程.html 重新生成失败（%s），请手动运行 app/make_tutorial_html.py" % (
                    (r.stderr or r.stdout or "").strip()[:120]))
        except Exception as e:
            log("提示：使用教程.html 重新生成失败（%r）" % (e,))
    if changed_files and log:
        log("文档已同步新数字 / 日期 / 版本：%s" % "、".join("%s(%d 处)" % (f, k) for f, k in changed_files))
    return bool(changed_files)


# ------------------------------------------------------------------ 待填规则骨架
def suggest_rule(marker, master):
    iid = marker.get("itemId") or ""
    samples = [r for r in (master or {}).values() if isinstance(r, dict) and r.get("itemId") == iid]
    rules = sorted({r.get("rule") for r in samples if r.get("rule")})
    base = {"itemId": iid}
    if not rules:
        base.update({"rule": "", "note": "未知分类：master_map 里没有相同 itemId 的点位，需确认判定方式（loot/task/observe/pin）"})
        return base
    if len(rules) > 1:
        base.update({"rule": "", "ruleOptions": rules,
                     "note": "该分类存在多种规则（%s），请参照同 itemId 的其他点位与本点位情况填写" % " / ".join(rules)})
        return base
    r = rules[0]
    sample = samples[0]
    if r == "loot":
        base.update({"rule": "loot", "gameId": "", "note": "填写 StaticServerItemMap 的物品 ID（gameId，数字字符串）"})
    elif r == "pin":
        base.update({"rule": "pin", "tp": 0, "note": "填写传送点 ID（整数 tp）"})
    elif r == "task":
        base.update({"rule": "task", "set": sample.get("set", "fin2"), "tasks": [],
                     "note": "填写任务 ID 列表（tasks，整数数组）"})
    elif r == "observe":
        base.update({"rule": "observe", "observeId": "", "note": "填写观察条目 ID（observeId，数字字符串）"})
    else:
        base.update({"rule": "", "note": "未知规则类型：%s" % r})
    return base


def _clean_rule(mid, raw, marker):
    """校验并规整单条映射。返回 (rule_dict 或 None, 未填原因)；格式错误抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("%s：映射必须是对象" % mid)
    r = raw.get("rule") or ""
    iid = raw.get("itemId") or marker.get("itemId") or ""
    if not r:
        return None, "rule 未填写"
    if r == "loot":
        gid = raw.get("gameId", "")
        gid = str(gid).strip() if gid is not None else ""
        if not gid:
            return None, "gameId 未填写"
        if not gid.isdigit() or int(gid) <= 0:
            raise ValueError("%s：gameId 应为正整数（当前 %r）" % (mid, gid))
        out = {"rule": "loot", "gameId": gid, "itemId": iid}
        if raw.get("unlocked"):
            out["unlocked"] = True
        return out, None
    if r == "pin":
        tp = raw.get("tp", 0)
        if tp in (None, "", 0, "0"):
            return None, "tp 未填写"
        try:
            tpi = int(tp)
        except Exception:
            raise ValueError("%s：tp 应为整数（当前 %r）" % (mid, tp))
        if tpi <= 0:
            raise ValueError("%s：tp 应为正整数" % mid)
        return {"rule": "pin", "tp": tpi, "itemId": iid}, None
    if r == "task":
        tasks = raw.get("tasks")
        if tasks in (None, "", []):
            return None, "tasks 未填写"
        if not isinstance(tasks, list):
            raise ValueError("%s：tasks 应为整数数组" % mid)
        out = []
        for t in tasks:
            try:
                ti = int(t)
            except Exception:
                raise ValueError("%s：tasks 中有非整数 %r" % (mid, t))
            if ti <= 0:
                raise ValueError("%s：tasks 应为正整数" % mid)
            if ti not in out:
                out.append(ti)
        if not out:
            return None, "tasks 未填写"
        st = raw.get("set") or "fin2"
        if st not in ("fin1", "fin2"):
            raise ValueError("%s：set 只能是 fin1 或 fin2（当前 %r）" % (mid, st))
        return {"rule": "task", "set": st, "tasks": out, "itemId": iid}, None
    if r == "observe":
        oid = raw.get("observeId", "")
        oid = str(oid).strip() if oid is not None else ""
        if not oid:
            return None, "observeId 未填写"
        if not oid.isdigit():
            raise ValueError("%s：observeId 应为数字字符串（当前 %r）" % (mid, oid))
        return {"rule": "observe", "observeId": oid, "itemId": iid}, None
    raise ValueError("%s：未知规则类型 %r（仅支持 loot / pin / task / observe）" % (mid, r))


# ------------------------------------------------------------------ 报告
def _marker_desc(m):
    parts = []
    if m.get("name"):
        parts.append(str(m["name"]))
    if m.get("title") and m.get("title") != m.get("name"):
        parts.append("标题：%s" % m["title"])
    if m.get("objective"):
        parts.append("目标：%s" % str(m["objective"])[:80])
    pos = m.get("pos")
    if isinstance(pos, (list, tuple)) and len(pos) >= 2:
        parts.append("坐标：(%s, %s)" % (pos[0], pos[1]))
    return "；".join(parts).replace("|", "/")


def _rule_hint(sug):
    r = sug.get("rule")
    if r:
        return "建议 %s（%s）" % (r, sug.get("note", ""))
    note = sug.get("note", "")
    opts = sug.get("ruleOptions")
    if opts:
        note = "可选规则 %s；%s" % (" / ".join(opts), note)
    return note or "待确认"


def _pending_section(pending, added_ids):
    lines = []
    if pending:
        lines.append("## 待填清单 app/pending_map.json（%d 条）" % len(pending))
        for mid in sorted(pending):
            sug = pending[mid]
            m = next((x for x in added_ids if x.get("id") == mid), None)
            desc = _marker_desc(m) if m else ""
            lines.append("- `%s`（%s）：%s ｜ %s" % (mid, (m or {}).get("itemId", ""), desc, _rule_hint(sug)))
        lines.append("")
        lines.append("填好 `app/pending_map.json` 中各项的 ID 字段后运行：")
        lines.append("```")
        lines.append("python app/update_tool.py --apply app/pending_map.json")
        lines.append("```")
    return lines


def _write_fetch_report(root, info):
    p = os.path.join(root, "docs", "update_report.md")
    lines = [
        "# 地图数据更新报告",
        "",
        "- 生成时间：%s" % info["generated_at"],
        "- 数据源：%s" % info["source"],
        "- 点位数据：旧 %d 个 → 新 %d 个（新增 %d 个，移除 %d 个）" % (
            info["old_total"], info["new_total"], len(info["added"]), len(info["removed"])),
        "- 已映射点位（master_map）：%d 个；自动移除失效点位 %d 个" % (info["covered"], info["pruned"]),
        "- 本地站点 gucia_map/data.js：%s" % ("已同步更新" if info.get("site_data_updated") else "未改动"),
    ]
    if info.get("backup"):
        lines.append("- 旧文件备份：%s" % _rel(root, info["backup"]))
    lines.append("")
    if info["added"]:
        lines.append("## 新增点位（%d 个，尚未映射）" % len(info["added"]))
        for m in info["added"]:
            lines.append("- `%s`（%s）：%s" % (m.get("id"), m.get("itemId", ""), _marker_desc(m)))
        lines.append("")
    else:
        lines.append("## 新增点位")
        lines.append("无")
        lines.append("")
    if info["removed"]:
        lines.append("## 已移除点位（%d 个，已从 master_map 自动删除）" % len(info["removed"]))
        for mid in info["removed"]:
            lines.append("- `%s`" % mid)
        lines.append("")
    else:
        lines.append("## 已移除点位")
        lines.append("无")
        lines.append("")
    pend_lines = _pending_section(info.get("pending") or {}, info["added"])
    if pend_lines:
        lines.extend(pend_lines)
        lines.append("")
    else:
        lines.append("所有点位均已有映射，无需填表。")
        lines.append("")
    _write_text(p, "\n".join(lines).rstrip() + "\n")


def _append_report_section(root, title, lines):
    p = os.path.join(root, "docs", "update_report.md")
    old = _read_text(p).rstrip() + "\n\n" if os.path.isfile(p) else "# 地图数据更新报告\n\n"
    body = ["## %s" % title, ""] + list(lines)
    _write_text(p, old + "\n".join(body).rstrip() + "\n")


# ------------------------------------------------------------------ 拉取更新
def fetch_update(root, source=None, log=print):
    root = os.path.abspath(root)
    data_path = os.path.join(root, "docs", "data.js")
    master_path = os.path.join(root, "app", "master_map.json")
    pending_path = os.path.join(root, "app", "pending_map.json")
    old_text = _read_text(data_path) if os.path.isfile(data_path) else ""
    old_pts = parse_markers(old_text) if old_text else []
    new_text, src_label = fetch_source(source, log=log)
    new_pts = parse_markers(new_text)
    if old_text and new_text == old_text:
        log("点位数据已是最新（共 %d 个点位，无需更新）" % len(new_pts))
        return {"changed": False, "old_total": len(old_pts), "new_total": len(new_pts),
                "added": [], "removed": [], "pruned": 0, "covered": None, "pending": {}}
    old_ids = {p["id"] for p in old_pts}
    new_by_id = {p["id"]: p for p in new_pts}
    new_ids = set(new_by_id)
    added = [new_by_id[i] for i in sorted(new_ids - old_ids)]
    removed = sorted(old_ids - new_ids)
    if not os.path.isfile(master_path):
        raise RuntimeError("找不到 app/master_map.json")
    master = json.load(open(master_path, encoding="utf-8"))
    if not isinstance(master, dict):
        raise RuntimeError("master_map.json 格式异常")
    master_before = dict(master)   # 生成新增点位建议规则时沿用旧表（包含本次被移除的点位分类）
    stale = sorted(k for k in master if k not in new_ids)
    for k in stale:
        del master[k]
    backup = backup_files(root)
    pending = {}
    if os.path.isfile(pending_path):
        try:
            d = json.load(open(pending_path, encoding="utf-8"))
            if isinstance(d, dict):
                pending = {k: v for k, v in d.items() if k in new_ids and k not in master}
        except Exception:
            pending = {}
    for m in added:
        mid = m["id"]
        if mid not in pending:
            pending[mid] = suggest_rule(m, master_before)
    # 写入 data.js / master_map.json
    _write_text(data_path, new_text)
    with open(master_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(master, f, ensure_ascii=False, indent=0)
        f.write("\n")
    if pending:
        _write_json(pending_path, pending, indent=1)
    elif os.path.isfile(pending_path):
        try:
            os.remove(pending_path)
        except OSError:
            pass
    # 本地地图站点 data.js：仅在它和旧快照完全一致时同步更新，避免打乱不同版本的站点文件
    site_updated = False
    site_data = os.path.join(root, "gucia_map", "data.js")
    if os.path.isfile(site_data) and old_text:
        try:
            if _read_text(site_data) == old_text:
                _write_text(site_data, new_text)
                site_updated = True
            else:
                log("提示：gucia_map/data.js 与旧快照不一致，未改动本地站点；如需更新整站请在设置页使用「从 GitHub 自动部署」")
        except Exception:
            pass
    snapshot_date = _today()
    patch_version(root, snapshot_date=snapshot_date)
    covered = sum(1 for k in master if k in new_ids)
    info = {
        "generated_at": _now(), "source": src_label, "old_total": len(old_pts), "new_total": len(new_pts),
        "added": added, "removed": removed, "pruned": len(stale), "covered": covered,
        "pending": pending, "site_data_updated": site_updated, "backup": backup,
        "snapshot_date": snapshot_date, "changed": True,
    }
    _write_fetch_report(root, info)
    log("点位数据已更新：旧 %d → 新 %d（新增 %d，移除 %d）；master_map 现有映射 %d 个（自动清理失效 %d 个）" % (
        len(old_pts), len(new_pts), len(added), len(removed), covered, len(stale)))
    if added:
        log("新增 %d 个点位已写入 docs/update_report.md 与 app/pending_map.json，需要补充映射后运行 --apply" % len(added))
    if backup:
        log("旧文件已备份到：%s" % backup)
    return info


# ------------------------------------------------------------------ 合并映射
def apply_mappings(root, path=None, log=print):
    root = os.path.abspath(root)
    pending_path = os.path.join(root, "app", "pending_map.json")
    path = path or pending_path
    if not os.path.isfile(path):
        raise RuntimeError("找不到映射文件：%s" % path)
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        raise RuntimeError("映射文件不是有效 JSON：%s" % e)
    if not isinstance(raw, dict):
        raise RuntimeError("映射文件应为 {点位ID: 规则} 的对象")
    data_path = os.path.join(root, "docs", "data.js")
    master_path = os.path.join(root, "app", "master_map.json")
    if not os.path.isfile(data_path) or not os.path.isfile(master_path):
        raise RuntimeError("找不到 docs/data.js 或 app/master_map.json")
    markers = {p["id"]: p for p in parse_markers(_read_text(data_path))}
    master = json.load(open(master_path, encoding="utf-8"))
    if not isinstance(master, dict):
        raise RuntimeError("master_map.json 格式异常")
    applied = {}
    incomplete = {}
    skipped = []
    errors = []
    for mid in sorted(raw):
        rule = raw[mid]
        if mid in master:
            skipped.append(mid)
            continue
        marker = markers.get(mid)
        if marker is None:
            errors.append("%s：当前 data.js 中不存在这个点位" % mid)
            continue
        try:
            cleaned, why = _clean_rule(mid, rule, marker)
        except ValueError as e:
            errors.append(str(e))
            continue
        if cleaned is None:
            incomplete[mid] = rule
        else:
            applied[mid] = cleaned
    if errors:
        raise RuntimeError("映射文件有错误，未做任何修改：\n- " + "\n- ".join(errors))
    if skipped:
        log("已在 master_map 中、跳过：%s" % ", ".join(skipped))
    if not applied:
        log("没有可合并的完整映射（还需填写 %d 条）；文件：%s" % (len(incomplete), _rel(root, path)))
        if incomplete:
            _write_json(pending_path, incomplete, indent=1)
        return {"applied": [], "incomplete": sorted(incomplete), "errors": []}
    backup = backup_files(root)
    master.update(applied)
    with open(master_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(master, f, ensure_ascii=False, indent=0)
        f.write("\n")
    # 写入 audit_details.json 的人工映射记录
    audit_path = os.path.join(root, "docs", "audit_details.json")
    try:
        aud = json.load(open(audit_path, encoding="utf-8")) if os.path.isfile(audit_path) else {}
        if not isinstance(aud, dict):
            aud = {}
    except Exception:
        aud = {}
    mu = aud.get("manual_updates")
    if not isinstance(mu, dict):
        mu = aud["manual_updates"] = {"desc": "后续更新中由 update_tool.py 合并的新点位映射（人工核对后写入）", "data": {}}
    if not isinstance(mu.get("data"), dict):
        mu["data"] = {}
    now = _now()
    for mid, rule in applied.items():
        m = markers.get(mid, {})
        rec = {"rule": rule, "updated_at": now}
        for k in ("itemId", "name", "title", "pos"):
            if k in m:
                rec[k] = m[k]
        mu["data"][mid] = rec
    aud["last_updated"] = now
    try:
        _write_json(audit_path, aud, indent=1)
    except Exception as e:
        log("提示：写入 audit_details.json 失败（不影响使用）：%s" % e)
    # 待填清单只保留未填项
    if incomplete:
        _write_json(pending_path, incomplete, indent=1)
    elif os.path.isfile(pending_path):
        try:
            os.remove(pending_path)
        except OSError:
            pass
    desc_by_id = {m["id"]: m for m in parse_markers(_read_text(data_path))}
    lines = []
    for mid in sorted(applied):
        lines.append("- `%s`（%s）：%s → `%s`" % (
            mid, desc_by_id.get(mid, {}).get("itemId", ""), _marker_desc(desc_by_id.get(mid, {})),
            json.dumps(applied[mid], ensure_ascii=False, sort_keys=True)))
    if skipped:
        lines.append("- 已在 master_map 中跳过：%s" % ", ".join("`%s`" % x for x in skipped))
    if incomplete:
        lines.append("- 仍未填写完整：%s（保留在 `app/pending_map.json`）" % ", ".join("`%s`" % x for x in sorted(incomplete)))
    _append_report_section(root, "应用映射 %s" % now, lines)
    covered = sum(1 for k in master if k in markers)
    log("已合并 %d 条映射（master_map 现有 %d 条，覆盖当前 %d 个点位）；仍未填 %d 条" % (
        len(applied), len(master), covered, len(incomplete)))
    if backup:
        log("旧文件已备份到：%s" % backup)
    return {"applied": sorted(applied), "incomplete": sorted(incomplete), "skipped": skipped, "errors": []}


# ------------------------------------------------------------------ 打包并覆盖 exe
def build_tool(root, deploy_to=None, app_version=None, log=print):
    root = os.path.abspath(root)
    app_dir = os.path.join(root, "app")
    spec = os.path.join(app_dir, "白银之城收集状态工具.spec")
    if not os.path.isfile(spec):
        raise RuntimeError("找不到 app/白银之城收集状态工具.spec，无法重新打包（请在源码目录中运行本脚本）")
    if getattr(sys, "frozen", False):
        raise RuntimeError("当前是打包后的 exe 环境，无法重新打包；请用 Python 运行 app/update_tool.py")
    patch_version(root, release_date=_today(), app_version=app_version)
    log("开始重新打包 exe（PyInstaller）…")
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "白银之城收集状态工具.spec"]
    try:
        r = subprocess.run(cmd, cwd=app_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise RuntimeError("找不到 Python/PyInstaller，请确认已安装 pyinstaller 与 numpy")
    if r.returncode != 0:
        tail = "\n".join((r.stdout or "").strip().splitlines()[-15:])
        raise RuntimeError("PyInstaller 打包失败（请确认已安装 pyinstaller 与 numpy）：\n%s" % tail)
    src = os.path.join(app_dir, "dist", "白银之城收集状态工具.exe")
    if not os.path.isfile(src):
        raise RuntimeError("打包结束后没有找到 app/dist/白银之城收集状态工具.exe")
    targets = []
    for name in (EXE_NAME, SPEC_EXE):
        p = os.path.join(root, name)
        if os.path.isfile(p):
            targets.append(p)
    if not targets:
        targets.append(os.path.join(root, EXE_NAME))
    if deploy_to:
        dd = os.path.abspath(deploy_to)
        if not os.path.isdir(dd):
            raise RuntimeError("--deploy-to 指定的目录不存在：%s" % dd)
        for name in (EXE_NAME, SPEC_EXE):
            p = os.path.join(dd, name)
            if os.path.isfile(p):
                targets.append(p)
        if not any(os.path.dirname(p) == dd for p in targets):
            targets.append(os.path.join(dd, EXE_NAME))
    replaced = []
    seen = set()
    for t in targets:
        key = os.path.normcase(os.path.abspath(t))
        if key in seen:
            continue
        seen.add(key)
        tmp = t + ".update_tmp"
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, t)
        except PermissionError:
            try:
                os.remove(tmp)
            except Exception:
                pass
            raise RuntimeError("无法覆盖 %s：文件正在使用中，请先关闭工具窗口后再运行" % t)
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            raise RuntimeError("覆盖 %s 失败：%s" % (t, e))
        replaced.append(t)
        log("已覆盖：%s" % t)
    return {"exe": replaced, "src": src}


# ------------------------------------------------------------------ CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="跟进 Gucia Library 地图更新并自动覆盖本地版本")
    ap.add_argument("--root", default=P.ROOT, help="工具根目录（默认：本脚本上一级目录）")
    ap.add_argument("--source", default=None, help="data.js 来源：本地文件或 URL（默认 GitHub raw，失败后试 jsDelivr）")
    ap.add_argument("--apply", metavar="FILE", help="合并填好的新增点位映射 JSON（如 app/pending_map.json）")
    ap.add_argument("--fetch", action="store_true", help="与 --apply 一起使用时，先拉取最新 data.js 再合并")
    ap.add_argument("--no-build", action="store_true", help="不重新打包 exe，只更新数据/报告")
    ap.add_argument("--build-only", action="store_true", help="只重新打包并覆盖 exe")
    ap.add_argument("--deploy-to", metavar="DIR", help="打包后把新 exe 额外覆盖到另一个工具目录")
    ap.add_argument("--version", dest="app_version", metavar="X.Y.Z", help="同时更新版本号 APP_VERSION")
    ap.add_argument("--bump", action="store_true", help="打包前自动把 APP_VERSION 末位 +1（如 1.0.0 → 1.0.1）")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    try:
        before = _docs_snapshot(root)
        if args.bump and not args.app_version:
            args.app_version = bump_version(root)
            print("版本号已更新为：%s" % args.app_version)
        if args.build_only:
            res = build_tool(root, deploy_to=args.deploy_to, app_version=args.app_version, log=print)
            _sync_docs(root, before, _docs_snapshot(root), log=print)
            print("完成：已重新打包并覆盖 %d 个 exe" % len(res["exe"]))
            return 0
        changed = False
        applied_info = None
        if args.apply:
            if args.fetch:
                f = fetch_update(root, args.source, log=print)
                changed = bool(f.get("changed"))
            applied_info = apply_mappings(root, args.apply, log=print)
            changed = changed or bool(applied_info.get("applied"))
            should_build = (not args.no_build) and (bool(applied_info.get("applied")) or bool(args.app_version))
        else:
            f = fetch_update(root, args.source, log=print)
            changed = bool(f.get("changed"))
            should_build = (not args.no_build) and (changed or bool(args.app_version))
            if f.get("pending"):
                print("提示：新增 %d 个点位等待映射，见 app/pending_map.json 与 docs/update_report.md" % len(f["pending"]))
        if should_build:
            build_tool(root, deploy_to=args.deploy_to, app_version=args.app_version, log=print)
            print("完成：已重新打包并覆盖 exe")
        elif not changed:
            print("没有需要更新的内容（可用 --build-only 强制重新打包）")
        else:
            print("数据已更新（未打包 exe，见 docs/update_report.md）")
        # 文档里的写死数字 / 日期 / 版本同步 + 重新生成 使用教程.html（build 内外都做，幂等）
        _sync_docs(root, before, _docs_snapshot(root), log=print)
        return 0
    except Exception as e:
        print("更新失败：%s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
