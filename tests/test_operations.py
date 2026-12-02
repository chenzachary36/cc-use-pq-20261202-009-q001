from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import stat
from threading import Thread

from pressmesh import courier, files
from pressmesh.edge.sync import catch_up
from pressmesh.format import hash_of
from pressmesh.hub import checkpoint
from pressmesh.transport import Client, Relay

from support import RelayCase


class OperationsTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.flow.setup(self.press, self.guests)

    @contextmanager
    def actual_relay(self):
        path = self.directory / "hub.sock"
        with Relay(path, self.flow.hub) as server:
            serving = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            serving.start()
            try:
                yield Client(path)
            finally:
                server.shutdown()
                serving.join(timeout=3)
                self.assertFalse(serving.is_alive())
        self.assertFalse(path.exists())

    def test_socket_loss_after_apply_can_report_durable_receipt_on_reconnect(self):
        self.put("alpha")
        self.put("beta")
        with self.actual_relay() as client:
            offered = client.wire("dispatch", self.press.request(1))
            receipt = self.press.apply(offered)
            self.assertEqual(receipt["value"]["through"], 1)
            self.assertEqual(self.press.diagnose({})["unreported"]["remaining"], 1)
            with self.error("action"):
                client.wire("registry", {})
        with self.error("transport"):
            client.wire("confirm", receipt)
        self.assertEqual(self.channel()["ack"], 0)
        self.clock.now += 400
        stale = self.press.diagnose({})["unreported"]["items"]
        self.assertTrue(stale[0]["batch_expired"])
        with self.actual_relay() as client:
            outcome = catch_up(self.press, client, 1, 3)
        self.assertEqual(outcome["rounds"], 1)
        self.assertTrue(outcome["caught_up"])
        self.assertEqual(outcome["through"], 2)
        self.assertEqual(self.press.diagnose({})["unreported"]["remaining"], 0)
        self.assertEqual(self.read("alpha")["body"], "原始简报")
        self.assertEqual(self.read("beta")["body"], "原始简报")
        self.assertTrue(self.flow.hub.check()["ok"])

    def test_parallel_identical_claims_and_confirmations_record_one_each(self):
        self.put()
        one = self.press.request()
        with self.actual_relay() as client, ThreadPoolExecutor(max_workers=4) as pool:
            pieces = list(pool.map(lambda _: client.wire("dispatch", one), range(4)))
            self.assertEqual(pieces, [pieces[0]] * 4)
            acknowledgements = list(pool.map(self.press.apply, pieces))
            self.assertEqual(acknowledgements, [acknowledgements[0]] * 4)
            results = list(pool.map(lambda value: client.wire("confirm", value), acknowledgements))
        self.assertEqual(sum(row["advanced"] for row in results), 1)
        self.assertEqual({row["through"] for row in results}, {1})
        self.assertEqual(self.flow.hub.check()["counts"]["offers"], 1)
        self.assertEqual(self.flow.hub.check()["counts"]["acknowledgements"], 1)
        self.assertTrue(self.press.check()["ok"])

    def test_private_file_exchange_preserves_exact_binding_and_can_repeat(self):
        self.put()
        shared = self.directory / "courier"
        shared.mkdir(mode=0o700)
        ticket = "morning"
        request = courier.edge_prepare(self.press, shared, ticket, 2)
        self.assertEqual(request["state"], "prepared")
        self.assertEqual(courier.edge_prepare(self.press, shared, ticket, 2)["state"], "existing")
        with self.error("courier_conflict"):
            courier.edge_prepare(self.press, shared, ticket, 3)
        with self.error("courier_conflict"):
            courier.edge_prepare(self.guests, shared, ticket, 2)
        offer = courier.hub_dispatch(self.flow.hub, shared, ticket)
        self.assertEqual(offer["state"], "prepared")
        self.assertEqual(courier.hub_dispatch(self.flow.hub, shared, ticket)["dispatch"], offer["dispatch"])
        staged = shared / "morning.dispatch.local.json"
        sent = files.load(staged)
        self.assertEqual(sent["previous"], request["request"])
        self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
        ack = courier.edge_accept(self.press, shared, ticket)
        self.assertEqual(ack["through"], 1)
        self.assertEqual(courier.edge_accept(self.press, shared, ticket)["state"], "existing")
        self.assertTrue(courier.hub_accept(self.flow.hub, shared, ticket)["advanced"])
        self.assertFalse(courier.hub_accept(self.flow.hub, shared, ticket)["advanced"])
        self.assertEqual(self.read()["body"], "原始简报")

    def test_courier_recovers_ack_file_after_saved_dispatch_expired(self):
        self.put()
        shared = self.directory / "bridge"
        shared.mkdir(mode=0o700)
        courier.edge_prepare(self.press, shared, "drop", 5)
        courier.hub_dispatch(self.flow.hub, shared, "drop")
        sent = files.load(shared / "drop.dispatch.local.json")["message"]
        receipt = self.press.apply(sent)
        self.clock.now += 360
        self.assertFalse(self.press.status()["readable"])
        self.assertFalse((shared / "drop.ack.local.json").exists())
        recovered = courier.edge_accept(self.press, shared, "drop")
        self.assertEqual(recovered["through"], 1)
        self.assertEqual(files.load(shared / "drop.ack.local.json")["message"], receipt)
        self.assertTrue(courier.hub_accept(self.flow.hub, shared, "drop")["advanced"])
        self.assertTrue(self.desk_evidence()["items"][0]["confirmed_payload"])

    def test_courier_does_not_apply_unrelated_signed_dispatch(self):
        self.put()
        folder = self.directory / "isolated"
        folder.mkdir(mode=0o700)
        courier.edge_prepare(self.press, folder, "media", 5)
        courier.edge_prepare(self.guests, folder, "guests", 5)
        courier.hub_dispatch(self.flow.hub, folder, "guests")
        guest = files.load(folder / "guests.dispatch.local.json")
        files.save(folder / "media.dispatch.local.json", guest)
        with self.error("courier_conflict"):
            courier.edge_accept(self.press, folder, "media")
        self.assertEqual(self.press.diagnose({})["read_reason"], "awaiting_first_batch")
        self.assertFalse((folder / "media.ack.local.json").exists())
        with self.error("courier_conflict"):
            courier.hub_dispatch(self.flow.hub, folder, "media")

    def test_public_or_symlinked_directory_is_rejected_before_writing(self):
        outside = self.directory / "open"
        outside.mkdir(mode=0o755)
        outside.chmod(0o755)
        with self.error("socket_directory"):
            courier.edge_prepare(self.press, outside, "forbidden", 1)
        self.assertEqual(list(outside.iterdir()), [])
        alias = self.directory / "alias"
        alias.symlink_to(self.directory, target_is_directory=True)
        with self.error("socket_directory"):
            courier.edge_prepare(self.press, alias, "aliased", 1)
        with self.error("socket_directory"):
            Client(alias / "hub.sock")
        self.assertFalse((self.directory / "aliased.pull.local.json").exists())

    def test_receipt_export_stays_pinned_when_new_confirmations_arrive(self):
        self.put()
        sent, _ = self.flow.pull(self.press)
        exported = self.flow.ask("auditor", "export-receipts", {"desk": self.press.code})
        self.assertEqual(exported["scope"]["receipts"][0]["packet"], hash_of(sent))
        self.assertEqual(self.flow.hub.verify(exported)["count"], 1)
        self.withdraw()
        self.flow.pull(self.press)
        self.assertEqual(self.flow.hub.verify(exported)["count"], 1)
        later = self.flow.ask("auditor", "export-receipts", {
            "desk": self.press.code, "after": exported["scope"]["through"]})
        self.assertEqual([receipt["through"] for receipt in later["scope"]["receipts"]], [2])
        damaged = deepcopy(exported)
        damaged["scope"]["receipts"][0]["through"] = 2
        self.assertEqual(self.flow.hub.verify(damaged), {"valid": False, "reason": "signature"})
        with self.error("forbidden"):
            self.flow.ask("reviewer", "export-receipts", {"desk": self.press.code})

    def test_checkpoint_remains_verifiable_after_source_moves_forward(self):
        self.put()
        self.flow.pull(self.press)
        final = self.directory / "verified.sqlite"
        frozen = checkpoint.create(self.flow.hub, final)
        before = checkpoint.verify(self.flow.hub, final, frozen)
        self.assertTrue(before["valid"])
        self.assertEqual(before["counts"]["queue"], 1)
        self.assertEqual(before["counts"]["acknowledgements"], 1)
        self.assertEqual(stat.S_IMODE(final.stat().st_mode), 0o600)
        self.withdraw()
        self.flow.pull(self.press)
        self.assertEqual(self.flow.hub.check()["counts"]["queue"], 2)
        self.assertEqual(checkpoint.verify(self.flow.hub, final, frozen), before)
        second = self.directory / "later.sqlite"
        checkpoint.create(self.flow.hub, second)
        self.assertEqual(checkpoint.verify(self.flow.hub, second, frozen), {"valid": False, "reason": "changed"})
        self.assertTrue(final.is_file())

    def test_local_consistency_audits_separate_projection_and_centre_history(self):
        self.put()
        self.flow.pull(self.press)
        self.assertTrue(self.flow.hub.check()["ok"])
        self.assertTrue(self.press.check()["ok"])
        with self.press.store.transaction(True) as sql:
            sql.execute("UPDATE shelf SET body=? WHERE story=?", ("本机存档偏差", "briefing"))
        edge = self.press.check()
        self.assertFalse(edge["ok"])
        self.assertIn({"reason": "projection"}, edge["issues"])
        self.assertTrue(self.flow.hub.check()["ok"])
        with self.flow.hub.store.transaction(True) as sql:
            sql.execute("UPDATE revisions SET body=? WHERE story=?", ("中央存档偏差", "briefing"))
        hub = self.flow.hub.check()
        self.assertFalse(hub["ok"])
        self.assertTrue(hub["history"]["valid"])
        self.assertTrue(any(item["record"] == "briefing" for item in hub["findings"]))
        with self.error("copy_integrity"):
            checkpoint.create(self.flow.hub, self.directory / "blocked.sqlite")
        self.assertFalse((self.directory / "blocked.sqlite").exists())

    def test_truncated_diagnostics_keep_oldest_unreported_confirmations(self):
        self.put()
        first = self.flow.hub.send(self.press.request())
        self.press.apply(first)
        self.clock.now += 5
        next_batch = self.flow.hub.send(self.press.request())
        self.press.apply(next_batch)
        data = self.press.diagnose({"limit": 1})
        self.assertEqual(data["read_reason"], "current")
        self.assertEqual(data["shelf"]["next_expiry"], self.start + 305)
        self.assertEqual(data["unreported"]["remaining"], 2)
        self.assertTrue(data["unreported"]["truncated"])
        self.assertEqual(data["unreported"]["items"][0]["packet"], hash_of(first))
        self.press.mark_confirmed(hash_of(first))
        remaining = self.press.diagnose({"limit": 1})["unreported"]
        self.assertEqual(remaining["items"][0]["packet"], hash_of(next_batch))
        self.assertEqual(remaining["items"][0]["applied_from"], 1)
        self.assertFalse(remaining["truncated"])
        self.clock.now = self.start - 40
        self.assertEqual(self.press.diagnose({})["read_reason"], "clock_behind")
        with self.error("read_paused"):
            self.read()
