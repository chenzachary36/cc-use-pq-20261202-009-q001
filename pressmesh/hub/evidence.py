"""按特定记者站和业务事件出具中心实收证明。"""

from ..format import MAX_SEQ, digest, fail, fields, hash_of, hidden, ident, match, number, parse, sign
from . import registry

MAX_RANGE = 100


def history(db, desk, epoch, code, limit, after):
    rows = db.execute(
        "SELECT * FROM queue WHERE desk=? AND epoch=? AND seq>? ORDER BY seq", (desk, epoch, after),
    )
    result = []
    for row in rows:
        item = parse(row["event"])["item"]
        if item["story"] == code:
            result.append(row)
            if len(result) == limit + 1:
                break
    return result


def first_confirmation(db, desk, epoch, number, content):
    rows = db.execute(
        """SELECT a.through,a.accepted,a.payload,a.signature,o.payload AS batch,o.packet_hash
           FROM acknowledgements a JOIN offers o
           ON a.desk=o.desk AND a.epoch=o.epoch AND a.packet_hash=o.packet_hash
           WHERE a.desk=? AND a.epoch=? AND a.through>=? AND o.from_seq<? AND o.through>=? ORDER BY a.ordinal""",
        (desk, epoch, number, number, number),
    )
    for row in rows:
        ack = parse(row["payload"])
        if number <= ack["applied_from"]:
            continue
        sent = parse(row["batch"])
        frame = sent["frames"][number - sent["from_seq"] - 1]
        if (frame["item"] is not None) != content:
            continue
        return {"packet": ack["packet"], "through": row["through"], "accepted": row["accepted"],
                "edge_at": ack["at"], "ack_digest": hash_of({"value": ack, "proof": row["signature"]})}
    return None


def item_status(db, desk, epoch, row):
    original = parse(row["event"])["item"]
    lang = original.get("lang", "zh")
    fact = original.get("fact", original["revision"])
    visible = first_confirmation(db, desk, epoch, row["seq"], True)
    masked = first_confirmation(db, desk, epoch, row["seq"], False)
    return {"sequence": row["seq"], "story": original["story"], "kind": original["kind"],
            "language": lang, "revision": original["revision"], "fact_revision": fact,
            "status": original.get("status"), "alternative": original.get("alternative", False),
            "hash": row["digest"], "confirmed_payload": visible, "confirmed_mask": masked}


def progress(db, actor, at, raw, audit):
    registry.require(actor, "reviewer", "auditor")
    fields(raw, ("desk", "story"), ("epoch", "after", "limit"))
    node = registry.desk(db, raw["desk"])
    code = ident(raw["story"])
    if not node:
        hidden()
    epoch = number(raw.get("epoch", node["epoch"]), "代次", 1)
    state = registry.channel(db, node["code"], epoch)
    if not state:
        hidden()
    after = number(raw.get("after", 0), "起点", 0, MAX_SEQ)
    size = number(raw.get("limit", 25), "页长", 1, 50)
    rows = history(db, node["code"], epoch, code, size, after)
    return {"desk": node["code"], "epoch": epoch, "story": code, "items": [
        item_status(db, node["code"], epoch, row) for row in rows[:size]
    ], "next": rows[size - 1]["seq"] if len(rows) > size else None}


def material(db, node, epoch, start, end, cutoff):
    rows = db.execute(
        "SELECT * FROM acknowledgements WHERE desk=? AND epoch=? AND ordinal>? AND ordinal<=? ORDER BY ordinal LIMIT ?",
        (node, epoch, start, end, MAX_RANGE + 1),
    ).fetchall()
    if len(rows) > MAX_RANGE:
        fail("proof_range", "确认记录过多，请缩小范围")
    return [summary(row) for row in rows if row["accepted"] <= cutoff]


def summary(row):
    payload = parse(row["payload"])
    return {"ordinal": row["ordinal"], "through": row["through"], "accepted": row["accepted"], "edge_at": payload["at"],
            "packet": payload["packet"], "head": payload["head"],
            "ack": hash_of({"value": payload, "proof": row["signature"]})}


def export(db, actor, at, raw, audit):
    registry.require(actor, "auditor")
    fields(raw, ("desk",), ("epoch", "after", "through"))
    node = registry.desk(db, raw["desk"])
    if not node:
        hidden()
    epoch = number(raw.get("epoch", node["epoch"]), "代次", 1)
    channel = registry.channel(db, node["code"], epoch)
    if not channel:
        hidden()
    tail = db.execute("SELECT COALESCE(max(ordinal),0) FROM acknowledgements WHERE desk=? AND epoch=?",
                      (node["code"], epoch)).fetchone()[0]
    start = number(raw.get("after", 0), "起点", 0, tail)
    end = number(raw.get("through", tail), "确认水位", start, tail)
    scope = {"format": 1, "desk": node["code"], "epoch": epoch, "after": start,
             "through": end, "at": at, "receipts": material(db, node["code"], epoch, start, end, at)}
    return {"scope": scope, "proof": sign(audit.key, "delivery-report", scope)}


def verify(db, key, raw):
    fields(raw, ("scope", "proof"))
    scope = fields(raw["scope"], ("format", "desk", "epoch", "after", "through", "at", "receipts"))
    if not match(sign(key, "delivery-report", scope), raw["proof"]):
        return {"valid": False, "reason": "signature"}
    selected = registry.channel(db, scope["desk"], scope["epoch"])
    maximum = db.execute("SELECT COALESCE(max(ordinal),0) FROM acknowledgements WHERE desk=? AND epoch=?",
                         (scope["desk"], scope["epoch"])).fetchone()[0]
    if selected is None or maximum < scope["through"]:
        return {"valid": False, "reason": "scope"}
    values = material(db, scope["desk"], scope["epoch"], scope["after"], scope["through"], scope["at"])
    if values != scope["receipts"]:
        return {"valid": False, "reason": "receipts"}
    return {"valid": True, "desk": scope["desk"], "epoch": scope["epoch"], "count": len(values)}
