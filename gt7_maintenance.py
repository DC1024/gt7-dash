"""GT7 场次离线维护。默认只列出将要执行的操作，不写入目录。"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import gt7_storage as storage


def _files(root: Path) -> list[Path]:
    trash = root / "_trash"
    storage._directory(trash)
    return sorted(
        path
        for folder in (root, trash)
        if folder.is_dir()
        for path in folder.iterdir()
        if path.name.endswith((".jsonl", ".jsonl.gz"))
    )


def inspect_file(root: Path, path: Path) -> str:
    """文件分类不写入状态或缓存，重复预览不延长已登记记录的保留期。"""
    state = storage._state(root, path.name)
    if state and state.pending is not None:
        return "pending"
    sig = storage._unique(root, path)
    if state and state.phase != "OPEN" and (state.snapshot != sig or state.path(root) != path):
        return "changed"
    if not path.name.endswith(".gz"):
        with path.open("rb") as stream:
            if stream.read(2) == b"\x1f\x8b":
                return (
                    "needs_gzip_extension"
                    if storage.scan_session(path, compressed=True).complete
                    else "corrupt"
                )
    result = storage.scan_session(path)
    if not result.complete:
        return result.status
    if state:
        return "unsealed" if state.phase == "OPEN" else "registered"
    if "writer_protocol" in (result.header or {}):
        return "unsealed"
    return "legacy_trash" if path.parent == root / "_trash" else "legacy"


def _clean_plan(root: Path) -> list[storage.Change]:
    """归档文件也必须通过准入检查，但不在 clean 原有的处理范围内。"""
    entries = []
    for path in _files(root):
        if path.parent != root:
            continue
        change = storage.plan_change(root, path, "trash")
        if not path.name.endswith(".gz"):
            entries.append(change)
    return entries


def _clean(root: Path, apply: bool) -> int:
    """保留原命令的普通 JSONL 范围。显示清单后必须再次确认，永不直接真删。"""
    entries = _clean_plan(root)
    for change in entries:
        print(f"移入回收站  {change.state.actual_name}  {change.state.revision}")
    if not apply or not entries:
        return 0
    if input(f"确认将以上 {len(entries)} 份未压缩场次移入回收站？输入 yes 确认  ") != "yes":
        print("已取消")
        return 0
    with storage.writer_lock(root):
        if _clean_plan(root) != entries:
            raise storage.StorageError("changed", "清单已变化，请重新预览")
        for change in entries:
            storage.commit_change(change)
            print(f"已移入回收站  {change.state.actual_name}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="场次维护。先备份整个目录，停止录制器及仪表盘，检查预览后再加 --apply。"
    )
    p.add_argument(
        "command",
        choices=("migrate", "reconcile", "recover", "verify-copy", "clean"),
        help="登记旧文件 / 对账中断操作 / 单独确认异常退出的文件 / 核验副本 / 移入回收站",
    )
    p.add_argument("--root", type=Path, default=Path("./data"), help="历史目录")
    p.add_argument("--backup", type=Path, help="verify-copy 使用的独立可信备份目录，含 .gt7/")
    p.add_argument("--file", help="仅处理指定的一个文件名，回收站条目加 --trash")
    p.add_argument("--trash", action="store_true", help="查找 _trash 目录下的指定文件")
    p.add_argument("--apply", action="store_true", help="已停录并备份，执行本次维护")
    args = p.parse_args(argv)
    root = args.root.resolve()
    if not root.is_dir():
        p.error("历史目录不存在")
    if args.command == "verify-copy":
        if not args.backup or not args.backup.is_dir() or args.backup.resolve() == root:
            p.error("verify-copy 需要独立的 --backup 目录")
    elif args.backup:
        p.error("仅 verify-copy 接受 --backup")
    if args.command == "recover" and (not args.file or args.trash):
        p.error("recover 必须逐一指定主目录中的 --file")
    if args.command in ("clean", "reconcile") and (args.file or args.trash):
        p.error("clean 和 reconcile 不接受 --file 或 --trash")
    if args.trash and not args.file:
        p.error("--trash 必须同时指定 --file")
    try:
        if args.command == "clean":
            return _clean(root, args.apply)
        if args.command == "reconcile":
            if args.apply:
                with storage.writer_lock(root):
                    result = storage.reconcile_all(root)
                print(json.dumps(result, ensure_ascii=False))
                return int(any(v.startswith("hold:") for v in result.values()))
            directory = root / ".gt7" / "state"
            storage._directory(root / ".gt7")
            storage._directory(directory)
            for path in directory.glob("*.json"):
                obj = storage._json_object(path)
                if obj.get("pending") is not None:
                    print("待对账", obj.get("canonical"))
            return 0
        if args.file:
            storage.canonical(args.file)
            paths = [(root / "_trash" if args.trash else root) / args.file]
        else:
            paths = _files(root)
        counts = Counter()
        for path in paths:
            try:
                if args.command == "verify-copy":
                    status = storage.verify_copy(
                        root, path, args.backup.resolve(), apply=args.apply
                    )
                else:
                    status = inspect_file(root, path)
                recover = args.command == "recover"
                if args.apply and (
                    status == "unsealed" if recover else status in ("legacy", "legacy_trash")
                ):
                    storage.register_legacy(root, path, recover_open=recover)
                    status = "recovered" if recover else "migrated"
                print(status, path.relative_to(root))
            except storage.READ_ERRORS as e:
                status = getattr(e, "code", "io_error")
                print(status, path.relative_to(root), str(e), file=sys.stderr)
            counts[status] += 1
        print(json.dumps(dict(counts), ensure_ascii=False))
        allowed = {"registered", "migrated", "recovered", "verified_copy", "rebound"}
        if not args.apply:
            if args.command == "recover":
                allowed.add("unsealed")
            else:
                allowed.update(("legacy", "legacy_trash"))
            print("仅预览，未修改文件")
        return int(bool(set(counts) - allowed))
    except (OSError, EOFError, ValueError) as e:
        print(f"未完成维护操作，保留未处理文件。{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
