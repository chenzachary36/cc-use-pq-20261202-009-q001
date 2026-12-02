"""管理场次及分站可接收时段。"""

from ..format import fail, fields, hidden, ident, number, page, text
from .registry import desk, require

DAY = 86400


def session(db, code):
    row = db.execute("SELECT * FROM sessions WHERE code=?", (ident(code, "场次"),)).fetchone()
    if not row:
        hidden()
    return row


def active_session(db, code):
    row = session(db, code)
    if row["state"] != "open":
        fail("session_closed", "场次已结束")
    return row


def create(db, person, at, raw, audit):
    require(person, "editor")
    fields(raw, ("session", "title"))
    code, label = ident(raw["session"]), text(raw["title"], "场次标题")
    if db.execute("SELECT 1 FROM sessions WHERE code=?", (code,)).fetchone():
        fail("session_exists", "该场次已经登记")
    db.execute("INSERT INTO sessions(code,title,owner,state,created) VALUES(?,?,?,'open',?)",
               (code, label, person.code, at))
    audit.append(db, at, person.code, "session_opened", code, {"title": label})
    return {"session": code, "title": label, "state": "open"}


def close(db, person, at, raw, audit):
    require(person, "reviewer")
    fields(raw, ("session", "reason"))
    row = session(db, raw["session"])
    description = text(raw["reason"])
    if row["state"] != "closed":
        db.execute("UPDATE sessions SET state='closed',closed=? WHERE code=?", (at, row["code"]))
        audit.append(db, at, person.code, "session_closed", row["code"], {"reason": description})
    return {"session": row["code"], "changed": row["state"] != "closed"}


def subscribe(db, person, at, raw, audit):
    require(person, "reviewer")
    fields(raw, ("desk", "session", "starts", "ends"))
    row, node = active_session(db, raw["session"]), desk(db, raw["desk"])
    if not node or not node["active"]:
        hidden()
    begins = number(raw["starts"], "开始", at, at + 30 * DAY)
    ends = number(raw["ends"], "结束", begins + 1, begins + 30 * DAY)
    old = db.execute("SELECT * FROM subscriptions WHERE desk=? AND session=?", (node["code"], row["code"])).fetchone()
    if old and old["withdrawn"] is None and at < old["ends"]:
        fail("subscription_exists", "已有待生效或有效的场次订阅")
    db.execute(
        """INSERT INTO subscriptions(desk,session,starts,ends) VALUES(?,?,?,?)
           ON CONFLICT(desk,session) DO UPDATE SET starts=excluded.starts,ends=excluded.ends,withdrawn=NULL""",
        (node["code"], row["code"], begins, ends),
    )
    audit.append(db, at, person.code, "subscribed", node["code"],
                 {"session": row["code"], "starts": begins, "ends": ends})
    return {"desk": node["code"], "session": row["code"], "starts": begins, "ends": ends}


def unsubscribe(db, person, at, raw, audit):
    require(person, "reviewer")
    fields(raw, ("desk", "session", "reason"))
    code, plan = ident(raw["desk"]), ident(raw["session"])
    reason = text(raw["reason"])
    saved = db.execute("SELECT * FROM subscriptions WHERE desk=? AND session=?", (code, plan)).fetchone()
    if not saved:
        hidden()
    retained = saved["withdrawn"] is None
    if retained:
        db.execute("UPDATE subscriptions SET withdrawn=? WHERE desk=? AND session=?", (at, code, plan))
        audit.append(db, at, person.code, "unsubscribed", code, {"session": plan, "reason": reason})
    return {"desk": code, "session": plan, "changed": retained}


def list_sessions(db, person, at, raw, audit):
    fields(raw, optional=("after", "limit"))
    after, size = page(raw)
    rows = db.execute("SELECT * FROM sessions WHERE code>? ORDER BY code LIMIT ?", (after, size + 1)).fetchall()
    return {"items": [dict(row) for row in rows[:size]],
            "next": rows[size - 1]["code"] if len(rows) > size else None}


def list_subscriptions(db, person, at, raw, audit):
    require(person, "reviewer", "auditor")
    fields(raw, ("desk",), ("after", "limit"))
    node = desk(db, raw["desk"])
    if not node:
        hidden()
    after, size = page(raw)
    rows = db.execute(
        """SELECT b.*,s.state AS session_state FROM subscriptions b JOIN sessions s ON s.code=b.session
           WHERE b.desk=? AND b.session>? ORDER BY b.session LIMIT ?""", (node["code"], after, size + 1),
    ).fetchall()
    records = []
    for row in rows[:size]:
        can_read = (row["session_state"] == "open" and row["withdrawn"] is None
                    and row["starts"] <= at < row["ends"] and bool(node["active"]))
        records.append(dict(row) | {"allowed": can_read})
    return {"items": records, "next": rows[size - 1]["session"] if len(rows) > size else None}
