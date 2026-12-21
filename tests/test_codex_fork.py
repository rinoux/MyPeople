import unittest
from unittest.mock import Mock, call

from mypeople.codex_fork import Codex


class ForkTest(unittest.TestCase):
    def test_search_collects_later_pages_and_routes_out_of_order_replies(self):
        self.c.serial = 0
        self.c.send = Mock()
        self.c.get.side_effect = [
            {"method": "notification"},
            {"id": 2, "result": {"data": [2], "nextCursor": "next"}},
            {"id": 1, "result": {"data": [1]}},
            {"id": 4, "result": {"data": [4]}},
            {"id": 3, "result": {"data": [3]}},
        ]
        stats = {term: {"pages": []} for term in ("a", "b", "c")}
        rows, complete = self.c.search_many(list(stats), stats)
        self.assertEqual(rows, {"a": [1], "b": [2, 3], "c": [4]})
        self.assertEqual(complete, set(stats))
        self.assertEqual(len(stats["b"]["pages"]), 2)
        params = [c.args[0]["params"] for c in self.c.send.call_args_list]
        self.assertEqual([p["searchTerm"] for p in params], ["a", "b", "b", "c"])
        self.assertEqual(params[2]["cursor"], "next")
        self.assertTrue(all(p["limit"] == 100 for p in params))

    def test_disconnect_sending_next_page_keeps_first(self):
        self.c.request = Mock(side_effect=[1, BrokenPipeError()])
        self.c.get = Mock(
            return_value={"id": 1, "result": {"data": [1], "nextCursor": "two"}}
        )
        rows, complete = self.c.search_many(["a"], {"a": {"pages": []}})
        self.assertEqual(rows, {"a": [1]})
        self.assertFalse(complete)

    def test_partial_pages_are_not_complete(self):
        self.c.request = Mock(side_effect=[1, 2, 3, 4])
        self.c.get.side_effect = [
            {"id": 1, "result": {"data": [1], "nextCursor": "next"}},
            {"id": 2, "result": {"data": [2], "nextCursor": "next"}},
            {"id": 3, "error": {}},
            {"id": 4, "result": {"data": [3], "nextCursor": "next"}},
        ]
        rows, complete = self.c.search_many(
            ["a", "b"], {"a": {"pages": []}, "b": {"pages": []}}
        )
        self.assertEqual(rows, {"a": [1], "b": [2, 3]})
        self.assertFalse(complete)

    def test_disconnect_keeps_completed_terms_and_partial_pages(self):
        self.c.request = Mock(side_effect=[1, 2, 3])
        self.c.get.side_effect = [
            {"id": 1, "result": {"data": [1]}},
            {"id": 2, "result": {"data": [2], "nextCursor": "next"}},
            EOFError,
        ]
        stats = {term: {"pages": []} for term in ("a", "b")}
        rows, complete = self.c.search_many(list(stats), stats)
        self.assertEqual(rows, {"a": [1], "b": [2]})
        self.assertEqual(complete, {"a"})

    def test_search_stops_at_max_pages_and_marks_incomplete(self):
        from mypeople.codex_fork import MAX_SEARCH_PAGES

        self.c.serial = 0
        self.c.send = Mock()
        self.c.get.side_effect = [
            {"id": i, "result": {"data": [i], "nextCursor": f"c{i}"}}
            for i in range(1, MAX_SEARCH_PAGES + 3)
        ]
        stats = {"a": {"pages": []}}
        rows, complete = self.c.search_many(["a"], stats)
        self.assertEqual(len(rows["a"]), MAX_SEARCH_PAGES)
        self.assertEqual(len(stats["a"]["pages"]), MAX_SEARCH_PAGES)
        self.assertEqual(complete, set())

    def setUp(self):
        self.c = Codex.__new__(Codex)
        self.c.folder = "/tmp"
        self.c.model = None
        self.parent = {"id": "origin", "cwd": "allowed", "ephemeral": False}
        self.child = {
            "id": "child",
            "forkedFromId": "origin",
            "ephemeral": True,
            "path": None,
        }
        self.c.ask = Mock(
            side_effect=[
                {"thread": self.parent},
                {"thread": self.child},
                {},
                {"status": "unsubscribed"},
            ]
        )
        self.c.get = Mock(
            side_effect=[
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": key,
                        "item": {"type": "agentMessage", "text": key},
                    },
                }
                for key in ["child", "origin"]
            ]
            + [
                {
                    "method": "turn/completed",
                    "params": {"threadId": "child", "turn": {"status": "completed"}},
                }
            ]
        )

    def follow(self):
        return self.c.follow("origin", "question", lambda cwd: cwd == "allowed")

    def test_only_child_can_answer(self):
        self.assertEqual(self.follow(), "child")
        calls = self.c.ask.call_args_list
        self.assertTrue(calls[1].kwargs["ephemeral"])
        self.assertEqual(calls[2].kwargs["threadId"], "child")
        self.assertEqual(calls[-1], call("thread/unsubscribe", threadId="child"))

    def test_timeout_releases_child(self):
        self.c.get.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.follow()
        self.c.ask.assert_called_with("thread/unsubscribe", threadId="child")

    def test_scope_change(self):
        self.parent["cwd"] = "other"
        with self.assertRaises(ValueError):
            self.follow()
        self.assertEqual(self.c.ask.call_count, 1)

    def test_never_write_parent_or_persistent_child(self):
        for key, value in [
            ("id", "origin"),
            ("ephemeral", False),
            ("path", "stored"),
            ("forkedFromId", "other"),
        ]:
            self.setUp()
            self.child[key] = value
            with self.assertRaises(ValueError):
                self.follow()
            self.assertEqual(self.c.ask.call_count, 2)


class CandidateTest(unittest.TestCase):
    def test_only_returned_authorized_handle_and_original_question(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from mypeople.history_agent import History

        with TemporaryDirectory() as tmp:
            h = History(
                Path(tmp),
                {"probe": True, "engine": {"kind": "codex"}, "question": "original"},
            )
            h.lib = Mock(sources=["codex"])
            h.lib.allows_workspace.side_effect = lambda path: path == "allowed"
            h.lib.context_search.return_value = {
                "matches": [],
                "incomplete_sources": [],
            }
            h.native = Mock()
            h.native.search_many.return_value = (
                {
                    "sample": [
                        {
                            "thread": {"id": key, "cwd": key, "ephemeral": False},
                            "snippet": "sample",
                        }
                        for key in ("other", "allowed")
                    ]
                },
                {"sample"},
            )
            h.native.follow.return_value = "conclusion"
            hits = h.search_history("sample")["matches"]
            self.assertEqual(len(hits), 1)
            self.assertTrue(hits[0]["can_fork"])
            with self.assertRaises(ValueError):
                h.fork_history(2)
            self.assertEqual(h.fork_history(1)["answer"], "conclusion")
            self.assertEqual(h.fork_history(1)["answer"], "conclusion")
            self.assertEqual(h.native.follow.call_count, 2)
            h.native.follow.assert_called_with(
                "allowed", "original", h.lib.allows_workspace
            )
