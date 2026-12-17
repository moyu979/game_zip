"""Create a full or rolling FastCDC archive from a game directory."""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from rolling_archive import (BLOCK, DEFAULT_STATE, DEFAULT_WORK, SUFFIX,
                             catalog, choose_parent, commit_archive, component,
                             locks, parent_signature, receipt_path, signature_files, timestamp,
                             zstd_path)
from common import GIB, checked, hash_file, read_json, write_json
from stream_archive import decoded_tar, generate_stream, tar_stream


def archive(args):
    checked(args.source.absolute())
    source = args.source.resolve(strict=True)
    destination, state_root, work = (p.resolve() for p in
                                     (args.destination, args.state_dir, args.work_dir))
    for root in (destination, state_root, work):
        if root.is_relative_to(source):
            raise ValueError(f"output or state directory is inside the game directory: {root}")
    game = component(args.game or source.name)
    version = component(args.version)
    state = state_root / game
    if state.resolve() == destination:
        raise ValueError("choose a separate directory for online signatures and receipts")
    for folder in (destination, state, work):
        folder.mkdir(parents=True, exist_ok=True)
        checked(folder)
    reserve = args.reserve_gib * GIB
    zstd = zstd_path(args.zstd)
    with locks(state, destination, game):
        entries = catalog((destination, state), game)
        parent = choose_parent(entries, args.parent_id)
        if args.require_full and parent:
            raise ValueError("archive destination already has a parent")
        archive_id = component(f"{game}_{version}_{timestamp()}")
        print(f"Creating {archive_id} ({'parent ' + parent['archive_id'] if parent else 'full'})",
              flush=True)
        with tempfile.TemporaryDirectory(prefix="archive-", dir=work) as scratch:
            job = Path(scratch)
            signature = parent_signature(state, destination, job, parent) if parent else None
            pathname = archive_id + SUFFIX
            package = job / pathname
            next_signature, next_metadata = signature_files(state, {"archive_id": archive_id})
            stream = decoded_tar(source, zstd) if args.tar_zst else tar_stream(source)
            print("Streaming TAR into delivery and signature", flush=True)
            target = generate_stream(stream, parent["tree_id"] if parent else None,
                                     signature, package, next_signature, args.level, reserve)
            tar_info = target["entries"]["original.tar"]
            if args.expected_tar_sha512 and args.expected_tar_sha512.lower() != tar_info["sha512"]:
                raise ValueError("source TAR SHA512 differs from the expected digest")
            subprocess.run([zstd, "-q", "-t", "--", str(package)], check=True)
            record = {
                "schema": 1,
                "game": game,
                "version": version,
                "created_utc": timestamp(),
                "archive_id": archive_id,
                "parent_id": parent["archive_id"] if parent else None,
                "parent_tree_id": parent["tree_id"] if parent else None,
                "tree_id": target["id"],
                "tar": {key: tar_info[key] for key in ("bytes", "sha512")},
                "package": pathname,
                "delivery": hash_file(package),
                "signature": hash_file(next_signature),
                "signature_metadata": hash_file(next_metadata),
                "block_bytes": BLOCK,
            }
            print("Uploading delivery and signature, then checking destination SHA512", flush=True)
            receipt = commit_archive(package, destination, record, state)
            write_json(receipt_path(state, archive_id), record)
        return receipt


def resolve_paths(args):
    if args.destination is not None:
        args.source = Path(args.source)
        args.state_dir = args.state_dir or DEFAULT_STATE
        args.work_dir = args.work_dir or DEFAULT_WORK
        return

    if args.game is not None:
        raise ValueError("provide the game name as the first argument in config mode")
    args.game = component(args.source)
    config_path = args.config.resolve()
    config = read_json(config_path)
    if not isinstance(config, dict) or not isinstance(config.get("games"), dict):
        raise ValueError(f"expected a games object in {config_path}")
    game = config["games"].get(args.game)
    if not isinstance(game, dict):
        raise ValueError(f"game {args.game!r} is missing from {config_path}")

    def config_path_value(key, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"set {key} for {args.game!r} in {config_path}")
        return config_path.parent / value

    args.source = config_path_value("source", game.get("source"))
    args.destination = config_path_value("destination", game.get("destination"))
    if args.state_dir is None:
        args.state_dir = config_path_value(
            "state_dir", game.get("state_dir", config.get("state_dir", str(DEFAULT_STATE))))
    if args.work_dir is None:
        args.work_dir = config_path_value(
            "work_dir", game.get("work_dir", config.get("work_dir", str(DEFAULT_WORK))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", metavar="GAME_OR_SOURCE", help="configured game name or source directory")
    parser.add_argument("version")
    parser.add_argument("destination", type=Path, nargs="?", help="explicit directory for archives and receipts")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("games.json"))
    parser.add_argument("--game", help="stable game name; defaults to the source directory name")
    parser.add_argument("--tar-zst", action="store_true", help="stream an existing tar.zst as the source")
    parser.add_argument("--expected-tar-sha512", help="require this exact SHA512 of the TAR stream")
    parser.add_argument("--require-full", action="store_true", help="fail if a parent already exists")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--parent-id", help="choose an explicit parent when the catalog branches")
    parser.add_argument("--reserve-gib", type=int, default=60)
    parser.add_argument("--level", type=int, default=6)
    parser.add_argument("--zstd", default="zstd")
    args = parser.parse_args()
    if args.reserve_gib < 0:
        parser.error("--reserve-gib must be nonnegative")
    try:
        resolve_paths(args)
        receipt = archive(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps({"receipt": str(receipt)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
