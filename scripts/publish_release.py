#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 dist/ 发布产物上传到当前标签对应的 GitHub Release（使用 Actions 内置 GITHUB_TOKEN，无需额外 Secrets）。
需要环境变量：GITHUB_TOKEN、GITHUB_REPOSITORY、GITHUB_REF_NAME（标签名）。
显式按原始文件名上传，确保中文文件名（白银之城收集状态工具.exe / .zip）不变为 default.*。"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")
API = "https://api.github.com"
# GitHub Releases 会抹掉非 ASCII 资产名（中文会变成 default.exe/default.zip），
# 因此 Release 页资产用仓库英文名；本地文件与 zip 内部仍保留原始中文名。
ASSETS = [
    ("白银之城收集状态工具.exe", "silver-palace-collectible-tool.exe"),
    ("白银之城收集状态工具.zip", "silver-palace-collectible-tool.zip"),
]


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _req(method, url, data=None, headers=None, raw=False):
    h = {"User-Agent": "silver-palace-collectible-tool-release", "Accept": "application/vnd.github+json"}
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        if raw:
            body = data
        else:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            h["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt else None)
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        print("HTTP %s %s -> %s %s" % (method, url, e.code, txt[:400]), file=sys.stderr)
        raise


def main():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    tag = os.environ.get("GITHUB_REF_NAME", "").strip()
    if not (token and repo and tag):
        raise SystemExit("missing GITHUB_TOKEN / GITHUB_REPOSITORY / GITHUB_REF_NAME")
    auth = {"Authorization": "Bearer " + token, "X-GitHub-Api-Version": "2022-11-28"}
    notes_path = os.path.join(DIST, "RELEASE_NOTES.md")
    body = open(notes_path, encoding="utf-8").read() if os.path.isfile(notes_path) else ("v" + tag)
    for fn, _remote in ASSETS:
        p = os.path.join(DIST, fn)
        if not os.path.isfile(p):
            raise SystemExit("missing release asset: " + p)
    # 生成与 Release 页英文资产名一致的 SHA256SUMS.txt
    sums_path = os.path.join(DIST, "SHA256SUMS.txt")
    with open(sums_path, "w", encoding="utf-8", newline="\n") as f:
        for fn, remote in ASSETS:
            f.write("%s  %s\n" % (_sha256(os.path.join(DIST, fn)), remote))

    qtag = urllib.parse.quote(tag, safe="")
    rel = None
    try:
        st, rel = _req("GET", "%s/repos/%s/releases/tags/%s" % (API, repo, qtag), headers=auth)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    if rel is None:
        st, rel = _req("POST", "%s/repos/%s/releases" % (API, repo),
                       {"tag_name": tag, "name": tag, "body": body, "draft": False, "prerelease": False}, headers=auth)
        print("created release", tag, "id", rel["id"])
    else:
        rel = _req("PATCH", "%s/repos/%s/releases/%s" % (API, repo, rel["id"]),
                   {"name": tag, "body": body, "draft": False, "prerelease": False}, headers=auth)[1]
        print("updated release", tag, "id", rel["id"])

    # 清理旧资产（包括重跑时旧的错误命名资产），再按原文件名上传
    for a in list(rel.get("assets") or []):
        _req("DELETE", "%s/repos/%s/releases/assets/%s" % (API, repo, a["id"]), headers=auth)
        print("deleted old asset", a.get("name"))

    uploads = [(os.path.join(DIST, fn), remote) for fn, remote in ASSETS] + [(sums_path, "SHA256SUMS.txt")]
    for p, remote in uploads:
        data = open(p, "rb").read()
        url = "https://uploads.github.com/repos/%s/releases/%s/assets?name=%s" % (
            repo, rel["id"], urllib.parse.quote(remote))
        h = dict(auth)
        h["Content-Type"] = "application/octet-stream"
        h["Content-Length"] = str(len(data))
        st, asset = _req("POST", url, data=data, headers=h, raw=True)
        print("uploaded", asset.get("name"), asset.get("size"), asset.get("browser_download_url"))
    print("release publish done:", "https://github.com/%s/releases/tag/%s" % (repo, tag))


if __name__ == "__main__":
    main()
