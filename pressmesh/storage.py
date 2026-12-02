"""中心账本与边缘已保存副本的 SQLite 事务。"""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3

from .format import fail

HUB = 2101
EDGE = 2102

HUB_SCHEMA = """
CREATE TABLE people(code TEXT PRIMARY KEY, role TEXT NOT NULL, secret BLOB NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE desks(
 code TEXT PRIMARY KEY, label TEXT NOT NULL, audience TEXT NOT NULL, material BLOB NOT NULL UNIQUE,
 epoch INTEGER NOT NULL DEFAULT 1, active INTEGER NOT NULL DEFAULT 1, enrolled INTEGER NOT NULL,
 lang TEXT NOT NULL DEFAULT 'zh', alt_langs BLOB NOT NULL DEFAULT '[]'
);
CREATE TABLE secrets(
 desk TEXT NOT NULL REFERENCES desks(code), epoch INTEGER NOT NULL, material BLOB NOT NULL UNIQUE,
 opened INTEGER NOT NULL, closed INTEGER, PRIMARY KEY(desk,epoch)
);
CREATE TABLE sessions(
 code TEXT PRIMARY KEY, title TEXT NOT NULL, owner TEXT NOT NULL REFERENCES people(code),
 state TEXT NOT NULL, created INTEGER NOT NULL, closed INTEGER
);
CREATE TABLE subscriptions(
 desk TEXT NOT NULL REFERENCES desks(code), session TEXT NOT NULL REFERENCES sessions(code),
 starts INTEGER NOT NULL, ends INTEGER NOT NULL, withdrawn INTEGER, PRIMARY KEY(desk,session)
);
CREATE TABLE stories(
 code TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(code), author TEXT NOT NULL REFERENCES people(code),
 revision INTEGER NOT NULL, live INTEGER, state TEXT NOT NULL
);
CREATE TABLE revisions(
 story TEXT NOT NULL REFERENCES stories(code), revision INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
 audiences BLOB NOT NULL, embargo INTEGER NOT NULL, created INTEGER NOT NULL,
 state TEXT NOT NULL, reviewer TEXT REFERENCES people(code), approved INTEGER, reason TEXT,
 PRIMARY KEY(story,revision)
);
CREATE TABLE translations(
 story TEXT NOT NULL REFERENCES stories(code), lang TEXT NOT NULL, revision INTEGER NOT NULL,
 fact_revision INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, audiences BLOB NOT NULL,
 embargo INTEGER NOT NULL, created INTEGER NOT NULL, state TEXT NOT NULL,
 reviewer TEXT REFERENCES people(code), approved INTEGER, reason TEXT,
 PRIMARY KEY(story,lang,revision)
);
CREATE TABLE projection(
 desk TEXT NOT NULL REFERENCES desks(code), story TEXT NOT NULL REFERENCES stories(code), lang TEXT NOT NULL,
 revision INTEGER NOT NULL, fact_revision INTEGER NOT NULL, visible INTEGER NOT NULL,
 status TEXT, alternative INTEGER NOT NULL DEFAULT 0, event INTEGER NOT NULL, until INTEGER,
 PRIMARY KEY(desk,story,lang)
);
CREATE TABLE channels(
 desk TEXT NOT NULL REFERENCES desks(code), epoch INTEGER NOT NULL, tip INTEGER NOT NULL DEFAULT 0, head TEXT NOT NULL,
 ack INTEGER NOT NULL DEFAULT 0, ack_hash TEXT NOT NULL, serial INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(desk,epoch)
);
CREATE TABLE queue(
 desk TEXT NOT NULL, epoch INTEGER NOT NULL, seq INTEGER NOT NULL, digest TEXT NOT NULL,
 event BLOB NOT NULL, PRIMARY KEY(desk,epoch,seq), FOREIGN KEY(desk,epoch) REFERENCES channels(desk,epoch)
);
CREATE TABLE offers(
 desk TEXT NOT NULL, epoch INTEGER NOT NULL, from_seq INTEGER NOT NULL, through INTEGER NOT NULL,
 packet_hash TEXT NOT NULL, payload BLOB NOT NULL, signature TEXT NOT NULL, created INTEGER NOT NULL,
 PRIMARY KEY(desk,epoch,packet_hash), FOREIGN KEY(desk,epoch) REFERENCES channels(desk,epoch)
);
CREATE TABLE acknowledgements(
 desk TEXT NOT NULL, epoch INTEGER NOT NULL, through INTEGER NOT NULL,
 payload BLOB NOT NULL, signature TEXT NOT NULL, accepted INTEGER NOT NULL,
 packet_hash TEXT NOT NULL, ordinal INTEGER PRIMARY KEY, UNIQUE(desk,epoch,packet_hash),
 FOREIGN KEY(desk,epoch) REFERENCES channels(desk,epoch)
);
CREATE INDEX ack_station ON acknowledgements(desk,epoch,through);
CREATE TABLE dispatch_recovery(
 desk TEXT NOT NULL, epoch INTEGER NOT NULL, reference TEXT NOT NULL, request_hash TEXT NOT NULL, packet_hash TEXT NOT NULL,
 PRIMARY KEY(desk,epoch,reference), FOREIGN KEY(desk,epoch,packet_hash) REFERENCES offers(desk,epoch,packet_hash)
);
CREATE TABLE requests(
 actor TEXT NOT NULL, reference TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(actor,reference)
);
CREATE TABLE operations(
 actor TEXT NOT NULL, request TEXT NOT NULL, body_hash TEXT NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(actor,request)
);
CREATE TABLE logs(
 seq INTEGER PRIMARY KEY, at INTEGER NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
 subject TEXT NOT NULL, detail BLOB NOT NULL, previous TEXT NOT NULL, proof TEXT NOT NULL
);
CREATE TRIGGER log_update BEFORE UPDATE ON logs BEGIN SELECT RAISE(ABORT,'locked journal'); END;
CREATE TRIGGER log_delete BEFORE DELETE ON logs BEGIN SELECT RAISE(ABORT,'locked journal'); END;
"""
EDGE_SCHEMA = """
CREATE TABLE endpoint(code TEXT PRIMARY KEY, epoch INTEGER NOT NULL, high INTEGER NOT NULL, head TEXT NOT NULL,
 last_packet TEXT NOT NULL, serial INTEGER NOT NULL, refreshed INTEGER NOT NULL, read_until INTEGER NOT NULL);
CREATE TABLE seen(seq INTEGER PRIMARY KEY, digest TEXT NOT NULL, item BLOB NOT NULL);
CREATE TABLE shelf(
 story TEXT NOT NULL, lang TEXT NOT NULL, session TEXT NOT NULL,
 revision INTEGER NOT NULL, fact INTEGER NOT NULL, event INTEGER NOT NULL,
 title TEXT, body TEXT, released INTEGER, until INTEGER,
 state TEXT NOT NULL, status TEXT, alternative INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(story,lang)
);
CREATE INDEX shelf_session ON shelf(session,story);
CREATE TABLE packet_receipts(
 checksum TEXT PRIMARY KEY, through INTEGER NOT NULL, packet_at INTEGER NOT NULL, result BLOB NOT NULL, dispatched BLOB NOT NULL, reported INTEGER NOT NULL DEFAULT 0
);
"""


