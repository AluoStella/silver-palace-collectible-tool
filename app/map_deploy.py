# -*- coding: utf-8 -*-
"""从 GitHub 自动下载 Gucia Library 地图站点并部署到本地目录；以及检查 / 提示本地地图更新。

流程：下载仓库 main 分支 zip → 校验内容（index.html / data.js）→ 解压到目标目录旁的临时目录
→ 用新目录替换目标目录（旧目录先备份，成功后再删除；失败自动还原）。
部署成功后会在目标目录写入 .gucia_deploy.json（记录来源与上游提交），用于下次检查更新。
仅使用标准库（urllib / zipfile），不依赖管理员权限。
"""
import hashlib
import json
import os
import re
import shutil
import socket
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

DEFAULT_URL = (os.environ.get("GUCIA_MAP_ZIP_URL")
               or "https://github.com/Mercynuonuo/gucia-library-map/archive/refs/heads/main.zip")
MAX_BYTES = 600 * 1024 * 1024  # 下载大小上限，防止异常响应占满磁盘
CHUNK = 256 * 1024
META_NAME = ".gucia_deploy.json"   # 部署元数据（只在本工具部署的目录里）
REPO_SLUG = "Mercynuonuo/gucia-library-map"
API_BASE = (os.environ.get("GUCIA_GITHUB_API") or "https://api.github.com").rstrip("/")


def _emit(progress, msg, detail="", frac=None):
    if progress:
        try:
            progress(msg, detail, frac)
        except Exception:
            pass


def _safe_remove(path):
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _is_within(path, root):
    try:
        p = os.path.normcase(os.path.realpath(path))
        r = os.path.normcase(os.path.realpath(root))
        return p == r or p.startswith(r + os.sep)
    except Exception:
        return False


