#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""GitHub 上传器（无 git/gh 也能用，走 GitHub REST API + Contents API）。
读取 github_token.txt（PAT，已在 .gitignore，绝不入库）→ 建仓库（幂等）→ 把「.gitignore 规则」下
的源文件逐个 PUT 到 /contents/{path}。用法：
    python -I tools/github_upload.py [--repo fundflow-dashboard] [--visibility private]
    （token 放 <项目根>/github_token.txt；或 --token-file 指定）
只上传被 .gitignore 允许的文件；机密/数据/日志/构建目录一律排除。"""
import argparse
import base64
import json
import os
import sys
import time
import urllib.request
import urllib.error

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = "https://api.github.com"

# ---- 与 .gitignore 同步的排除规则 ----
EXCL_FILES = {"mx_key.txt", "cloud_password.txt", "relay_config.json", "local_cookies.txt",
              "user_keys.json", "mx_budget.json", ".zcode-site.json", "github_token.txt",
              "gh_token.txt", "etf-design-handoff.zip", ".gitignore"}
EXCL_DIR_PREFIX = (".zcode-site", "data", "_backup", ".workbuddy", "__pycache__", "site/backup")
EXCL_SUFFIX = (".log", ".bak", ".pyc")
EXCL_PAT = ("_dk.json", "_ff.json", "_r.json", "_demo_data.json", "_design_demo_template.html")
EXCL_TOP = ("%ZCODE_DATA_DIR%",)


def excluded(rel_root, name):
    rel_root = rel_root.replace("\\", "/").strip("/")
    if name in EXCL_FILES or name in EXCL_TOP:
        return True
    if rel_root and rel_root.startswith(EXCL_DIR_PREFIX):
        return True
    if name.endswith(EXCL_SUFFIX):
        return True
    if name in EXCL_PAT:
        return True
    if name.startswith("_") and name.endswith(".json"):
        return True
    if name == ".gitignore":
        return True   # 先只传源码；.gitignore 末尾单独作为首个提交文件加入
    return False


def collect_files():
    out = []
    for root, _dirs, files in os.walk(PROJ):
        rel_root = os.path.relpath(root, PROJ).replace("\\", "/")
        rel_root = "" if rel_root == "." else rel_root
        for fn in files:
            if excluded(rel_root, fn):
                continue
            out.append((rel_root + "/" + fn if rel_root else fn, os.path.join(root, fn)))
    return out


class Gh:
    def __init__(self, token):
        self.token = token
        self.owner = None

    def _req(self, method, path, body=None):
        url = API + path
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": "token " + self.token,
            "Accept": "application/vnd.github+json",
            "User-Agent": "etf-board-upload",
            "Content-Type": "application/json"})
        try:
            resp = urllib.request.build_opener(urllib.request.ProxyHandler({})
                                               ).open(r, timeout=60)
            raw = resp.read()
            return resp.status, (json.loads(raw.decode("utf-8", "replace")) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"raw": raw[:300]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="fundflow-dashboard")
    ap.add_argument("--visibility", default="private", choices=["private", "public"])
    ap.add_argument("--token-file", default=os.path.join(PROJ, "github_token.txt"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    files = collect_files()
    print("to upload: %d files" % len(files))
    if a.dry_run:
        for rel, _p in sorted(files):
            print("   " + rel)
        print("\n(dry-run；未推 GitHub。去掉 --dry-run 并放置 %s 即真正上传)" % a.token_file)
        return

    tok_p = a.token_file
    if not os.path.exists(tok_p):
        raise SystemExit("缺少 token 文件 %s。请把你的 GitHub PAT(勾 repo 权限)写入该文件后重跑。" % tok_p)
    token = open(tok_p, encoding="utf-8").read().strip()
    if not token:
        raise SystemExit("token 文件为空")

    gh = Gh(token)
    st, me = gh._req("GET", "/user")
    if st != 200:
        raise SystemExit("认证失败 HTTP %s: %s（token 无效或无权限）" % (st, me))
    owner = me["login"]
    print("github account = @%s ; visibility = %s ; repo = %s" % (owner, a.visibility, a.repo))

    # 建仓库（幂等：已存在则复用）
    st, res = gh._req("POST", "/user/repos", {"name": a.repo, "private": a.visibility == "private",
                                               "description": "ETF 资金流 · 竞价猎龙看板（本地复刻）",
                                               "auto_init": False})
    if st in (200, 201):
        print("repo created: %s/%s" % (owner, a.repo))
    elif st == 409:
        print("repo already exists, reusing @%s" % owner)
    else:
        raise SystemExit("建仓库失败 HTTP %s: %s" % (st, res))

    # 逐个上传（含 .gitignore 本身，作为第一笔）
    ordered = [(".gitignore", os.path.join(PROJ, ".gitignore"))] + files
    ok = fail = 0
    for rel, path in ordered:
        with open(path, "rb") as f:
            content = base64.b64encode(f.read()).decode()
        body = {"content": content, "message": "upload: " + rel}
        st, res = gh._req("PUT", "/repos/%s/%s/contents/%s" % (owner, a.repo, rel), body)
        if st in (200, 201):
            ok += 1
        elif st == 409:   # 已存在 → 需带 sha 重试
            try:
                sha = res["content"]["sha"]
                body["sha"] = sha
                st, res = gh._req("PUT", "/repos/%s/%s/contents/%s" % (owner, a.repo, rel), body)
                st in (200, 201) and (ok := ok + 1)
            except Exception:
                pass
        if st not in (200, 201):
            fail += 1
            print("  !! %s HTTP %s" % (rel, st))
        time.sleep(1.3)   # 守 GitHub 二次限流（写操作 ~50/min）
    print("\nuploaded %d, failed %d → https://github.com/%s/%s" % (ok, fail, owner, a.repo))


if __name__ == "__main__":
    main()
