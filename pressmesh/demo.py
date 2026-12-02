"""演示流动采访站的延迟时序与中心确认链。"""

from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time

from .edge.reader import Edge
from .format import Problem, encode_key
from .hub.console import Hub
from .hub.registry import make
from .storage import EDGE, HUB, Store


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Session:
    def __init__(self, folder, now):
        self.clock, self.folder = Clock(now), Path(folder)
        storage = Store(self.folder / "dispatch.sqlite", HUB)
        storage.initialise()
        self.hub = Hub(storage, secrets.token_bytes(32), self.clock)
        self.people = {}
        for role in ("editor", "reviewer", "auditor"):
            material = secrets.token_bytes(32)
            self.people[role] = material
            self.hub.manage("add-actor", {"actor": role, "role": role, "material": encode_key(material)})

    def add(self, code, audience, lang="zh", alt_langs=()):
        material = encode_key(secrets.token_bytes(32))
        self.hub.manage("add-desk", {
            "desk": code, "label": code, "audience": audience, "material": material,
            "lang": lang, "alt_langs": list(alt_langs),
        })
        store = Store(self.folder / (code + ".sqlite"), EDGE)
        store.initialise()
        return Edge(store, {"desk": code, "material": material, "epoch": 1}, self.clock)

    def set_langs(self, edge, lang=None, alt_langs=None):
        body = {"desk": edge.code}
        if lang is not None:
            body["lang"] = lang
        if alt_langs is not None:
            body["alt_langs"] = list(alt_langs)
        return self.hub.manage("set-desk-langs", body)

    def ask(self, role, action, body, request=None):
        envelope = make(self.people[role], role, self.clock.now, action, request or ("req-" + secrets.token_hex(12)), body)
        return self.hub.operation(envelope)

    def draft(self, code, content, audiences, embargo, base=None):
        value = {"story": code, "session": "field-visit", "title": "走访合成简报",
                 "body": content, "audiences": audiences, "embargo": embargo}
        if base:
            value["base"] = base
        self.ask("editor", "draft", value)
        return self.ask("reviewer", "review", {"story": code, "revision": (base or 0) + 1, "accept": True})

    def translate(self, story, lang, content, audiences, fact=1, embargo=None, base=None,
                  accept=True, reason=None):
        value = {"story": story, "lang": lang, "fact": fact, "title": lang + " 译题",
                 "body": content, "audiences": audiences,
                 "embargo": self.clock.now if embargo is None else embargo}
        if base is not None:
            value["base"] = base
        drafted = self.ask("editor", "translation-draft", value)
        if accept:
            reviewed = self.ask("reviewer", "translation-review",
                                {"story": story, "lang": lang, "revision": drafted["revision"], "accept": True})
        else:
            reviewed = self.ask("reviewer", "translation-review",
                                {"story": story, "lang": lang, "revision": drafted["revision"],
                                 "accept": False, "reason": reason or "对应事实已更正"})
        return drafted, reviewed

    def setup(self, *nodes):
        self.ask("editor", "create-session", {"session": "field-visit", "title": "合成交流场次"})
        for edge in nodes:
            self.ask("reviewer", "subscribe", {"desk": edge.code, "session": "field-visit",
                                             "starts": self.clock.now, "ends": self.clock.now + 900})

    def pull(self, edge, limit=18):
        value = self.hub.send(edge.request(limit))
        ack = edge.apply(value)
        return value, self.hub.confirm(ack)


def assertion(value, message):
    if not value:
        raise RuntimeError(message)


def scenario(flow, media, guests):
    start = flow.clock.now
    flow.setup(media, guests)
    flow.draft("field-note", "原定采访集合地点", ["press", "guests"], start + 10)
    waiting, _ = flow.pull(media)
    assertion(waiting["value"]["frames"] == [] and media.list({})["items"] == [], "解禁前出现了简报")
    flow.clock.now += 11
    flow.pull(media)
    assertion(media.read({"story": "field-note"})["revision"] == 1, "首次投递未保存")
    flow.draft("field-note", "记者站更正集合地点", ["press"], flow.clock.now, 1)
    outdated, _ = flow.pull(guests)
    assertion(all(row["item"] is None or row["item"]["kind"] == "hide" for row in outdated["value"]["frames"]),
              "延迟收件仍取得了无权材料")
    sent, acked = flow.pull(media)
    assertion(acked["advanced"] and media.read({"story": "field-note"})["revision"] == 2, "更正未取得实收")
    flow.ask("reviewer", "retract", {"story": "field-note", "reason": "合成场次取消"})
    flow.pull(media)
    report = flow.hub.check()
    assertion(report["ok"] and media.check()["ok"] and guests.check()["ok"], "中继账本未通过核验")
    try:
        media.read({"story": "field-note"})
    except Problem as error:
        assertion(error.code == "not_visible", "撤回失败")
    else:
        raise RuntimeError("已撤回简报仍在可读架")
    return {"embargo_held": True, "corrected_revision": 2, "guest_redacted": True,
            "withdrawn": True, "through": sent["value"]["through"], "counts": report["counts"]}


def demo():
    with TemporaryDirectory(prefix="pressmesh-demo-") as name:
        flow = Session(name, int(time.time()))
        return scenario(flow, flow.add("media-room", "press"), flow.add("guest-room", "guests"))


