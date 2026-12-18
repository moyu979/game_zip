"""Promote a retained version to a full baseline and verify the shortened chain."""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path
from chain_tools import copy_archives, restore_options, stage_directory, verify_and_publish
from rolling_archive import DEFAULT_WORK, SUFFIX, commit_archive, receipt_path, signature_files
from common import GIB, hash_file
from restore_game import resolve_chain, restore_chain
from stream_archive import generate_stream


def rebase(args):
    ordered = resolve_chain(args.tip, args.search_dir)
    retained = next((index for index, (record, _) in enumerate(ordered)
                     if record["archive_id"] == args.base), None)
    if retained is None or retained == 0:
        raise ValueError("--base must be an incremental archive ID on the selected chain")
    base, source = ordered[retained]
    destination, stage = stage_directory(args.destination)
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rebase-", dir=work) as scratch:
        job = Path(scratch)
        tar = job / "original.tar"
        source_receipt = receipt_path(source.parent, base["archive_id"])
        restore_chain(restore_options(source_receipt, [path.parent for _, path in ordered[:retained]],
                                      work, args, tar))
        package = job / (base["archive_id"] + SUFFIX)
        signature, metadata = signature_files(job, base)
        generated = generate_stream(tar.open("rb"), None, None, package, signature,
                                    args.reserve_gib * GIB)
        if generated["id"] != base["tree_id"]:
            raise ValueError("promoted TAR differs from the original base")
        tar.unlink()
        promoted = {**base, "parent_id": None, "parent_tree_id": None,
                    "package": package.name, "delivery": hash_file(package),
                    "signature": hash_file(signature), "signature_metadata": hash_file(metadata)}
        commit_archive(package, stage, promoted, job)
    descendants = ordered[retained + 1:]
    missing_backups = copy_archives(descendants, stage)
    result = {"base": base["archive_id"],
              "omitted": [record["archive_id"] for record, _ in ordered[:retained]],
              "retained_deltas": [record["archive_id"] for record, _ in descendants],
              "missing_signature_backups": missing_backups}
    return verify_and_publish(stage, destination, ordered[-1][0], work, args, result, "rebase-result.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tip", type=Path, help="package or receipt of the last version to retain")
    parser.add_argument("destination", type=Path, help="new archive directory")
    parser.add_argument("--base", required=True, help="archive ID to promote to a full baseline")
    parser.add_argument("--search-dir", action="append", default=[], type=Path)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK)
    parser.add_argument("--reserve-gib", type=int, default=60)
    parser.add_argument("--zstd", default="zstd")
    args = parser.parse_args()
    if args.reserve_gib < 0:
        parser.error("--reserve-gib must be nonnegative")
    try:
        result = rebase(args)
    except (EOFError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
