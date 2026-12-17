"""Streaming I/O, path validation and independent input inventories."""
import hashlib
import json
import os
import shutil
import stat
from pathlib import Path, PureWindowsPath


GIB = 1 << 30
IO = 1 << 20
REPARSE = 0x400


def require_space(path, reserve, upcoming=0):
    directory = Path(path)
    while not directory.exists() and directory != directory.parent:
        directory = directory.parent
    free = shutil.disk_usage(directory).free
    if free < reserve + upcoming:
        raise OSError(f"{directory}: {free} free; need {reserve + upcoming} bytes")


def checked(path):
    info = Path(path).lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE:
        raise ValueError(f"link or reparse point: {path}")
    return info


def parts(name):
    segments = name.split("/")
    for segment in segments:
        if (not segment or segment in (".", "..") or segment[-1] in " ."
                or any(c in '<>:"\\|?*' or ord(c) < 32 for c in segment)
                or (os.path.isreserved(segment) if os.name == "nt"
                    else PureWindowsPath(segment).is_reserved())):
            raise ValueError(f"unsafe relative path: {name!r}")
    return segments


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def read_json(path):
    return json.loads(Path(path).read_bytes())


def publish(temp, path):
    # Windows rename fails if the destination already exists. POSIX link has
    # the same no-replacement property on the same volume.
    if os.name == "nt":
        Path(temp).rename(path)
    else:
        os.link(temp, path)
        Path(temp).unlink()


def write_json(path, value):
    path = Path(path)
    temp = Path(str(path) + ".partial")
    with temp.open("xb") as output:
        output.write(encode(value) + b"\n")
    publish(temp, path)


class Meter:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha512()
        self.size = 0

    def read(self, length):
        data = self.stream.read(length)
        self.digest.update(data)
        self.size += len(data)
        return data

    def result(self):
        return {"bytes": self.size, "sha512": self.digest.hexdigest()}


def transfer(src, dst=None, length=None, guard=None):
    while length is None or length:
        data = src.read(IO if length is None else min(IO, length))
        if not data:
            if length:
                raise EOFError(f"expected {length} more bytes")
            break
        if dst is not None:
            if guard:
                guard(len(data))
            dst.write(data)
        if length is not None:
            length -= len(data)


def hash_file(path):
    with Path(path).open("rb") as src:
        meter = Meter(src)
        transfer(meter)
    return meter.result()


def tree_id(entries):
    content = [(name, row["type"], row.get("bytes"), row.get("sha512"))
               for name, row in sorted(entries.items())]
    return hashlib.sha512(encode(content)).hexdigest()
