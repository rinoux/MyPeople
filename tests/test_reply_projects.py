import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mypeople.desk import Desk
from mypeople.query import Library
from mypeople.reply_policy import effective, initialize_defaults, projects
from mypeople.sources import SOURCES, Session


class Projects(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.client = Mock(inbox_path=self.home / "inbox.sqlite")
        self.client.contacts.return_value = {"channels": ["工作", "家里"]}
        self.client.inbox.return_value = {"after": 7, "more": False}
        self.config = self.client.inbox_path.with_suffix(".auto.json")
        self.a = self.home / "app"
        self.b = self.home / "app-private"
        self.a.mkdir()
        self.b.mkdir()
        self.sub = self.a / "src"
        self.sub.mkdir()

    def test_defaults_and_existing(self):
        initialize_defaults(self.client)
        settings = json.loads(self.config.read_text())
        for ch in [None, "工作", "新加入"]:
            policy = effective(settings, ch)
            self.assertEqual(policy["after"], 7)
            self.assertEqual(policy["from"], ["*"])
            self.assertEqual(policy["sources"], ["all"])
        initialize_defaults(self.client)
        self.client.inbox.assert_called_once()
        self.config.write_text("{}")
        initialize_defaults(self.client)
        self.assertEqual(self.config.read_text(), "{}")

    def test_append_and_disabled(self):
        self.config.write_text(
            json.dumps(
                {
                    "after": 4,
                    "from": ["abc"],
                    "sources": ["codex"],
                    "channels": {"家里": {"disabled": True}},
                }
            )
        )
        initialize_defaults(self.client)
        first = projects(self.client, "工作", [str(self.a)])
        self.assertTrue(first["previously_unrestricted"])
        second = projects(self.client, "工作", [str(self.b), str(self.a)])
        self.assertEqual(second["projects"], [str(self.a), str(self.b)])
        settings = json.loads(self.config.read_text())
        self.assertEqual(effective(settings, None)["from"], ["abc"])
        self.assertTrue(effective(settings, "家里")["disabled"])
        with self.assertRaises(ValueError):
            projects(self.client, "家里", [str(self.a)])
        with self.assertRaises(ValueError):
            projects(self.client, "工作", ["app"])
        self.assertEqual(settings, json.loads(self.config.read_text()))

    def test_only_known_workspaces(self):
        lib = Library(
            self.home, self.home / "db.sqlite", ["codex"], projects=[str(self.a)]
        )
        outside = self.a / "alias"
        outside.symlink_to(self.b, target_is_directory=True)
        self.assertTrue(lib.allows_workspace(json.dumps([self.sub.as_uri()])))
        for bad in (
            "",
            str(self.b),
            str(outside),
            json.dumps([self.sub.as_uri(), self.b.as_uri()]),
            "[]",
        ):
            self.assertFalse(lib.allows_workspace(bad))
        forbidden = Mock(side_effect=AssertionError("read outside project"))
        inside = Session(
            "in",
            "1",
            "",
            str(self.sub),
            1,
            lambda: iter([("assistant", 1, "1234567890 验收通过")]),
        )
        denied = Session("out", "1", "", str(self.b), 1, forbidden)
        with patch.dict(SOURCES, {"codex": lambda _: iter([inside, denied])}):
            self.assertEqual(Desk(lib).ask("1234567890")["status"], "history")
            inside.workspace = str(self.b)
            self.assertEqual(
                lib.context_search("1234567890", freshness="latest")["matches"], []
            )
        forbidden.assert_not_called()

    def test_initial_projects(self):
        initialize_defaults(self.client, [str(self.a)])
        self.assertEqual(projects(self.client, "工作", None)["projects"], [str(self.a)])
        projects(self.client, "工作", [str(self.b)])
        self.assertEqual(projects(self.client, "家里", None)["projects"], [str(self.a)])
