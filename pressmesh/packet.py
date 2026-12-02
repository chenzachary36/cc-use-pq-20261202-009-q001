"""离线中继数据包、连续序号和持久确认的协议。"""

import secrets

from .format import ZERO, choose, digest, fail, fields, hash_of, ident, match, number, sign, text, MAX_SEQ

MAX_BATCH = 18
LEASE = 300
SKEW = 30


def envelope(key, purpose, value):
    return {"value": value, "proof": sign(key, purpose, value)}


def authenticate(key, purpose, raw):
    fields(raw, ("value", "proof"))
    value = raw["value"]
    if not isinstance(value, dict) or not match(sign(key, purpose, value), raw["proof"]):
        fail("packet_proof", "消息未通过记者站签章核对")
    return value


def credential(raw):
    from .format import decode_key
    fields(raw, ("desk", "epoch", "material"))
    return ident(raw["desk"]), number(raw["epoch"], "代次", 1), decode_key(raw["material"])


def poll(desk, epoch, key, at, limit):
    value = {"format": 1, "desk": desk, "epoch": epoch, "at": at, "limit": limit,
             "reference": secrets.token_hex(32)}
    return envelope(key, "pull", value)


def poll_value(key, raw, at):
    value = authenticate(key, "pull", raw)
    fields(value, ("format", "desk", "epoch", "at", "limit", "reference"))
    base(value)
    digest(value["reference"])
    number(value["limit"], "批量", 1, MAX_BATCH)
    if abs(at - value["at"]) > 180:
        fail("poll_expired", "请以当前时刻重新签出领取请求")
    return value


def base(value):
    number(value["format"], "格式", 1, 1)
    ident(value["desk"], "记者站")
    number(value["at"], "时刻")
    number(value["epoch"], "代次", 1)


def item(value):
    if value is None:
        return
    if not isinstance(value, dict):
        fail("fields", "投递内容须为对象")
    kind = choose(value.get("kind"), {"show", "hide"}, "变更类型")
    base_fields = ("kind", "story", "revision")
    fields(value, base_fields + ("session", "title", "body", "released", "until") if kind == "show" else base_fields)
    ident(value["story"])
    number(value["revision"], "版本", 1, MAX_SEQ)
    if kind == "show":
        ident(value["session"])
        text(value["title"], "标题", 120)
        text(value["body"], "正文", 3200)
        released = number(value["released"], "发布时间")
        number(value["until"], "授予截止", released + 1)


def frame(raw):
    fields(raw, ("link", "item"))
    link = fields(raw["link"], ("sequence", "previous", "content"))
    number(link["sequence"], "序号", 1, MAX_SEQ)
    digest(link["previous"])
    digest(link["content"])
    item(raw["item"])
    if raw["item"] is not None and hash_of(raw["item"]) != link["content"]:
        fail("packet_content", "投递内容与链路承诺不符")
    return hash_of(link)


def batch(key, raw, at):
    value = authenticate(key, "dispatch", raw)
    fields(value, ("format", "desk", "epoch", "at", "serial", "until", "from_seq", "through", "tip", "base", "head", "frames"))
    base(value)
    number(value["serial"], "回包序号", 1, MAX_SEQ)
    number(value["until"], "读期", value["at"], value["at"] + LEASE)
    from_seq = number(value["from_seq"], "起点", 0, MAX_SEQ)
    end = number(value["through"], "终点", from_seq, MAX_SEQ)
    number(value["tip"], "中心水位", end, MAX_SEQ)
    if value["at"] > at + SKEW or at >= value["until"]:
        fail("batch_expired", "该投递件的本机使用期限已结束或时钟偏差过大")
    items = value["frames"]
    if not isinstance(items, list) or len(items) != end - from_seq or len(items) > MAX_BATCH:
        fail("batch_range", "批次与实际序号不一致")
    parent = digest(value["base"])
    if not from_seq and parent != ZERO:
        fail("batch_range", "流起点的摘要不符")
    for offset, entry in enumerate(items, from_seq + 1):
        proof = frame(entry)
        if entry["link"]["sequence"] != offset or entry["link"]["previous"] != parent:
            fail("batch_chain", "批内链路不连续")
        if entry["item"] is not None and entry["item"]["kind"] == "show" and (
            entry["item"]["released"] > value["at"] or entry["item"]["until"] <= value["at"]
        ):
            fail("batch_window", "该正文在签收文件产生时没有有效刊发权")
        parent = proof
    if parent != digest(value["head"]):
        fail("batch_chain", "批次末端摘要不一致")
    return value


def acknowledgement(key, code, epoch, at, packet_hash, through, head, applied_from):
    return envelope(key, "ack", {"format": 1, "desk": code, "epoch": epoch, "at": at,
                                 "packet": packet_hash, "through": through, "head": head, "applied_from": applied_from})


def ack_value(key, raw):
    value = authenticate(key, "ack", raw)
    fields(value, ("format", "desk", "epoch", "at", "packet", "through", "head", "applied_from"))
    base(value)
    digest(value["packet"])
    digest(value["head"])
    number(value["through"], "确认水位", 0, MAX_SEQ)
    number(value["applied_from"], "应用起点", 0, value["through"])
    return value
