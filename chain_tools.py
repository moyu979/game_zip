"""Staging and validation shared by archive chain transformations."""
import tempfile
from pathlib import Path
from types import SimpleNamespace

from common import checked, write_json
from restore_game import restore_chain
from rolling_archive import commit_archive, receipt_path, valid_signature


def restore_options(receipt, search_dirs, work, args, output=None):
    return SimpleNamespace(archive=receipt, search_dir=search_dirs, work_dir=work,
                           reserve_gib=args.reserve_gib, zstd=args.zstd, output=output)


def stage_directory(path):
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"destination must be a new directory: {path}")
    destination = path.resolve()
    if not destination.parent.is_dir():
        raise NotADirectoryError(destination.parent)
    checked(destination.parent)
    stage = Path(tempfile.mkdtemp(prefix=destination.name + ".partial-", dir=destination.parent))
    print(f"Staging archive chain in {stage}", flush=True)
    return destination, stage


def copy_archives(items, stage):
    missing = []
    for record, package in items:
        print(f"Copying {record['archive_id']}", flush=True)
        backup = (package.parent if "signature_metadata" in record and
                  valid_signature(package.parent, record) else None)
        if backup is None:
            missing.append(record["archive_id"])
        commit_archive(package, stage, record, backup)
    return missing


def verify_and_publish(stage, destination, tip, work, args, result, report):
    archived = receipt_path(stage, tip["archive_id"])
    verified = restore_chain(restore_options(archived, [], work, args))
    if not verified["verified"] or any(verified[key] != value for key, value in tip["tar"].items()):
        raise ValueError("staged chain did not reproduce the original tip TAR")
    result.update(verified=True, tip=tip["archive_id"], destination=str(destination),
                  receipt=str(receipt_path(destination, tip["archive_id"])), tar=tip["tar"])
    write_json(stage / report, result)
    if stage.resolve().parent != destination.parent or destination.exists():
        raise ValueError("destination changed before publication")
    stage.rename(destination)
    return result
