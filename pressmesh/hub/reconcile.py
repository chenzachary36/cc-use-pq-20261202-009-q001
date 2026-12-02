"""由留存链路和权限决定还原中心业务状态。"""

from .. import packet
from ..format import ZERO, Problem, canonical, hash_of, match, parse, sign
from ..languages import SOURCE_LANG
from . import editorial, ledger_links, queue_checks


def issue(kind, record, reason, **extra):
    return {"kind": kind, "record": record, "reason": reason} | extra


def inspect(db, journal):
    sqlite = db.execute("PRAGMA integrity_check(1)").fetchone()[0] == "ok"
    references = db.execute("PRAGMA foreign_key_check").fetchone() is None
    try:
        history = journal.check(db)
    except (Problem, TypeError):
        history = {"valid": False, "reason": "payload"}
    findings = []
    if sqlite and references:
        proofs = (ledger_links.record_events(db),) if history["valid"] else ()
        for checker in (revisions(db), transfers(db), projections(db), audited(db),
                      queue_checks.reviews(db), queue_checks.translations(db),
                      queue_checks.offers(db), queue_checks.request_bindings(db)) + proofs:
            try:
                for finding in checker:
                    if len(findings) == 70:
                        break
                    findings.append(finding)
            except (Problem, KeyError, TypeError, ValueError) as err:
                findings.append(issue("storage", "internal", "payload", detail=type(err).__name__))
            if len(findings) >= 70:
                break
    counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
              for name in ("desks", "stories", "queue", "offers", "acknowledgements", "sessions")}
    return {"ok": sqlite and references and not findings and history["valid"],
            "sqlite": sqlite, "references": references, "history": history, "findings": findings, "counts": counts}


def revisions(db):
    for story in db.execute("SELECT * FROM stories ORDER BY code"):
        choices = db.execute(
            """SELECT r.*,p.role FROM revisions r LEFT JOIN people p ON p.code=r.reviewer
               WHERE r.story=? ORDER BY r.revision""", (story["code"],),
        ).fetchall()
        if not choices or choices[-1]["revision"] != story["revision"] or any(
            number != row["revision"] for number, row in enumerate(choices, 1)
        ):
            yield issue("story", story["code"], "revisions")
        if story["state"] not in {"working", "live", "retracted"}:
            yield issue("story", story["code"], "state")
        if story["live"] is not None:
            selected = editorial.revision(db, story["code"], story["live"])
            if not selected or selected["state"] != "approved" or story["state"] == "working":
                yield issue("story", story["code"], "live")
        elif story["state"] == "live":
            yield issue("story", story["code"], "live")
        for row in choices:
            if row["state"] == "pending":
                valid = row["revision"] == story["revision"] and all(row[k] is None for k in ("reviewer", "approved", "reason"))
            else:
                valid = (row["state"] in {"approved", "declined"} and row["role"] == "reviewer"
                         and row["approved"] is not None and row["approved"] >= row["created"]
                         and (row["reason"] is None) == (row["state"] == "approved"))
            if not valid:
                yield issue("revision", story["code"], "review", revision=row["revision"])


def transfers(db):
    for row in db.execute(
        """SELECT c.*,s.material,s.opened,s.closed FROM channels c
           JOIN secrets s ON s.desk=c.desk AND s.epoch=c.epoch ORDER BY c.desk,c.epoch"""
    ):
        code, epoch, key = row["desk"], row["epoch"], row["material"]
        last, head = 0, ZERO
        links = {0: ZERO}
        for event in db.execute("SELECT * FROM queue WHERE desk=? AND epoch=? ORDER BY seq", (code, epoch)):
            item = parse(event["event"])
            actual = packet.frame(item)
            if (event["seq"] != last + 1 or item["link"]["sequence"] != event["seq"]
                    or item["item"] is None or item["link"]["previous"] != head or actual != event["digest"]):
                yield issue("queue", code, "link", epoch=epoch, sequence=event["seq"])
            last, head = event["seq"], event["digest"]
            links[last] = head
        if (row["tip"], row["head"]) != (last, head) or links.get(row["ack"]) != row["ack_hash"]:
            yield issue("channel", code, "watermark", epoch=epoch)
        issued, serials = {}, []
        for sent in db.execute("SELECT * FROM offers WHERE desk=? AND epoch=?", (code, epoch)):
            payload = parse(sent["payload"])
            envelope = {"value": payload, "proof": sent["signature"]}
            checked = packet.batch(key, envelope, payload["at"])
            if (hash_of(envelope) != sent["packet_hash"] or payload["desk"] != code or payload["epoch"] != epoch
                    or checked["from_seq"] != sent["from_seq"] or checked["through"] != sent["through"]
                    or links.get(checked["from_seq"]) != checked["base"] or links.get(checked["through"]) != checked["head"]):
                yield issue("offer", code, "evidence", epoch=epoch)
            issued[sent["packet_hash"]] = checked
            serials.append(checked["serial"])
        if sorted(serials) != list(range(1, row["serial"] + 1)):
            yield issue("offer", code, "serial", epoch=epoch)
        confirmed = 0
        for receipt in db.execute("SELECT * FROM acknowledgements WHERE desk=? AND epoch=? ORDER BY through", (code, epoch)):
            payload = parse(receipt["payload"])
            value = packet.ack_value(key, {"value": payload, "proof": receipt["signature"]})
            event = issued.get(value["packet"])
            if (not event or (code, epoch) != (value["desk"], value["epoch"])
                    or value["through"] != receipt["through"] or value["packet"] != receipt["packet_hash"]
                    or event["from_seq"] > value["applied_from"] or event["head"] != value["head"]
                    or event["through"] != value["through"]):
                yield issue("ack", code, "evidence", epoch=epoch)
            confirmed = receipt["through"]
        if row["ack"] != confirmed:
            yield issue("ack", code, "watermark", epoch=epoch)


