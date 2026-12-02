from copy import deepcopy

from pressmesh import packet
from pressmesh.edge.reader import Edge
from pressmesh.format import ZERO, encode_key, hash_of

from support import RelayCase


class DeliveryTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.flow.setup(self.press, self.guests)

    def test_overlap_after_withdrawal_masks_body_but_preserves_first_receipt(self):
        self.put()
        first = self.flow.hub.send(self.press.request())
        first_ack = self.press.apply(first)
        self.assertEqual(self.read()["body"], "原始简报")
        self.assertEqual(self.channel()["ack"], 0)
        self.withdraw()
        latest = self.flow.hub.send(self.press.request())
        self.assertEqual(latest["value"]["from_seq"], 0)
        self.assertIsNone(latest["value"]["frames"][0]["item"])
        self.assertEqual(latest["value"]["frames"][1]["item"]["kind"], "hide")
        last_ack = self.press.apply(latest)
        self.assertEqual(last_ack["value"]["applied_from"], 1)
        self.assertTrue(self.flow.hub.confirm(last_ack)["advanced"])
        with self.error("not_visible"):
            self.read()
        missing = self.desk_evidence()["items"]
        self.assertIsNone(missing[0]["confirmed_payload"])
        self.assertIsNone(missing[0]["confirmed_mask"])
        self.assertIsNotNone(missing[1]["confirmed_payload"])
        self.clock.now += 400
        recovered = self.press.resume_ack(hash_of(first))
        self.assertEqual(recovered, first_ack)
        self.assertFalse(self.flow.hub.confirm(recovered)["advanced"])
        history = self.desk_evidence()["items"]
        self.assertEqual(history[0]["confirmed_payload"]["packet"], hash_of(first))
        self.assertIsNone(history[0]["confirmed_mask"])
        self.assertEqual(self.channel()["ack"], 2)
        self.assertTrue(self.press.check()["ok"])
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_fresh_receiver_can_only_confirm_commitment_for_old_body(self):
        self.put(audience=("press", "guests"), body="退出公报原稿")
        self.withdraw()
        body, receipt = self.flow.pull(self.press)
        self.assertIsNone(body["value"]["frames"][0]["item"])
        self.assertEqual(receipt["through"], 2)
        self.assertEqual(self.press.list({})["items"], [])
        rows = self.desk_evidence()["items"]
        self.assertIsNone(rows[0]["confirmed_payload"])
        self.assertEqual(rows[0]["confirmed_mask"]["packet"], hash_of(body))
        self.assertEqual(rows[1]["confirmed_payload"]["packet"], hash_of(body))
        self.assertIsNone(rows[1]["confirmed_mask"])
        self.assertNotIn("退出公报原稿", str(rows))

    def test_lost_dispatch_replays_only_current_signed_cut(self):
        self.put()
        poll = self.press.request()
        signed = self.flow.hub.send(poll)
        self.clock.now += 8
        self.assertEqual(self.flow.hub.send(poll), signed)
        self.assertEqual(self.channel()["serial"], 1)
        self.withdraw()
        with self.error("poll_stale"):
            self.flow.hub.send(poll)
        fresh = self.flow.hub.send(self.press.request())
        self.assertEqual(fresh["value"]["serial"], 2)
        self.assertIsNone(fresh["value"]["frames"][0]["item"])
        self.assertEqual(fresh["value"]["frames"][0]["link"], signed["value"]["frames"][0]["link"])
        self.assertEqual(len(fresh["value"]["frames"]), 2)

    def test_existing_reference_cannot_change_batch_size(self):
        self.put()
        poll = self.press.request(1)
        first = self.flow.hub.send(poll)
        changed = packet.envelope(self.press.key, "pull", poll["value"] | {"limit": 2})
        with self.error("replay"):
            self.flow.hub.send(changed)
        self.assertEqual(self.flow.hub.send(poll), first)
        self.assertEqual(self.flow.hub.check()["counts"]["offers"], 1)

    def test_only_complete_catch_up_unlocks_cached_shelf(self):
        self.put("alpha")
        self.flow.pull(self.press)
        self.assertEqual(self.read("alpha")["revision"], 1)
        self.put("beta")
        self.put("gamma")
        part, confirmed = self.flow.pull(self.press, 1)
        self.assertEqual((part["value"]["through"], part["value"]["tip"]), (2, 3))
        self.assertEqual(confirmed["through"], 2)
        self.assertEqual(self.press.diagnose({})["read_reason"], "partial_batch")
        with self.error("read_paused"):
            self.read("alpha")
        with self.error("read_paused"):
            self.press.list({})
        complete, reply = self.flow.pull(self.press, 1)
        self.assertEqual((complete["value"]["through"], complete["value"]["tip"]), (3, 3))
        self.assertEqual(reply["through"], 3)
        self.assertEqual(self.press.diagnose({})["shelf"]["readable"], 3)
        self.assertEqual([item["story"] for item in self.press.list({"after": "alpha"})["items"]], ["beta", "gamma"])

    def test_station_lease_cannot_extend_item_subscription(self):
        self.flow.ask("reviewer", "unsubscribe", {"desk": self.press.code, "session": "field-visit", "reason": "调整期限"})
        self.subscribe(ends=self.start + 40)
        self.put()
        self.flow.pull(self.press)
        self.clock.now += 39
        self.assertEqual(self.read()["until"], self.start + 40)
        self.assertEqual(self.press.diagnose({})["shelf"]["next_expiry"], self.start + 40)
        self.clock.now += 1
        self.assertTrue(self.press.status()["readable"])
        self.assertEqual(self.press.list({})["items"], [])
        with self.error("not_visible"):
            self.read()
        final, _ = self.flow.pull(self.press)
        self.assertEqual(final["value"]["frames"][0]["item"]["kind"], "hide")
        self.assertEqual(self.press.diagnose({})["shelf"]["saved"], 0)

    def test_duplicate_and_older_batches_cannot_renew_read_lease(self):
        self.put()
        out_of_order = self.flow.hub.send(self.press.request())
        self.clock.now += 10
        on_time = self.flow.hub.send(self.press.request())
        receipt = self.press.apply(on_time)
        self.assertEqual(self.press.status()["read_until"], self.start + 310)
        self.clock.now += 48
        self.assertEqual(self.press.apply(on_time), receipt)
        with self.error("packet_order"):
            self.press.apply(out_of_order)
        self.assertEqual(self.press.status()["read_until"], self.start + 310)
        self.clock.now = self.start + 310
        with self.error("batch_expired"):
            self.press.apply(on_time)
        with self.error("read_paused"):
            self.read()
        self.assertEqual(self.press.resume_ack(hash_of(on_time)), receipt)
        self.assertEqual(self.press.diagnose({})["read_reason"], "lease_expired")

    def test_receiving_wrong_or_out_of_range_packets_leaves_outstanding_receipt_intact(self):
        self.put()
        sent = self.flow.hub.send(self.press.request())
        with self.error("packet_proof"):
            self.guests.apply(sent)
        tampered = deepcopy(sent)
        tampered["value"]["frames"][0]["item"]["body"] = "损坏的正文"
        with self.error("packet_proof"):
            self.press.apply(tampered)
        signed = packet.envelope(self.press.key, "dispatch", tampered["value"])
        with self.error("packet_content"):
            self.press.apply(signed)
        self.assertEqual(self.press.status()["state"], "uninitialised")
        correct = self.press.apply(sent)
        record = correct["value"]
        bad_ack = packet.acknowledgement(self.press.key, self.press.code, self.press.epoch, self.start,
                                         record["packet"], record["through"], ZERO, 0)
        with self.error("ack_scope"):
            self.flow.hub.confirm(bad_ack)
        self.assertEqual(self.channel()["ack"], 0)
        self.assertTrue(self.flow.hub.confirm(correct)["advanced"])
        self.assertEqual(self.read()["body"], "原始简报")

    def test_suspended_and_rotated_configuration_cannot_advance_current_epoch(self):
        self.put()
        before = self.flow.hub.send(self.press.request())
        prev_ack = self.press.apply(before)
        self.flow.hub.manage("suspend-desk", {"desk": self.press.code, "reason": "设备收回"})
        with self.error("not_visible"):
            self.flow.hub.send(self.press.request())
        with self.error("not_visible"):
            self.flow.hub.confirm(prev_ack)
        replacement = encode_key(bytes(range(32)))
        current = self.flow.hub.manage("restore-desk", {"desk": self.press.code, "material": replacement})
        self.assertEqual(current["epoch"], 2)
        new = Edge(self.press.store, {"desk": self.press.code, "material": replacement, "epoch": 2}, self.clock)
        with self.error("destination"):
            new.list({})
        replay, receipt = self.flow.pull(new)
        self.assertEqual(replay["value"]["from_seq"], 0)
        self.assertEqual(receipt["epoch"], 2)
        self.assertEqual(self.read(edge=new)["revision"], 1)
        with self.error("destination"):
            self.press.apply(before)
        with self.error("packet_proof"):
            self.flow.hub.confirm(prev_ack)
        self.assertEqual(self.channel(epoch=1)["ack"], 0)
        self.assertEqual(self.channel()["ack"], 1)
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(new.check()["ok"])
