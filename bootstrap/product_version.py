#!/usr/bin/env python3
"""读取绑定 Product Root 的可审计版本。

版本格式固定为 ``<branch>-<tag>-<commit-count>-<short-sha>``。本模块属于
安装面；工作流不得依赖仅维护仓库可见的 ``internal/``。
"""
from __future__ import annotations

# 产品入口：先取得租约，再重新加载本版脚本；导入库模块不启动 CLI。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[1] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))


import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from workflow.git_environment import git_environment


def _git(root, *arguments):
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=root, capture_output=True, text=True, timeout=10,
            env=git_environment(read_only=True),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("无法读取 Product Root 的 Git 事实：%s" % error) from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "未知 Git 错误"
        raise ValueError("无法读取 Product Root 的 Git 事实：%s" % detail)
    return result.stdout.strip()


def describe(product_root, allow_dirty=False):
    """默认要求干净产品；诊断可显示带 dirty 后缀的版本，接管水印保持严格。"""
    root = Path(product_root).resolve()
    if not root.is_dir():
        raise ValueError("Product Root 不存在：%s" % root)
    dirty = bool(_git(root, "status", "--porcelain"))
    if dirty and not allow_dirty:
        raise ValueError("Product Root 存在未提交改动，不能作为可追溯接管版本")
    branch = _git(root, "branch", "--show-current") or "detached"
    commit = _git(root, "rev-parse", "--short=8", "HEAD")
    try:
        tag = _git(root, "describe", "--tags", "--abbrev=0")
        count = _git(root, "rev-list", "--count", "%s..HEAD" % tag)
    except ValueError:
        tag = "untagged"
        count = _git(root, "rev-list", "--count", "HEAD")
    return "%s-%s-%s-%s%s" % (branch, tag, count, commit, "-dirty" if dirty else "")


def verified_ancestor(product_root, version):
    """Verify a published version stamp against installed Git history."""
    if not re.fullmatch(r"[^\s]+-[0-9]+-[0-9a-f]{8,40}", version):
        return False
    prefix, count, short = version.rsplit("-", 2)
    root = Path(product_root)
    try:
        commit = _git(root, "rev-parse", "--verify", short + "^{commit}")
        if _git(root, "merge-base", "HEAD", commit) != commit:
            return False
        tag = "untagged"
        if not prefix.endswith("-untagged"):
            tag = _git(root, "describe", "--tags", "--abbrev=0", commit)
        if not prefix.endswith("-" + tag) or len(prefix) <= len(tag) + 1:
            return False
        revision = commit if tag == "untagged" else "refs/tags/" + tag + ".." + commit
        return _git(root, "rev-list", "--count", revision) == count
    except ValueError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--allow-dirty", action="store_true", help="显示未提交修改的版本，并附加 -dirty")
    args = parser.parse_args()
    try:
        print(describe(args.product_root, allow_dirty=args.allow_dirty))
        return 0
    except ValueError as error:
        print("[AgenticOps][版本][失败] %s（退出码=2）" % error, file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    raise SystemExit(main())
