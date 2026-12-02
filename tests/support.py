from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pressmesh.demo import Session
from pressmesh.format import Problem


class RelayCase(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix="pm-", dir="/tmp"))
        self.directory = Path(temporary).resolve()
        self.start = 2400000
        self.flow = Session(self.directory, self.start)
        self.press = self.flow.add("press-room", "press")
        self.guests = self.flow.add("guest-room", "guests")

    @property
    def clock(self):
        return self.flow.clock

    def put(self, story="briefing", body="原始简报", audience=("press",), embargo=None, base=None):
        return self.flow.draft(story, body, list(audience), self.clock.now if embargo is None else embargo, base)

    def raw_draft(self, story="briefing", **changes):
        value = {"story": story, "session": "field-visit", "title": "合成标题", "body": "候审正文",
                 "audiences": ["press"], "embargo": self.clock.now}
        return value | changes

    @contextmanager
    def error(self, code):
        with self.assertRaises(Problem) as result:
            yield
        self.assertEqual(result.exception.code, code)

    def subscribe(self, endpoint=None, starts=None, ends=None):
        now = self.clock.now
        return self.flow.ask("reviewer", "subscribe", {
            "desk": (endpoint or self.press).code, "session": "field-visit",
            "starts": now if starts is None else starts, "ends": now + 900 if ends is None else ends,
        })

    def read(self, story="briefing", edge=None):
        return (edge or self.press).read({"story": story})

    def withdraw(self, story="briefing"):
        return self.flow.ask("reviewer", "retract", {"story": story, "reason": "已由值班席确认撤回"})

    def desk_evidence(self, story="briefing", **values):
        return self.flow.ask("auditor", "desk-delivery", {"story": story, "desk": self.press.code} | values)

    def channel(self, **values):
        return self.flow.ask("auditor", "channel-state", {"desk": self.press.code} | values)
