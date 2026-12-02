"""防止处置、确认与业务事实失去可核的历史依据。"""

from ..format import ZERO, canonical, ident, match, number, parse, fields, sign, MAX_SEQ


def data(row):
    return {name: row[name] for name in ("seq", "at", "actor", "kind", "subject", "previous")} | {
        "detail": parse(row["detail"]),
    }


class Journal:
    def __init__(self, key):
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("中心审计密钥须为 32 字节")
        self.key = key

    def append(self, db, at, actor, kind, subject, detail):
        old = db.execute("SELECT seq,proof FROM logs ORDER BY seq DESC LIMIT 1").fetchone()
        seq, previous = (old["seq"] + 1, old["proof"]) if old else (1, ZERO)
        event = {"seq": seq, "at": at, "actor": actor, "kind": kind, "subject": subject,
                 "detail": detail, "previous": previous}
        proof = sign(self.key, "journal", event)
        db.execute("INSERT INTO logs VALUES(?,?,?,?,?,?,?,?)",
                   (seq, at, actor, kind, subject, canonical(detail), previous, proof))
        return seq

    def check(self, db):
        head, index = ZERO, 1
        for row in db.execute("SELECT * FROM logs ORDER BY seq"):
            if row["seq"] != index or row["previous"] != head or not match(sign(self.key, "journal", data(row)), row["proof"]):
                return {"valid": False, "failed": index}
            head, index = row["proof"], index + 1
        return {"valid": True, "count": index - 1, "head": head}


def listing(db, actor, at, raw, audit):
    from .registry import require
    require(actor, "auditor")
    fields(raw, optional=("after", "limit", "subject"))
    cursor = number(raw.get("after", 0), "游标", 0, MAX_SEQ)
    size = number(raw.get("limit", 25), "页长", 1, 75)
    terms = ["seq>?"]
    args = [cursor]
    if "subject" in raw:
        terms.append("subject=?")
        args.append(ident(raw["subject"]))
    rows = db.execute(f"SELECT * FROM logs WHERE {' AND '.join(terms)} ORDER BY seq LIMIT ?",
                      (*args, size + 1)).fetchall()
    return {"items": [data(item) for item in rows[:size]], "next": rows[size - 1]["seq"] if len(rows) > size else None}
