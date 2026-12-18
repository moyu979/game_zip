"""Catalog and storage helpers for the rolling L1 command-line tools."""
import contextlib
import datetime as dt
import os
import shutil
import stat
import sys
import tarfile
import uuid
from pathlib import Path

DEPS = Path(__file__).resolve().parent / ".deps"
if DEPS.is_dir():
    sys.path.insert(0, str(DEPS))

from common import (Meter, checked, hash_file, parts, publish, read_json,
                    require_space, transfer, write_json)

BLOCK = 256 * 1024
SUFFIX = ".gdelta"
COMPRESSED_SUFFIX = ".gdelta.zst"
PACKAGE_SUFFIXES = (COMPRESSED_SUFFIX, SUFFIX)
RECEIPT = ".gdelta.commit.json"
DEFAULT_STATE = Path(r"D:\GameDelta\state\rolling")
DEFAULT_WORK = Path(r"C:\GameDelta\rolling")


def component(value):
    if parts(value) != [value]:
        raise ValueError(f"expected a single path component: {value}")
    return value


def timestamp():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def sorted_members(root, excluded=frozenset(), *, casefold_order=False):
    casing = set()
    for path in sorted(root.iterdir(), key=lambda item: item.name.casefold() if casefold_order else item.name):
        if path.name.casefold() in excluded:
            continue
        component(path.name)
        if path.name.casefold() in casing:
            raise ValueError(f"case collision: {path}")
        casing.add(path.name.casefold())
        info = checked(path)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError(f"unsupported source member: {path}")
        yield path
        if stat.S_ISDIR(info.st_mode):
            yield from sorted_members(path, casefold_order=casefold_order)


def write_tar(game, file, excluded=(), include_root=False):
    checked(game)
    if not game.is_dir():
        raise NotADirectoryError(game)
    with tarfile.open(
            fileobj=file, mode="w|", bufsize=1024 * 1024,
            format=tarfile.PAX_FORMAT, dereference=True) as tar:
        if include_root:
            tar.add(game, arcname=component(game.name), recursive=False)
        names = frozenset(component(name).casefold() for name in excluded)
        for path in sorted_members(game, names, casefold_order=include_root):
            before = checked(path)
            relative = path.relative_to(game)
            if include_root:
                relative = Path(game.name) / relative
            tar.add(path, arcname=relative.as_posix(), recursive=False)
            after = checked(path)
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                    after.st_size, after.st_mtime_ns, after.st_ino):
                raise ValueError(f"source member changed during TAR creation: {path}")


def receipt_path(root, archive_id):
    return root / (component(archive_id) + RECEIPT)


def read_receipt(path):
    checked(path)
    record = read_json(path)
    archive_id = component(record["archive_id"])
    if (record["schema"] != 1 or path.name != archive_id + RECEIPT
            or record["package"] not in tuple(archive_id + suffix for suffix in PACKAGE_SUFFIXES)):
        raise ValueError(f"invalid rolling archive receipt: {path}")
    component(record["game"])
    if record["parent_id"] is not None:
        component(record["parent_id"])
    return record


def catalog(roots, game, require_package=False):
    entries = {}
    for root in dict.fromkeys(roots):
        if not root.is_dir():
            raise NotADirectoryError(root)
        for path in sorted(root.glob("*" + RECEIPT)):
            if not path.name.casefold().startswith(game.casefold() + "_"):
                continue
            record = read_receipt(path)
            if record["game"].casefold() != game.casefold():
                continue
            key = record["archive_id"]
            package = root / record["package"]
            if require_package and not package.is_file():
                continue
            if key in entries and entries[key][0] != record:
                previous = entries[key][0]
                same_archive = (previous.keys() == record.keys() and
                                all(previous[field] == record[field] for field in record
                                    if field not in {"package", "delivery"}))
                if not same_archive or previous["package"] == record["package"]:
                    raise ValueError(f"conflicting receipt for {key}")
            entries.setdefault(key, (record, package))
    return entries


