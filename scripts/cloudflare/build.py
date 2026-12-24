#!/usr/bin/env python3
"""Assemble the public site in dist/ from a git commit.

Only committed files on the allowlist below are copied, so untracked files,
scripts and package manifests are never published. Neither are drafts: markdown
sources (blog/md) and any blog page that blog/index.html does not list.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "dist"
HEADERS = Path(__file__).with_name("_headers")

FILES = {"index.html", "cv.html", "styles/main.less.css"}
DIRS = ("images/", "blog/")
EXCLUDED_DIRS = ("blog/md/", "blog/scripts/")
# Blog pages that are not posts, so are not expected in the index.
NON_POSTS = {"blog/index.html", "blog/404.html", "blog/about/index.html"}
SUFFIXES = {".html", ".css", ".xml", ".png", ".jpg", ".jpeg", ".gif", ".svg",
            ".webp", ".ico", ".woff", ".woff2"}


def is_public(path: str) -> bool:
    if path in FILES:
        return True
    p = PurePosixPath(path)
    return (path.startswith(DIRS) and not path.startswith(EXCLUDED_DIRS)
            and p.suffix.lower() in SUFFIXES
            and not any(part.startswith(".") for part in p.parts))


def is_draft(path: str, listed: set[str]) -> bool:
    return (path.startswith("blog/") and path.endswith(".html")
            and path not in NON_POSTS and path not in listed)


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True,
                          stdout=subprocess.PIPE).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD", help="commit to build (default: HEAD)")
    args = parser.parse_args()

    commit = git("rev-parse", "--verify", f"{args.ref}^{{commit}}").decode().strip()
    if DIST.is_symlink():
        raise SystemExit("dist is a symlink; refusing to replace it")
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir()

    index = git("cat-file", "blob", f"{commit}:blog/index.html").decode()
    listed = {url.lstrip("/") for url in re.findall(r'class="post-link" href="([^"]+)"', index)}
    if not listed:
        raise SystemExit("no posts found in blog/index.html; refusing to build")

    published, skipped = 0, []
    for entry in git("ls-tree", "-r", "-z", commit).decode().split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, _, blob = meta.split()
        if not mode.startswith("100") or not is_public(path) or is_draft(path, listed):
            skipped.append(path)
            continue
        target = DIST / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("cat-file", "blob", blob))
        published += 1

    # Without a root 404.html, Pages answers every unknown URL with the home page.
    shutil.copyfile(DIST / "blog/404.html", DIST / "404.html")
    shutil.copyfile(HEADERS, DIST / "_headers")

    print(f"Built dist/ from {commit[:10]}: {published} files published, {len(skipped)} withheld")
    for path in skipped:
        if path.startswith(DIRS):
            note = " (draft: not listed in blog/index.html)" if is_draft(path, listed) else ""
            print(f"  withheld: {path}{note}")


if __name__ == "__main__":
    main()
