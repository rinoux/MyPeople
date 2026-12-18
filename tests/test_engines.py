import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mypeople.engines import orca_agents
from mypeople.runtime import (
    agy_output,
    check_engine,
    command,
    execute,
    run,
    select_engine,
)


class EngineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_upgrade_probes_saved_engine_without_discovery(self):
        engine = {"kind": "agy", "exe": str(self.root / "agy"), "model": None}
        with (
            patch.dict(os.environ, PATH=""),
            patch("mypeople.runtime.candidates", side_effect=AssertionError),
            patch("subprocess.check_output", return_value=b"1.2.3") as probe,
            patch("mypeople.runtime.run", return_value=True) as run_probe,
            patch("mypeople.runtime.inspect_sources", return_value={}),
        ):
            self.assertIs(check_engine("agy", {}, installed=engine), engine)
            self.assertEqual(probe.call_args.args[0], [engine["exe"], "--version"])
            run_probe.assert_called_once_with(engine, {})
            with self.assertRaises(ValueError):
                check_engine("claude", {}, installed=engine)

    def test_failed_check_stops_without_prompt_or_fallback(self):
        for errors, reason in [
            ([], "未找到"),
            (["codex: rate_limit"], "限流"),
            (["codex: authentication"], "登录"),
            (["codex: TimeoutExpired"], "超时"),
        ]:
            with (
                patch(
                    "mypeople.runtime.select_engine", return_value=(None, errors)
                ) as select,
                patch("builtins.input", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, reason),
            ):
                check_engine("codex", {})
            select.assert_called_once_with("codex", {}, installed=None)

    def test_noninteractive_failure_stops_before_registration_and_activation(self):
        from io import StringIO

        from mypeople.skill import main

        profile = self.root / "profile.json"
        profile.write_text(json.dumps({"handle": "alice", "token": "test"}))
        profile.chmod(0o600)
        from mypeople.link import Link

        engine = Link("https://example.org", profile).inbox_path.with_suffix(
            ".engine.json"
        )
        engine.write_text("existing")
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(
                sys,
                "argv",
                [
                    "setup",
                    "install",
                    "--host",
                    "codex",
                    "--profile",
                    str(profile),
                    "--url",
                    "https://example.org",
                ],
            ),
            patch("sys.stdin", StringIO("a\n")) as stdin,
            patch("sys.stderr", new_callable=StringIO) as stderr,
            patch("mypeople.runtime.select_engine", return_value=(None, [])),
            patch("mypeople.skill.Link.call") as register,
            patch("mypeople.skill.autostart") as start,
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("MYPEOPLE_ENGINE_FAILED", stderr.getvalue())
        self.assertEqual(stdin.tell(), 0)
        self.assertEqual(engine.read_text(), "existing")
        register.assert_not_called()
        start.assert_not_called()

    def test_orca_uses_local_installed_providers_only(self):
        agents = [
            {"id": "dsh"},
            {"id": "unknown"},
            {"id": "antigravity", "default": True},
        ]
        with (
            patch("mypeople.engines.launcher", return_value=["orca"]),
            patch(
                "subprocess.check_output",
                return_value=json.dumps({"result": {"agents": agents}}),
            ) as check,
        ):
            self.assertEqual(orca_agents(), ["agy", "dsh"])
            self.assertIn("local", check.call_args.args[0])

    def test_orca_install_uses_requested_host(self):
        from mypeople.skill import main

        with (
            patch.object(
                sys, "argv", ["setup", "install", "--host", "orca", "--via", "dsh"]
            ),
            patch("mypeople.engines.orca_agents", return_value=["dsh"]),
            patch("mypeople.skill.install", return_value=("a", "ok")) as install,
        ):
            main()
            self.assertEqual(install.call_args.args[0].host, "dsh")

    def test_workbuddy_desktop_prefers_signed_in_app(self):
        from mypeople.engines import BUNDLED, AgentRuntime, launcher

        with (
            patch("sys.platform", "darwin"),
            patch("pathlib.Path.is_file", return_value=True),
            patch("shutil.which", side_effect=lambda exe: "/bin/" + exe),
        ):
            exe, script = launcher("workbuddy")
        self.assertEqual([exe, script], ["/bin/node", BUNDLED["workbuddy"]])
        engine = {"kind": "workbuddy", "exe": exe, "prefix": [script]}
        self.assertTrue(AgentRuntime.select(engine).broker)
        cmd = command(engine, self.root, snapshot=True)
        self.assertEqual(Path(cmd[1]).name, "workbuddy.mjs")
        self.assertEqual(cmd[2:], [script])
        self.assertTrue(Path(cmd[1]).is_file())

    def test_workbuddy_desktop_failure_does_not_use_standalone_account(self):
        from mypeople.engines import BUNDLED

        engine = {"kind": "workbuddy", "exe": "node", "prefix": [BUNDLED["workbuddy"]]}
        with (
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [], 1, b"", b"WorkBuddy desktop unavailable"
                ),
            ) as process,
            self.assertRaisesRegex(ValueError, "desktop_unavailable"),
        ):
            execute(engine, self.root, "probe", 5, snapshot=True)
        process.assert_called_once()
        self.assertEqual(process.call_args.kwargs["env"]["MYPEOPLE_WORKER_MS"], "4000")

    def test_workbuddy_rejects_unverified_answer(self):
        from mypeople.engines import BUNDLED

        engine = {"kind": "workbuddy", "exe": "node", "prefix": [BUNDLED["workbuddy"]]}
        with (
            patch("mypeople.runtime.execute", return_value="guess"),
            self.assertRaisesRegex(ValueError, "no_search"),
        ):
            run(engine, {"sources": ["workbuddy"]}, "验收结果？")

    def test_workbuddy(self):
        engine = {"kind": "workbuddy", "exe": "node", "prefix": ["wb.mjs"]}
        for snapshot in (False, True):
            cmd = command(engine, self.root, snapshot=snapshot)
            self.assertEqual(cmd[:2], ["node", "wb.mjs"])
            self.assertIn("--strict-mcp-config", cmd)
            self.assertIn("--no-session-persistence", cmd)
            self.assertEqual(cmd[cmd.index("--tools") + 1], "")
            self.assertTrue(
                json.loads(cmd[cmd.index("--settings") + 1])["disableAllHooks"]
            )
            self.assertEqual(
                "history"
                in json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"],
                not snapshot,
            )
        with (
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [], 0, b"Authentication required. Please use /login"
                ),
            ),
            self.assertRaisesRegex(ValueError, "authentication"),
        ):
            execute(engine, self.root, "question", 5)

    def test_dsh_disables_unknown_tools_and_rejects_unknown_layout(self):
        engine = {"kind": "dsh", "exe": "dsh"}
        tree = (
            b"- id: credentials\n- id: session-persistence-jsonl\n- id: session-query-sqlite\n"
            b"- id: headless-runner\n- id: tool-bash\n- id: tool-fs\n- id: new-plugin\n"
        )
        with patch(
            "subprocess.check_output", side_effect=[tree, b"unrecognized"]
        ) as check:
            cmd = command(engine, self.root, snapshot=True)
            self.assertIn("127.0.0.1", check.call_args.kwargs["env"]["NO_PROXY"])
            self.assertIn("read-only", cmd)
            disabled = json.loads((self.root / "isolate.yml").read_text())
            rows = {i["id"]: i for i in disabled}
            self.assertFalse(rows["credentials"]["disabled"])
            self.assertEqual(
                rows["session-persistence-jsonl"]["config"]["root"],
                str(self.root / "sessions"),
            )
            self.assertEqual(
                {i["id"] for i in disabled if i.get("disabled")},
                {"tool-bash", "tool-fs", "new-plugin"},
            )
            with self.assertRaisesRegex(ValueError, "isolation"):
                command(engine, self.root)

    def test_agy_stream(self):
        event = {"event": "result", "result": {"response": "ok", "status": "SUCCESS"}}
        with patch(
            "mypeople.runtime.run_agy",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(event).encode()),
        ) as proc:
            self.assertEqual(
                execute(
                    {"kind": "agy", "exe": "agy"},
                    self.root,
                    "question",
                    5,
                    snapshot=True,
                ),
                "ok",
            )
            cmd = proc.call_args.args[0]
            self.assertEqual(
                json.loads(proc.call_args.kwargs["input"])["message"]["content"],
                "question",
            )
            self.assertEqual(
                proc.call_args.kwargs["env"].get("HOME"), os.getenv("HOME")
            )
            self.assertNotIn("question", cmd)
            deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
            self.assertTrue(
                {"command(*)", "mcp(*)", "read_file(*)", "write_file(*)"} <= set(deny)
            )

    def test_probe_new_engines_only_after_challenge(self):
        for kind in ("agy", "workbuddy", "dsh"):
            engine = {"kind": kind, "exe": kind}
            with (
                patch("mypeople.runtime.candidates", return_value=[engine]),
                patch("subprocess.check_output", return_value=b"1.5.22"),
                patch(
                    "mypeople.runtime.run", side_effect=[ValueError("challenge"), True]
                ),
            ):
                self.assertIsNone(select_engine(kind, {})[0])
                self.assertEqual(select_engine(kind, {})[0], engine)

    def test_broker_rejects_non_history_tools(self):
        import asyncio

        from mypeople.broker import investigate

        (self.root / "scope.json").write_text('{"probe":true}')
        with patch(
            "mypeople.runtime.execute", return_value='{"tool":"send","args":{}}'
        ) as call:
            with self.assertRaisesRegex(ValueError, "isolation"):
                asyncio.run(
                    investigate(
                        {"kind": "dsh"},
                        self.root,
                        "probe",
                        10,
                        sys.executable,
                        ["-I", "-m", "mypeople.history_agent", str(self.root)],
                    )
                )
            call.assert_called_once()

    def test_correct_step_after_bad_json(self):
        import asyncio

        from mypeople.broker import investigate

        (self.root / "scope.json").write_text('{"probe":true}')
        with patch(
            "mypeople.runtime.execute",
            side_effect=[
                '{"tool":"search_history","args":{"query":"probe"}}',
                "invalid",
                "invalid again",
                '{"answer":"已查"}',
            ],
        ) as model:
            self.assertEqual(
                asyncio.run(
                    investigate(
                        {"kind": "agy"},
                        self.root,
                        "question",
                        30,
                        sys.executable,
                        ["-I", "-m", "mypeople.history_agent", str(self.root)],
                    )
                ),
                "已查",
            )
            self.assertIn("challenge", model.call_args.args[2])
            self.assertIn("格式有误", model.call_args.args[2])

    def test_network_retry_keeps_step_and_ignores_plugin_errors(self):
        import time

        from mypeople.dialogue import DEADLINE
        from mypeople.runtime import NETWORK_PROGRESS, RETRY_STATS

        phases = []
        retries = []
        failed = subprocess.CompletedProcess(
            [],
            1,
            b"",
            b"Print mode: eligibility check failed: Get https://example.org: EOF",
        )
        disconnected = subprocess.CompletedProcess(
            [], 1, b"", b"failed to get model config: dial tcp: connection refused"
        )
        success = subprocess.CompletedProcess(
            [],
            0,
            b'{"event":"result","result":{"status":"SUCCESS","response":"ok"}}',
            b"",
        )
        engine = {"kind": "agy", "exe": "agy"}
        with (
            DEADLINE.set(time.monotonic() + 120),
            NETWORK_PROGRESS.set(phases.append),
            RETRY_STATS.set(retries.append),
            patch(
                "mypeople.runtime.time.perf_counter",
                side_effect=[0, 3, 3, 5, 5, 8, 8, 12, 12, 17],
            ),
            patch("mypeople.runtime.time.sleep") as sleep,
            patch(
                "mypeople.runtime.run_agy", side_effect=[failed, disconnected, success]
            ) as calls,
        ):
            self.assertEqual(
                execute(engine, self.root, "previous evidence", 120, snapshot=True),
                "ok",
            )
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4])
            self.assertEqual(len({c.kwargs["input"] for c in calls.call_args_list}), 1)
            self.assertEqual(phases, ["network_retry", "network_resumed"])
            self.assertEqual(
                retries,
                [
                    {
                        "network": True,
                        "failed_ms": 3000,
                        "wait_ms": 2000,
                        "call_ms": 3000,
                    },
                    {
                        "network": True,
                        "failed_ms": 3000,
                        "wait_ms": 4000,
                        "call_ms": 5000,
                    },
                ],
            )
        with (
            patch(
                "mypeople.runtime.run_agy",
                return_value=subprocess.CompletedProcess(
                    [], 1, b"", b"telemetry: Get https://example.org: EOF"
                ),
            ),
            self.assertRaisesRegex(ValueError, "cli_exit"),
        ):
            execute(engine, self.root, "test", 5, snapshot=True)

    def test_agy_network_login_prompt_does_not_block(self):
        script = r"""
import sys,time
from pathlib import Path
log = Path(sys.argv[sys.argv.index("--log-file")+1])
log.write_text("token refresh failed due to network error: Post https://example.org: EOF\nPrint mode: triggering interactive OAuth")
time.sleep(30)
"""
        with (
            patch(
                "mypeople.runtime.command", return_value=[sys.executable, "-c", script]
            ),
            self.assertRaisesRegex(ValueError, "^network$"),
        ):
            execute({"kind": "agy", "exe": "agy"}, self.root, "test", 8, snapshot=True)
        self.assertFalse(list(self.root.rglob("agy.log")))

    def test_network_retry_deadline(self):
        import time

        from mypeople.dialogue import DEADLINE

        with (
            DEADLINE.set(time.monotonic() + 0.5),
            patch(
                "mypeople.runtime.generate", side_effect=ValueError("network")
            ) as model,
        ):
            with self.assertRaises(TimeoutError):
                execute({"kind": "agy"}, self.root, "test", 60, snapshot=True)
            self.assertEqual(model.call_count, 1)

    def test_retry_generation_only(self):
        import time

        from mypeople.dialogue import DEADLINE

        with (
            DEADLINE.set(time.monotonic() + 60),
            patch("mypeople.runtime.time.sleep"),
            patch(
                "mypeople.runtime.generate", side_effect=[ValueError("cli_exit"), "ok"]
            ) as model,
        ):
            self.assertEqual(
                execute({"kind": "agy"}, self.root, "question", 60, snapshot=True), "ok"
            )
            self.assertEqual(model.call_count, 2)

    def test_broker_keeps_evidence_after_thirteen_calls(self):
        import asyncio

        from mypeople.broker import investigate

        (self.root / "scope.json").write_text('{"probe":true}')
        actions = [
            json.dumps({"tool": "search_history", "args": {"query": str(i)}})
            for i in range(14)
        ]
        for last in (actions[0], '{"tool":"read_history","args":{}}'):
            with patch(
                "mypeople.runtime.execute",
                side_effect=[*actions, last, '{"answer":"已有证据"}'],
            ) as model:
                answer = asyncio.run(
                    investigate(
                        {"kind": "agy"},
                        self.root,
                        "question",
                        30,
                        sys.executable,
                        ["-I", "-m", "mypeople.history_agent", str(self.root)],
                    )
                )
                self.assertEqual(answer, "已有证据")
                final = model.call_args.args[2]
                self.assertIn('"search_history":', final)
                self.assertGreaterEqual(final.count("challenge"), len(actions))

    @unittest.skipIf(os.name == "nt", "POSIX test launcher")
    def test_real_mcp_combines_three_sessions_with_one_fork(self):
        from uuid import uuid4

        home = self.root / "isolated"
        project = home / "allowed"
        project.mkdir(parents=True)
        source = home / ".claude/projects/test"
        source.mkdir(parents=True)
        for text in ("计划验收", "周一开测", "周二失败", "无权查看"):
            path = source / (str(uuid4()) + ".jsonl")
            cwd = home if text == "无权查看" else project
            path.write_text(
                "".join(
                    json.dumps(
                        {
                            "type": role,
                            "cwd": str(cwd),
                            "message": {"role": role, "content": content},
                        }
                    )
                    + "\n"
                    for role, content in [("user", "青竹任务"), ("assistant", text)]
                )
            )
        cli = self.root / "agy"
        cli.write_text(
            "#!"
            + sys.executable
            + """
import sys,json
prompt=json.load(sys.stdin)["message"]["content"]
if '"steps":' not in prompt:
    action="已核实单个会话"
elif '"steps": []' in prompt:
    action=json.dumps({"tool":"search_history","args":{"query":"青竹"}})
else:
    assert all(t in prompt for t in ("计划验收","周一开测","周二失败"))
    assert "无权查看" not in prompt
    action=json.dumps({"answer":"星期一开测，次日失败"} if "已核实单个会话" in prompt else {"tool":"fork_history","args":{"session":1}})
print(json.dumps({"event":"result","result":{"response":action,"status":"SUCCESS"}}))
"""
        )
        cli.chmod(0o700)
        with patch.dict(os.environ, HOME=str(home)):
            result, _, stats = run(
                {"kind": "agy", "exe": str(cli)},
                {"sources": ["claude"], "projects": [str(project)]},
                "青竹进度？",
            )
        self.assertEqual(result.text, "星期一开测，次日失败")
        self.assertEqual(stats["candidate_count"], 3)
        self.assertEqual(len(stats["branches"]), 1)
        self.assertFalse(stats["recovered"])

    @unittest.skipIf(os.name == "nt", "isolated HOME fixture")
    def test_repeated_read_uses_existing_evidence_for_final_answer(self):
        source = self.root / ".claude/projects/test"
        source.mkdir(parents=True)
        (source / "test.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "cwd": str(self.root),
                    "message": {"role": "user", "content": "青竹任务周一开测"},
                }
            )
            + "\n"
        )
        search = '{"tool":"search_history","args":{"query":"青竹"}}'
        for session in (1, 999):
            read = json.dumps({"tool": "read_history", "args": {"session": session}})
            with (
                patch.dict(os.environ, HOME=str(self.root)),
                patch(
                    "mypeople.runtime.generate",
                    side_effect=[search, read, read, read, "周一开测"]
                    if session == 1
                    else [search, read, read, "周一开测"],
                ) as model,
            ):
                result, _, stats = run(
                    {"kind": "agy", "exe": "agy"},
                    {"sources": ["claude"], "projects": [str(self.root)]},
                    "青竹进度？",
                )
            self.assertEqual(result.text, "周一开测")
            self.assertTrue(stats["recovered"])
            self.assertIn("青竹任务周一开测", model.call_args.args[2])
            self.assertNotIn('"steps":', model.call_args.args[2])

    def test_real_mcp_search_and_snapshot_for_broker(self):
        cli = self.root / "agy"
        cli.write_text(
            """#!"""
            + sys.executable
            + """
import sys,json,re,os
assert os.environ['HTTPS_PROXY'] == os.environ['https_proxy'] == 'http://127.0.0.1:9753'
prompt=json.load(sys.stdin)['message']['content']
number=re.search(r'(?<![0-9])[0-9]{6}(?![0-9])',prompt)
if '"steps":' in prompt:
    answer=json.dumps({"answer":number[0]} if number else {"tool":"search_history","args":{"query":"probe"}})
else:
    assert "UNRELATED_ENV" not in os.environ
    answer=number[0]
print(json.dumps({"event":"result","result":{"response":answer,"status":"SUCCESS"}}))
"""
        )
        cli.chmod(0o700)
        if os.name == "nt":
            self.skipTest("POSIX test launcher")
        with patch.dict(
            os.environ, https_proxy="http://127.0.0.1:9753", UNRELATED_ENV="private"
        ):
            self.assertTrue(run({"kind": "agy", "exe": str(cli)}, {}))

    def test_cleanup_only_own_new_session(self):
        sid = "cafe1234-1234-1234-1234-123412341234"
        event = json.dumps({"event": "init", "conversation_id": sid}).encode()
        with (
            patch("mypeople.runtime.agy_sessions", return_value={sid}),
            patch("subprocess.run") as proc,
        ):
            for output, old in [
                (event, {sid}),
                (b'{"event":"init","conversation_id":"--yes"}', set()),
                (b"{}", set()),
            ]:
                agy_output("agy", output, old, self.root)
            proc.assert_not_called()
            agy_output("agy", event + b'\n{"incomplete"', set(), self.root)
            self.assertEqual(
                proc.call_args.args[0], ["agy", "conversations", "clean", "--yes", sid]
            )

    def test_workbuddy_reports_authentication_on_stderr(self):
        with (
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [], 0, b"", b"Authentication required."
                ),
            ),
            self.assertRaisesRegex(ValueError, "authentication"),
        ):
            execute({"kind": "workbuddy", "exe": "codebuddy"}, self.root, "probe", 5)

    def test_codex_uses_local_provider_without_user_tools(self):
        (self.root / "config.toml").write_text(
            'model_provider="custom"\n[mcp_servers.test]\ncommand="untrusted"'
        )
        with patch.dict(os.environ, CODEX_HOME=str(self.root)):
            args = command({"kind": "codex", "exe": "codex"}, self.root, snapshot=True)
        self.assertNotIn("--ignore-user-config", args)
        self.assertIn("notify=[]", args)
        self.assertIn("mcp_servers.test.enabled=false", args)
        self.assertNotIn("untrusted", " ".join(args))

    def test_claude_safe_mode_and_rate_limit(self):
        engine = {"kind": "claude", "exe": "claude"}
        cmd = command(engine, self.root)
        self.assertIn("--safe-mode", cmd)
        self.assertNotIn("--bare", cmd)
        self.assertNotIn("history", " ".join(cmd))
        retry = b'{"type":"system","subtype":"api_retry","error_status":429}'
        with (
            patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd, 1, output=retry),
            ),
            self.assertRaisesRegex(ValueError, "rate_limit"),
        ):
            execute(engine, self.root, "q", 1, snapshot=True)
        ok = retry + b'\n{"type":"result","result":"ok","is_error":false}'
        with patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(cmd, 0, ok)
        ):
            self.assertEqual(execute(engine, self.root, "q", 1, snapshot=True), "ok")
