"""多语种发布回归：一组事实更正下的可用备选、禁止备选与不同步译文。

覆盖编辑/复核/记者站现有办理路径（签名办理 + 领取同步 + 架面阅读 + 实收证据），
以及迟到旧译文包、译法-only 更新、未来刊发时刻和 CLI 接线。
"""

import contextlib
import io
import json
import time

from pressmesh import files
from pressmesh.edge import shelf as edge_shelf
from pressmesh.format import canonical, parse
from pressmesh.storage import EDGE, HUB, Store
from pressmesh.edge.reader import Edge
from pressmesh.hub.console import Hub
from pressmesh.__main__ import main as cli_main

from support import RelayCase


class MultilingualCorrectionTests(RelayCase):
    def setUp(self):
        super().setUp()
        # 三个分站对应同一组事实更正的三种处境；press-room 沿用默认原文语种。
        self.alt_ok = self.flow.add("alt-ok-room", "guests", lang="fr", alt_langs=("en",))
        self.alt_off = self.flow.add("alt-off-room", "guests", lang="fr", alt_langs=())
        self.lag = self.flow.add("sync-lag-room", "press", lang="ja", alt_langs=())
        self.t = self.clock.now

    def drain(self, *edges):
        for edge in edges:
            self.flow.pull(edge)

    def notice_view(self, edge, story="briefing"):
        return edge.read({"story": story})

    def test_one_correction_three_station_outcomes(self):
        self.flow.setup(self.press, self.alt_ok, self.alt_off, self.lag)
        # 事实一（原文），并配齐三种语言的事实一译稿。
        self.put("briefing", "事实一：集合地点东门，时间09:00",
                 audience=("press", "guests"), embargo=self.t)
        self.flow.translate("briefing", "fr", "FR-1: porte Est, 09:00", ["guests"], fact=1)
        self.flow.translate("briefing", "en", "EN-1: East Gate, 09:00",
                            ["press", "guests"], fact=1)
        self.flow.translate("briefing", "ja", "JA-1: 東門 09:00", ["press"], fact=1)
        self.drain(self.press, self.alt_ok, self.alt_off, self.lag)

        self.assertEqual(self.read()["body"], "事实一：集合地点东门，时间09:00")
        fr_view = self.alt_ok.read({"story": "briefing"})
        self.assertEqual((fr_view["language"], fr_view["fact_revision"], fr_view["revision"]),
                         ("fr", 1, 1))
        self.assertIn("FR-1", fr_view["body"])
        self.assertEqual(self.alt_off.read({"story": "briefing"})["body"],
                         "FR-1: porte Est, 09:00")
        ja_view = self.lag.read({"story": "briefing"})
        self.assertEqual((ja_view["language"], ja_view["fact_revision"]), ("ja", 1))
        self.assertIn("JA-1", ja_view["body"])

        # 同一事实更正只办理一次，立即刊发；新事实版本为 2。
        self.put("briefing", "事实二：集合地点改为北门，时间10:30",
                 audience=("press", "guests"), embargo=self.t, base=1)
        self.drain(self.press, self.alt_ok, self.alt_off, self.lag)

        # 能读原文的记者立即拿到正确事实，不等任何译稿。
        source = self.read()
        self.assertEqual((source["language"], source["revision"], source["fact_revision"]),
                         ("zh", 2, 2))
        self.assertIn("北门", source["body"])

        # 三个译稿主用站都先收到“原译文失效”提示，提示不含标题与正文。
        for edge in (self.alt_ok, self.alt_off, self.lag):
            view = self.notice_view(edge)
            self.assertFalse(view["available"])
            self.assertEqual(view["status"], "translation_expired")
            self.assertEqual(view["fact_revision"], 2)
            self.assertNotIn("body", view)
            self.assertNotIn("title", view)
            items = edge.list({})["items"]
            notice = next(item for item in items if item["state"] == "notice")
            self.assertEqual(notice["language"], {"alt-ok-room": "fr", "alt-off-room": "fr",
                                                  "sync-lag-room": "ja"}[edge.code])
            self.assertNotIn("title", notice)
            self.assertNotIn("body", notice)

        # 中心队列里的失效帧本身只有标识与状态，没有任何稿件详情。
        with self.flow.hub.store.transaction() as db:
            rows = db.execute(
                "SELECT event FROM queue WHERE desk=? ORDER BY seq", (self.alt_ok.code,)).fetchall()
            payloads = [parse(r["event"])["item"] for r in rows]
        expired = next(item for item in payloads
                       if item["kind"] == "notice" and item["lang"] == "fr"
                       and item["status"] == "expired")
        self.assertEqual(set(expired.keys()),
                         {"kind", "story", "lang", "revision", "fact", "session", "status"})
        self.assertNotIn("FR-1", canonical(expired).decode())

        # 情形一：可用备选。alt-ok 事前允许 en，且 en 的事实二译稿对 guests 获准。
        drafted, reviewed = self.flow.translate(
            "briefing", "en", "EN-2: meet at NORTH Gate, 10:30", ["guests"], fact=2, base=1)
        self.assertEqual(drafted["revision"], 2)
        self.assertTrue(reviewed["in_sync"])
        self.assertEqual(reviewed["live_fact"], 2)
        self.drain(self.alt_ok)
        alt_view = self.alt_ok.read({"story": "briefing"})
        self.assertTrue(alt_view["alternative"])
        self.assertEqual(alt_view["language"], "en")
        self.assertEqual((alt_view["fact_revision"], alt_view["revision"]), (2, 2))
        self.assertIn("NORTH", alt_view["body"])
        listing = {item["language"]: item for item in self.alt_ok.list({})["items"]}
        self.assertEqual(listing["fr"]["state"], "notice")
        self.assertEqual(listing["en"]["state"], "content")
        self.assertTrue(listing["en"]["alternative"])

        # 情形二：禁止备选。alt-off 没有任何备选语种，新译稿批准也不为它产生事件。
        empty, _ = self.flow.pull(self.alt_off)
        self.assertEqual(empty["value"]["frames"], [])
        blocked = self.alt_off.read({"story": "briefing"})
        self.assertEqual(blocked["status"], "translation_expired")
        self.assertEqual(self.alt_off.list({})["items"][0]["language"], "fr")
        evidence_off = self.flow.ask("auditor", "desk-delivery",
                                      {"desk": self.alt_off.code, "story": "briefing", "limit": 50})
        self.assertNotIn("en", [item["language"] for item in evidence_off["items"]
                                if item["kind"] == "translation"])

        # 情形三：不同步译文。迟到的 ja 旧事实译稿可继续复核：先独立驳回一份。
        _, rejected = self.flow.translate(
            "briefing", "ja", "JA-2 旧事实改译", ["press"], fact=1, base=1,
            accept=False, reason="集合事实已更正，须译事实二")
        self.assertEqual(rejected["state"], "declined")
        self.assertFalse(rejected["in_sync"])
        # 再批准一份绑定旧事实的迟到译稿：批准可以，但不能挤掉已发布的正确事实。
        _, approved_old = self.flow.translate(
            "briefing", "ja", "JA-3 旧事实译文", ["press"], fact=1, base=2)
        self.assertEqual(approved_old["state"], "approved")
        self.assertFalse(approved_old["in_sync"])
        self.assertEqual(approved_old["live_fact"], 2)
        stale_batch, _ = self.flow.pull(self.lag)
        self.assertEqual(stale_batch["value"]["frames"], [])
        lag_view = self.lag.read({"story": "briefing"})
        self.assertEqual(lag_view["status"], "translation_expired")
        self.assertEqual(lag_view["fact_revision"], 2)
        with self.lag.store.transaction() as db:
            shelf_rows = db.execute(
                "SELECT lang,state,status,fact,body FROM shelf WHERE story='briefing'").fetchall()
        self.assertEqual(len(shelf_rows), 1)
        self.assertEqual((shelf_rows[0]["lang"], shelf_rows[0]["state"], shelf_rows[0]["status"],
                         shelf_rows[0]["fact"]), ("ja", "notice", "expired", 2))
        self.assertIsNone(shelf_rows[0]["body"])

        # 复核工作台与历史能看到译稿绑定的事实版本及同步状态。
        work = self.flow.ask("reviewer", "translation-work", {})
        self.assertEqual(work["items"], [])
        history = self.flow.ask("auditor", "translation-history",
                               {"story": "briefing", "lang": "ja", "limit": 20})
        by_rev = {item["revision"]: item for item in history["items"]}
        self.assertEqual(by_rev[3]["state"], "approved")
        self.assertFalse(by_rev[3]["in_sync"])
        self.assertEqual(by_rev[3]["fact_revision"], 1)
        self.assertFalse(by_rev[1]["in_sync"])
        self.assertEqual(by_rev[1]["fact_revision"], 1)
        detail = self.flow.ask("reviewer", "view-translation",
                               {"story": "briefing", "lang": "ja", "revision": 3})
        self.assertEqual(detail["translation"]["fact_revision"], 1)
        self.assertEqual(detail["translation"]["live_fact"], 2)

        # 实收证据可区分每个站实际收了哪一语种的哪个事实版本、是否只有提示。
        evidence_ok = self.flow.ask("auditor", "desk-delivery",
                                    {"desk": self.alt_ok.code, "story": "briefing", "limit": 50})
        received = {(item["kind"], item["language"], item["fact_revision"])
                    for item in evidence_ok["items"]}
        self.assertIn(("translation", "fr", 1), received)
        self.assertIn(("notice", "fr", 2), received)
        self.assertIn(("translation", "en", 2), received)
        for item in evidence_ok["items"]:
            self.assertIsNotNone(item["confirmed_payload"],
                                 "已同步批次的事件应能核对到实际应用的签收")
        evidence_lag = self.flow.ask("auditor", "desk-delivery",
                                     {"desk": self.lag.code, "story": "briefing", "limit": 50})
        kinds_lag = [(i["kind"], i["language"], i["fact_revision"]) for i in evidence_lag["items"]]
        self.assertIn(("notice", "ja", 2), kinds_lag)
        self.assertNotIn(("translation", "ja", 2), kinds_lag)

        # 中心与各分站账本全部通过一致性核验。
        self.assertTrue(self.flow.hub.check()["ok"])
        for edge in (self.press, self.alt_ok, self.alt_off, self.lag):
            self.assertTrue(edge.check()["ok"], edge.code)

    def test_alternative_also_requires_language_authorized_for_station_audience(self):
        audience_ok = self.flow.add("aud-ok-room", "guests", lang="fr", alt_langs=("en",))
        audience_blocked = self.flow.add("aud-block-room", "press", lang="fr", alt_langs=("en",))
        self.flow.setup(audience_ok, audience_blocked)
        self.put("briefing", "事实一", audience=("press", "guests"), embargo=self.t)
        self.put("briefing", "事实二：北门", audience=("press", "guests"),
                 embargo=self.t, base=1)
        # en 的事实二译稿只对 guests 获准。
        self.flow.translate("briefing", "en", "EN-2 guests only", ["guests"], fact=2, base=None)
        self.drain(audience_ok, audience_blocked)
        ok_view = audience_ok.read({"story": "briefing"})
        self.assertEqual((ok_view["language"], ok_view["alternative"]), ("en", True))
        blocked_view = audience_blocked.read({"story": "briefing"})
        self.assertEqual(blocked_view["status"], "translation_pending")
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(audience_blocked.check()["ok"])

    def test_wording_only_translation_revision_stays_on_same_fact(self):
        word = self.flow.add("word-room", "press", lang="en", alt_langs=())
        self.flow.setup(self.press, word)
        self.put("briefing", "原文事实不变", audience=("press",), embargo=self.t)
        self.flow.translate("briefing", "en", "EN wording v1", ["press"], fact=1)
        self.drain(self.press, word)
        self.assertEqual(word.read({"story": "briefing"})["body"], "EN wording v1")
        # 只改译法：同一事实版本上出新译稿，事实线不前进，其他语种/原文继续用事实一。
        self.flow.translate("briefing", "en", "EN wording v2 润色", ["press"], fact=1, base=1)
        self.flow.pull(word)
        updated = word.read({"story": "briefing"})
        self.assertEqual(updated["body"], "EN wording v2 润色")
        self.assertEqual((updated["fact_revision"], updated["revision"]), (1, 2))
        self.assertEqual(self.read()["revision"], 1)
        with self.flow.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT max(revision) AS m FROM stories WHERE code='briefing'")
                             .fetchone()["m"], 1)
        history = self.flow.ask("auditor", "translation-history",
                               {"story": "briefing", "lang": "en"})
        self.assertEqual([item["revision"] for item in history["items"]], [1, 2])
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(word.check()["ok"])

    def test_old_translation_remains_readable_until_correction_embargo(self):
        future = self.flow.add("future-room", "guests", lang="fr", alt_langs=())
        self.flow.setup(future)
        self.put("briefing", "事实一：东门", audience=("guests",), embargo=self.t)
        self.flow.translate("briefing", "fr", "FR-1 东门", ["guests"], fact=1)
        self.flow.pull(future)
        self.assertEqual(future.read({"story": "briefing"})["fact_revision"], 1)
        # 更正已批准但刊发时刻在 45 秒后。
        self.put("briefing", "事实二：北门", audience=("guests",),
                 embargo=self.t + 45, base=1)
        self.clock.now = self.t + 44
        waiting, _ = self.flow.pull(future)
        self.assertEqual(waiting["value"]["frames"], [])
        self.assertEqual(future.read({"story": "briefing"})["body"], "FR-1 东门")
        self.clock.now += 1
        self.flow.pull(future)
        view = future.read({"story": "briefing"})
        self.assertEqual(view["status"], "translation_expired")
        self.assertEqual(view["fact_revision"], 2)
        # 新译稿随后批准并同步，站点恢复可读。
        self.flow.translate("briefing", "fr", "FR-2 北门", ["guests"], fact=2, base=1,
                             embargo=self.clock.now)
        self.flow.pull(future)
        recovered = future.read({"story": "briefing"})
        self.assertEqual((recovered["language"], recovered["fact_revision"]), ("fr", 2))
        self.assertIn("FR-2", recovered["body"])
        self.assertTrue(future.check()["ok"])

    def test_late_old_translation_package_cannot_reshelve_after_invalidation(self):
        late = self.flow.add("late-room", "press", lang="en", alt_langs=())
        self.flow.setup(late)
        self.put("briefing", "旧事实正文", audience=("press",), embargo=self.t)
        self.flow.translate("briefing", "en", "OLD EN fact-one body", ["press"], fact=1)

        # 旧译文投递包已在中心签出，但终端一直没有办理。
        old_packet = self.flow.hub.send(late.request())
        old_translation_item = old_packet["value"]["frames"][1]["item"]
        self.assertEqual(old_translation_item["kind"], "translation")
        self.assertEqual(old_translation_item["fact"], 1)

        # 事实更正生效；终端先同步到失效提示（旧正文截面在新批次中被掩码为承诺）。
        self.put("briefing", "新事实正文", audience=("press",), embargo=self.t, base=1)
        fresh, receipt = self.flow.pull(late)
        self.assertEqual(receipt["through"], 3)
        self.assertIsNone(fresh["value"]["frames"][1]["item"])
        self.assertEqual(fresh["value"]["frames"][2]["item"]["kind"], "notice")
        view = late.read({"story": "briefing"})
        self.assertEqual(view["status"], "translation_expired")

        # 之后才把之前生成的旧译文包交给终端：批次序号已旧，直接拒绝续架。
        with self.error("packet_order"):
            late.apply(old_packet)
        still = late.read({"story": "briefing"})
        self.assertEqual(still["status"], "translation_expired")

        with late.store.transaction() as db:
            rows = db.execute("SELECT state,fact,body FROM shelf WHERE story='briefing'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "notice")
        self.assertIsNone(rows[0]["body"])

        # 折算规则本身：更高事实的提示在位时，旧事实正文被判定 skip。
        current = {"story": "briefing", "lang": "en", "state": "notice", "fact": 2,
                   "revision": 1}
        action, _ = edge_shelf.transition(current, old_translation_item, 99)
        self.assertEqual(action, "skip")
        self.assertTrue(late.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_reviewer_work_queue_reports_bound_fact_and_sync(self):
        self.flow.setup(self.press)
        self.put("briefing", "事实一", audience=("press",), embargo=self.t)
        self.put("briefing", "事实二更正", audience=("press",), embargo=self.t, base=1)
        self.flow.ask("editor", "translation-draft", {
            "story": "briefing", "lang": "de", "fact": 2, "title": "DE 译题",
            "body": "DE body", "audiences": ["press"], "embargo": self.t})
        self.flow.ask("editor", "translation-draft", {
            "story": "briefing", "lang": "fr", "fact": 1, "title": "FR 译题",
            "body": "FR body", "audiences": ["press"], "embargo": self.t})
        work = self.flow.ask("reviewer", "translation-work", {"limit": 10})
        by_lang = {item["lang"]: item for item in work["items"]}
        self.assertEqual(set(by_lang), {"de", "fr"})
        self.assertEqual((by_lang["de"]["fact_revision"], by_lang["de"]["live_fact"],
                          by_lang["de"]["in_sync"]), (2, 2, True))
        self.assertEqual((by_lang["fr"]["fact_revision"], by_lang["fr"]["live_fact"],
                          by_lang["fr"]["in_sync"]), (1, 2, False))
        # 复核席可以独立驳回不同步的 fr 译稿，且不影响已生效的事实二。
        declined = self.flow.ask("reviewer", "translation-review",
                                 {"story": "briefing", "lang": "fr", "revision": 1,
                                  "accept": False, "reason": "对应事实版本已被更正取代"})
        self.assertEqual(declined["state"], "declined")
        with self.flow.hub.store.transaction() as db:
            self.assertEqual(db.execute("SELECT live FROM stories WHERE code='briefing'")
                             .fetchone()["live"], 2)
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_desk_language_policy_change_reprojects_reading_view(self):
        self.flow.setup(self.guests)
        self.put("briefing", "事实一原文", audience=("guests",), embargo=self.t)
        self.flow.pull(self.guests)
        self.assertEqual(self.guests.read({"story": "briefing"})["language"], "zh")

        # 值班席事前把 guest-room 主用语种改为 fr、允许 en 备选；中心立即重投影。
        changed = self.flow.hub.manage("set-desk-langs", {
            "desk": self.guests.code, "lang": "fr", "alt_langs": ["en"]})
        self.assertTrue(changed["changed"])
        self.drain(self.guests)
        pending = self.guests.read({"story": "briefing"})
        self.assertEqual((pending["language"], pending["status"]), ("fr", "translation_pending"))
        self.assertEqual([item["language"] for item in self.guests.list({})["items"]], ["fr"])

        # fr 译稿到齐并批准后，站点读到主用语种正文。
        self.flow.translate("briefing", "fr", "FR 正文", ["guests"], fact=1)
        self.drain(self.guests)
        fr_view = self.guests.read({"story": "briefing"})
        self.assertEqual((fr_view["language"], fr_view["fact_revision"], fr_view["body"]),
                         ("fr", 1, "FR 正文"))

        # 策略改回原文语种后，旧语种键清除、原文重新上架。
        self.flow.hub.manage("set-desk-langs", {
            "desk": self.guests.code, "lang": "zh", "alt_langs": []})
        self.drain(self.guests)
        back = self.guests.read({"story": "briefing"})
        self.assertEqual((back["language"], back["body"]), ("zh", "事实一原文"))
        self.assertEqual([item["language"] for item in self.guests.list({})["items"]], ["zh"])
        self.assertTrue(self.guests.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_closing_session_clears_never_published_pending_notice(self):
        pending = self.flow.add("pending-room", "guests", lang="fr", alt_langs=())
        self.flow.setup(pending)
        self.put("briefing", "事实一", audience=("guests",), embargo=self.t)
        self.flow.pull(pending)
        view = pending.read({"story": "briefing"})
        self.assertEqual(view["status"], "translation_pending")
        self.assertEqual(view["revision"], 0)

        # 场次结束：revision=0 的待译提示键也要能发出合法的清除帧并从架面移除。
        self.flow.ask("reviewer", "close-session",
                      {"session": "field-visit", "reason": "合成场次结束"})
        packet, receipt = self.flow.pull(pending)
        kinds = [frame["item"]["kind"] for frame in packet["value"]["frames"]]
        self.assertEqual(kinds, ["hide-lang"])
        self.assertEqual(packet["value"]["frames"][0]["item"]["revision"], 0)
        self.assertEqual(receipt["through"], 2)
        self.assertEqual(pending.list({})["items"], [])
        with self.error("not_visible"):
            pending.read({"story": "briefing"})
        self.assertTrue(pending.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_cli_signed_path_and_edge_lang_read_wire_multilingual(self):
        root = self.directory
        hub_db, hub_key = root / "cli-hub.sqlite", root / "cli-hub.key"
        editor_cfg, reviewer_cfg, desk_cfg = (root / "editor.json", root / "reviewer.json",
                                                root / "desk.json")

        def run_cli(argv):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                rc = cli_main(argv)
            self.assertEqual(rc, 0, buffer.getvalue())
            return json.loads(buffer.getvalue()) if buffer.getvalue().strip() else None

        run_cli(["init", "hub", str(hub_db)])
        run_cli(["new-secret", str(hub_key)])
        run_cli(["new-config", "actor", "editor", str(editor_cfg)])
        run_cli(["new-config", "actor", "reviewer", str(reviewer_cfg)])
        run_cli(["new-config", "desk", "station-cli", str(desk_cfg), "--epoch", "1"])
        editor = files.load(editor_cfg)
        reviewer = files.load(reviewer_cfg)
        desk = files.load(desk_cfg)

        def hub_manage(action, body):
            label = body.get("actor") or body.get("desk") or "x"
            body_file = root / f"manage-{action}-{label}.json"
            files.save(body_file, body)
            run_cli(["hub", "--db", str(hub_db), "--key", str(hub_key), action, str(body_file)])

        hub_manage("add-actor", {"actor": "editor", "role": "editor",
                                  "material": editor["material"]})
        hub_manage("add-actor", {"actor": "reviewer", "role": "reviewer",
                                  "material": reviewer["material"]})
        hub_manage("add-desk", {"desk": "station-cli", "label": "CLI 站", "audience": "press",
                                 "material": desk["material"], "lang": "en", "alt_langs": ["zh"]})
        edge_db = root / "cli-edge.sqlite"
        run_cli(["init", "edge", str(edge_db)])

        now = int(time.time())
        starts, ends, embargo = now + 2, now + 3600, now + 2

        def signed_operation(config, request, action, body):
            body_file = root / f"body-{request}.json"
            envelope = root / f"env-{request}.json"
            result_file = root / f"result-{request}.json"
            files.save(body_file, body)
            run_cli(["sign", str(config), action, request, str(body_file), str(envelope)])
            run_cli(["hub", "--db", str(hub_db), "--key", str(hub_key), "operate",
                     str(envelope), "--output", str(result_file)])
            return files.load(result_file)

        signed_operation(editor_cfg, "cli-session", "create-session",
                         {"session": "cli-visit", "title": "CLI 场次"})
        signed_operation(reviewer_cfg, "cli-sub", "subscribe",
                         {"desk": "station-cli", "session": "cli-visit",
                          "starts": starts, "ends": ends})
        signed_operation(editor_cfg, "cli-fact", "draft",
                          {"story": "cli-brief", "session": "cli-visit", "title": "CLI 原文标题",
                           "body": "CLI 原文事实正文", "audiences": ["press"], "embargo": embargo})
        signed_operation(reviewer_cfg, "cli-fact-review", "review",
                         {"story": "cli-brief", "revision": 1, "accept": True})
        result = signed_operation(editor_cfg, "cli-trans", "translation-draft",
                                 {"story": "cli-brief", "lang": "en", "fact": 1,
                                  "title": "CLI EN 标题", "body": "CLI EN body",
                                  "audiences": ["press"], "embargo": embargo})
        self.assertEqual(result["state"], "pending")
        review_result = signed_operation(
            reviewer_cfg, "cli-trans-review", "translation-review",
            {"story": "cli-brief", "lang": "en", "revision": 1, "accept": True})
        self.assertEqual(review_result["state"], "approved")
        self.assertEqual(review_result["fact"], 1)

        # 等待 embargo 到点后，用同一套账本把批次同步到 CLI 初始化的边缘库。
        time.sleep(3)
        hub = Hub(Store(hub_db, HUB), files.bytes_from(hub_key, 32))
        edge = Edge(Store(edge_db, EDGE), desk)
        packet = hub.send(edge.request())
        ack = edge.apply(packet)
        self.assertTrue(hub.confirm(ack)["advanced"])

        listed = run_cli(["edge", "--db", str(edge_db), "--config", str(desk_cfg), "list"])
        self.assertIn("en", [item["language"] for item in listed["items"]])
        listed_en = run_cli(["edge", "--db", str(edge_db), "--config", str(desk_cfg),
                            "list", "--lang", "en"])
        self.assertEqual([item["language"] for item in listed_en["items"]], ["en"])

        read_out = root / "cli-read-en.json"
        run_cli(["edge", "--db", str(edge_db), "--config", str(desk_cfg),
                 "read", "cli-brief", str(read_out), "--lang", "en"])
        view = files.load(read_out)
        self.assertEqual(view["language"], "en")
        self.assertEqual(view["body"], "CLI EN body")
        self.assertEqual(view["fact_revision"], 1)
        self.assertTrue(edge.check()["ok"])
        self.assertTrue(hub.check()["ok"])
