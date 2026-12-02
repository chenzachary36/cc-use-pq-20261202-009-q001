"""多语种译稿的编写与独立复核。

事实主线仍是 ``revisions``（原文）。每份译稿在送审时绑定一次**已批准**的事实版本
``fact_revision``；复核结论与事实是否同步无关，复核席可以独立批准或驳回。
批准一份旧事实的译稿只进入译稿历史，投影层只选择与当前生效事实一致的译稿，
因此迟到的旧事实译文不能挤掉已发布的正确事实。
"""

from ..format import (
    audience_list, boolean, canonical, fail, fields, hash_of, hidden, ident, number, page,
    parse, text,
)
from ..languages import SOURCE_LANG, language
from . import agenda, editorial
from .registry import require

MAX_DELAY = 30 * 86400


def _translation(db, code, lang, revision):
    return db.execute(
        "SELECT * FROM translations WHERE story=? AND lang=? AND revision=?",
        (code, lang, revision),
    ).fetchone()


def draft(db, person, at, raw, audit):
    require(person, "editor")
    fields(raw, ("story", "lang", "fact", "title", "body", "audiences", "embargo"), ("base",))
    code = ident(raw["story"], "简报")
    story_row = editorial.story(db, code)
    if story_row["author"] != person.code:
        hidden()
    agenda.active_session(db, story_row["session"])
    lang = language(raw["lang"], "译稿语种")
    if lang == SOURCE_LANG:
        fail("translation_language", "原文语种的事实更正请使用简报更正办理")
    fact_no = number(raw["fact"], "对应事实版本", 1)
    fact = editorial.revision(db, code, fact_no)
    if fact is None:
        hidden()
    if fact["state"] != "approved":
        fail("fact_not_approved", "译稿只能对应已批准的事实版本")
    title, body = text(raw["title"], "译题", 120), text(raw["body"], "译文正文", 3200)
    recipients = audience_list(raw["audiences"])
    embargo = number(raw["embargo"], "可发布时刻", at, at + MAX_DELAY)
    previous = db.execute(
        "SELECT * FROM translations WHERE story=? AND lang=? ORDER BY revision DESC LIMIT 1",
        (code, lang),
    ).fetchone()
    if previous:
        if previous["state"] == "pending":
            fail("review_pending", "该语种上次送审稿仍待审")
        if number(raw.get("base", 1), "底稿版本", 1) != previous["revision"]:
            fail("stale_draft", "译稿底稿已经变更")
        revision = previous["revision"] + 1
    else:
        if "base" in raw:
            fail("stale_draft", "新语种译稿没有可引用底稿")
        revision = 1
    db.execute(
        """INSERT INTO translations(story,lang,revision,fact_revision,title,body,audiences,
                                     embargo,created,state)
           VALUES(?,?,?,?,?,?,?,?,?,'pending')""",
        (code, lang, revision, fact_no, title, body, canonical(recipients), embargo, at),
    )
    audit.append(db, at, person.code, "translation_submitted", code,
                 {"lang": lang, "revision": revision, "fact": fact_no, "embargo": embargo,
                  "audiences": recipients,
                  "digest": hash_of({"lang": lang, "fact": fact_no, "title": title, "body": body,
                                     "embargo": embargo, "audiences": recipients})})
    return {"story": code, "lang": lang, "revision": revision, "fact": fact_no, "state": "pending"}


