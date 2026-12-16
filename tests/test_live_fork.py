import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mypeople.dialogue import Result
from mypeople.investigation import Investigation, InvestigationManager
from mypeople.live_fork import LiveFork, ask_owner
from mypeople.proxy import proxy_env


class TestLive(unittest.TestCase):
    def setUp(self):
        self.owner = self.enterContext(patch("mypeople.live_fork.Codex")).return_value
        self.owner.proxies = proxy_env()
        self.owner.proc.poll.return_value = None
        self.owner.fork.return_value = "child"
        self.owner.turn.return_value = "ok"
        self.live = LiveFork({"kind": "codex"})
        self.addCleanup(self.live.close)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.home / "settings"
        self.key = (self.config, "alice", None, "a")
        self.manager = InvestigationManager()

    def test_three_turns(self):
        def investigate(scope, question, *args, **kwargs):
            scope["selected"] = ["sid", "parent", 0]
            folder = self.home / question
            folder.mkdir()
            with scope["live"].serve(scope, question) as endpoint:
                self.assertEqual(ask_owner(endpoint, "parent"), ("ok", False))
            return Result("answer", "ok")

        history = []
        self.owner.turn.side_effect = [
            "ok",
            json.dumps({"status": "verified", "answer": "ok"}),
            json.dumps({"status": "verified", "answer": "ok"}),
        ]
        with patch(
            "mypeople.investigation.investigate", side_effect=investigate
        ) as full:
            for i in (1, 2, 3):
                history.append({"id": i, "created": time.time() - 1790})
                audit = {"id": i}
                self.manager.run(
                    self.key,
                    history,
                    {"sources": ["all"]},
                    {"kind": "codex"},
                    audit,
                    {"round": i, "question": str(i)},
                    Mock(),
                )
                history.append({"kind": "answer"})
                self.assertEqual(self.owner.release.call_count, int(i == 3))
        self.assertEqual(full.call_count, 1)
        self.assertEqual(self.owner.check.call_count, 3)
        self.owner.fork.assert_called_once_with("parent")
        self.assertEqual(self.owner.turn.call_count, 3)
        self.owner.release.assert_called_once_with("child")
        self.assertFalse(self.manager.idle)

    def test_proxy_change_reopens_fork(self):
        self.live.follow("origin", {}, Mock())
        with patch(
            "mypeople.live_fork.proxy_env",
            return_value={"HTTPS_PROXY": "http://localhost:9001"},
        ):
            self.live.follow("origin", {}, Mock())
        self.assertEqual(self.owner.fork.call_count, 2)
        self.owner.close.assert_called_once()

    def test_reap_and_revoke(self):
        policy = {"sources": ["codex"]}
        self.config.write_text(json.dumps(policy | {"after": 0}))
        for deadline, after in [(0, 0), (time.monotonic() + 300, 1)]:
            live = Mock()
            self.manager.idle[self.key] = Investigation(
                policy | {"after": after}, deadline, 1, [], live
            )
            self.manager.sweep(self.config)
            live.close.assert_called_once()
            self.assertFalse(self.manager.idle)

    def test_check_failed(self):
        self.owner.check.side_effect = ValueError("scope")
        with self.live.serve({}, {}) as endpoint, self.assertRaises(ValueError):
            ask_owner(endpoint, "parent")
        self.owner.turn.assert_not_called()
        self.owner.close.assert_called_once()

    def test_evidence_gap_restarts_investigation(self):
        self.live.child = "child"
        self.live.parent = "origin"
        item = Investigation(
            {"sources": ["codex"]},
            time.monotonic() + 30,
            1,
            ["sid", "origin", 0],
            self.live,
        )
        with (
            patch.object(
                self.live, "follow", return_value=('{"status":"search"}', True)
            ),
            patch(
                "mypeople.investigation.investigate",
                return_value=Result("answer", "new"),
            ) as full,
        ):
            self.assertEqual(
                item.ask(
                    self.live.engine, {"round": 2, "question": "other"}, {}, Mock()
                ).text,
                "new",
            )
            self.assertIsNone(full.call_args.args[0]["candidate"])
            self.assertIsNone(item.branch)

    def test_direct_answer_does_not_bypass_validation(self):
        self.live.child = "child"
        self.live.parent = "origin"
        item = Investigation(
            {"sources": ["codex"]},
            time.monotonic() + 30,
            1,
            ["sid", "origin", 0],
            self.live,
        )
        answer = json.dumps({"status": "verified", "answer": "https://example.org"})
        with patch.object(self.live, "follow", return_value=(answer, True)):
            self.assertEqual(
                item.ask(
                    self.live.engine, {"round": 2, "question": "more"}, {}, Mock()
                ).kind,
                "insufficient",
            )
