"""预览编辑稿在场次授权和各站停用条件下的可投递范围。"""

from ..format import fields, hidden, number, page, parse
from . import agenda, editorial, registry


def eligible_row(record, node, planned):
    if not node["active"]:
        return "station_suspended", None
    if record is None:
        return "not_subscribed", None
    if record["withdrawn"] is not None:
        return "subscription_withdrawn", None
    since = max(planned, record["starts"])
    if since >= record["ends"]:
        return "outside_window", None
    return "scheduled", since


def forecast(db, person, now, raw, audit):
    registry.require(person, "reviewer", "auditor")
    fields(raw, ("story",), ("revision", "after", "limit"))
    row = editorial.story(db, raw["story"])
    plan = agenda.session(db, row["session"])
    revision = number(raw.get("revision", row["revision"]), "版本", 1, row["revision"])
    target = editorial.revision(db, row["code"], revision)
    if target is None:
        hidden()
    audience = parse(target["audiences"])
    boundary = max(now, target["embargo"])
    after, size = page(raw, 25, 60)
    nodes = db.execute("SELECT * FROM desks WHERE code>? ORDER BY code LIMIT ?", (after, size + 1)).fetchall()
    results = []
    for node in nodes[:size]:
        rec = db.execute("SELECT * FROM subscriptions WHERE desk=? AND session=?",
                         (node["code"], plan["code"])).fetchone()
        result, earliest = decision(row, plan, target, node, rec, audience, boundary, now)
        results.append({"desk": node["code"], "audience": node["audience"], "state": result, "earliest": earliest})
    return {"story": row["code"], "session": plan["code"], "revision": revision,
            "rows": results, "next": nodes[size - 1]["code"] if len(nodes) > size else None}


def decision(row, session, revision, node, subscription, scope, boundary, now):
    if session["state"] != "open" or row["state"] == "retracted":
        return "withdrawn", None
    if revision["state"] != "approved":
        return revision["state"], None
    if row["live"] is not None and revision["revision"] < row["live"]:
        return "superseded", None
    if node["audience"] not in scope:
        return "outside_audience", None
    result, earliest = eligible_row(subscription, node, boundary)
    return ("ready", earliest) if earliest is not None and earliest <= now else (result, earliest)


def window_view(db, actor, at, raw, audit):
    registry.require(actor, "reviewer", "auditor")
    fields(raw, ("session",), ("after", "limit", "within"))
    row = agenda.session(db, raw["session"])
    period = number(raw.get("within", 600), "观察范围", 0, 86400)
    cursor, size = page(raw)
    rows = db.execute(
        """SELECT p.*,d.audience,d.active FROM subscriptions p JOIN desks d ON d.code=p.desk
           WHERE session=? AND desk>? ORDER BY desk LIMIT ?""", (row["code"], cursor, size + 1),
    ).fetchall()
    values = []
    for record in rows[:size]:
        state = gate(record, row, at, period)
        values.append({key: record[key] for key in ("desk", "audience", "starts", "ends")} | {"state": state})
    return {"session": row["code"], "items": values, "next": rows[size - 1]["desk"] if len(rows) > size else None}


def gate(sub, session, at, period):
    if not sub["active"]:
        return "station_suspended"
    if session["state"] == "closed":
        return "session_closed"
    if sub["withdrawn"] is not None:
        return "subscription_withdrawn"
    if sub["starts"] > at:
        return "opening_soon" if sub["starts"] <= at + period else "scheduled"
    if sub["ends"] <= at:
        return "expired"
    return "closing_soon" if sub["ends"] <= at + period else "active"
