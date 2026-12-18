import json
import plistlib
import secrets
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from starlette.testclient import TestClient

from mypeople.hub import app, connect, issue
from mypeople.onboard import autostart
from mypeople.skill import SOURCE, install


class RegistrationTest(unittest.TestCase):
    def test_mac_login_job_removes_background_priority_on_reinstall(self):
        label = "com.rinoux.mypeople.inbox"
        path = self.root / "Library/LaunchAgents" / (label + ".plist")
        path.parent.mkdir(parents=True)
        path.write_bytes(plistlib.dumps({"Label": label, "ProcessType": "Background"}))
        with (
            patch.object(Path, "home", return_value=self.root),
            patch("mypeople.onboard.sys.platform", "darwin"),
            patch("mypeople.onboard.os.getuid", return_value=501, create=True),
            patch("mypeople.onboard.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            autostart(["mypeople-link"])
            self.assertEqual(run.call_args.args[0][1], "bootstrap")
            job = plistlib.loads(path.read_bytes())
            self.assertNotIn("ProcessType", job)
            self.assertTrue(job["KeepAlive"])
            self.assertEqual(job["ProgramArguments"], ["mypeople-link", "--daemon"])
            run.reset_mock()
            autostart(["mypeople-link"])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][1], "print")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "hub.sqlite"
        self.client = TestClient(app(self.db))
        self.code = issue(self.db, "alice", "Alice", invite=True)
        self.data = {
            "action": "register",
            "handle": "alice",
            "device_id": "a" * 32,
            "skill_revision": "b" * 64,
            "invite": self.code,
        }

    def request(self, token, **changes):
        return self.client.post(
            "/v1",
            headers={"Authorization": "Bearer " + token},
            json=self.data | changes,
        ).status_code

    def test_replay_and_identity(self):
        token = secrets.token_urlsafe(32)
        self.assertEqual(self.request(token, handle="bob"), 401)
        self.assertEqual(self.request(token, history="private"), 400)
        self.assertEqual(self.request(token), 200)
        self.assertEqual(self.request(token), 200)
        self.assertEqual(self.request(secrets.token_urlsafe(32)), 401)
        self.assertEqual(self.request(token, handle="bob"), 401)
        self.assertEqual(self.request(token, device_id="c" * 32), 200)
        with closing(connect(self.db)) as db:
            self.assertEqual(
                db.execute("select count(*) from devices").fetchone()[0], 2
            )
            self.assertEqual(
                db.execute("select count(*) from invitations").fetchone()[0], 0
            )
        with self.assertRaises(ValueError):
            issue(self.db, "alice", "Other", invite=True)

    def test_expired(self):
        with closing(connect(self.db)) as db, db:
            db.execute("update invitations set expires=0")
        self.assertEqual(self.request(secrets.token_urlsafe(32)), 401)

    def test_installer(self):
        profile = self.root / "alice.mypeople.json"
        invite = self.root / "invite.mypeople.json"
        invite.write_text(json.dumps({"handle": "alice", "invite": self.code}))
        invite.chmod(0o600)
        args = SimpleNamespace(
            action="install",
            skills_dir=self.root / "skills",
            url="http://127.0.0.1",
            profile=profile,
            invite=invite,
            ca=None,
        )
        files = args.skills_dir / "mypeople"

        def post(url, headers, json, **kwargs):
            return self.client.post("/v1", headers=headers, json=json)

        with (
            patch("mypeople.skill.Path.home", return_value=self.root),
            patch("mypeople.link.httpx.post", post),
        ):
            self.assertEqual(install(args), ("alice", "install"))
            args.invite = None
            args.action = "update"
            creds = profile.read_bytes()
            self.assertNotIn(self.code.encode(), creds)
            self.assertEqual(install(args), ("alice", "unchanged"))
            installed = files / "SKILL.md"
            installed.write_text("previous version")
            with (
                patch("mypeople.link.Link.call", side_effect=ValueError),
                self.assertRaises(ValueError),
            ):
                install(args)
            self.assertEqual(installed.read_text(), "previous version")
            self.assertEqual(install(args), ("alice", "update"))
            self.assertEqual(installed.read_bytes(), (SOURCE / "SKILL.md").read_bytes())
            self.assertEqual(creds, profile.read_bytes())
            with closing(connect(self.db)) as db:
                self.assertEqual(
                    db.execute("select count(*) from devices").fetchone()[0], 1
                )

    def test_first_channel_install_uses_daemon_paths(self):
        from io import StringIO

        from mypeople.hub import create_channel
        from mypeople.link import Link
        from mypeople.reply_policy import effective

        project = self.root.resolve() / "workspace"
        project.mkdir()
        token = issue(self.db, "admin", "Admin")
        create_channel(self.db, "team", ["admin"])
        code = self.client.post(
            "/v1",
            headers={"Authorization": "Bearer " + token},
            json={"action": "issue_code", "channel": "team"},
        ).json()["code"]
        args = SimpleNamespace(
            action="install",
            host="codex",
            skills_dir=self.root / "skills",
            url="http://127.0.0.1",
            profile=self.root / "new.json",
            invite=None,
            ca=None,
            project=[str(project)],
        )

        def post(url, headers, json, **kwargs):
            return self.client.post("/v1", headers=headers, json=json)

        with (
            patch.object(Path, "home", return_value=self.root),
            patch("mypeople.link.httpx.post", post),
            patch("mypeople.runtime.check_engine", return_value={"kind": "codex"}),
            patch("mypeople.skill.autostart") as start,
            patch.object(Link, "socket") as sock,
            patch("sys.stdin", StringIO(code + "\nTester\ntester\n")),
        ):
            sock.return_value.__enter__.return_value.recv.return_value = json.dumps(
                {"type": "ready", "me": "tester"}
            )
            install(args)
            params = start.call_args.args[0]
            client = Link(args.url, Path(params[params.index("--profile") + 1]))
            config = client.inbox_path.with_suffix(".auto.json")
            self.assertEqual(
                effective(json.loads(config.read_text()), "team")["after"], 0
            )
            self.assertEqual(
                json.loads(client.inbox_path.with_suffix(".engine.json").read_text())[
                    "kind"
                ],
                "codex",
            )
            self.assertEqual(list(self.root.glob("*.auto.json")), [config])
            legacy = config.with_name(
                "new.json.tester" + config.name.removeprefix("new")
            )
            config.rename(legacy)
            args.project = []
            install(args)
            self.assertEqual(
                effective(json.loads(config.read_text()), "team")["projects"],
                [str(project)],
            )
            config.write_text("{}")
            install(args)
            self.assertEqual(config.read_text(), "{}")

    def test_shared_installer(self):
        from io import StringIO

        from mypeople.hub import create_channel
        from mypeople.index import redact
        from mypeople.link import Link

        token = issue(self.db, "host", "Host")
        create_channel(self.db, "工作", ["host"])
        profile = self.root / "owner.json"
        profile.write_text(json.dumps({"handle": "host", "token": token}))
        profile.chmod(0o600)
        owner = Link("http://127.0.0.1", profile)

        def post(url, headers, json, **kwargs):
            return self.client.post("/v1", headers=headers, json=json)

        with (
            patch.object(Path, "home", return_value=self.root),
            patch("mypeople.link.httpx.post", post),
        ):
            result = owner.channel_code("工作")
            file = Path(result["file"])
            code = file.read_text().strip()
            self.assertNotIn(code, str(result))
            self.assertNotIn(code, redact("邀请码" + code))
            self.assertEqual(owner.channel_code("工作"), result)
            self.assertEqual(file.read_text().strip(), code)
            args = SimpleNamespace(
                action="install",
                skills_dir=self.root / "skills",
                url="http://127.0.0.1",
                profile=self.root / "new.json",
                invite=None,
                code=True,
                ca=None,
            )
            with patch("sys.stdin", StringIO(code + "\n小张\nZhang\n")):
                self.assertEqual(install(args), ("zhang", "install"))
            self.assertNotIn(code, args.profile.read_text())
            from mypeople.link import SKILL_VERSION

            member = owner.contacts("工作")["contacts"][0]
            self.assertEqual(member["name"], "小张")
            self.assertEqual(member["skill_versions"], [SKILL_VERSION])
            with patch("mypeople.skill.SKILL_VERSION", "1.5.2"):
                self.assertEqual(install(args), ("zhang", "unchanged"))
            self.assertEqual(
                owner.contacts("工作")["contacts"][0]["skill_versions"], ["1.5.2"]
            )
            owner.channel_code("工作", "rotate")
            self.assertNotEqual(file.read_text().strip(), code)
            owner.channel_code("工作", "revoke")
            self.assertEqual(install(args), ("zhang", "unchanged"))
