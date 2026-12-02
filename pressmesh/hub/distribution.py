"""把当前授权投影为记者站专属的有序变更。"""

from ..format import ZERO, canonical, hash_of, parse
from . import editorial, registry


def live_map(db, node, at):
    rows = db.execute(
        """SELECT s.code,s.session,s.live,v.title,v.body,v.embargo,v.audiences,p.ends
           FROM subscriptions p JOIN sessions e ON e.code=p.session
           JOIN stories s ON s.session=e.code JOIN revisions v ON v.story=s.code AND v.revision=s.live
           WHERE p.desk=? AND p.starts<=? AND p.ends>? AND p.withdrawn IS NULL
             AND e.state='open' AND s.state='live' ORDER BY s.code""", (node["code"], at, at),
    )
    return {row["code"]: row for row in rows if node["audience"] in parse(row["audiences"])}


def append_event(db, at, node, payload):
    code, epoch = node["code"], node["epoch"]
    stream = registry.channel(db, code, epoch)
    sequence = stream["tip"] + 1
    packet = {"sequence": sequence, "previous": stream["head"], "content": hash_of(payload)}
    checksum = hash_of(packet)
    db.execute("INSERT INTO queue VALUES(?,?,?,?,?)", (code, epoch, sequence, checksum,
                                                        canonical({"link": packet, "item": payload})))
    db.execute("UPDATE channels SET tip=?,head=? WHERE desk=? AND epoch=?", (sequence, checksum, code, epoch))
    return sequence


def diff(db, at, node):
    target = live_map(db, node, at) if node["active"] else {}
    saved = {row["story"]: row for row in db.execute("SELECT * FROM projection WHERE desk=?", (node["code"],))}
    updates = 0
    for code in sorted(target.keys() | saved.keys()):
        old, item = saved.get(code), target.get(code)
        if item and (not old or not old["visible"] or old["revision"] != item["live"] or old["until"] != item["ends"]):
            payload = {"kind": "show", "story": code, "revision": item["live"], "session": item["session"],
                       "title": item["title"], "body": item["body"], "released": item["embargo"],
                       "until": item["ends"]}
        elif old and old["visible"] and not item:
            payload = {"kind": "hide", "story": code, "revision": old["revision"]}
        else:
            continue
        position = append_event(db, at, node, payload)
        db.execute(
            """INSERT INTO projection VALUES(?,?,?,?,?,?) ON CONFLICT(desk,story) DO UPDATE SET
               revision=excluded.revision,visible=excluded.visible,event=excluded.event,until=excluded.until""",
            (node["code"], code, payload["revision"], int(item is not None), position, item["ends"] if item is not None else None),
        )
        updates += 1
    return updates


def advance(db, at, audit, desk=None):
    activated = editorial.activate(db, at, audit)
    total = 0
    query, args = ("SELECT * FROM desks ORDER BY code", ()) if desk is None else ("SELECT * FROM desks WHERE code=?", (desk,))
    for row in db.execute(query, args):
        count = diff(db, at, row)
        if count:
            total += count
            audit.append(db, at, "scheduler", "stream_advanced", row["code"], {"events": count, "epoch": row["epoch"]})
    return {"revisions": activated, "events": total}


def visible_event(db, node, item, sequence):
    if item["kind"] == "hide":
        return item
    latest = db.execute("SELECT visible,event FROM projection WHERE desk=? AND story=?",
                        (node["code"], item["story"])).fetchone()
    if latest and latest["visible"] and latest["event"] == sequence:
        return item
    return None
