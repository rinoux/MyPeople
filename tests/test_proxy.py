import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mypeople.proxy import PROXY_KEYS, agent_env, proxy_env, remember_local_proxy
from mypeople.runtime import command


class AgentProxy(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.system = self.enterContext(
            patch("mypeople.proxy.system_proxies", return_value={})
        )

    def test_background_observes_system_changes_and_preserves_bypass(self):
        os.environ["NO_PROXY"] = "internal.example"
        self.system.return_value = {"https": "http://localhost:9000"}
        first = agent_env()
        self.assertEqual(first["HTTPS_PROXY"], "http://localhost:9000")
        self.assertEqual(first["https_proxy"], first["HTTPS_PROXY"])
        self.assertTrue(
            {"localhost", "127.0.0.1", "::1", "internal.example"}
            <= set(first["no_proxy"].split(","))
        )
        self.system.return_value = {"https": "http://localhost:9001"}
        self.assertEqual(agent_env()["HTTPS_PROXY"], "http://localhost:9001")
        self.system.return_value = {}
        self.assertNotIn("HTTPS_PROXY", agent_env())
        self.assertEqual(dict(os.environ), {"NO_PROXY": "internal.example"})

    def test_daemon_without_shell_inherits_only_local_endpoints(self):
        os.environ.update(
            https_proxy="http://localhost:9001",
            HTTP_PROXY="http://user:pass@localhost:9002",
            ALL_PROXY="http://remote.example:1234",
        )
        remember_local_proxy()
        os.environ.clear()
        stored = json.loads((self.home / ".mypeople/agent-proxy.json").read_bytes())
        self.assertEqual(stored, {"https": "http://localhost:9001"})
        self.assertEqual(proxy_env()["HTTPS_PROXY"], "http://localhost:9001")
        self.system.return_value = {"https": "http://localhost:9002"}
        self.assertEqual(proxy_env()["HTTPS_PROXY"], "http://localhost:9002")
        os.environ["HTTPS_PROXY"] = "http://localhost:9003"
        self.assertEqual(proxy_env()["HTTPS_PROXY"], "http://localhost:9003")

    def test_codex_passes_names_only(self):
        os.environ["ALL_PROXY"] = "socks5://user:pass@localhost:9999"
        env = proxy_env()
        self.assertEqual(env["all_proxy"], os.environ["ALL_PROXY"])
        args = command({"kind": "codex", "exe": "codex"}, self.home)
        self.assertIn("mcp_servers.history.env_vars=" + json.dumps(PROXY_KEYS), args)
        self.assertNotIn("user:pass", " ".join(args))
        self.assertNotIn(
            "mcp_servers.history",
            " ".join(
                command({"kind": "codex", "exe": "codex"}, self.home, snapshot=True)
            ),
        )
