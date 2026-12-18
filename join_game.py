"""Join two archive chains by turning the right baseline into a boundary delta."""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from chain_tools import copy_archives, restore_options, stage_directory, verify_and_publish
from common import GIB, hash_file
from restore_game import resolve_chain, restore_chain
from rolling_archive import (DEFAULT_WORK, SUFFIX, commit_archive, receipt_path,
                             signature_files, valid_signature)
from stream_archive import generate_stream


def join(args):
    left = resolve_chain(args.left_tip, args.left_search_dir)
    right = resolve_chain(args.right_tip, args.right_search_dir)
    left_tip, left_package = left[-1]
    right_base, right_package = right[0]
    right_tip = right[-1][0]
    if left_tip["game"] != right_base["game"]:
        raise ValueError("the two chains must represent the same game or launcher")
    if {record["archive_id"] for record, _ in left} & {record["archive_id"] for record, _ in right}:
        raise ValueError("the selected chains share archive IDs")
    destination, stage = stage_directory(args.destination)
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    missing = copy_archives(left, stage)
    reserve = args.reserve_gib * GIB
    with tempfile.TemporaryDirectory(prefix="join-", dir=work) as scratch:
        job = Path(scratch)
        tar = job / "original.tar"
        if valid_signature(left_package.parent, left_tip):
            basis, _ = signature_files(left_package.parent, left_tip)
        else:
            source = receipt_path(left_package.parent, left_tip["archive_id"])
            restore_chain(restore_options(source, args.left_search_dir, work, args, tar))
            basis, _ = signature_files(job, left_tip)
            indexed = generate_stream(tar.open("rb"), None, None, None, basis, reserve)
            if indexed["id"] != left_tip["tree_id"]:
                raise ValueError("rebuilt parent signature differs from the left tip")
            tar.unlink()
        source = receipt_path(right_package.parent, right_base["archive_id"])
        restore_chain(restore_options(source, [], work, args, tar))
        package = job / (right_base["archive_id"] + SUFFIX)
        signature, metadata = signature_files(job, right_base)
        generated = generate_stream(tar.open("rb"), left_tip["tree_id"], basis,
                                    package, signature, reserve)
        if generated["id"] != right_base["tree_id"]:
            raise ValueError("boundary delta does not reproduce the right baseline")
        tar.unlink()
        replacement = {**right_base, "parent_id": left_tip["archive_id"],
                       "parent_tree_id": left_tip["tree_id"], "package": package.name,
                       "delivery": hash_file(package), "signature": hash_file(signature),
                       "signature_metadata": hash_file(metadata)}
        commit_archive(package, stage, replacement, job)
    missing += copy_archives(right[1:], stage)
    result = {"base": left[0][0]["archive_id"], "left_tip": left_tip["archive_id"],
              "converted_baseline": right_base["archive_id"],
              "full_before_bytes": right_base["delivery"]["bytes"],
              "delta_after_bytes": replacement["delivery"]["bytes"],
              "missing_signature_backups": missing}
    return verify_and_publish(stage, destination, right_tip, work, args, result, "join-result.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left_tip", type=Path, help="package or receipt of the last version in the left chain")
    parser.add_argument("right_tip", type=Path, help="package or receipt of the last version in the right chain")
    parser.add_argument("destination", type=Path, help="new directory for the merged chain")
    parser.add_argument("--left-search-dir", action="append", default=[], type=Path)
    parser.add_argument("--right-search-dir", action="append", default=[], type=Path)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK)
    parser.add_argument("--reserve-gib", type=int, default=60)
    parser.add_argument("--zstd", default="zstd")
    args = parser.parse_args()
    if args.reserve_gib < 0:
        parser.error("--reserve-gib must be nonnegative")
    try:
        result = join(args)
    except (EOFError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
