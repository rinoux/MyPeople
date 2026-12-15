import json
import secrets
import tempfile
import time
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from mypeople.hub import app, connect, create_channel, digest, issue
from mypeople.onboard import HOSTS, configure


class Join(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "hub.sqlite"
        self.http = TestClient(app(self.db))
        self.owner = issue(self.db, "a", "Alice")
        self.other = issue(self.db, "c", "Charlie")

    def post(self, token, action, **args):
        return self.http.post(
            "/v1",
            headers={"Authorization": "Bearer " + token},
            json={"action": action, **args},
        )

    def test_one_registration_updates_all_channels_without_leaking_devices(self):
        from mypeople.hub import pair
        from mypeople.link import SKILL_VERSION, Link

        pair(self.db, "a", "c")
        device = "a" * 32
        reg = {"handle": "c", "device_id": device, "skill_revision": "b" * 64}
        self.assertEqual(
            self.post(
                self.other, "register", **reg, skill_version=SKILL_VERSION
            ).status_code,
            200,
        )
        self.assertNotIn(
            "skill_versions", self.post(self.owner, "contacts").json()["contacts"][0]
        )
        local = self.root / ".mypeople"
        local.mkdir()
        (local / "device-id").write_text(device)
        profile = local / "profile.json"
        profile.write_text(json.dumps({"handle": "c", "token": self.other}))
        profile.chmod(0o600)
        client = Link("http://127.0.0.1", profile)

        def send(url, headers, json, **kwargs):
            self.assertEqual(json["skill_version"], SKILL_VERSION)
            self.assertEqual(json["device_id"], device)
            return self.http.post("/v1", headers=headers, json=json)

        channels = ("工作", "测试")
        for channel in channels:
            create_channel(self.db, channel, ["a"])
            code = self.post(self.owner, "issue_code", channel=channel).json()["code"]
            with (
                patch.object(Path, "home", return_value=self.root),
                patch("mypeople.link.httpx.post", send),
            ):
                self.assertEqual(client.join_channel(code)["channel"], channel)
            self.assertEqual(
                self.post(self.owner, "contacts", channel=channel).json()["contacts"][
                    0
                ]["skill_versions"],
                [SKILL_VERSION],
            )
        self.assertEqual(
            self.post(self.other, "register", **reg, skill_version="1.2.3").status_code,
            200,
        )
        for channel in channels:
            result = self.post(self.owner, "contacts", channel=channel).json()
            self.assertEqual(result["contacts"][0]["skill_versions"], ["1.2.3"])
            self.assertNotIn(device, str(result))
            self.assertNotIn(reg["skill_revision"], str(result))
        self.assertEqual(
            self.post(
                self.other,
                "join",
                code=code,
                device_id=device,
                skill_version=SKILL_VERSION,
            ).status_code,
            409,
        )
        for key, version in (("c", "1.1.0"), ("d", "1.1.0")):
            self.assertEqual(
                self.post(
                    self.other,
                    "register",
                    **(reg | {"device_id": key * 32}),
                    skill_version=version,
                ).status_code,
                200,
            )
        self.assertEqual(
            self.post(self.other, "contacts").json()["skill_versions"],
            ["1.1.0", "1.2.3"],
        )
        self.assertEqual(self.post(self.other, "register", **reg).status_code, 200)
        self.assertEqual(
            self.post(self.owner, "contacts").json()["contacts"][0]["skill_versions"],
            [None, "1.1.0"],
        )

    def test_invalid_version_does_not_join_or_consume_invitation(self):
        create_channel(self.db, "工作", ["a"])
        code = self.post(self.owner, "issue_code", channel="工作").json()["code"]
        reg = {
            "handle": "b",
            "name": "Bob",
            "invite": code,
            "device_id": "a" * 32,
            "skill_revision": "a" * 64,
        }
        token = secrets.token_urlsafe(32)
        for version in ("0.1", "untrusted text", "2.0.1\n", [], None):
            self.assertEqual(
                self.post(token, "register", **reg, skill_version=version).status_code,
                400,
            )
        self.assertEqual(
            self.post(self.other, "join", code=code, skill_version="2.0.1").status_code,
            400,
        )
        self.assertEqual(self.post(self.other, "contacts").json()["channels"], [])
        self.assertEqual(
            self.post(token, "register", **reg, skill_version="2.0.1").status_code, 200
        )
        self.assertEqual(
            self.post(self.owner, "contacts").json()["contacts"][0]["skill_versions"],
            ["2.0.1"],
        )

    def test_existing_device_migration(self):
        from mypeople.hub import initialize

        with closing(connect(self.db)) as db, db:
            db.execute("alter table devices drop column skill_version")
            db.execute(
                "insert into devices values(?,?,?,?,?)", ("c", "a" * 32, "b" * 64, 1, 2)
            )
        initialize(self.db)
        initialize(self.db)
        self.assertEqual(
            self.post(self.other, "contacts").json()["skill_versions"], [None]
        )
        with closing(connect(self.db)) as db:
            self.assertEqual(
                db.execute("select registered_at from devices").fetchone()[0], 1
            )

    def test_legacy_redemption(self):
        create_channel(self.db, "工作", ["a"])
        old = "MP-b-" + secrets.token_hex(12)
        with closing(connect(self.db)) as db, db:
            db.execute(
                "insert into channel_invites values(?,?,?,?,?,?)",
                ("b", "工作", "a", "Bob", digest(old), int(time.time()) + 3600),
            )
        reg = {"handle": "b", "skill_revision": "b" * 64, "device_id": "a" * 32}
        token = secrets.token_urlsafe(32)
        shared = self.post(self.owner, "issue_code", channel="工作").json()["code"]
        self.assertEqual(
            self.post(token, "register", name="X", invite=shared, **reg).status_code,
            409,
        )
        self.assertEqual(
            self.post(token, "register", invite=old, **reg).status_code, 200
        )
        self.assertEqual(self.post(token, "register", **reg).status_code, 200)
        self.assertEqual(
            self.post(
                secrets.token_urlsafe(32), "register", invite=old, **reg
            ).status_code,
            401,
        )
        self.assertEqual(self.post(token, "contacts").json()["channels"], ["工作"])
        self.assertEqual(self.post(self.other, "contacts").json()["contacts"], [])
        self.assertEqual(
            self.post(self.owner, "invite", handle="b", name="Bob").status_code, 400
        )

    def test_code_lifecycle(self):
        with closing(connect(self.db)) as db, db:
            db.execute("insert into admins values('a')")
        args = {"channel": "测试"}
        self.assertEqual(
            self.post(self.other, "create_channel", **args).status_code, 404
        )
        first = self.post(self.owner, "create_channel", **args).json()
        self.assertAlmostEqual(first["expires"] - time.time(), 604800, delta=3)
        self.assertEqual(
            self.post(self.owner, "create_channel", **args).status_code, 409
        )
        self.assertEqual(
            self.post(self.owner, "issue_code", **args).json()["digest"],
            digest(first["code"]),
        )
        self.assertEqual(
            self.post(self.other, "join", code=first["code"]).status_code, 200
        )
        for op in ("issue_code", "rotate_code", "revoke_code"):
            self.assertEqual(self.post(self.other, op, **args).status_code, 404)
        second = self.post(self.owner, "rotate_code", **args).json()["code"]
        self.assertEqual(
            self.post(self.other, "join", code=first["code"]).status_code, 404
        )
        self.assertEqual(self.post(self.other, "join", code=second).status_code, 200)
        self.assertEqual(self.post(self.owner, "revoke_code", **args).status_code, 200)
        self.assertEqual(self.post(self.other, "join", code=second).status_code, 404)
        self.assertEqual(self.post(self.other, "contacts").json()["channels"], ["测试"])
        expired = self.post(self.owner, "issue_code", **args).json()["code"]
        with closing(connect(self.db)) as db, db:
            db.execute("update shared_codes set expires=0")
        self.assertEqual(self.post(self.other, "join", code=expired).status_code, 404)

    def test_host_settings(self):
        with patch.object(Path, "home", return_value=self.root):
            for host, (_, rel) in HOSTS.items():
                path = self.root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                params = ["/a/path with spaces/join", "--url", "https://example.org"]
                configure(host, params)

                def read_config(path):
                    data = path.read_text()
                    return (
                        tomllib.loads(data)["mcp_servers"]
                        if path.suffix == ".toml"
                        else json.loads(data)["mcpServers"]
                    )

                self.assertEqual(
                    read_config(path)["MyPeopleLink"]["command"], params[0]
                )
                path.write_text(
                    '[mcp_servers.other]\ncommand="x"\n'
                    if host == "codex"
                    else '{"mcpServers":{"other":{"command":"x"}}}'
                )
                configure(host, params)
                configure(host, params)
                self.assertEqual(set(read_config(path)), {"MyPeopleLink", "other"})
                self.assertEqual(read_config(path)["other"]["command"], "x")

    def test_probe_is_not_online(self):
        from mypeople.hub import pair

        pair(self.db, "a", "c")
        with (
            self.http as client,
            client.websocket_connect(
                "/ws", headers={"authorization": "Bearer " + self.owner}
            ) as ws,
        ):
            ws.send_json({"action": "probe"})
            self.assertEqual(ws.receive_json(), {"type": "ready", "me": "a"})
            self.assertFalse(
                self.post(self.other, "contacts").json()["contacts"][0]["online"]
            )
