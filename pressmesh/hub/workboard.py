"""编辑台核查待审、定时刊发和分站同步态。"""

from ..format import boolean, choose, fields, ident, number, page, parse
from . import agenda, registry


def due(db, actor, at, raw, audit):
    registry.require(actor, "reviewer", "auditor")
    fields(raw, optional=("after", "limit", "session", "phase"))
    after, size = page(raw)
    stage = choose(raw.get("phase", "all"), {"all", "pending", "scheduled", "due"}, "阶段")
    filters = ["s.code>?", "s.state!='retracted'", "e.state='open'",
               "((? IN ('all','pending') AND v.state='pending') OR (v.state='approved' AND v.revision>COALESCE(s.live,0) "
               "AND ((? IN ('all','scheduled') AND v.embargo>?) OR (? IN ('all','due') AND v.embargo<=?))))"]
    args = [after, stage, stage, at, stage, at]
    if "session" in raw:
        filters.append("s.session=?")
        args.append(agenda.session(db, raw["session"])["code"])
    rows = db.execute(
        f"""SELECT s.code,s.author,s.live,s.session,v.embargo,v.state,v.audiences,v.revision,v.created
            FROM stories s JOIN sessions e ON s.session=e.code JOIN revisions v ON v.story=s.code AND v.revision=s.revision
            WHERE {' AND '.join(filters)} ORDER BY s.code LIMIT ?""", (*args, size + 1),
    ).fetchall()
    return {"items": [dict(item) | {"audiences": parse(item["audiences"]),
                                    "stage": ("pending" if item["state"] == "pending" else
                                              ("scheduled" if item["embargo"] > at else "due"))}
                      for item in rows[:size]],
            "next": rows[size - 1]["code"] if len(rows) > size else None}


def stations(db, actor, at, raw, audit):
    registry.require(actor, "reviewer", "auditor")
    fields(raw, optional=("after", "limit", "backlog", "audience"))
    after, size = page(raw)
    needed = boolean(raw.get("backlog", False))
    filters = ["d.code>?", "(?=0 OR c.tip>c.ack)"]
    args = [after, int(needed)]
    if "audience" in raw:
        from ..format import AUDIENCES
        filters.append("d.audience=?")
        args.append(choose(raw["audience"], AUDIENCES, "用户组"))
    rows = db.execute(
        f"""SELECT d.code,d.label,d.audience,d.active,d.lang,d.alt_langs,d.epoch,c.tip,c.ack,c.serial
            FROM desks d JOIN channels c ON d.code=c.desk AND d.epoch=c.epoch
            WHERE {' AND '.join(filters)} ORDER BY d.code LIMIT ?""", (*args, size + 1),
    ).fetchall()
    selected = []
    for row in rows[:size]:
        code, ep = row["code"], row["epoch"]
        last = db.execute("SELECT max(created) FROM offers WHERE desk=? AND epoch=?", (code, ep)).fetchone()[0]
        accepted = db.execute("SELECT max(accepted) FROM acknowledgements WHERE desk=? AND epoch=?", (code, ep)).fetchone()[0]
        selected.append(dict(row) | {"active": bool(row["active"]), "behind": row["tip"] - row["ack"],
                                      "alt_langs": parse(row["alt_langs"]),
                                      "last_poll": last, "last_new_ack": accepted})
    return {"items": selected, "next": rows[size - 1]["code"] if len(rows) > size else None}


def review_queue(db, actor, at, raw, audit):
    registry.require(actor, "reviewer", "auditor")
    fields(raw, ("story",), ("after", "limit"))
    from .editorial import story
    current = story(db, raw["story"])
    cursor = number(raw.get("after", 0), "版本起点", 0, current["revision"])
    size = number(raw.get("limit", 20), "页长", 1, 75)
    rows = db.execute(
        "SELECT * FROM revisions WHERE story=? AND revision>? ORDER BY revision LIMIT ?",
        (current["code"], cursor, size + 1),
    ).fetchall()
    keys = ("revision", "state", "embargo", "created", "approved", "reviewer", "reason")
    result = [{key: item[key] for key in keys} | {"current": current["live"] == item["revision"]}
              for item in rows[:size]]
    return {"story": current["code"], "status": current["state"], "items": result,
            "next": rows[size - 1]["revision"] if len(rows) > size else None}
