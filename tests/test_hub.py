import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import httpx
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mypeople.hub import app, issue, pair
from mypeople.link import Link


class HubTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "hub.sqlite"
        self.client = TestClient(app(self.db))
        self.tokens = {u: issue(self.db, u, u) for u in ("alice", "bob", "eve")}
        pair(self.db, "bob", "alice")
        self.msg = {
            "action": "send",
            "recipient": "bob",
            "request_id": "request-01",
            "body": "确认版本？",
        }

    def socket(self, user):
        return self.client.websocket_connect(
            "/ws", headers={"Authorization": "Bearer " + self.tokens[user]}
        )

    def post(self, user, **data):
        if data["action"] == "send":
            with self.socket(user) as ws:
                ws.send_json(data)
                frame = ws.receive_json()
                return httpx.Response(frame["status"], json=frame["result"])
        return self.client.post(
            "/v1", json=data, headers={"Authorization": "Bearer " + self.tokens[user]}
        )

    def test_failure_codes_over_websocket(self):
        from mypeople.dialogue import FAILURES

        for i, reason in enumerate(FAILURES):
            receipt = self.post(
                "alice", **(self.msg | {"request_id": f"err-test-{i}"})
            ).json()
            with self.socket("bob") as ws:
                report = {"action": "report", "state": "failed", "mid": receipt["id"]}
                ws.send_json(report | {"detail": "raw private text"})
                self.assertEqual(ws.receive_json()["status"], 400)
            with self.socket("bob") as ws:
                ws.send_json(report | {"detail": reason})
                self.assertEqual(ws.receive_json()["status"], 200)
            status = self.post(
                "alice", action="status", thread=receipt["thread"], after=receipt["id"]
            ).json()
            self.assertEqual(status["events"][-1]["detail"], reason)

    def test_restart_and_reply(self):
        thread = self.post("alice", **self.msg).json()["thread"]
        self.client = TestClient(app(self.db))
        msg = self.post("bob", action="inbox").json()["messages"][0]
        self.assertEqual(msg["body"], self.msg["body"])
        self.assertEqual(
            self.post("bob", action="inbox", after=msg["id"]).json()["messages"], []
        )
        self.post(
            "bob", action="send", thread=thread, request_id="response-01", body="旧版"
        )
        history = self.post("alice", action="conversation", thread=thread).json()[
            "messages"
        ]
        self.assertEqual([m["sender"] for m in history], ["alice", "bob"])
        self.assertEqual(
            self.post("alice", action="inbox").json()["messages"][0]["body"], "旧版"
        )

    def test_permissions(self):
        self.assertEqual(self.client.post("/v1", json=self.msg).status_code, 401)
        self.assertEqual(self.post("eve", action="contacts").json()["contacts"], [])
        self.assertEqual(self.post("eve", **self.msg).status_code, 404)
        self.assertEqual(self.post("alice", **self.msg, sender="eve").status_code, 400)
        thread = self.post("alice", **self.msg).json()["thread"]
        pair(self.db, "alice", "eve")
        self.assertEqual(
            self.post("eve", action="conversation", thread=thread).status_code, 404
        )
        self.assertEqual(
            self.post(
                "eve", action="send", thread=thread, body="x", request_id="invalid-01"
            ).status_code,
            404,
        )
        with closing(sqlite3.connect(self.db)) as db:
            self.assertNotIn(
                self.tokens["bob"], str(db.execute("select * from users").fetchall())
            )

    def test_idempotency(self):
        one = self.post("alice", **self.msg)
        self.assertEqual(one.status_code, 201)
        self.assertEqual(self.post("alice", **self.msg).json(), one.json())
        self.assertEqual(
            self.post("alice", **(self.msg | {"body": "changed"})).status_code, 409
        )
        self.assertEqual(len(self.post("bob", action="inbox").json()["messages"]), 1)
        self.assertEqual(
            self.post("alice", **(self.msg | {"body": " " * 4})).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                "/v1",
                headers={"authorization": "Bearer " + self.tokens["alice"]},
                json={"body": "x" * 18000},
            ).status_code,
            413,
        )

    def test_nonlocal_http(self):
        with self.assertRaises(ValueError):
            Link("http://example.org", self.db)

    def test_socket(self):
        with (
            self.assertRaises(WebSocketDisconnect),
            self.client.websocket_connect("/ws"),
        ):
            pass
        with self.client, self.socket("bob") as ws:
            ws.send_json({"action": "listen"})
            self.assertEqual(ws.receive_json()["type"], "ready")
            self.assertTrue(
                self.post("alice", action="contacts").json()["contacts"][0]["online"]
            )
            mid = self.post("alice", **self.msg).json()["id"]
            self.assertEqual(ws.receive_json()["message"]["id"], mid)
            ws.send_json({"ack": mid})
        with self.socket("bob") as ws:
            ws.send_json({"action": "listen", "after": 0})
            ws.receive_json()
            self.assertEqual(ws.receive_json()["message"]["id"], mid)
            ws.send_json({"ack": -1})
            with self.assertRaises(WebSocketDisconnect):
                ws.receive_json()

    def test_channels(self):
        from mypeople.hub import create_channel

        create_channel(self.db, "工作", ["alice", "eve"])
        self.assertEqual(
            self.post("bob", action="contacts", channel="工作").status_code, 404
        )
        self.assertEqual(
            self.post("bob", action="issue_code", channel="工作").status_code, 404
        )
        people = self.post("alice", action="contacts", channel="工作").json()[
            "contacts"
        ]
        self.assertEqual([p["handle"] for p in people], ["eve"])
        msg = dict(self.msg, channel="工作", recipient="eve")
        self.assertEqual(self.post("bob", **msg).status_code, 404)
        with self.client, self.socket("eve") as ws:
            ws.send_json({"action": "listen", "channels": True})
            self.assertEqual(ws.receive_json()["type"], "ready")
            thread = self.post("alice", **msg).json()["thread"]
            received = ws.receive_json()["message"]
            self.assertEqual(received["channel"], "工作")
            ws.send_json({"ack": received["id"]})
        self.assertEqual(self.post("eve", action="inbox").json()["messages"], [])
        create_channel(self.db, "第二", ["alice", "eve", "bob"])
        self.assertEqual(
            self.post("alice", **dict(msg, channel="第二")).status_code, 409
        )
        self.assertEqual(
            self.post("bob", action="conversation", thread=thread).status_code, 404
        )
        reply = {
            "action": "send",
            "thread": thread,
            "body": "done",
            "request_id": "response-02",
        }
        self.assertEqual(self.post("eve", channel="第二", **reply).status_code, 404)
        self.assertEqual(self.post("eve", **reply).status_code, 201)
        self.assertEqual(
            self.post("alice", action="conversation", thread=thread).json()["messages"][
                1
            ]["channel"],
            "工作",
        )
        self.assertEqual(
            self.post("bob", action="conversation", thread=thread).status_code, 404
        )

    def test_independent_invites(self):
        import secrets

        from mypeople.hub import create_channel

        create_channel(self.db, "工作", ["alice", "eve"])
        args = {"action": "issue_code"}
        first = self.post("alice", channel="工作", **args).json()["code"]
        create_channel(self.db, "第二", ["alice"])
        self.assertEqual(self.post("alice", **args).status_code, 400)
        second = self.post("alice", channel="第二", **args).json()["code"]
        for h in ("new", "another"):
            self.tokens[h] = secrets.token_urlsafe(32)
            reg = {
                "action": "register",
                "handle": h,
                "name": h,
                "device_id": "a" * 32,
                "skill_revision": "a" * 64,
            }
            self.assertEqual(self.post(h, **reg, invite=first).status_code, 200)
            self.assertEqual(
                self.post(h, action="contacts").json()["channels"], ["工作"]
            )
        for _ in range(2):
            self.assertEqual(
                self.post("new", action="join", code=second).status_code, 200
            )
        self.assertEqual(len(self.post("new", action="contacts").json()["channels"]), 2)
        self.assertEqual(self.post("bob", action="join", code=first).status_code, 200)
        self.assertEqual(
            self.post("bob", action="contacts").json()["channels"], ["工作"]
        )

    def test_phase_for_old_and_new_watchers(self):
        receipt = self.post("alice", **self.msg).json()
        for phase in ("search", "review", "verify", "review", "read", "verify"):
            with self.socket("bob") as ws:
                ws.send_json(
                    {
                        "action": "report",
                        "mid": receipt["id"],
                        "state": "processing",
                        "detail": phase,
                    }
                )
                self.assertEqual(ws.receive_json()["status"], 200)
        for enabled in (False, True):
            with self.socket("alice") as watch:
                watch.send_json(
                    {
                        "action": "watch",
                        "thread": receipt["thread"],
                        "after": receipt["id"],
                        "phases": enabled,
                    }
                )
                self.assertEqual(
                    watch.receive_json()["events"][-1]["detail"],
                    "verify" if enabled else "search",
                )

    def test_persistent_progress(self):
        receipt = self.post("alice", **self.msg).json()
        mid = receipt["id"]
        params = {"thread": receipt["thread"], "after": mid}

        def report(who, state, detail=""):
            with self.socket(who) as ws:
                ws.send_json(
                    {"action": "report", "mid": mid, "state": state, "detail": detail}
                )
                return ws.receive_json()["status"]

        self.assertEqual(self.post("eve", action="status", **params).status_code, 404)
        self.assertEqual(report("eve", "accepted"), 404)
        self.assertEqual(report("alice", "accepted"), 404)
        self.assertEqual(report("bob", "answered"), 400)
        self.assertEqual(report("bob", "processing", "private data"), 400)
        with self.client, self.socket("alice") as watch:
            watch.send_json({"action": "watch", **params})
            self.assertEqual(watch.receive_json()["events"][-1]["state"], "sent")
            with self.socket("bob") as reader:
                reader.send_json({"action": "listen"})
                reader.receive_json()
                msg = reader.receive_json()["message"]
                self.assertEqual(msg["id"], mid)
                reader.send_json({"ack": mid})
                self.assertEqual(
                    watch.receive_json()["events"][-1]["state"], "delivered"
                )
            self.assertEqual(report("bob", "accepted"), 200)
            self.assertEqual(watch.receive_json()["events"][-1]["state"], "accepted")
        self.client = TestClient(app(self.db))
        for stage in ["search", "generate", "search"]:
            self.assertEqual(report("bob", "processing", stage), 200)
        with self.client, self.socket("alice") as watch:
            watch.send_json({"action": "watch", **params})
            self.assertEqual(
                [e["detail"] for e in watch.receive_json()["events"]],
                ["", "", "", "search", "generate"],
            )
            self.post(
                "bob",
                action="send",
                thread=params["thread"],
                body="ok",
                request_id="replytest",
            )
            result = watch.receive_json()
            self.assertEqual(result["events"][-1]["state"], "answered")
            self.assertEqual(result["message"]["body"], "ok")
        self.assertEqual(report("bob", "failed", "timeout"), 200)
        status = self.post("alice", action="status", **params).json()
        self.assertGreaterEqual(status.pop("server_time"), result.pop("server_time"))
        self.assertEqual(status, result)
        self.assertEqual(len(self.post("bob", action="inbox").json()["messages"]), 1)

    def test_decline_and_manual_reply(self):
        r = self.post("alice", **self.msg).json()
        with self.socket("bob") as ws:
            ws.send_json(
                {
                    "action": "report",
                    "mid": r["id"],
                    "state": "declined",
                    "detail": "disabled",
                }
            )
            self.assertEqual(ws.receive_json()["status"], 200)
        self.assertEqual(
            self.post(
                "alice", action="status", thread=r["thread"], after=r["id"]
            ).json()["events"][-1]["state"],
            "declined",
        )
        self.post(
            "bob",
            action="send",
            thread=r["thread"],
            body="manual",
            request_id="manual123",
        )
        self.assertEqual(
            self.post(
                "alice", action="status", thread=r["thread"], after=r["id"]
            ).json()["events"][-1]["state"],
            "answered",
        )

    def enable_admin(self):
        from mypeople.hub import create_channel

        create_channel(self.db, "team", ["bob", "alice"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("insert into admins values('alice')")
        return {
            "action": "notify_update",
            "channel": "team",
            "version": "0.3.3",
            "all_members": False,
        }

    def test_only_admin_can_select_explicit_targets(self):
        notice = self.enable_admin()
        self.assertEqual(self.post("bob", **notice).status_code, 403)
        self.assertEqual(
            self.post("bob", action="set_update_policy", mode="managed").status_code,
            403,
        )
        self.assertEqual(
            self.post(
                "bob", action="update_status", channel="", all_members=True
            ).status_code,
            403,
        )
        for extra in [
            {"version": "latest"},
            {"version": "../bad"},
            {"url": "https://invalid"},
            {"channel": ""},
            {"all_members": True},
            {"all_members": "false"},
        ]:
            self.assertEqual(self.post("alice", **(notice | extra)).status_code, 400)
        self.assertEqual(
            self.post("alice", **(notice | {"channel": "bad"})).status_code, 404
        )
        self.assertEqual(
            self.post("bob", action="contacts").json()["update"],
            {"mode": "auto", "seq": 0, "version": None},
        )

    def test_update_notice_survives_restart_without_entering_inbox(self):
        notice = self.enable_admin()
        with TestClient(app(self.db)) as self.client, self.socket("bob") as ws:
            ws.send_json({"action": "listen", "updates": True})
            self.assertEqual(ws.receive_json()["type"], "ready")
            sent = self.post("alice", **notice).json()
            self.assertEqual(sent["recipients"], 2)
            self.assertEqual(ws.receive_json(), {"type": "update", "seq": sent["seq"]})
            self.assertIsNone(
                self.post("eve", action="contacts").json()["update"]["version"]
            )
            self.assertEqual(self.post("bob", action="inbox").json()["messages"], [])
        self.client = TestClient(app(self.db))
        latest = self.post(
            "alice",
            **(notice | {"version": "0.3.4", "channel": "", "all_members": True}),
        ).json()
        self.assertEqual(latest["recipients"], 3)
        with self.socket("eve") as ws:
            ws.send_json({"action": "listen", "updates": True})
            self.assertEqual(ws.receive_json()["type"], "ready")
            self.assertEqual(
                ws.receive_json(), {"type": "update", "seq": latest["seq"]}
            )
        with self.socket("bob") as old:
            old.send_json({"action": "listen"})
            self.assertEqual(old.receive_json()["type"], "ready")
            self.post("alice", **self.msg)
            frame = old.receive_json()
            self.assertEqual(frame["type"], "message")
            old.send_json({"ack": frame["message"]["id"]})

    def test_legacy_routes_only_in_automatic_mode(self):
        self.enable_admin()
        for version, bridge in [
            ("0.3.2", "0.3.6"),
            ("0.3.5", "0.3.7"),
            ("0.3.7", None),
        ]:
            result = self.post(
                "bob",
                action="register",
                handle="bob",
                skill_revision="a" * 64,
                device_id="b" * 32,
                skill_version=version,
            )
            self.assertEqual(result.status_code, 200)
            self.assertEqual(
                self.post("bob", action="contacts").json()["update"]["version"], bridge
            )
            self.assertIsNone(
                self.post("bob", action="contacts", updater=2).json()["update"][
                    "version"
                ]
            )

        self.assertEqual(
            self.post("bob", action="contacts").json()["update"]["mode"], "managed"
        )
        self.assertEqual(
            self.post("bob", action="contacts", updater=2).json()["update"]["mode"],
            "auto",
        )

    def test_recheck_plan_when_registering_and_report_versions(self):
        notice = self.enable_admin()
        self.post("alice", action="set_update_policy", mode="managed")
        seq = self.post("alice", **notice).json()["seq"]
        reg = {
            "action": "register",
            "handle": "bob",
            "skill_revision": "a" * 64,
            "device_id": "b" * 32,
            "skill_version": "0.3.3",
            "update_seq": str(seq),
        }
        self.assertEqual(
            self.post("bob", **(reg | {"skill_version": "0.3.4"})).status_code, 409
        )
        self.assertEqual(self.post("bob", **reg).json()["update_seq"], str(seq))
        self.post("alice", **(notice | {"version": "0.3.4"}))
        self.assertEqual(self.post("bob", **reg).status_code, 409)
        status = self.post(
            "alice", action="update_status", channel="team", all_members=False
        ).json()
        self.assertEqual(status["mode"], "managed")
        self.assertEqual(
            status["members"][-1],
            {"handle": "bob", "target": "0.3.4", "versions": ["0.3.3"]},
        )
        self.post("alice", action="set_update_policy", mode="auto")
        self.assertIsNone(
            self.post("bob", action="contacts", updater=2).json()["update"]["version"]
        )
