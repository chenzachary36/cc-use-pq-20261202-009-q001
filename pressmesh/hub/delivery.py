"""制作可重试的中继批次，核对终端提交的持久确认。"""

from .. import packet
from ..format import ZERO, canonical, fail, fields, hash_of, hidden, ident, number, parse
from . import distribution, registry


def endpoint(db, raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("value"), dict):
        fail("fields", "需要带签章的记者站信封")
    node = registry.desk(db, raw["value"].get("desk"))
    if not node or not node["active"]:
        hidden()
    return node


def source(db, code, epoch, seq):
    return db.execute("SELECT * FROM queue WHERE desk=? AND epoch=? AND seq=?", (code, epoch, seq)).fetchone()


def get_offer(db, node, checksum):
    return db.execute("SELECT * FROM offers WHERE desk=? AND epoch=? AND packet_hash=?",
                      (node["code"], node["epoch"], checksum)).fetchone()


def export(db, at, raw, audit):
    node = endpoint(db, raw)
    request = packet.poll_value(node["material"], raw, at)
    if request["epoch"] != node["epoch"]:
        fail("epoch", "请使用最新记者站配置")
    code, epoch = node["code"], node["epoch"]
    distribution.advance(db, at, audit, desk=code)
    retry = db.execute(
        "SELECT * FROM dispatch_recovery WHERE desk=? AND epoch=? AND reference=?",
        (code, epoch, request["reference"]),
    ).fetchone()
    if retry:
        return recover(db, node, at, raw, retry)
    flow = registry.channel(db, code, epoch)
    rows = db.execute(
        "SELECT * FROM queue WHERE desk=? AND epoch=? AND seq>? ORDER BY seq LIMIT ?",
        (code, epoch, flow["ack"], request["limit"]),
    ).fetchall()
    selected, through, head = frames(db, node, rows, flow)
    serial = flow["serial"] + 1
    value = {"format": 1, "desk": code, "epoch": epoch, "at": at, "serial": serial, "until": at + packet.LEASE,
             "from_seq": flow["ack"], "through": through, "tip": flow["tip"], "base": flow["ack_hash"], "head": head,
             "frames": selected}
    result = packet.envelope(node["material"], "dispatch", value)
    checksum = hash_of(result)
    db.execute("INSERT INTO offers VALUES(?,?,?,?,?,?,?,?)",
               (code, epoch, flow["ack"], through, checksum, canonical(value), result["proof"], at))
    db.execute("INSERT INTO dispatch_recovery VALUES(?,?,?,?,?)",
               (code, epoch, request["reference"], hash_of(raw), checksum))
    db.execute("UPDATE channels SET serial=? WHERE desk=? AND epoch=?", (serial, code, epoch))
    audit.append(db, at, code, "packet_offered", code, {"serial": serial, "through": through, "digest": checksum})
    return result


def recover(db, node, at, raw, retry):
    if hash_of(raw) != retry["request_hash"]:
        fail("replay", "同一领取引用不能绑定到不同请求")
    old = get_offer(db, node, retry["packet_hash"])
    original = parse(old["payload"])
    channel = registry.channel(db, node["code"], node["epoch"])
    if (at >= original["until"] or channel["tip"] != original["tip"]
            or channel["serial"] != original["serial"] or channel["ack"] != original["from_seq"]):
        fail("poll_stale", "原投递截面已变化，请重新领取")
    rows = db.execute(
        "SELECT * FROM queue WHERE desk=? AND epoch=? AND seq>? AND seq<=? ORDER BY seq",
        (node["code"], node["epoch"], original["from_seq"], original["through"]),
    ).fetchall()
    projected, _, _ = frames(db, node, rows, channel)
    if projected != original["frames"]:
        fail("poll_stale", "原投递截面的可见范围已变化")
    return {"value": original, "proof": old["signature"]}


def frames(db, node, rows, flow):
    result = []
    for row in rows:
        full = parse(row["event"])
        allow = distribution.visible_event(db, node, full["item"], row["seq"])
        result.append({"link": full["link"], "item": allow})
    through = rows[-1]["seq"] if rows else flow["ack"]
    head = rows[-1]["digest"] if rows else flow["ack_hash"]
    return result, through, head


def confirm(db, at, raw, audit):
    node = endpoint(db, raw)
    ack = packet.ack_value(node["material"], raw)
    if node["epoch"] != ack["epoch"]:
        fail("epoch", "旧代次不能推进新投递流")
    sent = get_offer(db, node, ack["packet"])
    if (not sent or sent["through"] != ack["through"] or sent["from_seq"] > ack["applied_from"]
            or parse(sent["payload"])["head"] != ack["head"]):
        fail("ack_scope", "确认没有匹配的已发送范围")
    if ack["at"] < sent["created"] - packet.SKEW or ack["at"] >= parse(sent["payload"])["until"] or ack["at"] > at + packet.SKEW:
        fail("ack_time", "确认时点与可应用批次不符")
    code, epoch, through = node["code"], node["epoch"], ack["through"]
    before = registry.channel(db, code, epoch)
    seen = db.execute(
        """INSERT OR IGNORE INTO acknowledgements(desk,epoch,through,payload,signature,accepted,packet_hash)
           VALUES(?,?,?,?,?,?,?)""", (code, epoch, through, canonical(ack), raw["proof"], at, ack["packet"]),
    )
    advanced = through > before["ack"]
    if advanced:
        db.execute("UPDATE channels SET ack=?,ack_hash=? WHERE desk=? AND epoch=?", (through, ack["head"], code, epoch))
    if seen.rowcount:
        audit.append(db, at, code, "packet_confirmed", code, {"through": through, "packet": ack["packet"], "epoch": epoch})
    return {"desk": code, "epoch": epoch, "through": max(through, before["ack"]), "advanced": advanced}


def status(db, person, at, raw, audit):
    registry.require(person, "auditor", "reviewer")
    fields(raw, ("desk",), ("epoch",))
    node = registry.desk(db, raw["desk"])
    if not node:
        hidden()
    epoch = number(raw.get("epoch", node["epoch"]), "代次", 1)
    row = registry.channel(db, node["code"], epoch)
    if not row:
        hidden()
    return dict(row) | {"outstanding": row["tip"] - row["ack"], "active_epoch": node["epoch"]}