def _queue_state(item, seq):
    """从队列最后一个条目还原某 (简报,语种) 键应有的投影状态。"""
    kind = item["kind"]
    lang = item.get("lang", SOURCE_LANG)
    if kind == "show":
        return (item["revision"], item["revision"], 1, None, 0, item["until"], seq)
    if kind == "hide":
        return (item["revision"], item["revision"], 0, None, 0, None, seq)
    if kind == "translation":
        return (item["revision"], item["fact"], 1, None, int(item["alternative"]),
                item["until"], seq)
    if kind == "notice":
        return (item["revision"], item["fact"], 0, item["status"], 0, None, seq)
    return (item["revision"], item["fact"], 0, None, 0, None, seq)  # hide-lang


def projections(db):
    for node in db.execute("SELECT * FROM desks ORDER BY code"):
        code = node["code"]
        secret = db.execute("SELECT * FROM secrets WHERE desk=? ORDER BY epoch DESC LIMIT 1", (code,)).fetchone()
        if (not secret or (secret["epoch"], secret["material"]) != (node["epoch"], node["material"])
                or (secret["closed"] is None) != bool(node["active"])):
            yield issue("desk", code, "epoch")
        expected = {}
        for row in db.execute("SELECT * FROM queue WHERE desk=? AND epoch=? ORDER BY seq", (code, node["epoch"])):
            item = parse(row["event"])["item"]
            if item is None:
                continue
            key = (item["story"], item.get("lang", SOURCE_LANG))
            expected[key] = _queue_state(item, row["seq"])
        present = {
            (row["story"], row["lang"]): (row["revision"], row["fact_revision"], row["visible"],
                                          row["status"], row["alternative"], row["until"], row["event"])
            for row in db.execute("SELECT * FROM projection WHERE desk=?", (code,))
        }
        if expected != present:
            yield issue("desk", code, "projection")


def audited(db):
    reviews = {}
    for row in db.execute("SELECT * FROM logs WHERE kind='revision_reviewed'"):
        item = parse(row["detail"])
        reviews[(row["subject"], item["revision"])] = (row["actor"], row["at"], item["state"])
    for row in db.execute("SELECT * FROM revisions WHERE state!='pending'"):
        current = (row["reviewer"], row["approved"], row["state"])
        if reviews.get((row["story"], row["revision"])) != current:
            yield issue("revision", row["story"], "review_audit", revision=row["revision"])
    translation_reviews = {}
    for row in db.execute("SELECT * FROM logs WHERE kind='translation_reviewed'"):
        item = parse(row["detail"])
        translation_reviews[(row["subject"], item["lang"], item["revision"])] = (
            row["actor"], row["at"], item["state"])
    for row in db.execute("SELECT * FROM translations"):
        if row["state"] == "pending":
            if any(row[k] is not None for k in ("reviewer", "approved", "reason")):
                yield issue("translation", row["story"], "review_state",
                            lang=row["lang"], revision=row["revision"])
            continue
        current = (row["reviewer"], row["approved"], row["state"])
        if translation_reviews.get((row["story"], row["lang"], row["revision"])) != current:
            yield issue("translation", row["story"], "review_audit",
                        lang=row["lang"], revision=row["revision"])
        if row["reviewer"] is None or row["approved"] is None or row["approved"] < row["created"]:
            yield issue("translation", row["story"], "review_window",
                        lang=row["lang"], revision=row["revision"])
        if (row["reason"] is None) != (row["state"] == "approved"):
            yield issue("translation", row["story"], "review_reason",
                        lang=row["lang"], revision=row["revision"])
