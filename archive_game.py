"""Create a full or rolling FastCDC archive from a game directory."""
import argparse
import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from rolling_archive import (BLOCK, DEFAULT_STATE, DEFAULT_WORK, SUFFIX,
                             catalog, choose_parent, commit_archive, component,
                             locks, parent_signature, read_receipt, receipt_path, signature_files, timestamp,
                             zstd_path)
from common import GIB, checked, hash_file, read_json, write_json
from stream_archive import decoded_tar, generate_stream, tar_stream


@dataclass(frozen=True)
class ArchiveJob:
    source: Path
    destination: Path
    state_dir: Path
    work_dir: Path
    game: str
    version: str
    reserve_gib: int
    zstd: str
    tar_zst: bool = False
    expected_tar_sha512: str | None = None
    parent_id: str | None = None
    require_full: bool = False
    exclude_top_level: tuple[str, ...] = ()
    launcher_snapshot: bool = False
    raw_tar: bool = False


def archive(args, launcher=None):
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
    zstd = zstd_path(args.zstd) if args.tar_zst else None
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
            if args.raw_tar:
                stream = source.open("rb")
            elif args.tar_zst:
                stream = decoded_tar(source, zstd)
            else:
                stream = tar_stream(source, args.exclude_top_level, args.launcher_snapshot)
            print("Streaming TAR into delivery and signature", flush=True)
            target = generate_stream(stream, parent["tree_id"] if parent else None,
                                     signature, package, next_signature, reserve)
            tar_info = target["entries"]["original.tar"]
            if args.expected_tar_sha512 and args.expected_tar_sha512.lower() != tar_info["sha512"]:
                raise ValueError("source TAR SHA512 differs from the expected digest")
            if args.launcher_snapshot and parent and target["id"] == parent["tree_id"]:
                next_signature.unlink()
                next_metadata.unlink()
                print(f"Launcher unchanged, reusing {parent['archive_id']}", flush=True)
                return receipt_path(entries[parent["archive_id"]][1].parent, parent["archive_id"])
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
            if launcher is not None:
                record["launcher"] = launcher
            print("Uploading delivery and signature, then checking destination SHA512", flush=True)
            receipt = commit_archive(package, destination, record, state)
            write_json(receipt_path(state, archive_id), record)
        return receipt


def plan_jobs(args):
    if args.destination is not None:
        source = Path(args.source)
        game = ArchiveJob(source, args.destination, args.state_dir or DEFAULT_STATE,
                          args.work_dir or DEFAULT_WORK, args.game or source.name,
                          args.version, args.reserve_gib, args.zstd, args.tar_zst,
                          args.expected_tar_sha512, args.parent_id, args.require_full,
                          raw_tar=args.tar)
        return game, None

    if args.game is not None:
        raise ValueError("provide the game name as the first argument in config mode")
    name = component(args.source)
    config_path = args.config.resolve()
    config = read_json(config_path)
    if not isinstance(config, dict) or not isinstance(config.get("games"), dict):
        raise ValueError(f"expected a games object in {config_path}")
    game = config["games"].get(name)
    if not isinstance(game, dict):
        raise ValueError(f"game {name!r} is missing from {config_path}")

    def config_path_value(key, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"set {key} in {config_path}")
        return config_path.parent / value

    def job_for(entry, title, version, **options):
        state = args.state_dir or config_path_value(
            "state_dir", entry.get("state_dir", config.get("state_dir", str(DEFAULT_STATE))))
        work = args.work_dir or config_path_value(
            "work_dir", entry.get("work_dir", config.get("work_dir", str(DEFAULT_WORK))))
        return ArchiveJob(config_path_value(f"{title}.source", entry.get("source")),
                          config_path_value(f"{title}.destination", entry.get("destination")),
                          state, work, title, version, args.reserve_gib, args.zstd, **options)

    game_job = job_for(game, name, args.version, tar_zst=args.tar_zst,
                       expected_tar_sha512=args.expected_tar_sha512, parent_id=args.parent_id,
                       require_full=args.require_full, raw_tar=args.tar)
    launcher_name = game.get("launcher")
    if launcher_name is None:
        return game_job, None
    if not isinstance(launcher_name, str) or not isinstance(config.get("launchers"), dict):
        raise ValueError(f"invalid launcher configuration for {name}")
    entry = config["launchers"].get(component(launcher_name))
    if not isinstance(entry, dict):
        raise ValueError(f"launcher {launcher_name!r} is missing from {config_path}")
    excluded = entry.get("exclude_top_level", [])
    if not isinstance(excluded, list) or any(not isinstance(path, str) for path in excluded):
        raise ValueError(f"invalid exclude_top_level for {launcher_name}")
    launcher = job_for(entry, launcher_name, "snapshot",
                       exclude_top_level=tuple(component(path) for path in excluded),
                       launcher_snapshot=True)
    if launcher.destination.resolve() == game_job.destination.resolve():
        raise ValueError("game and launcher must use different archive directories")
    if game_job.source.resolve().is_relative_to(launcher.source.resolve()):
        relative = game_job.source.resolve().relative_to(launcher.source.resolve())
        if not relative.parts or relative.parts[0].casefold() not in {part.casefold() for part in excluded}:
            raise ValueError("exclude the game directory from its launcher archive")
    return game_job, launcher


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", metavar="GAME_OR_SOURCE", help="configured game name or source directory")
    parser.add_argument("version")
    parser.add_argument("destination", type=Path, nargs="?", help="explicit directory for archives and receipts")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("games.json"))
    parser.add_argument("--game", help="stable game name; defaults to the source directory name")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--tar-zst", action="store_true", help="stream an existing tar.zst as the source")
    sources.add_argument("--tar", action="store_true", help="stream an existing TAR as the source")
    parser.add_argument("--expected-tar-sha512", help="require this exact SHA512 of the TAR stream")
    parser.add_argument("--require-full", action="store_true", help="fail if a parent already exists")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--parent-id", help="choose an explicit parent when the catalog branches")
    parser.add_argument("--reserve-gib", type=int, default=60)
    parser.add_argument("--zstd", default="zstd")
    args = parser.parse_args()
    if args.reserve_gib < 0:
        parser.error("--reserve-gib must be nonnegative")
    try:
        game, launcher = plan_jobs(args)
        launcher_record = None
        if launcher is not None:
            launcher_record = read_receipt(archive(launcher))
            launcher_record = {key: launcher_record[key] for key in ("game", "archive_id", "tree_id")}
        receipt = archive(game, launcher_record)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    result = {"receipt": str(receipt)}
    if launcher_record:
        result["launcher"] = launcher_record
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
