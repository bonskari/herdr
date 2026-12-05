"""One click never opens a conversation twice (session_bridge.resume)."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import session_bridge as bridge

CID = "claude:11111111-1111-4111-8111-111111111111"


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.calls = []
        self.agents, self.panes = [], ["w1:p1"]
        self.entry = dict(endpoint="local", id=CID, title="Claude · T", cwd="/tmp",
                          machine="Local", reachable=True, loaded=False)

        def api(machine, *args):
            self.calls.append(args)
            if args[:2] == ("agent", "list"):
                return {"agents": self.agents}
            if args[:2] == ("pane", "list"):
                return {"panes": [{"pane_id": p} for p in self.panes]}
            if args[:2] == ("workspace", "create"):
                self.panes.append("w9:p1")
                return {"root_pane": {"pane_id": "w9:p1"}}
            return {}

        for target, value in (
            ("session_bridge.base.CACHE", self.tmp),
            ("session_bridge.VIEWS", self.tmp / "views.json"),
            ("session_bridge.base.api", api),
            ("session_bridge.collect", lambda: [self.entry]),
        ):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def created(self):
        return [c for c in self.calls if c[:2] == ("workspace", "create")]

    def test_second_click_reuses_the_unreported_new_pane(self):
        bridge.resume("local", CID)
        bridge.resume("local", CID)  # agent has not reported its ID yet
        self.assertEqual(len(self.created()), 1)

    def test_bound_pane_is_focused_not_duplicated(self):
        self.agents = [{"pane_id": "w1:p1", "agent_session": {
            "agent": "claude", "kind": "id", "value": CID.split(":")[1]}}]
        self.assertEqual(bridge.resume("local", CID)["pane"], "w1:p1")
        self.assertEqual(self.created(), [])

    def test_running_outside_herdr_is_refused(self):
        self.entry["loaded"] = True
        with self.assertRaises(RuntimeError):
            bridge.resume("local", CID)
        self.assertEqual(self.created(), [])

    def test_closed_view_is_reopened(self):
        bridge.resume("local", CID)
        self.panes.remove("w9:p1")
        bridge.resume("local", CID)
        self.assertEqual(len(self.created()), 2)


if __name__ == "__main__":
    unittest.main()
