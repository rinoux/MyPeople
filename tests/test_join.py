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
