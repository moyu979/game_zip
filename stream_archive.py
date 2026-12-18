"""Single-pass TAR delivery with a verified footer and online FastCDC index."""
import contextlib
import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import threading

import zstandard as zstd
from pyfastcdc import FastCDC

from common import encode, hash_file, publish, require_space, tree_id, write_json
from rolling_archive import BLOCK, write_tar, zstd_path

MAGIC = b"GDELTA2\0"
NAME = "original.tar"
U64 = struct.Struct("<Q")
SPAN = struct.Struct("<QQ")


class GuardedOutput:
    def __init__(self, stream, path, reserve):
        self.stream = stream
        self.path = path
        self.reserve = reserve

    def write(self, data):
        require_space(self.path, self.reserve, len(data))
        return self.stream.write(data)

    def flush(self):
        self.stream.flush()


def exact(stream, length):
    data = stream.read(length)
    if len(data) != length:
        raise EOFError(f"expected {length} bytes, received {len(data)}")
    return data


def dbopen(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


@contextlib.contextmanager
def tar_stream(source, excluded=(), include_root=False):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
        failures = []

        def produce():
            try:
                with writer:
                    write_tar(source, writer, excluded, include_root)
            except BaseException as error:
                failures.append(error)

        thread = threading.Thread(target=produce)
        thread.start()
        try:
            yield reader
        finally:
            reader.close()
            thread.join()
        if failures:
            raise failures[0]


@contextlib.contextmanager
def decoded_tar(source, binary):
    before = source.stat()
    with subprocess.Popen([binary, "-q", "-d", "-c", "--", str(source)],
                          stdout=subprocess.PIPE) as process:
        try:
            yield process.stdout
        except BaseException:
            process.kill()
            raise
        if process.wait():
            raise ValueError(f"could not decode source: {source}")
    after = source.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError(f"source changed during decoding: {source}")


def manifest(size, digest):
    entries = {NAME: {"type": "file", "bytes": size, "sha512": digest}}
    return {"id": tree_id(entries), "entries": entries}


def parse_json(reader):
    size = U64.unpack(exact(reader, U64.size))[0]
    if not 0 < size <= 4096:
        raise ValueError("invalid stream metadata length")
    return json.loads(exact(reader, size))


def write_json_record(writer, value):
    data = encode(value)
    writer.write(U64.pack(len(data)) + data)


def generate_stream(input_stream, parent, basis, package, signature, reserve):
    if (parent is None) != (basis is None) or (package is None and basis is not None):
        raise ValueError("invalid parent signature or signature-only request")
    partial = signature.with_suffix(".sqlite.partial")
    with partial.open("xb"):
        pass
    whole = hashlib.sha512()
    size = 0
    with contextlib.ExitStack() as stack:
        source = stack.enter_context(input_stream)
        old_db = stack.enter_context(contextlib.closing(dbopen(basis))) if basis else None
        if old_db:
            old_settings = json.loads(old_db.execute("SELECT value FROM settings").fetchone()[0])
            if (old_settings["id"], old_settings["algo"], old_settings["block"]) != (parent, "fastcdc", BLOCK):
                raise ValueError("parent signature settings do not match the parent archive")
        db = stack.enter_context(contextlib.closing(sqlite3.connect(partial)))
        stack.enter_context(db)
        db.executescript("""
            CREATE TABLE settings (value BLOB NOT NULL);
            CREATE TABLE file (path TEXT PRIMARY KEY, length INTEGER, digest TEXT);
            CREATE INDEX file_digest ON file(digest, length, path);
            CREATE TABLE block (digest BLOB PRIMARY KEY, path TEXT, pos INTEGER, length INTEGER)
                WITHOUT ROWID;
        """)
        writer = None
        if package is not None:
            sink = stack.enter_context(package.open("xb"))
            writer = GuardedOutput(sink, package, reserve)
            writer.write(MAGIC)
            write_json_record(writer, {"parent": parent, "block": BLOCK})
        for chunk in FastCDC(BLOCK).cut_stream(source):
            data = chunk.data
            length = len(data)
            if chunk.offset != size or not length:
                raise ValueError("noncontiguous TAR stream chunks")
            digest = hashlib.sha256(data).digest()
            whole.update(data)
            db.execute("INSERT OR IGNORE INTO block VALUES (?,?,?,?)", (digest, NAME, size, length))
            if writer is not None:
                old = (old_db.execute("SELECT pos,length FROM block WHERE digest=? AND path=?",
                                      (digest, NAME)).fetchone() if old_db else None)
                if old and old[1] == length:
                    writer.write(b"O" + SPAN.pack(*old))
                else:
                    writer.write(b"L" + U64.pack(length))
                    writer.write(data)
            size += length
        result = manifest(size, whole.hexdigest())
        if writer is not None:
            writer.write(b"E")
            write_json_record(writer, {"bytes": size, "sha512": whole.hexdigest(),
                                       "id": result["id"]})
        settings = {"format": 1, "id": result["id"], "algo": "fastcdc", "block": BLOCK}
        db.execute("INSERT INTO file VALUES (?,?,?)", (NAME, size, whole.hexdigest()))
        db.execute("INSERT INTO settings VALUES (?)", (encode(settings),))
    publish(partial, signature)
    write_json(str(signature) + ".json", {**settings, "index": hash_file(signature)})
    return result


def restore_stream(package, parent, output, reserve, reference, trusted_parent, compressed_zstd):
    if compressed_zstd:
        subprocess.run([zstd_path(compressed_zstd), "-q", "-t", "--", str(package)], check=True)
    with contextlib.ExitStack() as stack:
        packed = stack.enter_context(package.open("rb"))
        reader = packed
        if compressed_zstd:
            reader = stack.enter_context(zstd.ZstdDecompressor().stream_reader(
                packed, read_across_frames=True))
        if exact(reader, len(MAGIC)) != MAGIC:
            raise ValueError("unsupported archive format")
        header = parse_json(reader)
        if header["block"] != BLOCK or header["parent"] != (
                trusted_parent["id"] if parent else None):
            raise ValueError("incorrect streaming archive parent or block size")
        output.mkdir()
        sink = stack.enter_context((output / NAME).open("xb"))
        writer = GuardedOutput(sink, output, reserve)
        basis = stack.enter_context((parent / NAME).open("rb")) if parent else None
        limit = reference["tar"]["bytes"]
        size = 0
        whole = hashlib.sha512()
        while (tag := exact(reader, 1)) != b"E":
            if tag == b"O" and basis:
                offset, length = SPAN.unpack(exact(reader, SPAN.size))
                basis.seek(offset)
                source = basis
            elif tag == b"L":
                length = U64.unpack(exact(reader, U64.size))[0]
                source = reader
            else:
                raise ValueError(f"invalid stream operation: {tag!r}")
            if not 0 < length <= min(4 * BLOCK, limit - size):
                raise ValueError("invalid stream block length")
            data = exact(source, length)
            writer.write(data)
            whole.update(data)
            size += length
        footer = parse_json(reader)
        result = manifest(size, whole.hexdigest())
        if (reader.read(1) or footer != {"bytes": size, "sha512": whole.hexdigest(), "id": result["id"]}
                or reference["id"] != result["id"]):
            raise ValueError("stream footer or target SHA512 mismatch")
    if hash_file(output / NAME) != {"bytes": size, "sha512": whole.hexdigest()}:
        raise ValueError("restored TAR readback mismatch")
    return result
