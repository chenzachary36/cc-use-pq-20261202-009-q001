"""供记者站文件入口使用的局部存储与签收。"""

import time

from .. import packet
from ..format import number
from . import shelf


class Edge:
    def __init__(self, store, config, clock=time.time):
        self.store, self.config, self.clock = store, config, clock
        self.code, self.epoch, self.key = packet.credential(config)

    def at(self):
        return number(int(self.clock()), "记者站时刻")

    def request(self, limit=packet.MAX_BATCH):
        return packet.poll(self.code, self.epoch, self.key, self.at(), number(limit, "批量", 1, packet.MAX_BATCH))

    def apply(self, raw):
        with self.store.transaction(True) as db:
            return shelf.apply(db, self.at(), self.config, raw)

    def status(self):
        with self.store.transaction() as db:
            shelf.check_config(db, self.config)
            return shelf.status(db, self.at())

    def diagnose(self, raw):
        from . import health
        with self.store.transaction() as db:
            return health.report(db, self.at(), self.config, raw)

    def list(self, raw):
        with self.store.transaction() as db:
            return shelf.listing(db, self.at(), self.config, raw)

    def read(self, raw):
        with self.store.transaction() as db:
            return shelf.view(db, self.at(), self.config, raw)

    def check(self):
        from . import verify
        with self.store.transaction() as db:
            return verify.inspect(db, self.config)

    def resume_ack(self, checksum):
        from ..format import digest, hidden, parse
        with self.store.transaction() as db:
            shelf.check_config(db, self.config)
            saved = db.execute("SELECT result FROM packet_receipts WHERE checksum=?", (digest(checksum),)).fetchone()
            if saved is None:
                hidden()
            return parse(saved["result"])

    def unsent_ack(self):
        from ..format import parse
        with self.store.transaction() as db:
            shelf.check_config(db, self.config)
            row = db.execute(
                """SELECT result FROM packet_receipts WHERE reported=0
                   ORDER BY rowid LIMIT 1"""
            ).fetchone()
            return parse(row["result"]) if row else None

    def mark_confirmed(self, checksum):
        from ..format import digest, hidden
        with self.store.transaction(True) as db:
            shelf.check_config(db, self.config)
            row = db.execute("SELECT through FROM packet_receipts WHERE checksum=?", (digest(checksum),)).fetchone()
            if row is None:
                hidden()
            db.execute("UPDATE packet_receipts SET reported=1 WHERE checksum=?", (checksum,))