def multilingual_scenario(flow):
    """一组事实更正下的三种分站处境：可用备选、禁止备选、不同步译文。"""
    start = flow.clock.now
    source_reader = flow.add("source-room", "press", lang="zh")
    alt_ok = flow.add("alt-ok-room", "guests", lang="fr", alt_langs=("en",))
    alt_off = flow.add("alt-off-room", "guests", lang="fr", alt_langs=())
    lag = flow.add("sync-lag-room", "press", lang="ja", alt_langs=())
    flow.setup(source_reader, alt_ok, alt_off, lag)

    flow.draft("lang-brief", "事实一：集合地点东门，时间09:00", ["press", "guests"], start + 10)
    flow.clock.now += 11
    flow.translate("lang-brief", "fr", "FR-1: porte Est, 09:00", ["guests"], fact=1, embargo=flow.clock.now)
    flow.translate("lang-brief", "en", "EN-1: East Gate, 09:00", ["press", "guests"], fact=1, embargo=flow.clock.now)
    flow.translate("lang-brief", "ja", "JA-1: 東門 09:00", ["press"], fact=1, embargo=flow.clock.now)
    for edge in (source_reader, alt_ok, alt_off, lag):
        flow.pull(edge)
    assertion(source_reader.read({"story": "lang-brief"})["revision"] == 1, "原文首次版本未送达")
    assertion(alt_ok.read({"story": "lang-brief"})["language"] == "fr", "主用语种译稿未送达")

    # 同一事实更正只办理一次，立即刊发。
    flow.draft("lang-brief", "事实二：集合地点改为北门，时间10:30", ["press", "guests"],
               flow.clock.now, 1)
    for edge in (source_reader, alt_ok, alt_off, lag):
        flow.pull(edge)
    assertion(source_reader.read({"story": "lang-brief"})["body"].startswith("事实二"), "原文未立即切换到更正事实")
    for edge in (alt_ok, alt_off, lag):
        view = edge.read({"story": "lang-brief"})
        assertion(view.get("status") == "translation_expired", "旧译文失效提示缺失: %r" % view)
        assertion("body" not in view and "title" not in view, "失效提示泄露稿件详情")

    # 可用备选：alt-ok 事前允许 en，且 en 新译稿对 guests 获准。
    _, reviewed = flow.translate("lang-brief", "en", "EN-2: NORTH Gate, 10:30", ["guests"],
                                  fact=2, base=1, embargo=flow.clock.now)
    assertion(reviewed["in_sync"] is True, "新译稿应与当前事实同步")
    flow.pull(alt_ok)
    alt_view = alt_ok.read({"story": "lang-brief"})
    assertion(alt_view["language"] == "en" and alt_view["alternative"] is True
              and alt_view["fact_revision"] == 2 and "NORTH" in alt_view["body"], "备选正文未按策略上架")
    again, _ = flow.pull(alt_off)
    assertion(again["value"]["frames"] == [], "禁止备选的分站不应收到备选语种")
    assertion(alt_off.read({"story": "lang-brief"})["status"] == "translation_expired", "禁止备选分站状态错误")

    # 不同步译文：迟到的 ja 旧事实译稿可以继续复核并批准，但不能挤掉正确事实。
    _, rejected = flow.translate("lang-brief", "ja", "JA-2 旧事实改译", ["press"], fact=1,
                                 base=1, accept=False, reason="对应事实已更正")
    assertion(rejected["state"] == "declined" and rejected["in_sync"] is False, "不同步译稿应可独立驳回")
    _, approved_old = flow.translate("lang-brief", "ja", "JA-3 旧事实译文", ["press"], fact=1,
                                      base=2, embargo=flow.clock.now)
    assertion(approved_old["state"] == "approved" and approved_old["in_sync"] is False, "旧事实译稿批准状态错误")
    late, _ = flow.pull(lag)
    assertion(late["value"]["frames"] == [], "旧事实译稿不得产生新的上架事件")
    lag_view = lag.read({"story": "lang-brief"})
    assertion(lag_view["status"] == "translation_expired" and lag_view["fact_revision"] == 2,
              "不同步译稿挤掉了已发布事实")

    report = flow.hub.check()
    assertion(report["ok"], "多语种中心账本未通过核验: %s" % report.get("findings"))
    for edge in (source_reader, alt_ok, alt_off, lag):
        assertion(edge.check()["ok"], "分站账本未通过核验")
    evidence = flow.ask("auditor", "desk-delivery",
                        {"desk": alt_ok.code, "story": "lang-brief", "limit": 50})
    languages = {(item["kind"], item["language"], item["fact_revision"]) for item in evidence["items"]}
    assertion(("translation", "fr", 1) in languages and ("notice", "fr", 2) in languages
              and ("translation", "en", 2) in languages, "实收证据缺少语种/事实版本区分")
    return {"source_fact": 2, "alternative": "en", "alternative_station": alt_ok.code,
            "forbidden_station": alt_off.code, "stale_translation_station": lag.code,
            "evidence_events": len(evidence["items"]), "hub_counts": report["counts"]}


def demo_multilingual():
    with TemporaryDirectory(prefix="pressmesh-multi-") as name:
        flow = Session(name, int(time.time()))
        return multilingual_scenario(flow)
