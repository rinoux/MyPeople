import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mypeople import hub
from mypeople.reply_policy import effective


class DirectChannels(unittest.TestCase):
    def setUp(self):
        self.path = (
            Path(self.enterContext(tempfile.TemporaryDirectory())) / "hub.sqlite"
        )
        hub.initialize(self.path)
        self.tokens = {h: hub.issue(self.path, h, h) for h in ("alice", "bob", "eve")}

    def call(self, user, action, status=200, **data):
        result = hub.dispatch(self.path, self.tokens[user], dict(action=action, **data))
        self.assertEqual(result.status_code, status)
        return json.loads(result.body)

    def test_upgrade_and_continue(self):
        hub.pair(self.path, "alice", "bob")
        ask = {
            "kind": "ask",
            "recipient": "bob",
            "body": "哪一版？",
            "request_id": "first-key",
        }
        first = self.call("alice", "send", 201, **ask)
        with closing(hub.connect(self.path)) as db, db:
            db.execute("update messages set channel=null")
            db.execute("delete from members")
            db.execute("delete from channels")
            db.execute(
                "create table contacts(a text,b text,primary key(a,b),check(a<b))"
            )
            db.execute("insert into contacts values('alice','bob'),('alice','eve')")
        hub.initialize(self.path)
        hub.initialize(self.path)
        dm = hub.direct_channel("bob", "alice")
        self.assertEqual(self.call("alice", "send", channel=dm, **ask), first)
        self.assertEqual(self.call("alice", "send", **ask), first)
        self.assertIsNone(self.call("bob", "inbox")["messages"][0]["channel"])
        self.assertEqual(
            self.call("bob", "inbox", direct_channels=True)["messages"][0]["channel"],
            dm,
        )
        answer = self.call(
            "bob",
            "send",
            201,
            thread=first["thread"],
            prior=first["id"],
            kind="answer",
            body="第一版",
            request_id="answer-key",
        )
        self.call(
            "alice",
            "send",
            201,
            thread=first["thread"],
            prior=answer["id"],
            kind="followup",
            body="哪一天？",
            request_id="follow-key",
        )
        messages = self.call(
            "alice", "conversation", thread=first["thread"], direct_channels=True
        )["messages"]
        self.assertEqual([m["channel"] for m in messages], [dm] * 3)
        self.assertEqual(
            [
                c["handle"]
                for c in self.call("eve", "contacts", direct_channels=True)["contacts"]
            ],
            ["alice"],
        )
        self.call("eve", "contacts", 404, channel=dm, direct_channels=True)
        self.call("eve", "send", 404, channel=dm, **ask)

    def test_upgrade_after_rollback_merges_old_and_new_pairs(self):
        with closing(hub.connect(self.path)) as db, db:
            db.execute("create table contacts(a text,b text,primary key(a,b))")
            db.execute("insert into contacts values('alice','bob')")
        hub.initialize(self.path)
        with closing(hub.connect(self.path)) as db, db:
            db.execute("create table contacts(a text,b text,primary key(a,b))")
            db.execute("insert into contacts values('alice','bob'),('bob','eve')")
            db.execute("""insert into messages(thread,sender,recipient,body,created,request_id,parent)
                values('old-thread','eve','bob','hello',1,'rollback-ask','')""")
        hub.initialize(self.path)
        hub.initialize(self.path)
        with closing(hub.connect(self.path)) as db:
            self.assertCountEqual(
                hub.channels(db, "bob"),
                [hub.direct_channel("alice", "bob"), hub.direct_channel("bob", "eve")],
            )
            self.assertEqual(
                db.execute(
                    "select channel from messages where thread='old-thread'"
                ).fetchone()[0],
                hub.direct_channel("bob", "eve"),
            )
            self.assertFalse(db.execute("pragma foreign_key_check").fetchall())

    def test_invite_and_membership(self):
        with closing(hub.connect(self.path)) as db, db:
            db.execute("insert into admins values('alice')")
        self.call("bob", "create_direct", 404, private_with="alice")
        self.call("alice", "create_direct", 400, private_with="alice")
        self.call("alice", "create_direct", 404, private_with="unknown")
        invitation = self.call("alice", "create_direct", private_with="bob")
        dm = invitation["channel"]
        code = invitation["code"]
        self.call("alice", "create_channel", 400, channel=dm)
        self.call("eve", "join", 404, code=code)
        self.call("alice", "join", 404, code=code)
        self.assertEqual(self.call("bob", "join", code=code)["channel"], dm)
        self.call("bob", "join", 404, code=code)
        self.call("alice", "rotate_code", 409, channel=dm)
        self.call(
            "bob",
            "register",
            handle="bob",
            device_id="a" * 32,
            skill_revision="b" * 64,
            skill_version="0.3.10",
        )
        contact = self.call("alice", "contacts", direct_channels=True)["contacts"][0]
        self.assertEqual(contact["skill_versions"], ["0.3.10"])
        hub.create_channel(self.path, "工作", ["alice", "bob"])
        people = self.call("alice", "contacts", direct_channels=True)["contacts"]
        self.assertEqual(len(people), 1)
        self.assertCountEqual(people[0]["channels"], [dm, "工作"])
        self.assertEqual(self.call("alice", "contacts")["channels"], ["工作"])

    def test_permissions(self):
        dm = hub.direct_channel("alice", "bob")
        settings = {"default": {"after": 1}, "disabled": True}
        self.assertEqual(effective(settings, dm), {"disabled": True})
        settings = {"default": {"after": 1}, "after": 9, "projects": ["/private"]}
        self.assertEqual(
            effective(settings, dm), {"after": 9, "projects": ["/private"]}
        )
        settings["channels"] = {dm: {"disabled": True}}
        self.assertEqual(effective(settings, dm), {"disabled": True})
        self.assertEqual(effective(settings, "工作"), {"after": 1})