def _download(url, dest, progress=None, timeout=30.0, opener=None):
    req = urllib.request.Request(url, headers={"User-Agent": "GuciaExporter/1.0"})
    op = opener or urllib.request.build_opener()
    try:
        resp = op.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise RuntimeError("下载地图站点失败（HTTP %s），请稍后重试" % e.code)
    except urllib.error.URLError as e:
        raise RuntimeError("无法连接 GitHub：%s（请检查网络或代理设置）" % (e.reason,))
    except (socket.timeout, TimeoutError):
        raise RuntimeError("连接 GitHub 超时，请检查网络后重试")
    except Exception as e:
        raise RuntimeError("下载地图站点失败：%s" % e)
    try:
        total = 0
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except Exception:
            total = 0
        got = 0
        last_emit = 0.0
        with open(dest, "wb") as f:
            while True:
                try:
                    buf = resp.read(CHUNK)
                except (socket.timeout, TimeoutError):
                    raise RuntimeError("下载地图站点超时，请检查网络后重试")
                if not buf:
                    break
                f.write(buf)
                got += len(buf)
                if got > MAX_BYTES:
                    raise RuntimeError("下载内容超过大小上限（%d MB），已中止" % (MAX_BYTES // 1048576))
                now = time.time()
                if progress and now - last_emit >= 0.2:
                    last_emit = now
                    if total > 0:
                        frac = min(0.99, got / float(total))
                        _emit(progress, "正在下载地图站点",
                              "已下载 %.1f / %.1f MB（%d%%）" % (got / 1048576.0, total / 1048576.0, int(frac * 100)),
                              frac)
                    else:
                        _emit(progress, "正在下载地图站点", "已下载 %.1f MB" % (got / 1048576.0), None)
        if got <= 0:
            raise RuntimeError("下载到的地图文件为空，请检查网络后重试")
        _emit(progress, "下载完成，正在校验", "%.1f MB" % (got / 1048576.0), 1.0)
        return got, total
    finally:
        try:
            resp.close()
        except Exception:
            pass


def _norm_entries(zf):
    """返回 [(ZipInfo, 标准化路径)], 路径统一用 / 并去掉开头的 ./。"""
    out = []
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        while name.startswith("./"):
            name = name[2:]
        out.append((info, name))
    return out


def _pick_root(entries):
    """在 zip 条目中找到站点根目录（包含 index.html 的那一层，通常为 gucia-library-map-main/）。"""
    index_paths = []
    for info, name in entries:
        if info.is_dir():
            continue
        parts = [x for x in name.split("/") if x]
        if not parts or parts[-1].lower() != "index.html":
            continue
        if "__MACOSX" in parts:
            continue
        index_paths.append((len(parts), "/".join(parts[:-1])))
    if not index_paths:
        raise RuntimeError("下载的文件中没有找到 index.html，可能不是 Gucia Library 地图站点")
    index_paths.sort(key=lambda x: x[0])
    prefix = index_paths[0][1]
    names = {name for _, name in entries}
    for need in ("index.html", "data.js"):
        want = (prefix + "/" + need) if prefix else need
        if want not in names:
            raise RuntimeError("下载的地图站点不完整：缺少 %s" % need)
    return (prefix + "/") if prefix else ""


def _extract(zip_path, dest, progress=None):
    os.makedirs(dest, exist_ok=True)
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise RuntimeError("下载的文件不是有效的 zip 压缩包，请稍后重试")
    with zf:
        entries = _norm_entries(zf)
        prefix = _pick_root(entries)
        members = []
        total_bytes = 0
        for info, name in entries:
            if info.is_dir():
                continue
            if prefix and not name.startswith(prefix):
                continue
            rel = name[len(prefix):] if prefix else name
            if not rel:
                continue
            parts = rel.split("/")
            if any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
                continue
            members.append((info, rel))
            total_bytes += max(0, info.file_size)
        if not members:
            raise RuntimeError("压缩包里没有可解压的文件")
        done = 0
        last_emit = 0.0
        for info, rel in members:
            out = os.path.join(dest, *rel.split("/"))
            if not _is_within(out, dest):
                continue
            d = os.path.dirname(out)
            if d:
                os.makedirs(d, exist_ok=True)
            try:
                with zf.open(info) as src, open(out, "wb") as dst:
                    while True:
                        buf = src.read(CHUNK)
                        if not buf:
                            break
                        dst.write(buf)
                        done += len(buf)
            except Exception as e:
                raise RuntimeError("解压失败（%s）：%s" % (rel, e))
            now = time.time()
            if progress and now - last_emit >= 0.2:
                last_emit = now
                frac = (done / float(total_bytes)) if total_bytes else None
                if frac is not None:
                    frac = max(0.0, min(0.99, frac))
                _emit(progress, "正在解压地图站点",
                      "已解压 %.1f / %.1f MB" % (done / 1048576.0, total_bytes / 1048576.0), frac)
        if not os.path.isfile(os.path.join(dest, "index.html")) or not os.path.isfile(os.path.join(dest, "data.js")):
            raise RuntimeError("解压后的地图站点不完整（缺少 index.html 或 data.js）")
        return len(members), done


def _api_get(url, timeout=12.0, opener=None, accept="application/vnd.github+json"):
    req = urllib.request.Request(url, headers={"User-Agent": "GuciaExporter/1.0", "Accept": accept})
    op = opener or urllib.request.build_opener()
    try:
        resp = op.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise RuntimeError("GitHub 接口返回 HTTP %s" % e.code)
    except urllib.error.URLError as e:
        raise RuntimeError("无法连接 GitHub：%s（请检查网络或代理设置）" % (e.reason,))
    except (socket.timeout, TimeoutError):
        raise RuntimeError("连接 GitHub 超时，请检查网络后重试")
    except Exception as e:
        raise RuntimeError("连接 GitHub 失败：%s" % e)
    try:
        return resp.read()
    except Exception as e:
        raise RuntimeError("读取 GitHub 返回失败：%s" % e)
    finally:
        try:
            resp.close()
        except Exception:
            pass


def remote_latest(timeout=12.0, opener=None, api_base=None):
    """查询上游仓库 main 分支最新提交：返回 {commit, date, message, tree, url}；失败抛 RuntimeError。"""
    base = (api_base or API_BASE).rstrip("/")
    url = "%s/repos/%s/commits?per_page=1" % (base, REPO_SLUG)
    raw = _api_get(url, timeout=timeout, opener=opener)
    try:
        arr = json.loads(raw.decode("utf-8"))
        if isinstance(arr, dict):
            arr = [arr]
        c0 = arr[0]
        commit = str(c0.get("sha") or "")
        cobj = c0.get("commit") or {}
        date = str(((cobj.get("committer") or {}).get("date")) or ((cobj.get("author") or {}).get("date")) or "")
        msg = str(cobj.get("message") or "").split("\n")[0][:120]
        tree = str((cobj.get("tree") or {}).get("sha") or "")
    except Exception:
        raise RuntimeError("GitHub 返回格式无法解析")
    if not commit:
        raise RuntimeError("GitHub 返回中没有提交信息")
    return {"commit": commit, "date": date, "message": msg, "tree": tree,
            "url": "https://github.com/%s/commit/%s" % (REPO_SLUG, commit)}


def _ver_tuple(v):
    try:
        parts = [int(x) for x in re.findall(r"\d+", str(v or ""))[:4]]
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)
    except Exception:
        return (0,)


def check_tool_update(current_version, repo, timeout=10.0, opener=None, api_base=None):
    """检查本工具自身在 GitHub Releases 的最新版本（只提示、不下载不安装）。
    repo="owner/repo"；返回 {status: disabled|latest|new|error, latest, current, url, name, notes, published_at, error}。
    可注入 opener / api_base 便于离线测试。"""
    repo = str(repo or "").strip().strip("/")
    if not repo:
        return {"status": "disabled"}
    base = (api_base or API_BASE).rstrip("/")
    try:
        raw = _api_get("%s/repos/%s/releases/latest" % (base, repo), timeout=timeout, opener=opener)
        d = json.loads(raw.decode("utf-8"))
        if not isinstance(d, dict):
            raise ValueError("bad json")
    except Exception as e:
        return {"status": "error", "error": str(e)[:160]}
    tag = str(d.get("tag_name") or d.get("name") or "").strip()
    latest = tag.lstrip("vV")
    if not latest or not re.match(r"^\d+(\.\d+)+", latest):
        return {"status": "error", "error": "返回中没有版本号（tag_name）"}
    cur = _ver_tuple(current_version)
    new = _ver_tuple(latest)
    return {"status": "new" if new > cur else "latest", "latest": latest, "current": str(current_version),
            "url": str(d.get("html_url") or ""), "name": str(d.get("name") or tag),
            "notes": str(d.get("body") or "")[:600], "published_at": str(d.get("published_at") or "")}


def _remote_data_blob(remote, timeout=12.0, opener=None, api_base=None):
    """取上游最新提交里 data.js 的 git blob 哈希（用于旧部署没有提交记录时的比对）。"""
    tree = (remote or {}).get("tree")
    if not tree:
        return ""
    base = (api_base or API_BASE).rstrip("/")
    raw = _api_get("%s/repos/%s/git/trees/%s" % (base, REPO_SLUG, tree), timeout=timeout, opener=opener)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return ""
    for e in (obj.get("tree") or []):
        if e.get("path") == "data.js" and e.get("type") == "blob":
            return str(e.get("sha") or "")
    return ""


def _git_blob_sha1(path):
    """本地文件的 git blob 哈希（与 GitHub API 返回的 blob sha 同一算法，不用下载上游文件）。"""
    h = hashlib.sha1()
    size = os.path.getsize(path)
    h.update(("blob %d\0" % size).encode("ascii"))
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def read_meta(target):
    """读取目录内的部署元数据；不存在或损坏时返回 {}。"""
    try:
        p = os.path.join(target, META_NAME)
        d = json.load(open(p, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def write_meta(target, meta):
    try:
        os.makedirs(target, exist_ok=True)
        with open(os.path.join(target, META_NAME), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        return True
    except Exception:
        return False


def is_managed(target):
    """是否是本工具自动部署的目录（自动更新只会覆盖这类目录）：
    带本工具元数据的目录，或默认 gucia_map 目录（工具目录内，或旧版布局里与工具目录并列的 gucia_map；当时还没写元数据）。"""
    try:
        target = os.path.abspath(target)
        meta = read_meta(target)
        if meta:
            return bool(meta.get("managed", True))
        if not os.path.isfile(os.path.join(target, "index.html")):
            return False
        try:
            import paths as P
            tk = os.path.normcase(target)
            if tk in (os.path.normcase(os.path.abspath(os.path.join(P.ROOT, "gucia_map"))),
                      os.path.normcase(os.path.abspath(os.path.join(P.ROOT, "..", "gucia_map")))):
                return True
        except Exception:
            pass
    except Exception:
        pass
    return False


def check_update(target, timeout=12.0, opener=None, api_base=None):
    """检查本地地图目录相对上游是否有更新（只读，不修改站点文件，旧部署会补写元数据）。
    返回 {status, target, managed, local_commit, remote_commit, remote_date, remote_message, remote_url,
          deployed_at, inferred, error}；status 取值：missing / latest / update / error。
    """
    target = os.path.abspath(target)
    base_res = {"status": "missing", "target": target, "managed": False, "local_commit": "",
                "remote_commit": "", "remote_date": "", "remote_message": "", "remote_url": "",
                "deployed_at": "", "inferred": False, "error": ""}
    if not os.path.isfile(os.path.join(target, "index.html")):
        return base_res
    meta = read_meta(target)
    managed = is_managed(target)
    res = dict(base_res)
    res.update({"status": "update", "managed": managed, "local_commit": str(meta.get("commit") or ""),
                "deployed_at": str(meta.get("deployed_at") or "")})
    try:
        remote = remote_latest(timeout=timeout, opener=opener, api_base=api_base)
    except Exception as e:
        res["status"] = "error"
        res["error"] = str(e)
        return res
    res.update({"remote_commit": remote["commit"], "remote_date": remote.get("date") or "",
                "remote_message": remote.get("message") or "", "remote_url": remote.get("url") or ""})
    if res["local_commit"]:
        res["status"] = "latest" if res["local_commit"] == remote["commit"] else "update"
        return res
    # 旧部署没有记录提交：用 data.js 的 blob 哈希比对内容，避免把已经最新的目录误判成有更新
    try:
        blob = _remote_data_blob(remote, timeout=timeout, opener=opener, api_base=api_base)
        local_data = os.path.join(target, "data.js")
        if blob and os.path.isfile(local_data) and _git_blob_sha1(local_data) == blob:
            res["status"] = "latest"
            res["inferred"] = True
            res["local_commit"] = remote["commit"]
            if managed:
                nm = dict(meta)
                nm.update({"managed": True, "tool": "gucia-exporter",
                           "source": meta.get("source") or DEFAULT_URL,
                           "commit": remote["commit"],
                           "deployed_at": meta.get("deployed_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
                           "inferred": True})
                write_meta(target, nm)
            return res
    except Exception:
        pass
    return res


def deploy(target_dir, progress=None, log=None, url=None, timeout=30.0, opener=None, _work_root=None,
           commit=None, api_base=None):
    """下载并部署到 target_dir，返回 {target, files, bytes, seconds}；失败抛 RuntimeError（原有目录保持不变）。
    commit：已知的上游提交号（写入元数据，供后续检查更新）；不传时对默认 GitHub 源会顺带查询一次。"""
    url = url or DEFAULT_URL
    target = os.path.abspath(target_dir)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    work = None
    try:
        work = tempfile.mkdtemp(prefix=".map_deploy_", dir=_work_root or parent)
        zip_path = os.path.join(work, "map.zip")
        extract_dir = os.path.join(work, "site")
        t0 = time.time()
        _emit(progress, "正在连接 GitHub", "准备下载 Gucia Library 地图站点", 0.0)
        if log:
            log("开始从 GitHub 下载 Gucia Library 地图站点：%s" % url)
        dl_bytes, total = _download(url, zip_path, progress=progress, timeout=timeout, opener=opener)
        _emit(progress, "正在解压地图站点", "", 1.0)
        nfiles, out_bytes = _extract(zip_path, extract_dir, progress=progress)
        _emit(progress, "正在安装到本地目录", os.path.basename(target), 1.0)

        backup = target + ".old_deploy"
        _safe_remove(backup)
        had_old = os.path.exists(target)
        if had_old:
            try:
                os.rename(target, backup)
            except OSError as e:
                raise RuntimeError("无法替换本地地图目录（可能正被地图窗口占用，请先关闭地图窗口后重试）：%s" % e)
        try:
            try:
                os.rename(extract_dir, target)
            except OSError as e:
                raise RuntimeError("写入本地地图目录失败（可能正被占用，请关闭地图窗口后重试）：%s" % e)
        except Exception:
            if had_old and not os.path.exists(target) and os.path.exists(backup):
                try:
                    os.rename(backup, target)
                except Exception:
                    pass
            raise
        if had_old:
            _safe_remove(backup)
        # 写入部署元数据（记录来源与上游提交号，供「检查更新 / 自动更新」使用）
        try:
            csha = commit
            if not csha and url == DEFAULT_URL:
                try:
                    csha = remote_latest(timeout=6.0, opener=opener, api_base=api_base).get("commit")
                except Exception:
                    csha = None
            write_meta(target, {"managed": True, "tool": "gucia-exporter", "source": url,
                                "commit": csha or "",
                                "deployed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "files": nfiles, "bytes": out_bytes})
        except Exception:
            pass
        secs = time.time() - t0
        if log:
            log("地图站点部署完成：%s（%d 个文件，%.1f MB，用时 %.0f 秒）" % (
                target, nfiles, out_bytes / 1048576.0, secs))
        _emit(progress, "部署完成", os.path.basename(target), 1.0)
        return {"target": target, "files": nfiles, "bytes": out_bytes, "seconds": secs}
    finally:
        if work:
            _safe_remove(work)


if __name__ == "__main__":
    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import paths as P  # noqa: E402

    dest = sys.argv[1] if len(sys.argv) > 1 else os.path.join(P.ROOT, "gucia_map")

    def _prog(msg, detail="", frac=None):
        print("%s%s" % (msg, ("：" + detail) if detail else ""), flush=True)

    try:
        res = deploy(dest, progress=_prog, log=lambda m: print(m, flush=True))
        print("部署完成：%s（%d 个文件，%.1f MB）" % (res["target"], res["files"], res["bytes"] / 1048576.0))
        sys.exit(0)
    except Exception as e:
        print("自动部署失败：%s" % e, flush=True)
        sys.exit(1)
