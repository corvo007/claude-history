import unittest

from clean import parse_session


class ClaudeParserTests(unittest.TestCase):
    def test_keeps_real_user_only_turn(self):
        parsed = parse_session(
            [
                {
                    "type": "user",
                    "sessionId": "user-only",
                    "timestamp": "2026-07-24T00:00:00Z",
                    "message": {"content": "unanswered but important"},
                }
            ]
        )
        self.assertEqual(len(parsed["turns"]), 1)
        self.assertEqual(
            parsed["turns"][0]["user_text"],
            "unanswered but important",
        )

    def test_keeps_agent_result_but_discards_ordinary_output(self):
        parsed = parse_session(
            [
                {
                    "type": "user",
                    "sessionId": "tool-results",
                    "timestamp": "2026-07-24T00:00:00Z",
                    "message": {"content": "run tools"},
                },
                {
                    "type": "assistant",
                    "sessionId": "tool-results",
                    "timestamp": "2026-07-24T00:00:01Z",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "agent-1",
                                "name": "Agent",
                                "input": {
                                    "description": "investigate",
                                    "prompt": "full agent prompt",
                                },
                            },
                            {
                                "type": "tool_use",
                                "id": "bash-1",
                                "name": "Bash",
                                "input": {"command": "exit 1"},
                            },
                        ]
                    },
                },
                {
                    "type": "user",
                    "sessionId": "tool-results",
                    "timestamp": "2026-07-24T00:00:02Z",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "agent-1",
                                "content": "full agent result",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "bash-1",
                                "content": "ordinary output must disappear",
                                "is_error": True,
                            },
                        ]
                    },
                },
            ]
        )
        agent, command = parsed["turns"][0]["tools"]
        self.assertEqual(agent["tool_kind"], "agent_spawn")
        self.assertEqual(agent["agent_prompt"], "full agent prompt")
        self.assertEqual(agent["agent_result"], "full agent result")
        self.assertEqual(command["tool_kind"], "command")
        self.assertTrue(command["is_error"])
        self.assertIsNone(command["agent_result"])
        self.assertNotIn(
            "ordinary output must disappear",
            str(parsed["turns"][0]),
        )


if __name__ == "__main__":
    unittest.main()
