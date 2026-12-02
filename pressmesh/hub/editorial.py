"""编写、独立复核发布版本，并冻结撤回历史。"""

from ..format import audience_list, canonical, fail, fields, hash_of, hidden, ident, number, page, parse, text
from . import agenda
from .registry import require

MAX_DELAY = 30 * 86400


def story(db, code):
    row = db.execute("SELECT * FROM stories WHERE code=?", (ident(code, "简报"),)).fetchone()
    if not row:
        hidden()
    return row


def revision(db, code, number):
    return db.execute("SELECT * FROM revisions WHERE story=? AND revision=?", (code, number)).fetchone()


def stripped(row):
    return dict(row) | {"audiences": parse(row["audiences"])}


def draft(db, person, at, raw, audit):
    require(person, "editor")
    fields(raw, ("story", "session", "title", "body", "audiences", "embargo"), ("base",))
    code = ident(raw["story"])
    event = agenda.active_session(db, raw["session"])
    title, body = text(raw["title"], "标题", 120), text(raw["body"], "正文", 3200)
    recipients = audience_list(raw["audiences"])
    embargo = number(raw["embargo"], "可发布时刻", at, at + MAX_DELAY)
    previous = db.execute("SELECT * FROM stories WHERE code=?", (code,)).fetchone()
    if previous:
        if previous["author"] != person.code or previous["session"] != event["code"]:
            hidden()
        if previous["state"] == "retracted":
            fail("story_retracted", "已撤回的简报须另起新编号")
        if number(raw.get("base"), "底稿版本", 1) != previous["revision"]:
            fail("stale_draft", "底稿已经变更")
        old_revision = revision(db, code, previous["revision"])
        if old_revision["state"] == "pending":
            fail("review_pending", "上次送审稿仍待审")
        latest = previous["revision"] + 1
        db.execute("UPDATE stories SET revision=? WHERE code=?", (latest, code))
    else:
        if "base" in raw:
            fail("stale_draft", "新简报没有可引用底稿")
        latest = 1
        db.execute("INSERT INTO stories VALUES(?,?,?,?,NULL,'working')", (code, event["code"], person.code, latest))
    db.execute(
        """INSERT INTO revisions(story,revision,title,body,audiences,embargo,created,state)
           VALUES(?,?,?,?,?,?,?,'pending')""", (code, latest, title, body, canonical(recipients), embargo, at),
    )
    audit.append(db, at, person.code, "draft_submitted", code,
                 {"revision": latest, "embargo": embargo, "audiences": recipients,
                  "digest": hash_of({"title": title, "body": body, "embargo": embargo, "audiences": recipients})})
    return {"story": code, "revision": latest, "state": "pending"}


def review(db, person, at, raw, audit):
    require(person, "reviewer")
    fields(raw, ("story", "revision", "accept"), ("reason",))
    row = story(db, raw["story"])
    agenda.active_session(db, row["session"])
    count = number(raw["revision"], "版本", 1)
    from ..format import boolean
    accepted = boolean(raw["accept"])
    if accepted and "reason" in raw or not accepted and "reason" not in raw:
        fail("fields", "驳回须含原因，批准不填写原因")
    if row["state"] == "retracted" or row["revision"] != count or revision(db, row["code"], count)["state"] != "pending":
        fail("review_state", "只能复核当前待审版本")
    cause = None if accepted else text(raw["reason"], "驳回原因")
    state = "approved" if accepted else "declined"
    db.execute("UPDATE revisions SET state=?,reviewer=?,approved=?,reason=? WHERE story=? AND revision=?",
               (state, person.code, at, cause, row["code"], count))
    audit.append(db, at, person.code, "revision_reviewed", row["code"], {"revision": count, "state": state})
    return {"story": row["code"], "revision": count, "state": state}


def activate(db, at, audit):
    due = db.execute(
        """SELECT s.code,v.revision FROM stories s JOIN revisions v ON v.story=s.code
           JOIN sessions e ON e.code=s.session WHERE s.state!='retracted' AND e.state='open'
           AND v.state='approved' AND v.embargo<=? AND v.revision>COALESCE(s.live,0)
           AND v.revision=(SELECT max(t.revision) FROM revisions t WHERE t.story=s.code
                           AND t.state='approved' AND t.embargo<=?) ORDER BY s.code""",
        (at, at),
    ).fetchall()
    for item in due:
        db.execute("UPDATE stories SET state='live',live=? WHERE code=?", (item["revision"], item["code"]))
        audit.append(db, at, "scheduler", "revision_live", item["code"], {"revision": item["revision"]})
    return len(due)


def retract(db, person, at, raw, audit):
    require(person, "reviewer")
    fields(raw, ("story", "reason"))
    row = story(db, raw["story"])
    why = text(raw["reason"], "撤回原因")
    if row["state"] != "retracted":
        db.execute("UPDATE stories SET state='retracted' WHERE code=?", (row["code"],))
        audit.append(db, at, person.code, "story_retracted", row["code"], {"reason": why, "revision": row["live"]})
    return {"story": row["code"], "changed": row["state"] != "retracted"}


def view(db, person, at, raw, audit):
    fields(raw, ("story",), ("during",))
    row = story(db, raw["story"])
    if person.role == "editor" and person.code != row["author"]:
        hidden()
    selected = number(raw.get("during", row["revision"]), "版本", 1)
    item = revision(db, row["code"], selected)
    if not item:
        hidden()
    return {"story": dict(row), "revision": stripped(item)}


def listing(db, person, at, raw, audit):
    fields(raw, ("session",), ("after", "limit"))
    place = agenda.session(db, raw["session"])
    after, size = page(raw)
    query = "SELECT * FROM stories WHERE session=? AND code>?"
    args = [place["code"], after]
    if person.role == "editor":
        query += " AND author=?"
        args.append(person.code)
    rows = db.execute(query + " ORDER BY code LIMIT ?", (*args, size + 1)).fetchall()
    return {"items": [dict(row) for row in rows[:size]],
            "next": rows[size - 1]["code"] if len(rows) > size else None}
