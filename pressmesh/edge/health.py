"""记者站交接诊断，只报告本机保存状态和可读边界。"""

from .. import packet
from ..format import fields, number, parse
from . import shelf


def reading_reason(state, at):
    if state["state"] == "uninitialised":
        return "awaiting_first_batch"
    if at < state["refreshed"] - packet.SKEW:
        return "clock_behind"
    if not state["read_until"]:
        return "partial_batch"
    if at >= state["read_until"]:
        return "lease_expired"
    return "current"


def bounds(db, state, at):
    saved = db.execute("SELECT count(*) FROM shelf").fetchone()[0]
    notices = db.execute("SELECT count(*) FROM shelf WHERE state='notice'").fetchone()[0]
    if not state["readable"]:
        return {"saved": saved, "readable": 0, "notices": notices, "next_expiry": None}
    row = db.execute(
        "SELECT count(*) AS available,min(until) AS earliest FROM shelf WHERE state='content' AND released<=? AND until>?",
        (at, at),
    ).fetchone()
    return {"saved": saved, "readable": row["available"], "notices": notices,
            "next_expiry": min(state["read_until"], row["earliest"]) if row["earliest"] is not None else None}


def confirmations(db, at, size):
    rows = db.execute(
        """SELECT rowid,checksum,dispatched,result FROM packet_receipts WHERE reported=0
           ORDER BY rowid LIMIT ?""", (size + 1,),
    ).fetchall()
    result = []
    for row in rows[:size]:
        applied = parse(row["result"])["value"]
        offer = parse(row["dispatched"])["value"]
        result.append({"packet": row["checksum"], "applied_at": applied["at"],
                       "applied_from": applied["applied_from"], "through": applied["through"],
                       "batch_expired": offer["until"] <= at})
    count = db.execute("SELECT count(*) FROM packet_receipts WHERE reported=0").fetchone()[0]
    return {"items": result, "remaining": count, "truncated": len(rows) > size}


def report(db, at, config, raw):
    fields(raw, optional=("limit",))
    size = number(raw.get("limit", 10), "本机确认条数", 1, 50)
    shelf.check_config(db, config)
    state = shelf.status(db, at)
    return {"local": state, "read_reason": reading_reason(state, at),
            "shelf": bounds(db, state, at), "unreported": confirmations(db, at, size)}
