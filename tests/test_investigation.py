import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mypeople.dialogue import Result
from mypeople.history_agent import History
from mypeople.responder import investigate
from mypeople.runtime import RECEIPT, command, select_engine
from mypeople.sources import SOURCES, Session


class InvestigationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name).resolve()
        self.engine = {"kind": "codex", "exe": "codex"}

    def test_thirty_minutes_for_real_questions_only(self):
        from mypeople.runtime import run

        for kind in ("codex", "claude", "agy", "workbuddy", "dsh"):
            for question in ("调查", None):
                with patch(
                    "mypeople.runtime.execute", side_effect=TimeoutError
                ) as execute:
                    with self.assertRaises(TimeoutError):
                        run({"kind": kind}, {"sources": ["all"]}, question)
                    expected = 1760 if question else (150 if kind == "agy" else 65)
                    self.assertEqual(execute.call_args.args[-1], expected)

    def test_child_calls_share_remaining_budget(self):
        from mypeople.dialogue import DEADLINE, remaining
        from mypeople.runtime import snapshot_answer

        with (
            patch("time.monotonic", return_value=100),
            patch("mypeople.runtime.execute") as execute,
        ):
            with DEADLINE.set(1000):
                snapshot_answer(self.engine, "test", [])
                self.assertEqual(execute.call_args.args[-1], 900)
            with DEADLINE.set(107):
                snapshot_answer(self.engine, "test", [])
                self.assertEqual(execute.call_args.args[-1], 7)
            with DEADLINE.set(99), self.assertRaises(TimeoutError):
                remaining()
            self.assertIsNone(DEADLINE.get())

    def test_only_tool_phases_leave_investigation(self):
        from mypeople.history_agent import measured
        from mypeople.runtime import relay_phases

        phases = []

        class Task:
            folder = self.p
            lib = True

            @measured
            def search_history(self):
                return {"matches": [{"session": 1}]}

            @measured
            def fork_history(self):
                return {"unavailable": True}

            @measured
            def read_history(self, session):
                if session != 1:
                    raise ValueError("invalid session")
                return []

        with relay_phases(self.p, phases.append):
            task = Task()
            task.search_history()
            task.fork_history()
            task.read_history(1)
            with self.assertRaises(ValueError):
                task.read_history(2)
            with (self.p / "phases").open("a") as stream:
                print("private text", file=stream)
        self.assertEqual(
            phases,
            [
                "search",
                "review",
                "verify",
                "tool_error",
                "read",
                "no_matches",
                "read",
                "tool_error",
            ],
        )

    def test_probe_never_opens_real_library(self):
        with patch("mypeople.history_agent.Library") as lib:
            test = History(self.p, {"probe": True})
            self.assertTrue(test.search_history("probe")["challenge"])
            with self.assertRaises(ValueError):
                test.read_history(1)
            lib.assert_not_called()

    def test_candidate_read_and_scope(self):
        allowed = self.p / "alpha"
        allowed.mkdir()

        def sessions(_):
            yield Session(
                "a",
                "1",
                "纸飞机",
                str(allowed),
                100,
                lambda: iter(
                    [
                        ("user", 1, "纸飞机"),
                        ("assistant", 2, "电机正常"),
                        ("assistant", 3, "电机停转 192.168.0.2"),
                    ]
                ),
            )
            yield Session(
                "b",
                "1",
                "纸飞机",
                str(self.p),
                100,
                lambda: iter([("assistant", 2, "越界")]),
            )

        with (
            patch.object(Path, "home", return_value=self.p),
            patch.dict(SOURCES, {"codex": sessions}),
        ):
            h = History(self.p, {"sources": ["codex"], "projects": [str(allowed)]})
            with self.assertRaises(ValueError):
                h.read_history(1)
            result = h.search_history("纸飞机")["matches"]
            self.assertEqual(len(result), 1)
            self.assertNotIn("workspace", result[0])
            lines = h.read_history(result[0]["session"], term="电机")
            self.assertEqual([item["seq"] for item in lines], [3, 2])
            self.assertNotIn("192.168", str(lines))
            self.assertEqual(len(h.search_history()["matches"]), 1)
            self.assertNotIn("越界", (self.p / "evidence").read_text())
            with self.assertRaises(ValueError):
                h.read_history(2)

    def test_missing_engine_receipt(self):
        with patch("mypeople.investigation.run_agent") as run:
            self.assertEqual(investigate({}, "能收到吗？").text, RECEIPT)
            local = investigate(
                {"local_only": True}, "能收到吗？", engine={"kind": "codex"}
            )
            self.assertIn("仅收件", local.text)
            self.assertNotIn("自检", local.text)
            run.assert_not_called()

    def test_exact_question_no_prefilter(self):
        with patch(
            "mypeople.investigation.run_agent",
            return_value=(Result("answer", "已核实"), [], {"reads": 1}),
        ) as run:
            self.assertEqual(
                investigate({}, "进度？", engine=self.engine).text, "已核实"
            )
            run.assert_called_once_with(self.engine, {}, "进度？", progress=None)
            run.return_value = (
                Result("answer", "私密资料" * 11),
                ["私密资料" * 12],
                {},
            )
            self.assertNotIn(
                "私密资料", investigate({}, "进度？", engine=self.engine).text
            )

    def test_failed_probe_does_not_switch_agent(self):
        other = {"kind": "claude", "exe": "claude"}
        with (
            patch("mypeople.runtime.candidates", return_value=[other, self.engine]),
            patch(
                "mypeople.runtime.subprocess.check_output",
                side_effect=[b"Claude Code", b"codex-cli"],
            ),
            patch("mypeople.runtime.run", side_effect=[ValueError("challenge"), True]),
        ):
            selected, errors = select_engine("claude", {})
            self.assertIsNone(selected)
            self.assertEqual(errors, ["claude: challenge"])

    def test_no_external_tools(self):
        cmd = command(self.engine, self.p)
        for key in (
            "shell_tool",
            "plugins",
            "hooks",
            "apps",
            "multi_agent",
            "computer_use",
            "browser_use",
            "memories",
        ):
            self.assertEqual(cmd[cmd.index(key) - 1], "--disable")
        self.assertIn("notify=[]", cmd)
        self.assertIn("--ephemeral", cmd)
        claude = command({"kind": "claude", "exe": "claude"}, self.p)
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", claude)
        self.assertIn("--strict-mcp-config", claude)
        with self.assertRaises(ValueError):
            command({"kind": "unknown", "exe": "unknown"}, self.p)

    def test_independent_sessions_keep_identical_first_hit(self):
        def sessions(_):
            for key in ("one", "two"):
                yield Session(
                    key,
                    "rev",
                    "",
                    str(self.p),
                    100,
                    lambda: iter([("assistant", 1, "新计划通过")]),
                )

        with (
            patch.object(Path, "home", return_value=self.p),
            patch.dict(SOURCES, {"codex": sessions}),
        ):
            h = History(self.p, {"sources": ["codex"]})
            matches = h.search_history("新计划")["matches"]
            self.assertEqual({r["session"] for r in matches}, {1, 2})

    def test_no_cli_or_unsupported_engine(self):
        for options in ([], [{"kind": "unknown", "exe": "unknown"}]):
            with (
                patch("mypeople.runtime.candidates", return_value=options),
                patch("mypeople.runtime.run") as run,
            ):
                self.assertIsNone(select_engine("agy", {})[0])
                run.assert_not_called()