def choose_parent(entries, requested):
    if requested:
        if requested not in entries:
            raise ValueError(f"parent receipt unavailable: {requested}")
        return entries[requested][0]
    if not entries:
        return None
    used = {record["parent_id"] for record, _ in entries.values()}
    heads = sorted(entries.keys() - used)
    if len(heads) != 1:
        raise ValueError(f"expected one archive head; use --parent-id to select from {heads}")
    return entries[heads[0]][0]


def chain(entries, target):
    seen = set()
    result = []
    while target:
        if target in seen:
            raise ValueError(f"cycle in archive chain: {target}")
        if target not in entries:
            raise FileNotFoundError(f"missing archive in chain: {target}; add its --search-dir")
        seen.add(target)
        record, path = entries[target]
        result.append((record, path))
        target = record["parent_id"]
    previous = None
    for record, path in reversed(result):
        if record["parent_tree_id"] != previous:
            raise ValueError(f"parent identity mismatch: {path.name}")
        previous = record["tree_id"]
    return list(reversed(result))


def copy_checked(source, target, expected, reserve):
    checked(source)
    require_space(target, reserve, expected["bytes"])
    with source.open("rb") as file, target.open("xb") as output:
        reader = Meter(file)
        transfer(reader, output, guard=lambda size: require_space(target, reserve, size))
        output.flush()
        os.fsync(output.fileno())
    if reader.result() != expected:
        raise ValueError(f"copy source checksum mismatch: {source}")


def signature_files(base, record):
    signature = base / (component(record["archive_id"]) + ".sqlite")
    return signature, signature.with_suffix(".sqlite.json")


def valid_signature(base, record):
    signature, metadata = signature_files(base, record)
    if not signature.is_file() or not metadata.is_file():
        return False
    if hash_file(signature) != record["signature"]:
        return False
    expected = record.get("signature_metadata")
    return expected is None or hash_file(metadata) == expected


def parent_signature(state, destination, scratch, record):
    if valid_signature(state, record):
        return signature_files(state, record)[0]
    if "signature_metadata" not in record or not valid_signature(destination, record):
        raise ValueError(f"no valid signature for parent: {record['archive_id']}")
    sources = signature_files(destination, record)
    targets = signature_files(scratch, record)
    for source, target, key in zip(sources, targets, ("signature", "signature_metadata")):
        copy_checked(source, target, record[key], 0)
    print(f"Using verified signature backup: {sources[0]}", flush=True)
    return targets[0]


def commit_archive(local, destination, record, state):
    final = destination / record["package"]
    receipt = receipt_path(destination, record["archive_id"])
    backups = signature_files(destination, record)
    if any(path.exists() for path in (final, receipt, *backups)):
        raise FileExistsError(f"archive name already in use: {final}")
    items = [(local, final, "delivery")]
    if state is not None:
        items.extend(zip(signature_files(state, record), backups, ("signature", "signature_metadata")))
    staged = []
    for source, target, key in items:
        partial = target.with_name(f"{target.name}.{uuid.uuid4().hex}.partial")
        copy_checked(source, partial, record[key], 0)
        if hash_file(partial) != record[key]:
            raise ValueError(f"destination readback checksum mismatch: {partial}")
        staged.append((partial, target))
    for partial, target in staged:
        publish(partial, target)
    write_json(receipt, record)
    return receipt


@contextlib.contextmanager
def archive_lock(path):
    import msvcrt

    with path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def zstd_path(binary):
    path = shutil.which(str(binary))
    if not path:
        raise FileNotFoundError(f"zstd executable unavailable: {binary}")
    return path


@contextlib.contextmanager
def locks(state, destination, game):
    # Same lock order lets independent games run without a shared global lock.
    with archive_lock(state / "archive.lock"), archive_lock(destination / (game + ".archive.lock")):
        yield
