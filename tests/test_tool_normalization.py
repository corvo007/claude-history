import unittest

from tool_normalization import normalize_tool_call


class ToolNormalizationTests(unittest.TestCase):
    def test_cross_agent_aliases_share_kinds(self):
        cases = [
            ("claude", "Bash", {"command": "rg parser"}, "command"),
            ("codex", "exec_command", {"cmd": "rg parser"}, "command"),
            ("claude", "Write", {"file_path": "a.py"}, "file_change"),
            ("codex", "apply_patch", "*** Update File: a.py\n", "file_change"),
            ("claude", "Grep", {"pattern": "needle"}, "code_search"),
            ("codex", "update_plan", {"plan": []}, "plan"),
        ]
        for source, name, arguments, expected in cases:
            with self.subTest(name=name):
                normalized = normalize_tool_call(source, name, arguments)
                self.assertEqual(normalized["tool_name"], name)
                self.assertEqual(normalized["tool_kind"], expected)

    def test_unknown_tool_keeps_name_but_not_argument_json(self):
        normalized = normalize_tool_call(
            "codex",
            "future_tool",
            {"secret": "must-not-be-copied", "huge": [1, 2, 3]},
        )
        self.assertEqual(normalized["tool_name"], "future_tool")
        self.assertEqual(normalized["tool_kind"], "unknown")
        self.assertEqual(normalized["summary"], "")

    def test_apply_patch_keeps_only_affected_files(self):
        normalized = normalize_tool_call(
            "codex",
            "apply_patch",
            "*** Update File: clean.py\n"
            "@@\n"
            "-old secret body\n"
            "+new secret body\n"
            "*** Add File: tests/test_clean.py\n",
        )
        self.assertEqual(
            normalized["summary"],
            "clean.py, tests/test_clean.py",
        )
        self.assertNotIn("secret body", normalized["summary"])

    def test_update_plan_keeps_step_names(self):
        normalized = normalize_tool_call(
            "codex",
            "update_plan",
            {
                "explanation": "long runtime chatter",
                "plan": [
                    {"step": "inspect parser", "status": "completed"},
                    {"step": "build index", "status": "in_progress"},
                ],
            },
        )
        self.assertEqual(
            normalized["summary"],
            "inspect parser | build index",
        )

    def test_empty_process_poll_is_dropped(self):
        self.assertIsNone(
            normalize_tool_call(
                "codex",
                "write_stdin",
                {"session_id": 42, "chars": ""},
            )
        )
        normalized = normalize_tool_call(
            "codex",
            "write_stdin",
            {"session_id": 42, "chars": "\u0003"},
        )
        self.assertEqual(normalized["tool_kind"], "process_input")
        self.assertEqual(normalized["summary"], "session=42 input_chars=1")

    def test_agent_prompt_is_full_while_summary_is_concise(self):
        prompt = "investigate this exact issue\n" + ("detail " * 500)
        normalized = normalize_tool_call(
            "codex",
            "spawn_agent",
            {
                "task_name": "investigator",
                "agent_type": "explorer",
                "message": prompt,
            },
        )
        self.assertEqual(normalized["tool_kind"], "agent_spawn")
        self.assertEqual(normalized["summary"], "investigator")
        self.assertEqual(normalized["agent_prompt"], prompt)

    def test_mcp_summary_keeps_only_core_arguments(self):
        normalized = normalize_tool_call(
            "claude",
            "mcp__claude-history__search",
            {
                "query": "semantic scholar",
                "path": "D:/work",
                "opaque": {"large": "payload"},
            },
        )
        self.assertEqual(normalized["tool_kind"], "mcp")
        self.assertIn("query=semantic scholar", normalized["summary"])
        self.assertIn("path=D:/work", normalized["summary"])
        self.assertNotIn("opaque", normalized["summary"])

    def test_codex_namespace_marks_deferred_mcp_without_changing_raw_name(self):
        normalized = normalize_tool_call(
            "codex",
            "list_threads",
            {"query": "semantic scholar", "limit": 20},
            namespace="codex_app",
        )
        self.assertEqual(normalized["tool_name"], "list_threads")
        self.assertEqual(normalized["tool_kind"], "mcp")
        self.assertEqual(normalized["summary"], "query=semantic scholar")

    def test_codex_web_run_extracts_nested_query_and_fetch_arguments(self):
        normalized = normalize_tool_call(
            "codex",
            "run",
            {
                "search_query": [{"q": "Semantic Scholar WAF"}],
                "open": [{"ref_id": "turn0search0"}],
            },
            namespace="web",
        )
        self.assertEqual(normalized["tool_name"], "run")
        self.assertEqual(normalized["tool_kind"], "web_search")
        self.assertIn(
            "search_query(q=Semantic Scholar WAF)",
            normalized["summary"],
        )
        self.assertIn("open(ref_id=turn0search0)", normalized["summary"])

    def test_builtin_unknown_namespace_does_not_become_mcp(self):
        normalized = normalize_tool_call(
            "codex",
            "future_tool",
            {"secret": "must-not-be-copied"},
            namespace="functions",
        )
        self.assertEqual(normalized["tool_kind"], "unknown")
        self.assertEqual(normalized["summary"], "")


if __name__ == "__main__":
    unittest.main()
