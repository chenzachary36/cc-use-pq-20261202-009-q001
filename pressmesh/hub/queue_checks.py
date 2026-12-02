"""检查每次中心投影与待发信封对同一流的事实约束。"""

from ..format import hash_of, parse
from . import editorial


def issue(code, reason, epoch, sequence):
    return {"kind": "distribution", "record": code, "reason": reason, "epoch": epoch, "sequence": sequence}


def reviews(db):
    entries = db.execute(
        """SELECT q.*,d.audience FROM queue q JOIN desks d ON q.desk=d.code
           JOIN secrets s0 ON s0.desk=q.desk AND s0.epoch=q.epoch
           ORDER BY q.desk,q.epoch,q.seq"""
    )
    for row in entries:
        entire = parse(row["event"])
        payload = entire["item"]
        if payload["kind"] != "show":
            continue
        story = db.execute("SELECT session FROM stories WHERE code=?", (payload["story"],)).fetchone()
        source = editorial.revision(db, payload["story"], payload["revision"])
        if (not source or source["state"] != "approved" or row["audience"] not in parse(source["audiences"])
                or not story or story["session"] != payload["session"] or
                (source["title"], source["body"], source["embargo"]) != (payload["title"], payload["body"], payload["released"])):
            yield issue(row["desk"], "source_revision", row["epoch"], row["seq"])


def translations(db):
    entries = db.execute(
        """SELECT q.*,d.audience FROM queue q JOIN desks d ON q.desk=d.code
           JOIN secrets s0 ON s0.desk=q.desk AND s0.epoch=q.epoch
           ORDER BY q.desk,q.epoch,q.seq"""
    )
    for row in entries:
        payload = parse(row["event"])["item"]
        kind = payload["kind"]
        if kind == "translation":
            target = db.execute(
                "SELECT * FROM translations WHERE story=? AND lang=? AND revision=?",
                (payload["story"], payload["lang"], payload["revision"]),
            ).fetchone()
            fact = editorial.revision(db, payload["story"], payload["fact"])
            if (not target or target["state"] != "approved" or fact is None or fact["state"] != "approved"
                    or row["audience"] not in parse(target["audiences"])
                    or (target["title"], target["body"], target["embargo"], target["fact_revision"])
                    != (payload["title"], payload["body"], payload["released"], payload["fact"])):
                yield issue(row["desk"], "translation_source", row["epoch"], row["seq"])
            if payload.get("alternative") and not payload.get("alt_of"):
                yield issue(row["desk"], "alternative_marker", row["epoch"], row["seq"])
        elif kind == "notice":
            fact = editorial.revision(db, payload["story"], payload["fact"])
            if fact is None or fact["state"] != "approved":
                yield issue(row["desk"], "notice_fact", row["epoch"], row["seq"])
        elif kind == "hide-lang":
            # revision 为 0 表示该语种只有过待译提示、从未上架译稿；否则应能对应译稿版本。
            if payload["revision"] > 0:
                target = db.execute(
                    "SELECT 1 FROM translations WHERE story=? AND lang=? AND revision=?",
                    (payload["story"], payload["lang"], payload["revision"]),
                ).fetchone()
                if target is None:
                    yield issue(row["desk"], "hide_lang_unknown", row["epoch"], row["seq"])


def offers(db):
    records = db.execute("SELECT * FROM offers ORDER BY desk,epoch,from_seq")
    for row in records:
        value = parse(row["payload"])
        for frame in value["frames"]:
            number = frame["link"]["sequence"]
            original = db.execute("SELECT digest,event FROM queue WHERE desk=? AND epoch=? AND seq=?",
                                  (row["desk"], row["epoch"], number)).fetchone()
            if original is None or hash_of(frame["link"]) != original["digest"]:
                yield issue(row["desk"], "offer_chain", row["epoch"], number)
            elif frame["item"] is not None and parse(original["event"])["item"] != frame["item"]:
                yield issue(row["desk"], "offer_content", row["epoch"], number)


def request_bindings(db):
    rows = db.execute(
        """SELECT o.desk,o.epoch,o.through,count(r.reference) AS total FROM offers o
           LEFT JOIN dispatch_recovery r ON o.desk=r.desk AND o.epoch=r.epoch AND o.packet_hash=r.packet_hash
           GROUP BY o.desk,o.epoch,o.packet_hash ORDER BY o.desk,o.epoch,o.through"""
    )
    for row in rows:
        if row["total"] != 1:
            yield issue(row["desk"], "recovery_binding", row["epoch"], row["through"])
