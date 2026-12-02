"""编辑席和记者站分别登记，轮替后的传输代次隔离。"""

from dataclasses import dataclass
import secrets

from ..format import (
    AUDIENCES, ZERO, choose, decode_key, digest, fail, fields, ident, match, number, sign, text, hidden,
    canonical, parse,
)
from ..languages import SOURCE_LANG, language, language_list

ROLES = {"editor", "reviewer", "auditor"}
WINDOW = 180


@dataclass(frozen=True)
class Actor:
    code: str
    role: str


def require(actor, *roles):
    if actor.role not in roles:
        fail("forbidden", "当前角色不具备本项权限")


def actor(db, code):
    return db.execute("SELECT * FROM people WHERE code=?", (ident(code),)).fetchone()


def desk(db, code):
    return db.execute("SELECT * FROM desks WHERE code=?", (ident(code, "记者站"),)).fetchone()


def channel(db, code, epoch):
    return db.execute("SELECT * FROM channels WHERE desk=? AND epoch=?", (code, epoch)).fetchone()


def add_actor(db, at, raw, audit):
    fields(raw, ("actor", "role", "material"))
    code = ident(raw["actor"])
    role = choose(raw["role"], ROLES, "岗位")
    key = decode_key(raw["material"])
    if actor(db, code) or db.execute("SELECT 1 FROM people WHERE secret=?", (key,)).fetchone():
        fail("enrolled", "人员或认证材料已登记")
    db.execute("INSERT INTO people(code,role,secret) VALUES(?,?,?)", (code, role, key))
    audit.append(db, at, "registry", "actor_enrolled", code, {"role": role})
    return {"actor": code, "role": role}


def set_actor(db, at, raw, audit):
    fields(raw, ("actor", "active"))
    row = actor(db, raw["actor"])
    if row is None:
        hidden()
    from ..format import boolean
    active = boolean(raw["active"])
    if bool(row["active"]) == active:
        return {"actor": row["code"], "changed": False, "active": active}
    db.execute("UPDATE people SET active=? WHERE code=?", (int(active), row["code"]))
    audit.append(db, at, "registry", "actor_changed", row["code"], {"active": active})
    return {"actor": row["code"], "changed": True, "active": active}


def add_desk(db, at, raw, audit):
    fields(raw, ("desk", "label", "audience", "material"), ("lang", "alt_langs"))
    code = ident(raw["desk"])
    label = text(raw["label"], "记者站名称")
    audience = choose(raw["audience"], AUDIENCES, "接收组")
    material = decode_key(raw["material"])
    lang = language(raw["lang"], "主用语种") if "lang" in raw else SOURCE_LANG
    alt_langs = language_list(raw["alt_langs"], "备选语种") if "alt_langs" in raw else []
    if lang in alt_langs:
        fail("languages", "主用语种不能同时列为备选语种")
    if desk(db, code) or db.execute("SELECT 1 FROM secrets WHERE material=?", (material,)).fetchone():
        fail("enrolled", "记者站或材料已登记")
    db.execute(
        "INSERT INTO desks(code,label,audience,material,enrolled,lang,alt_langs) VALUES(?,?,?,?,?,?,?)",
        (code, label, audience, material, at, lang, canonical(alt_langs)),
    )
    open_epoch(db, at, code, 1, material)
    audit.append(db, at, "registry", "desk_enrolled", code,
                 {"audience": audience, "epoch": 1, "lang": lang, "alt_langs": alt_langs})
    return {"desk": code, "epoch": 1, "audience": audience, "lang": lang, "alt_langs": alt_langs}


def set_desk_langs(db, at, raw, audit):
    """值班席事前登记分站的主用语种与允许使用的备选语种。"""
    fields(raw, ("desk",), ("lang", "alt_langs"))
    code = ident(raw["desk"])
    row = desk(db, code)
    if row is None:
        hidden()
    lang = language(raw["lang"], "主用语种") if "lang" in raw else row["lang"]
    alt_langs = language_list(raw["alt_langs"], "备选语种") if "alt_langs" in raw else parse(row["alt_langs"])
    if lang in alt_langs:
        fail("languages", "主用语种不能同时列为备选语种")
    if row["lang"] == lang and parse(row["alt_langs"]) == alt_langs:
        return {"desk": code, "lang": lang, "alt_langs": alt_langs, "changed": False}
    db.execute("UPDATE desks SET lang=?,alt_langs=? WHERE code=?", (lang, canonical(alt_langs), code))
    audit.append(db, at, "registry", "desk_languages_changed", code,
                 {"lang": lang, "alt_langs": alt_langs})
    return {"desk": code, "lang": lang, "alt_langs": alt_langs, "changed": True}


