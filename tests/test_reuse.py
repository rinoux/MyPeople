import json
import unittest
from unittest.mock import patch

from mypeople.history_agent import History
from mypeople.index import identity
from mypeople.runtime import run


class FollowupTest(unittest.TestCase):
    def setUp(self):
        self.engine = {"kind": "codex", "exe": "codex"}
        self.candidate = [identity("codex", "original"), "original", 0]
        self.scope = {"sources": ["codex"], "candidate": self.candidate}

    def test_reuse_checks_scope_without_search_or_exposing_id(self):
        def execute(engine, folder, prompt, timeout):
            self.assertNotIn("original", prompt)
            h = History(folder, json.loads((folder / "scope.json").read_text()))
            with patch("mypeople.history_agent.Codex") as cli:
                cli.return_value.follow.return_value = "已确认"
                h.fork_history(1)
                cli.return_value.follow.assert_called_once_with(
                    "original", {"round": 2}, h.lib.allows_workspace
                )
                cli.return_value.search_many.assert_not_called()
            return "已确认"

        with patch("mypeople.runtime.execute", execute):
            _, _, stats = run(self.engine, self.scope, {"round": 2})
        self.assertTrue(stats["reused"])
        self.assertEqual(stats["searches"], 0)
        self.assertNotIn("original", json.dumps(stats))
        self.assertEqual(self.scope["selected"], self.candidate)

    def test_missing_parent_requires_new_evidence(self):
        def execute(engine, folder, prompt, timeout):
            h = History(folder, json.loads((folder / "scope.json").read_text()))
            with (
                patch("mypeople.history_agent.Codex") as cli,
                patch.object(h, "snapshot", return_value=[]),
            ):
                cli.return_value.follow.side_effect = ValueError("scope")
                self.assertTrue(h.fork_history(1)["unavailable"])
            return "不能直接采信"

        with (
            patch("mypeople.runtime.execute", execute),
            self.assertRaisesRegex(ValueError, "no_search"),
        ):
            run(self.engine, self.scope, {"round": 2})

    def test_disallowed_source_and_new_thread(self):
        def execute(engine, folder, prompt, timeout, *, snapshot=False):
            if snapshot:
                self.assertFalse((folder / "scope.json").exists())
                return "不能直接采信"
            h = History(folder, json.loads((folder / "scope.json").read_text()))
            self.assertFalse(h.sessions)
            return "不能直接采信"

        with patch("mypeople.runtime.execute", execute):
            for sources, n in [(["claude"], 2), (["codex"], 1)]:
                with self.assertRaisesRegex(ValueError, "no_search"):
                    run(self.engine, dict(self.scope, sources=sources), {"round": n})

    def test_bound_to_previous_request_policy_and_deadline(self):
        from mypeople.investigation import Investigation, InvestigationManager

        policy = {"sources": ["codex"]}
        history = [{"id": 1, "created": 0}, {"kind": "answer"}, {"id": 3}]
        for deadline, mid, prior, expected in [
            (11, 1, policy, True),
            (10, 1, policy, False),
            (11, 2, policy, False),
            (11, 1, {"sources": ["all"]}, False),
        ]:
            with patch("mypeople.investigation.time.monotonic", return_value=10):
                manager = InvestigationManager()
                manager.idle["thread"] = Investigation(
                    prior, deadline, mid, self.candidate
                )
                self.assertIsNone(manager.take("other", history, policy).candidate)
                self.assertEqual(
                    bool(manager.take("thread", history, policy).candidate), expected
                )
                self.assertIsNone(manager.take("thread", history, policy).candidate)
