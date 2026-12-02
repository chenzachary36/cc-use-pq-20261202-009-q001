"""以可重试的私有目录交接领取件、正文包和签收。"""

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat

from . import files, packet
from .format import Problem, digest, fail, fields, hash_of, ident
from .transport import path_ready


@contextmanager
def custody(folder):
    location = path_ready(Path(folder) / "placeholder").parent
    lock = location / ".pressmesh.lock"
    fd = os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+b") as lease:
        info = os.fstat(lease.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            fail("courier", "交接目录锁定文件不符合私有约定")
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("courier_busy", "正在办理上一份交接，请稍后重试")
        yield location


def present(path):
    return path.exists() or path.is_symlink()


def write_once(path, value):
    if present(path):
        if files.load(path) != value:
            fail("courier_conflict", "交接文件编号已对应其他内容")
        return False
    files.save(path, value)
    return True


def package(raw, parent, purpose):
    return {"format": 1, "purpose": purpose, "previous": parent, "message": raw}


def unpack(raw, purpose):
    fields(raw, ("format", "purpose", "previous", "message"))
    if type(raw["format"]) is not int or raw["format"] != 1 or raw["purpose"] != purpose:
        fail("courier", "交接方向或格式不相符")
    if raw["previous"] is not None:
        digest(raw["previous"])
    message = fields(raw["message"], ("value", "proof"))
    if not isinstance(message["value"], dict):
        fail("courier", "交接消息缺少原始签章")
    digest(message["proof"])
    if (purpose == "pull") != (raw["previous"] is None):
        fail("courier", "交接文件前序标记与方向不符")
    return raw


def edge_prepare(edge, directory, ticket, limit):
    name = ident(ticket, "交接号")
    with custody(directory) as folder:
        request_file = folder / (name + ".pull.local.json")
        if present(request_file):
            raw = unpack(files.load(request_file), "pull")
            value = raw["message"]["value"]
            if (value.get("desk"), value.get("epoch")) != (edge.code, edge.epoch):
                fail("courier_conflict", "交接号已被另一记者站或代次占用")
            saved = packet.poll_value(edge.key, raw["message"], value.get("at", 0))
            if saved["limit"] != limit:
                fail("courier_conflict", "重复交接须沿用原领取件的批量")
            return {"ticket": name, "request": hash_of(raw), "state": "existing"}
        raw = package(edge.request(limit), None, "pull")
        write_once(request_file, raw)
        return {"ticket": name, "request": hash_of(raw), "state": "prepared"}


def hub_dispatch(hub, directory, ticket):
    name = ident(ticket, "交接号")
    with custody(directory) as folder:
        incoming = unpack(files.load(folder / (name + ".pull.local.json")), "pull")
        checksum = hash_of(incoming)
        output = folder / (name + ".dispatch.local.json")
        if present(output):
            raw = unpack(files.load(output), "dispatch")
            if raw["previous"] != checksum:
                fail("courier_conflict", "已准备的投递对应另一领取件")
            return {"ticket": name, "dispatch": hash_of(raw), "state": "existing"}
        response = hub.send(incoming["message"])
        raw = package(response, checksum, "dispatch")
        write_once(output, raw)
        return {"ticket": name, "dispatch": hash_of(raw), "state": "prepared"}


def edge_accept(edge, directory, ticket):
    name = ident(ticket, "交接号")
    with custody(directory) as folder:
        incoming = unpack(files.load(folder / (name + ".dispatch.local.json")), "dispatch")
        request = unpack(files.load(folder / (name + ".pull.local.json")), "pull")
        if incoming["previous"] != hash_of(request):
            fail("courier_conflict", "投递件与原领取文件不相符")
        packet_hash = hash_of(incoming["message"])
        destination = folder / (name + ".ack.local.json")
        if present(destination):
            raw = unpack(files.load(destination), "ack")
            if raw["previous"] != hash_of(incoming) or raw["message"] != edge.resume_ack(packet_hash):
                fail("courier_conflict", "出站确认和本机持久记录不相符")
            return {"ticket": name, "through": raw["message"]["value"]["through"], "state": "existing"}
        try:
            acknowledged = edge.resume_ack(packet_hash)
        except Problem as error:
            if error.code != "not_visible":
                raise
            acknowledged = edge.apply(incoming["message"])
        raw = package(acknowledged, hash_of(incoming), "ack")
        write_once(destination, raw)
        return {"ticket": name, "through": acknowledged["value"]["through"], "state": "prepared"}


def hub_accept(hub, directory, ticket):
    name = ident(ticket, "交接号")
    with custody(directory) as folder:
        sent = unpack(files.load(folder / (name + ".dispatch.local.json")), "dispatch")
        reply = unpack(files.load(folder / (name + ".ack.local.json")), "ack")
        if reply["previous"] != hash_of(sent) or reply["message"]["value"].get("packet") != hash_of(sent["message"]):
            fail("courier_conflict", "持久确认不属于当前交接")
        confirmed = hub.confirm(reply["message"])
        return {"ticket": name} | confirmed
