import hashlib
import io
import json
import runpy
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mypeople import launcher, updates


class Updates(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(folder)))
        self.key = Ed25519PrivateKey.generate()
        self.enterContext(
            patch.object(
                updates, "PUBLIC_KEY", self.key.public_key().public_bytes_raw().hex()
            )
        )
        self.fetch = self.enterContext(patch.object(updates, "fetch"))
        self.home = updates.home()
        self.home.mkdir()
        (self.home / "device-id").write_text("a" * 32)
        hosts = {}
        for name in ["agy", "codex"]:
            path = updates.destination(name)
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text("old")
            hosts[name] = updates.revision(path)
        self.old = {
            "version": "0.3.0",
            "release": "a" * 20,
            "engine": "codex",
            "hosts": hosts,
            "key": updates.PUBLIC_KEY,
        }
        (self.home / "current.json").write_text(json.dumps(self.old))
        self.new = updates.release("b" * 20)
        source = self.new / ".agents/skills/mypeople"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("new")
        self.client = Mock(handle="a")
        self.client.contacts.return_value = {}
        self.client.call.side_effect = lambda action, **data: data

    def manifest(self, version, **extra):
        raw = json.dumps({"version": version, **extra}).encode()
        return json.dumps(
            {"payload": raw.decode(), "signature": self.key.sign(raw).hex()}
        ).encode()

    def test_windowless_listener_has_writable_stderr(self):
        def start(*args, stderr, **kwargs):
            self.assertEqual(kwargs["creationflags"], 0x08000000)
            stderr.write(b"connected\n")
            return Mock()

        with (
            patch.object(launcher.sys, "platform", "win32"),
            patch.object(launcher, "NO_WINDOW", 0x08000000),
            patch.object(launcher.subprocess, "Popen", side_effect=start),
        ):
            service = launcher.Service(self.new, ["--daemon"])
            self.addCleanup(service.drain)
        self.assertEqual((updates.home() / "inbox.log").read_bytes(), b"connected\n")

    def test_old_windowless_launcher_can_validate_new_package(self):
        from mypeople.link import SKILL_VERSION
        from mypeople.release_key import PUBLIC_KEY

        policy = self.home / "test.auto.json"
        (self.home / "test.engine.json").write_text("{}")
        argv = ["updates", SKILL_VERSION, PUBLIC_KEY, "codex", str(policy)]

        def probe(*args, **kwargs):
            print("ready", flush=True)
            print("diagnostic", file=sys.stderr, flush=True)

        with (
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "argv", argv),
            patch.object(sys, "stdout", None),
            patch.object(sys, "stderr", None),
            patch("mypeople.runtime.check_engine", side_effect=probe) as check,
            warnings.catch_warnings(),
        ):
            warnings.filterwarnings("ignore", message=".*found in sys.modules.*")
            runpy.run_module("mypeople.updates", run_name="__main__")
            check.assert_called_once_with("codex", {}, installed={})
            sys.stdout.close()
            sys.stderr.close()
        self.assertEqual((self.home / "inbox.log").read_text(), "diagnostic\n")

    def test_only_new_signed_compatible_versions(self):
        for v in ["0.2.9", "0.3.0"]:
            self.fetch.return_value = self.manifest(v)
            self.assertIsNone(updates.latest(self.old))
        self.fetch.return_value = self.manifest("0.3.10")
        self.assertEqual(updates.latest(self.old)["version"], "0.3.10")
        self.fetch.return_value = self.manifest("0.3.1").replace(b"0.3.1", b"0.3.2")
        with self.assertRaises(InvalidSignature):
            updates.latest(self.old)
        for legacy in (1, 2):
            self.fetch.return_value = self.manifest("0.3.1", permissions=legacy)
            self.assertEqual(updates.latest(self.old)["version"], "0.3.1")

    def test_migration_keeps_text_only_through_later_upgrades(self):
        previous = updates.release(self.old["release"])
        previous.mkdir(parents=True)
        (previous / "pyproject.toml").write_text('[project]\nversion="0.3.2"')
        current = dict(
            self.old, version="0.3.6", previous=previous.name, release="c" * 20
        )
        (self.home / "current.json").write_text(json.dumps(current))
        self.assertFalse(updates.images_enabled())
        updates.activate(
            self.new, current, {"version": "0.3.7"}, self.client, lambda: True, Mock()
        )
        self.assertFalse(updates.images_enabled())

    def test_archive_verified_before_install(self):
        contents = io.BytesIO()
        with ZipFile(contents, "w") as zipfile:
            zipfile.writestr("mypeople/../other", "test")
        self.fetch.return_value = contents.getvalue()
        info = {"version": "0.3.1", "sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "digest"):
            updates.stage(info, self.old)
        info["sha256"] = hashlib.sha256(contents.getvalue()).hexdigest()
        with self.assertRaisesRegex(ValueError, "path"):
            updates.stage(info, self.old)

    def switch(self, start):
        return updates.activate(
            self.new, self.old, {"version": "0.3.1"}, self.client, lambda: True, start
        )

    def test_switches_all_hosts_and_routes_new_calls(self):
        start = Mock()
        self.switch(start)
        start.assert_called_once()
        self.assertEqual(launcher.target(), self.new)
        self.assertEqual(updates.state()["previous"], self.old["release"])
        for host in self.old["hosts"]:
            self.assertEqual(
                (updates.destination(host) / "SKILL.md").read_text(), "new"
            )
        self.assertEqual(self.client.call.call_args.kwargs["skill_version"], "0.3.1")

    def test_start_failure_restores_skills_pointer_and_hub_version(self):
        with self.assertRaises(BrokenPipeError):
            self.switch(Mock(side_effect=BrokenPipeError))
        self.assertEqual(updates.state(), self.old)
        for host in self.old["hosts"]:
            self.assertEqual(
                (updates.destination(host) / "SKILL.md").read_text(), "old"
            )
        self.assertEqual(self.client.call.call_args.kwargs["skill_version"], "0.3.0")

    def test_preserves_user_changes_and_prevents_partial_updates(self):
        path = updates.destination("codex") / "SKILL.md"
        path.write_text("personal")
        with self.assertRaisesRegex(ValueError, "Modified"):
            self.switch(Mock())
        self.assertEqual(path.read_text(), "personal")
        self.assertEqual((updates.destination("agy") / "SKILL.md").read_text(), "old")
        self.client.call.assert_not_called()
        self.assertEqual(updates.state(), self.old)

    def test_failed_self_check_keeps_the_running_listener(self):
        old = Mock()
        with (
            patch.object(updates, "latest", return_value={"version": "0.3.1"}),
            patch.object(updates, "stage", return_value=self.new),
            patch.object(updates, "validate", side_effect=ValueError("self check")),
            patch.object(launcher, "Service") as service,
            self.assertRaisesRegex(ValueError, "self check"),
        ):
            launcher.upgrade(self.client, ["--daemon"], old)
        old.drain.assert_not_called()
        service.assert_not_called()
        self.assertEqual(updates.state(), self.old)

    def test_unavailable_feed_and_wrong_signer_leave_old_version(self):
        old = Mock()
        self.fetch.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            launcher.upgrade(self.client, [], old)
        self.fetch.side_effect = None
        self.key = Ed25519PrivateKey.generate()
        self.fetch.return_value = self.manifest("0.3.1")
        with self.assertRaises(InvalidSignature):
            launcher.upgrade(self.client, [], old)
        old.drain.assert_not_called()
        self.assertEqual(updates.state(), self.old)

    def test_manual_downgrade_blocked_before_install(self):
        with self.assertRaisesRegex(ValueError, "downgrade"):
            updates.check_install("0.2.5")
        self.assertEqual(updates.state(), self.old)

    def test_managed_checks_only_exact_approved_version(self):
        for v in [None, "0.3.0", "0.2.9"]:
            self.assertIsNone(
                updates.latest(self.old, {"mode": "managed", "version": v})
            )
        self.fetch.assert_not_called()
        self.fetch.return_value = self.manifest("0.3.1")
        plan = {"mode": "managed", "version": "0.3.1"}
        self.assertEqual(updates.latest(self.old, plan)["version"], "0.3.1")
        self.assertTrue(
            self.fetch.call_args.args[0].endswith("/download/v0.3.1/update.json")
        )
        self.fetch.return_value = self.manifest("0.3.2")
        with self.assertRaisesRegex(ValueError, "target"):
            updates.latest(self.old, plan)
        self.assertEqual(
            updates.latest(self.old, {"mode": "auto", "version": None})["version"],
            "0.3.2",
        )
        self.assertTrue(
            self.fetch.call_args.args[0].endswith("/latest/download/update.json")
        )