class Store:
    def __init__(self, path, version):
        self.path, self.version = Path(path).absolute(), version

    def connect(self):
        if self.path.is_symlink():
            fail("database", "拒绝数据库符号链接")
        db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        return db

    def initialise(self):
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if self.path.is_symlink() or not self.path.is_file():
                fail("database", "只接受普通数据库文件")
        else:
            os.close(fd)
        with self.transaction(True, initial=True) as db:
            revision = db.execute("PRAGMA user_version").fetchone()[0]
            if revision == self.version:
                return
            if revision:
                fail("schema", "数据库用途不相符")
            schema = HUB_SCHEMA if self.version == HUB else EDGE_SCHEMA
            statement = ""
            for line in schema.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            if statement.strip():
                raise RuntimeError("数据库结构未结束")
            db.execute(f"PRAGMA user_version={self.version}")

    @contextmanager
    def transaction(self, write=False, *, initial=False):
        db = self.connect()
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != self.version and not initial:
                fail("schema", "数据库用途不符或未初始化")
            if not write:
                db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", 0) & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                fail("busy", "账本暂忙，请重试同一办理")
            raise
        finally:
            db.close()


@contextmanager
def unit(db):
    db.execute("SAVEPOINT operation")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK TO operation")
        raise
    finally:
        db.execute("RELEASE operation")
