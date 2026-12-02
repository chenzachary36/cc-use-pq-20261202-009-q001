from pressmesh.format import encode_key
from pressmesh.hub.registry import make

from support import RelayCase


class EditorialTests(RelayCase):
    def test_pending_and_future_approval_are_never_delivered_early(self):
        self.flow.setup(self.press)
        draft = self.raw_draft(embargo=self.start + 25)
        self.assertEqual(self.flow.ask("editor", "draft", draft)["state"], "pending")
        self.assertEqual(self.flow.pull(self.press)[0]["value"]["frames"], [])
        self.assertEqual(self.press.list({})["items"], [])
        self.assertEqual(self.flow.ask("reviewer", "editorial-work", {})["items"][0]["stage"], "pending")
        approved = self.flow.ask("reviewer", "review", {"story": "briefing", "revision": 1, "accept": True})
        self.assertEqual(approved["state"], "approved")
        self.assertEqual(self.flow.ask("auditor", "editorial-work", {})["items"][0]["stage"], "scheduled")
        self.clock.now = self.start + 24
        waiting, receipt = self.flow.pull(self.press)
        self.assertFalse(receipt["advanced"])
        self.assertEqual(waiting["value"]["tip"], 0)
        with self.error("not_visible"):
            self.read()
        self.clock.now += 1
        launched, receipt = self.flow.pull(self.press)
        self.assertEqual(launched["value"]["frames"][0]["item"]["released"], self.clock.now)
        self.assertEqual(receipt["through"], 1)
        self.assertEqual(self.read()["body"], draft["body"])
        self.assertEqual(self.flow.ask("reviewer", "editorial-work", {})["items"], [])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_future_correction_keeps_old_revision_until_publish(self):
        self.flow.setup(self.press, self.guests)
        self.put(audience=("press", "guests"))
        self.flow.pull(self.press)
        self.flow.pull(self.guests)
        self.put(body="延迟刊发的更正", audience=("press",), embargo=self.start + 45, base=1)
        self.clock.now += 44
        self.flow.pull(self.press)
        self.flow.pull(self.guests)
        self.assertEqual(self.read()["revision"], 1)
        self.assertEqual(self.read(edge=self.guests)["revision"], 1)
        self.clock.now += 1
        news, _ = self.flow.pull(self.press)
        denied, _ = self.flow.pull(self.guests)
        self.assertEqual(news["value"]["frames"][0]["item"]["revision"], 2)
        self.assertEqual(denied["value"]["frames"][0]["item"], {"kind": "hide", "story": "briefing", "revision": 1})
        self.assertEqual(self.read()["body"], "延迟刊发的更正")
        with self.error("not_visible"):
            self.read(edge=self.guests)
        self.assertTrue(self.guests.check()["ok"])

    def test_declined_draft_requires_the_latest_base_but_does_not_replace_live(self):
        self.flow.setup(self.press)
        self.put()
        self.flow.pull(self.press)
        proposed = self.raw_draft(base=1)
        self.flow.ask("editor", "draft", proposed)
        with self.error("review_pending"):
            self.flow.ask("editor", "draft", self.raw_draft(base=2))
        with self.error("fields"):
            self.flow.ask("reviewer", "review", {"story": "briefing", "revision": 2, "accept": False})
        result = self.flow.ask("reviewer", "review",
                               {"story": "briefing", "revision": 2, "accept": False, "reason": "地点未获核实"})
        self.assertEqual(result["state"], "declined")
        self.flow.pull(self.press)
        self.assertEqual(self.read()["revision"], 1)
        with self.error("stale_draft"):
            self.flow.ask("editor", "draft", proposed)
        self.put(body="已核实的更正", base=2)
        self.flow.pull(self.press)
        self.assertEqual(self.read()["revision"], 3)
        entries = self.flow.ask("auditor", "review-history", {"story": "briefing", "limit": 2})
        self.assertEqual(entries["next"], 2)
        self.assertEqual(entries["items"][1]["reason"], "地点未获核实")
        final = self.flow.ask("auditor", "review-history", {"story": "briefing", "after": 2})
        self.assertTrue(final["items"][0]["current"])

    def test_reviewer_closing_session_revokes_live_and_pending_revisions(self):
        self.flow.setup(self.press)
        self.put()
        self.put("future", embargo=self.start + 15)
        self.flow.pull(self.press)
        closing = {"session": "field-visit", "reason": "闭场"}
        with self.error("forbidden"):
            self.flow.ask("editor", "close-session", closing)
        self.assertTrue(self.flow.ask("reviewer", "close-session", closing)["changed"])
        self.assertFalse(self.flow.ask("reviewer", "close-session", closing)["changed"])
        self.clock.now += 90
        packet, receipt = self.flow.pull(self.press)
        self.assertEqual(receipt["through"], 2)
        self.assertEqual([f["item"]["kind"] for f in packet["value"]["frames"]], ["hide"])
        self.assertEqual(self.press.list({})["items"], [])
        self.assertEqual(self.desk_evidence("future")["items"], [])
        with self.error("session_closed"):
            self.flow.ask("editor", "draft", self.raw_draft("late"))
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_subscription_start_withdrawal_and_reauthorisation_create_distinct_changes(self):
        self.flow.setup()
        self.subscribe(starts=self.start + 10, ends=self.start + 90)
        self.put()
        self.flow.pull(self.press)
        self.assertEqual(self.press.list({})["items"], [])
        self.clock.now += 10
        self.flow.pull(self.press)
        self.assertEqual(self.read()["until"], self.start + 90)
        request = {"desk": self.press.code, "session": "field-visit", "reason": "分站暂停采访"}
        self.assertTrue(self.flow.ask("reviewer", "unsubscribe", request)["changed"])
        self.assertFalse(self.flow.ask("reviewer", "unsubscribe", request)["changed"])
        self.flow.pull(self.press)
        with self.error("not_visible"):
            self.read()
        self.clock.now += 45
        self.subscribe(ends=self.start + 300)
        self.flow.pull(self.press)
        self.assertEqual(self.read()["until"], self.start + 300)
        self.assertEqual([item["kind"] for item in self.desk_evidence()["items"]], ["show", "hide", "show"])

    def test_request_retry_binds_body_and_fresh_envelope(self):
        self.flow.setup(self.press)
        raw = self.raw_draft()
        first = make(self.flow.people["editor"], "editor", self.start, "draft", "req-once", raw)
        saved = self.flow.hub.operation(first)
        with self.error("replay"):
            self.flow.hub.operation(first)
        self.assertEqual(self.flow.ask("editor", "draft", raw, "req-once"), saved)
        with self.error("request_reused"):
            self.flow.ask("editor", "draft", raw | {"body": "不同正文"}, "req-once")
        with self.error("forbidden"):
            self.flow.ask("editor", "review", {"story": "briefing", "revision": 1, "accept": True})
        view = self.flow.ask("auditor", "view-story", {"story": "briefing"})
        self.assertEqual(view["story"]["revision"], 1)
        self.assertEqual(view["revision"]["body"], raw["body"])

    def test_only_original_editor_reads_own_draft_and_disabled_editor_cannot_sign(self):
        other_key = bytes(range(32))
        self.flow.hub.manage("add-actor", {"actor": "substitute", "role": "editor", "material": encode_key(other_key)})
        self.flow.people["substitute"] = other_key
        self.flow.setup(self.press)
        self.flow.ask("editor", "draft", self.raw_draft())
        self.assertEqual(self.flow.ask("substitute", "list-stories", {"session": "field-visit"})["items"], [])
        with self.error("not_visible"):
            self.flow.ask("substitute", "view-story", {"story": "briefing"})
        self.flow.hub.manage("set-actor", {"actor": "editor", "active": False})
        with self.error("authentication"):
            self.flow.ask("editor", "view-story", {"story": "briefing"})
        self.assertEqual(self.flow.ask("auditor", "view-story", {"story": "briefing"})["story"]["author"], "editor")

    def test_forecast_distinguishes_never_allowed_from_future_subscribers(self):
        self.flow.setup(self.guests)
        self.subscribe(starts=self.start + 40, ends=self.start + 100)
        self.put(embargo=self.start + 30)
        review = self.flow.ask("auditor", "forecast-delivery", {"story": "briefing", "limit": 1})
        self.assertEqual(review["rows"][0]["state"], "outside_audience")
        self.assertEqual(review["next"], self.guests.code)
        upcoming = self.flow.ask("reviewer", "forecast-delivery", {"story": "briefing", "after": review["next"]})
        self.assertEqual(upcoming["rows"], [{"desk": self.press.code, "audience": "press", "state": "scheduled",
                                             "earliest": self.start + 40}])
        window = self.flow.ask("auditor", "subscription-windows", {"session": "field-visit", "within": 35})
        self.assertEqual(window["items"][1]["state"], "scheduled")
        self.clock.now += 41
        self.assertEqual(self.flow.ask("reviewer", "forecast-delivery", {"story": "briefing", "after": self.guests.code})
                         ["rows"][0]["state"], "ready")
        self.flow.pull(self.press)
        self.assertEqual(self.read()["revision"], 1)
