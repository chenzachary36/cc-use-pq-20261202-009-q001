"""编辑台与受保护的领取、确认入口。"""

import time

from ..format import Problem, canonical, fail, hash_of, number, parse
from ..storage import unit
from . import agenda, audit, delivery, distribution, editorial, evidence, planning, registry, translations, workboard

MUTATIONS = {
    "create-session": agenda.create,
    "close-session": agenda.close,
    "subscribe": agenda.subscribe,
    "unsubscribe": agenda.unsubscribe,
    "draft": editorial.draft,
    "review": editorial.review,
    "retract": editorial.retract,
    "translation-draft": translations.draft,
    "translation-review": translations.review,
}
LOOKUPS = {
    "list-sessions": agenda.list_sessions,
    "list-subscriptions": agenda.list_subscriptions,
    "list-stories": editorial.listing,
    "view-story": editorial.view,
    "translation-work": translations.work,
    "translation-history": translations.history,
    "view-translation": translations.view_one,
    "channel-state": delivery.status,
    "activity": audit.listing,
    "desk-delivery": evidence.progress,
    "export-receipts": evidence.export,
    "desk-overview": workboard.stations,
    "editorial-work": workboard.due,
    "review-history": workboard.review_queue,
    "forecast-delivery": planning.forecast,
    "subscription-windows": planning.window_view,
}
COMMANDS = MUTATIONS | LOOKUPS
REGISTRY = {"add-actor": registry.add_actor, "set-actor": registry.set_actor,
            "add-desk": registry.add_desk, "set-desk-langs": registry.set_desk_langs,
            "rotate-desk": registry.rotate,
            "suspend-desk": registry.suspend_desk, "restore-desk": registry.restore_desk}


class Hub:
    def __init__(self, store, key, clock=time.time):
        self.store, self.clock = store, clock
        self.journal = audit.Journal(key)

    def at(self):
        return number(int(self.clock()), "中心时刻")

    def manage(self, action, body):
        if action not in REGISTRY:
            fail("action", "未知登记操作")
        with self.store.transaction(True) as db:
            at = self.at()
            result = REGISTRY[action](db, at, body, self.journal)
            distribution.advance(db, at, self.journal)
            return result

    def refresh(self):
        with self.store.transaction(True) as db:
            current = self.at()
            result = distribution.advance(db, current, self.journal)
            return result | {"cleaned": registry.prune(db, current)}

    def operation(self, raw):
        error = None
        with self.store.transaction(True) as db:
            now = self.at()
            person = registry.authenticate(db, raw, now)
            try:
                with unit(db):
                    outcome = self.dispatch(db, person, now, raw)
            except Problem as problem:
                error = problem
        if error is not None:
            raise error
        return outcome

    def dispatch(self, db, person, at, raw):
        action = raw["action"]
        selected = COMMANDS.get(action)
        if selected is None:
            fail("action", "未知办理操作")
        if action not in MUTATIONS:
            return selected(db, person, at, raw["body"], self.journal)
        previous = db.execute("SELECT * FROM operations WHERE actor=? AND request=?",
                              (person.code, raw["request"])).fetchone()
        checksum = hash_of({"action": action, "body": raw["body"]})
        if previous:
            if previous["body_hash"] != checksum:
                fail("request_reused", "原办理编号已绑定其他业务")
            return parse(previous["payload"])
        result = selected(db, person, at, raw["body"], self.journal)
        distribution.advance(db, at, self.journal)
        db.execute("INSERT INTO operations VALUES(?,?,?,?)",
                   (person.code, raw["request"], checksum, canonical(result)))
        return result

    def send(self, raw):
        with self.store.transaction(True) as db:
            return delivery.export(db, self.at(), raw, self.journal)

    def confirm(self, raw):
        with self.store.transaction(True) as db:
            return delivery.confirm(db, self.at(), raw, self.journal)

    def check(self):
        from . import reconcile
        with self.store.transaction() as db:
            return reconcile.inspect(db, self.journal)


    def verify(self, proof):
        with self.store.transaction() as db:
            return evidence.verify(db, self.journal.key, proof)
