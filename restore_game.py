"""Restore an original TAR by replaying a rolling archive chain."""
import argparse
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from rolling_archive import (COMPRESSED_SUFFIX, DEFAULT_WORK, PACKAGE_SUFFIXES, RECEIPT,
                             catalog, chain, copy_checked, read_receipt, receipt_path)
from common import GIB, hash_file, publish
from stream_archive import restore_stream


def resolve_chain(archive, search_dirs):
    target = archive.resolve()
    for suffix in PACKAGE_SUFFIXES:
        if target.name.endswith(suffix):
            target = receipt_path(target.parent, target.name.removesuffix(suffix))
            break
    if not target.name.endswith(RECEIPT):
        raise ValueError(f"expected a .gdelta or .gdelta.zst package, or a {RECEIPT} receipt")
    target_record = read_receipt(target)
    roots = (target.parent, *(path.resolve() for path in search_dirs))
    entries = catalog(roots, target_record["game"], require_package=True)
    ordered = chain(entries, target_record["archive_id"])
    if ordered[-1][0] != target_record:
        raise ValueError("target differs from selected receipt")
    return ordered


def restore_chain(args):
    ordered = resolve_chain(args.archive, args.search_dir)
    target_record = ordered[-1][0]
    output = None
    if args.output:
        if args.output.is_symlink():
            raise FileExistsError(args.output)
        output = args.output.resolve()
        if output.exists():
            raise FileExistsError(output)
        if not output.parent.is_dir():
            raise NotADirectoryError(output.parent)
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    reserve = args.reserve_gib * GIB
    with tempfile.TemporaryDirectory(prefix="restore-", dir=work) as scratch:
        job = Path(scratch)
        parent = parent_manifest = None
        for number, (record, package) in enumerate(ordered, 1):
            print(f"{number}/{len(ordered)} Restoring {record['archive_id']}", flush=True)
            compressed = package.name.endswith(COMPRESSED_SUFFIX)
            cached = job / package.name
            try:
                copy_checked(package, cached, record["delivery"], reserve)
                restored = job / f"version-{number}"
                checked = restore_stream(cached, parent, restored, reserve,
                                         {"id": record["tree_id"], "tar": record["tar"]},
                                         parent_manifest, args.zstd if compressed else None)
            finally:
                cached.unlink(missing_ok=True)
            info = checked["entries"].get("original.tar", {})
            if {"original.tar"} != set(checked["entries"]) or any(
                    info.get(key) != value for key, value in record["tar"].items()):
                raise ValueError(f"restored TAR differs from receipt: {record['archive_id']}")
            if parent is not None:
                shutil.rmtree(parent)
            parent, parent_manifest = restored, checked
        if output:
            tar = parent / "original.tar"
            if os.stat(tar).st_dev == os.stat(output.parent).st_dev:
                publish(tar, output)
            else:
                partial = output.with_name(output.name + ".partial")
                copy_checked(tar, partial, target_record["tar"], reserve)
                if hash_file(partial) != target_record["tar"]:
                    raise ValueError(f"output readback checksum mismatch: {partial}")
                publish(partial, output)
    return {"verified": True, "output": str(output) if output else None, **target_record["tar"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help=f"target .gdelta, .gdelta.zst, or {RECEIPT}")
    parser.add_argument("output", type=Path, nargs="?", help="path for the restored TAR")
    parser.add_argument("--verify-only", action="store_true", help="verify the chain without exporting a TAR")
    parser.add_argument("--search-dir", action="append", type=Path, default=[],
                        help="additional archive directory, repeat for separate cold volumes")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK)
    parser.add_argument("--reserve-gib", type=int, default=60)
    parser.add_argument("--zstd", default="zstd")
    args = parser.parse_args()
    if args.verify_only == bool(args.output):
        parser.error("provide either an output path or --verify-only")
    if args.reserve_gib < 0:
        parser.error("--reserve-gib must be nonnegative")
    try:
        result = restore_chain(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