def open_epoch(db, at, code, epoch, material):
    db.execute("INSERT INTO secrets VALUES(?,?,?,?,NULL)", (code, epoch, material, at))
    db.execute("INSERT INTO channels(desk,epoch,head,ack_hash) VALUES(?,?,?,?)", (code, epoch, ZERO, ZERO))


def rotate(db, at, raw, audit):
    fields(raw, ("desk", "material"))
    row = desk(db, raw["desk"])
    if row is None or not row["active"]:
        hidden()
    key = decode_key(raw["material"])
    if db.execute("SELECT 1 FROM secrets WHERE material=?", (key,)).fetchone():
        fail("enrolled", "必须提供全新的记者站材料")
    epoch = row["epoch"] + 1
    db.execute("UPDATE secrets SET closed=? WHERE desk=? AND epoch=?", (at, row["code"], row["epoch"]))
    db.execute("UPDATE desks SET epoch=?,material=? WHERE code=?", (epoch, key, row["code"]))
    open_epoch(db, at, row["code"], epoch, key)
    db.execute("DELETE FROM projection WHERE desk=?", (row["code"],))
    audit.append(db, at, "registry", "desk_rotated", row["code"], {"epoch": epoch})
    return {"desk": row["code"], "epoch": epoch}


def make(key, code, at, action, request, body):
    value = {"format": 1, "actor": code, "at": at, "action": action, "request": request,
             "reference": secrets.token_hex(32), "body": body}
    return value | {"proof": sign(key, "request", value)}


def authenticate(db, raw, at):
    fields(raw, ("format", "actor", "at", "action", "request", "reference", "body", "proof"))
    number(raw["format"], "格式", 1, 1)
    ident(raw["action"], "操作")
    ident(raw["request"], "办理号")
    tracked = digest(raw["reference"])
    sent = number(raw["at"], "发信时刻")
    if not isinstance(raw["body"], dict):
        fail("fields", "传入的办理正文须为对象")
    selected = actor(db, raw["actor"])
    body = {k: value for k, value in raw.items() if k != "proof"}
    expected = sign(selected["secret"] if selected else bytes(32), "request", body)
    if not match(expected, raw["proof"]) or not selected or not selected["active"] or abs(at - sent) > WINDOW:
        fail("authentication", "操作身份或时间无法核对")
    db.execute("INSERT OR IGNORE INTO requests VALUES(?,?,?)", (selected["code"], tracked, at))
    if not db.execute("SELECT changes()").fetchone()[0]:
        fail("replay", "原信封已受理，请生成新信封办理")
    return Actor(selected["code"], selected["role"])


def prune(db, at):
    return db.execute("DELETE FROM requests WHERE at<?", (at - 2 * WINDOW,)).rowcount


def suspend_desk(db, at, raw, audit):
    fields(raw, ("desk", "reason"))
    row = desk(db, raw["desk"])
    if not row:
        hidden()
    reason = text(raw["reason"], "停用原因")
    if not row["active"]:
        return {"desk": row["code"], "epoch": row["epoch"], "changed": False}
    db.execute("UPDATE desks SET active=0 WHERE code=?", (row["code"],))
    db.execute("UPDATE secrets SET closed=? WHERE desk=? AND epoch=?", (at, row["code"], row["epoch"]))
    audit.append(db, at, "registry", "desk_suspended", row["code"], {"epoch": row["epoch"], "reason": reason})
    return {"desk": row["code"], "epoch": row["epoch"], "changed": True}


def restore_desk(db, at, raw, audit):
    fields(raw, ("desk", "material"))
    prior = desk(db, raw["desk"])
    if not prior or prior["active"]:
        fail("station_active", "只能恢复原已停用的记者站")
    key = decode_key(raw["material"])
    if db.execute("SELECT 1 FROM secrets WHERE material=?", (key,)).fetchone():
        fail("enrolled", "恢复必须发放新的材料")
    version = prior["epoch"] + 1
    db.execute("UPDATE desks SET active=1,epoch=?,material=? WHERE code=?", (version, key, prior["code"]))
    open_epoch(db, at, prior["code"], version, key)
    db.execute("DELETE FROM projection WHERE desk=?", (prior["code"],))
    audit.append(db, at, "registry", "desk_restored", prior["code"], {"epoch": version})
    return {"desk": prior["code"], "epoch": version}
