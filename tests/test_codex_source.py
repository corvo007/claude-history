import unittest
from pathlib import Path

from codex_source import parse_codex_rollout


class CodexSourceTests(unittest.TestCase):
    def test_rollout_id_wins_over_root_session_group_id(self):
        records = [
            {
                "timestamp": "2026-07-24T01:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "child-rollout-id",
                    "session_id": "shared-root-session-id",
                    "forked_from_id": "parent-thread-id",
                    "cwd": r"D:\work",
                },
            },
            {
                "timestamp": "2026-07-24T01:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "child task"},
            },
        ]

        parsed = parse_codex_rollout(records)

        self.assertEqual(parsed["meta"]["session_id"], "child-rollout-id")
        self.assertEqual(
            parsed["meta"]["forked_from_id"],
            "parent-thread-id",
        )

    def test_parses_real_events_and_ignores_injected_user_messages(self):
        records = [
            {
                "timestamp": "2026-07-24T00:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "session-1",
                    "timestamp": "2026-07-24T00:00:00Z",
                    "cwd": r"\\?\D:\work\demo",
                    "originator": "Codex Desktop",
                    "cli_version": "1.2.3",
                    "thread_source": "user",
                    "git": {"branch": "main"},
                },
            },
            {
                "timestamp": "2026-07-24T00:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "# AGENTS.md instructions for D:\\work\\demo",
                        }
                    ],
                },
            },
            {
                "timestamp": "2026-07-24T00:00:02Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": "find the history parser",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:03Z",
                "type": "event_msg",
                "payload": {
                    "type": "agent_reasoning",
                    "text": "Inspecting the existing design",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:04Z",
                "type": "event_msg",
                "payload": {
                    "type": "agent_message",
                    "message": "I found it.",
                    "phase": "commentary",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:05Z",
                "type": "response_item",
                "_line_number": 6,
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": '{"cmd":"rg parser"}',
                    "call_id": "call-1",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:06Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call-1",
                    "output": '{"exit_code":0,"output":"match"}',
                },
            },
            {
                "timestamp": "2026-07-24T00:00:07Z",
                "type": "event_msg",
                "payload": {
                    "type": "agent_message",
                    "message": "Done.",
                    "phase": "final_answer",
                },
            },
        ]

        parsed = parse_codex_rollout(
            records,
            source_path=Path("rollout.jsonl"),
            thread_metadata={
                "session-1": {
                    "title": "History parser",
                    "model": "gpt-test",
                    "reasoning_effort": "high",
                }
            },
        )

        self.assertIsNotNone(parsed)
        meta = parsed["meta"]
        self.assertEqual(meta["source"], "codex")
        self.assertEqual(meta["project"], r"D:\work\demo")
        self.assertEqual(meta["title"], "History parser")
        self.assertEqual(meta["model"], "gpt-test")
        self.assertEqual(meta["git_branch"], "main")

        self.assertEqual(len(parsed["turns"]), 1)
        turn = parsed["turns"][0]
        self.assertEqual(turn["user_text"], "find the history parser")
        self.assertEqual(turn["assistant_text"], "I found it.\nDone.")
        self.assertEqual(turn["thinking"], "Inspecting the existing design")
        self.assertEqual(len(turn["tools"]), 1)
        self.assertEqual(turn["tools"][0]["tool_name"], "exec_command")
        self.assertEqual(turn["tools"][0]["tool_kind"], "command")
        self.assertIn("rg parser", turn["tools"][0]["summary"])
        self.assertFalse(turn["tools"][0]["is_error"])

    def test_strips_response_annotation_envelope(self):
        records = [
            {
                "timestamp": "2026-07-24T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": "annotated-session"},
            },
            {
                "timestamp": "2026-07-24T00:00:01Z",
                "type": "event_msg",
                "payload": {
                    "type": "user_message",
                    "message": (
                        "# Response annotations:\n"
                        "runtime explanation\n"
                        "<response-annotations>[{\"text\":\"old\"}]"
                        "</response-annotations>\n\n"
                        "## My request for Codex:\n"
                        "继续实验"
                    ),
                },
            },
        ]
        parsed = parse_codex_rollout(records)
        self.assertEqual(parsed["turns"][0]["user_text"], "继续实验")

    def test_keeps_agent_result_and_drops_empty_process_poll(self):
        records = [
            {
                "timestamp": "2026-07-24T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": "agent-session"},
            },
            {
                "timestamp": "2026-07-24T00:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "delegate"},
            },
            {
                "timestamp": "2026-07-24T00:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "wait_agent",
                    "arguments": '{"timeout_ms":30000}',
                    "call_id": "agent-call",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:03Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "agent-call",
                    "output": "full condensed agent result",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:04Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "write_stdin",
                    "arguments": '{"session_id":7,"chars":""}',
                    "call_id": "poll-call",
                },
            },
        ]
        parsed = parse_codex_rollout(records)
        tools = parsed["turns"][0]["tools"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["tool_kind"], "agent_wait")
        self.assertEqual(
            tools[0]["agent_result"],
            "full condensed agent result",
        )

    def test_uses_codex_namespace_for_mcp_and_composite_web_calls(self):
        records = [
            {
                "timestamp": "2026-07-24T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": "namespace-session"},
            },
            {
                "timestamp": "2026-07-24T00:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "search"},
            },
            {
                "timestamp": "2026-07-24T00:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "list_threads",
                    "namespace": "codex_app",
                    "arguments": '{"query":"history"}',
                    "call_id": "mcp-call",
                },
            },
            {
                "timestamp": "2026-07-24T00:00:03Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "run",
                    "namespace": "web",
                    "arguments": (
                        '{"search_query":[{"q":"Semantic Scholar WAF"}]}'
                    ),
                    "call_id": "web-call",
                },
            },
        ]
        parsed = parse_codex_rollout(records)
        mcp_tool, web_tool = parsed["turns"][0]["tools"]
        self.assertEqual(mcp_tool["tool_name"], "list_threads")
        self.assertEqual(mcp_tool["tool_kind"], "mcp")
        self.assertEqual(mcp_tool["summary"], "query=history")
        self.assertEqual(web_tool["tool_name"], "run")
        self.assertEqual(web_tool["tool_kind"], "web_search")
        self.assertIn("Semantic Scholar WAF", web_tool["summary"])

    def test_applies_rollbacks(self):
        records = [
            {
                "timestamp": "2026-07-24T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": "session-2"},
            },
            {
                "timestamp": "2026-07-24T00:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "first"},
            },
            {
                "timestamp": "2026-07-24T00:00:02Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "answer one"},
            },
            {
                "timestamp": "2026-07-24T00:00:03Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "second"},
            },
            {
                "timestamp": "2026-07-24T00:00:04Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "answer two"},
            },
            {
                "timestamp": "2026-07-24T00:00:05Z",
                "type": "event_msg",
                "payload": {"type": "thread_rolled_back", "num_turns": 1},
            },
            {
                "timestamp": "2026-07-24T00:00:06Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "replacement"},
            },
            {
                "timestamp": "2026-07-24T00:00:07Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "new answer"},
            },
        ]

        parsed = parse_codex_rollout(records)
        self.assertEqual(
            [turn["user_text"] for turn in parsed["turns"]],
            ["first", "replacement"],
        )

    def test_fallback_user_parser_rejects_instruction_only_sessions(self):
        records = [
            {
                "timestamp": "2026-07-24T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": "subagent-session"},
            },
            {
                "timestamp": "2026-07-24T00:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "# AGENTS.md instructions for D:\\repo",
                        }
                    ],
                },
            },
        ]

        parsed = parse_codex_rollout(records)
        self.assertEqual(parsed["turns"], [])


if __name__ == "__main__":
    unittest.main()
