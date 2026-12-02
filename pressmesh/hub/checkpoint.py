"""从中心账本抽取完整的受保护检查点。"""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
import time

from .. import files
from ..format import fail, fields, match, sign
from ..storage import HUB
from . import reconcile


def identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def file_info(path):
    with files.opened(path) as reader:
        start = os.fstat(reader.fileno())
        digest = hashlib.file_digest(reader, "sha256").hexdigest()
        end = os.fstat(reader.fileno())
    if identity(start) != identity(end):
        fail("copy_changed", "副本核对期间内容变化")
    return start, digest


def read(path, journal):
    target = Path(path).absolute()
    outside, digest = file_info(target)
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA user_version").fetchone()[0] != HUB:
            fail("schema", "不是受支持的中心账本副本")
        result = reconcile.inspect(db, journal)
    if identity(outside) != identity(target.stat(follow_symlinks=False)):
        fail("copy_changed", "审计副本已被替换")
    return result | {"digest": digest, "size": outside.st_size}


def copy_db(source, path):
    boundary = time.monotonic() + 25

    def progress(status, remaining, total):
        if time.monotonic() > boundary:
            fail("copy_busy", "未在允许时限中取得独立快照")

    with closing(sqlite3.connect(path)) as target:
        source.backup(target, pages=128, progress=progress, sleep=0.04)
        if target.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            fail("copy_storage", "不能保存为独立的单文件快照")


def seal(result, journal):
    if not result["ok"]:
        fail("copy_integrity", "副本没有通过中心账本核查")
    frozen = {"format": 1, "digest": result["digest"], "size": result["size"],
              "journal_head": result["history"]["head"], "events": result["history"]["count"]}
    return {"checkpoint": frozen, "signature": sign(journal.key, "checkpoint", frozen)}


def create(hub, path):
    destination = files.reserve(path)
    with NamedTemporaryFile(dir=destination.parent, prefix=".press-backup-", delete=False) as staging:
        temporary = Path(staging.name)
    try:
        with closing(hub.store.connect()) as source:
            copy_db(source, temporary)
        frozen = seal(read(temporary, hub.journal), hub.journal)
        with temporary.open("rb") as file:
            os.fsync(file.fileno())
        files.finalise(temporary, destination)
        return frozen
    finally:
        temporary.unlink(missing_ok=True)


def verify(hub, path, raw):
    fields(raw, ("checkpoint", "signature"))
    expected = raw["checkpoint"]
    if not isinstance(expected, dict) or not match(sign(hub.journal.key, "checkpoint", expected), raw["signature"]):
        return {"valid": False, "reason": "signature"}
    state = read(path, hub.journal)
    if not state["ok"]:
        return {"valid": False, "reason": "integrity", "findings": state["findings"]}
    if seal(state, hub.journal)["checkpoint"] != expected:
        return {"valid": False, "reason": "changed"}
    return {"valid": True, "checkpoint": expected, "counts": state["counts"]}
