import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from mypeople.onboard import HOSTS, configure, previous_connection
from mypeople.skill import install


class SetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.args = Namespace(
            host="codex",
            url=None,
            profile=None,
            ca=None,
            invite=None,
            skills_dir=self.home / "skills",
            action="install",
        )

    def test_missing_url(self):
        with self.assertRaisesRegex(ValueError, "--url"):
            install(self.args)

    def test_reuse_only_for_same_origin(self):
        exe = str(self.home / ".mypeople/releases/old/bin/mypeople-link")
        profile = self.home / "alice.mypeople.json"
        profile.write_text("{}")
        profile.chmod(0o600)
        ca = self.home / "trusted.pem"
        for host in HOSTS:
            configure(
                host,
                [
                    exe,
                    "--url",
                    "https://hub.example.org",
                    "--profile",
                    str(profile),
                    "--ca",
                    str(ca),
                ],
            )
            self.assertEqual(previous_connection(host)["--profile"], str(profile))
        with (
            patch("mypeople.skill.Link", side_effect=RuntimeError("test")) as link,
            patch("mypeople.skill.configure"),
        ):
            profile.write_text('{"handle":"alice"}')
            with self.assertRaisesRegex(RuntimeError, "test"):
                install(self.args)
            link.assert_called_once_with("https://hub.example.org", profile, ca=ca)
            self.args.url = "https://other.example.org"
            with (
                patch("sys.stdin.readline", return_value="invalid"),
                patch("sys.stdin.isatty", return_value=False),
                self.assertRaises(ValueError),
            ):
                install(self.args)
            self.assertEqual(link.call_count, 1)