def review(db, person, at, raw, audit):
    require(person, "reviewer")
    fields(raw, ("story", "lang", "revision", "accept"), ("reason",))
    code = ident(raw["story"], "简报")
    lang = language(raw["lang"], "译稿语种")
    story_row = editorial.story(db, code)
    agenda.active_session(db, story_row["session"])
    count = number(raw["revision"], "译稿版本", 1)
    accepted = boolean(raw["accept"])
    if accepted and "reason" in raw or not accepted and "reason" not in raw:
        fail("fields", "驳回须含原因，批准不填写原因")
    item = _translation(db, code, lang, count)
    latest = db.execute(
        "SELECT max(revision) AS m FROM translations WHERE story=? AND lang=?", (code, lang)
    ).fetchone()["m"]
    if item is None or item["state"] != "pending" or count != latest:
        fail("review_state", "只能复核该语种当前待审译稿")
    cause = None if accepted else text(raw["reason"], "驳回原因")
    state = "approved" if accepted else "declined"
    db.execute(
        "UPDATE translations SET state=?,reviewer=?,approved=?,reason=? WHERE story=? AND lang=? AND revision=?",
        (state, person.code, at, cause, code, lang, count),
    )
    live_fact = story_row["live"]
    in_sync = live_fact is not None and item["fact_revision"] == live_fact
    audit.append(db, at, person.code, "translation_reviewed", code,
                 {"lang": lang, "revision": count, "fact": item["fact_revision"],
                  "live_fact": live_fact, "in_sync": in_sync, "state": state})
    return {"story": code, "lang": lang, "revision": count, "fact": item["fact_revision"],
            "live_fact": live_fact, "in_sync": in_sync, "state": state}


def _summary(row, live_fact):
    return {
        "story": row["story"], "lang": row["lang"], "revision": row["revision"],
        "fact_revision": row["fact_revision"], "title": row["title"],
        "audiences": parse(row["audiences"]), "embargo": row["embargo"],
        "created": row["created"], "state": row["state"], "reviewer": row["reviewer"],
        "approved": row["approved"], "reason": row["reason"],
        "live_fact": live_fact,
        "in_sync": live_fact is not None and row["fact_revision"] == live_fact,
    }


def work(db, person, at, raw, audit):
    require(person, "reviewer", "auditor")
    fields(raw, optional=("after", "limit", "session", "lang"))
    after, size = page(raw)
    where = ["t.state='pending'", "t.story>?"]
    args = [after]
    if "session" in raw:
        where.append("s.session=?")
        args.append(agenda.session(db, raw["session"])["code"])
    if "lang" in raw:
        where.append("t.lang=?")
        args.append(language(raw["lang"], "译稿语种"))
    rows = db.execute(
        f"""SELECT t.*, s.live AS live_fact FROM translations t
            JOIN stories s ON s.code=t.story
            WHERE {' AND '.join(where)}
            ORDER BY t.story,t.lang,t.revision LIMIT ?""",
        (*args, size + 1),
    ).fetchall()
    return {"items": [_summary(row, row["live_fact"]) for row in rows[:size]],
            "next": rows[size - 1]["story"] if len(rows) > size else None}


def history(db, person, at, raw, audit):
    require(person, "reviewer", "auditor")
    fields(raw, ("story",), ("lang", "after", "limit"))
    story_row = editorial.story(db, raw["story"])
    cursor = number(raw.get("after", 0), "版本起点", 0, 2**63 - 1)
    size = number(raw.get("limit", 20), "页长", 1, 75)
    where = ["story=?", "revision>?"]
    args = [story_row["code"], cursor]
    if "lang" in raw:
        where.append("lang=?")
        args.append(language(raw["lang"], "译稿语种"))
    rows = db.execute(
        f"SELECT * FROM translations WHERE {' AND '.join(where)} ORDER BY lang,revision LIMIT ?",
        (*args, size + 1),
    ).fetchall()
    return {"story": story_row["code"], "live_fact": story_row["live"],
            "items": [_summary(row, story_row["live"]) for row in rows[:size]],
            "next": rows[size - 1]["revision"] if len(rows) > size else None}


def view_one(db, person, at, raw, audit):
    fields(raw, ("story", "lang"), ("revision",))
    story_row = editorial.story(db, raw["story"])
    if person.role == "editor" and story_row["author"] != person.code:
        hidden()
    lang = language(raw["lang"], "译稿语种")
    if "revision" in raw:
        item = _translation(db, story_row["code"], lang, number(raw["revision"], "译稿版本", 1))
    else:
        item = db.execute(
            "SELECT * FROM translations WHERE story=? AND lang=? ORDER BY revision DESC LIMIT 1",
            (story_row["code"], lang),
        ).fetchone()
    if item is None:
        hidden()
    fact = editorial.revision(db, story_row["code"], item["fact_revision"])
    return {"story": dict(story_row), "translation": _summary(item, story_row["live"]),
            "fact": dict(fact) | {"audiences": parse(fact["audiences"])} if fact else None}
