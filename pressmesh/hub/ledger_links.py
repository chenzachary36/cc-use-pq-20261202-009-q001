"""比对登记记录和中继实收与已签的管理事件。"""

from ..format import hash_of, parse

KINDS = {"draft_submitted", "desk_enrolled", "desk_rotated", "desk_suspended", "desk_restored",
         "packet_offered", "packet_confirmed", "story_retracted", "revision_live",
         "translation_submitted", "translation_reviewed", "desk_languages_changed"}


def issue(code, kind):
    return {"kind": "journal_link", "record": code, "reason": kind}


def record_events(db):
    indexed = {}
    for row in db.execute("SELECT * FROM logs ORDER BY seq"):
        if row["kind"] not in KINDS:
            continue
        detail = parse(row["detail"])
        keys = {"draft_submitted": "revision", "packet_offered": "digest",
                "packet_confirmed": "packet", "revision_live": "revision"}
        if row["kind"] in ("translation_submitted", "translation_reviewed"):
            part = (detail["lang"], detail["revision"])
        elif row["kind"] == "desk_languages_changed":
            part = row["seq"]
        else:
            part = detail.get(keys.get(row["kind"], "epoch"))
        pair = row["kind"], row["subject"], part
        if pair in indexed:
            yield issue(row["subject"], "duplicate_" + row["kind"])
        indexed[pair] = (row, detail)
    yield from manuscripts(db, indexed)
    yield from translations(db, indexed)
    yield from packets(db, indexed)
    yield from registrations(db, indexed)
    for kind, subject, _ in indexed:
        yield issue(subject, "missing_" + kind)


def manuscripts(db, indexed):
    for row in db.execute("SELECT * FROM revisions ORDER BY story,revision"):
        event = indexed.pop(("draft_submitted", row["story"], row["revision"]), None)
        contents = {key: row[key] for key in ("title", "body", "embargo")} | {"audiences": parse(row["audiences"])}
        if not event or event[0]["at"] != row["created"] or event[1]["digest"] != hash_of(contents):
            yield issue(row["story"], "altered_draft")
        live = indexed.pop(("revision_live", row["story"], row["revision"]), None)
        if live and (row["state"] != "approved" or not max(row["approved"], row["embargo"]) <= live[0]["at"]):
            yield issue(row["story"], "early_live")
        latest = db.execute("SELECT live,state FROM stories WHERE code=?", (row["story"],)).fetchone()
        if latest["live"] == row["revision"] and not live:
            yield issue(row["story"], "untracked_live")
    for row in db.execute("SELECT * FROM stories WHERE state='retracted'"):
        removal = indexed.pop(("story_retracted", row["code"], None), None)
        if not removal or removal[1]["revision"] != row["live"]:
            yield issue(row["code"], "untracked_retraction")


def translations(db, indexed):
    for row in db.execute("SELECT * FROM translations ORDER BY story,lang,revision"):
        key = (row["story"], row["lang"], row["revision"])
        submitted = indexed.pop(("translation_submitted", row["story"],
                                 (row["lang"], row["revision"])), None)
        contents = {"lang": row["lang"], "fact": row["fact_revision"],
                    "title": row["title"], "body": row["body"], "embargo": row["embargo"],
                    "audiences": parse(row["audiences"])}
        if not submitted or submitted[0]["at"] != row["created"] or submitted[1]["digest"] != hash_of(contents):
            yield issue(row["story"], "altered_translation")
        reviewed = indexed.pop(("translation_reviewed", row["story"],
                                (row["lang"], row["revision"])), None)
        if row["state"] != "pending":
            expected = (row["reviewer"], row["approved"], row["state"])
            if (not reviewed or (reviewed[0]["actor"], reviewed[0]["at"], reviewed[1]["state"]) != expected):
                yield issue(row["story"], "untracked_translation_review")
        elif reviewed is not None:
            yield issue(row["story"], "pending_translation_reviewed")


def packets(db, indexed):
    for row in db.execute("SELECT * FROM offers"):
        offered = indexed.pop(("packet_offered", row["desk"], row["packet_hash"]), None)
        if (not offered or offered[0]["at"] != row["created"] or offered[1]["through"] != row["through"]
                or offered[1]["serial"] != parse(row["payload"])["serial"]):
            yield issue(row["desk"], "untracked_offer")
    for row in db.execute("SELECT * FROM acknowledgements"):
        confirm = indexed.pop(("packet_confirmed", row["desk"], row["packet_hash"]), None)
        if (not confirm or confirm[0]["at"] != row["accepted"] or confirm[1]["through"] != row["through"]
                or confirm[1]["epoch"] != row["epoch"]):
            yield issue(row["desk"], "untracked_confirmation")


def registrations(db, indexed):
    for row in db.execute("SELECT * FROM secrets ORDER BY desk,epoch"):
        code, epoch = row["desk"], row["epoch"]
        records = [entry for kind in ("desk_enrolled", "desk_rotated", "desk_restored")
                   if (entry := indexed.pop((kind, code, epoch), None))]
        if len(records) != 1 or records[0][0]["at"] != row["opened"]:
            yield issue(code, "authority_open")
        suspended = indexed.pop(("desk_suspended", code, epoch), None)
        if suspended and suspended[0]["at"] != row["closed"]:
            yield issue(code, "authority_closed")
        if row["closed"] is not None and row["closed"] < row["opened"]:
            yield issue(code, "authority_window")
    for desk in db.execute("SELECT * FROM desks ORDER BY code"):
        policy_logs = [indexed.pop(pair) for pair in list(indexed)
                        if pair[0] == "desk_languages_changed" and pair[1] == desk["code"]]
        if policy_logs:
            latest = max(policy_logs, key=lambda entry: entry[0]["seq"])[1]
            if latest.get("lang") != desk["lang"] or latest.get("alt_langs") != parse(desk["alt_langs"]):
                yield issue(desk["code"], "languages_policy_drift")
