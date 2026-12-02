"""核对记者站本机已落盘位置、可读租期和撤回。"""

from .. import packet
from ..format import ZERO, canonical, fail, fields, hash_of, hidden, ident, number, page, parse


def endpoint(db):
    return db.execute("SELECT * FROM endpoint").fetchone()


def apply(db, at, config, raw):
    code, epoch, key = packet.credential(config)
    value = packet.batch(key, raw, at)
    if value["desk"] != code or value["epoch"] != epoch:
        fail("destination", "投递件与本机登记不相符")
    state = endpoint(db)
    checksum = hash_of(raw)
    if state and (state["code"] != code or epoch < state["epoch"]):
        fail("destination", "不能用其他记者站或较旧代次接管本机")
    if not state or state["epoch"] < epoch:
        if value["from_seq"] != 0:
            fail("bootstrap", "新代次须从完整的起点开始接收")
        db.execute("DELETE FROM endpoint")
        db.execute("DELETE FROM seen")
        db.execute("DELETE FROM shelf")
        db.execute("DELETE FROM packet_receipts")
        db.execute("INSERT INTO endpoint VALUES(?,?,0,?,?,0,0,0)", (code, epoch, ZERO, ZERO))
        state = endpoint(db)
    saved = db.execute("SELECT result FROM packet_receipts WHERE checksum=?", (checksum,)).fetchone()
    if saved:
        return parse(saved["result"])
    if value["serial"] <= state["serial"] or value["at"] < state["refreshed"]:
        fail("packet_order", "不可用迟到批次续期或变更记者台")
    if value["from_seq"] > state["high"] or value["through"] < state["high"]:
        fail("packet_gap", "该件没有覆盖本机已确认的连续位置")
    expected = point(db, value["from_seq"])
    if expected != value["base"]:
        fail("packet_fork", "央站与本机的链路起点不一致")
    high = state["high"]
    for one in value["frames"]:
        number = one["link"]["sequence"]
        proof = hash_of(one["link"])
        if number <= high:
            if point(db, number) != proof:
                fail("packet_fork", "重复范围未保持原确认链")
            continue
        material = one["item"]
        db.execute("INSERT INTO seen VALUES(?,?,?)", (number, proof, canonical(one)))
        if material is not None:
            project(db, material, number)
    until = value["until"] if value["through"] == value["tip"] else 0
    db.execute("UPDATE endpoint SET high=?,head=?,last_packet=?,serial=?,refreshed=?,read_until=? WHERE code=?",
               (value["through"], value["head"], checksum, value["serial"], value["at"], until, code))
    result = packet.acknowledgement(key, code, epoch, at, checksum, value["through"], value["head"], high)
    db.execute("INSERT INTO packet_receipts(checksum,through,packet_at,result,dispatched) VALUES(?,?,?,?,?)",
               (checksum, value["through"], value["at"], canonical(result), canonical(raw)))
    return result


def point(db, value):
    if not value:
        return ZERO
    record = db.execute("SELECT digest FROM seen WHERE seq=?", (value,)).fetchone()
    return record["digest"] if record else None


def project(db, item, seq):
    if item["kind"] == "hide":
        db.execute("DELETE FROM shelf WHERE story=?", (item["story"],))
        return
    db.execute(
        """INSERT INTO shelf VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(story) DO UPDATE SET session=excluded.session,revision=excluded.revision,event=excluded.event,
           title=excluded.title,body=excluded.body,released=excluded.released,until=excluded.until""",
        (item["story"], item["session"], item["revision"], seq, item["title"], item["body"], item["released"], item["until"]),
    )


def status(db, at):
    current = endpoint(db)
    if not current:
        return {"state": "uninitialised", "readable": False}
    state = "ready" if current["read_until"] > at >= current["refreshed"] - packet.SKEW else "paused"
    return {name: current[name] for name in ("code", "epoch", "high", "head", "serial", "refreshed", "read_until")} | {
        "state": state, "readable": state == "ready",
    }


def check_config(db, config):
    code, epoch, _ = packet.credential(config)
    row = endpoint(db)
    if row and (row["code"] != code or row["epoch"] != epoch):
        fail("destination", "已存记者台与当前配置的代次不同")


def listing(db, at, config, raw):
    check_config(db, config)
    fields(raw, optional=("session", "after", "limit"))
    state = status(db, at)
    if not state["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    cursor, size = page(raw)
    conditions, args = ["story>?", "released<=?", "until>?"], [cursor, at, at]
    if "session" in raw:
        conditions.append("session=?")
        args.append(ident(raw["session"]))
    rows = db.execute(f"SELECT * FROM shelf WHERE {' AND '.join(conditions)} ORDER BY story LIMIT ?", (*args, size + 1)).fetchall()
    return {"items": [{k: r[k] for k in ("story", "session", "title", "revision", "released")} for r in rows[:size]],
            "next": rows[size - 1]["story"] if len(rows) > size else None}


def view(db, at, config, raw):
    check_config(db, config)
    fields(raw, ("story",))
    if not status(db, at)["readable"]:
        fail("read_paused", "请获取最新已完整同步的投递批次")
    row = db.execute("SELECT * FROM shelf WHERE story=? AND released<=? AND until>?", (ident(raw["story"]), at, at)).fetchone()
    if row is None:
        hidden()
    return dict(row)
