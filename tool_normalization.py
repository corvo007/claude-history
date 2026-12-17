"""Shared tool-call normalization for Claude Code and Codex histories.

The raw tool name is preserved for provenance.  ``tool_kind`` provides a
small cross-agent vocabulary, while ``summary`` keeps only the parameters
that are useful when reconstructing what happened.  Ordinary tool outputs
are intentionally not handled here; parsers retain only error status, except
for sub-agent communication where the full prompt/result is research data.
"""

from __future__ import annotations

import json
import re
from typing import Any


SUMMARY_LIMIT = 1_000

_PATCH_FILE_RE = re.compile(
    r"^\*\*\* (?:Add|Update|Delete) File: (.+)$",
    re.MULTILINE,
)

_COMMAND_NAMES = {
    "bash",
    "powershell",
    "exec_command",
    "shell_command",
    "shell",
    "run_shell_command",
    "run_terminal_cmd",
    "execute_command",
    "copilot_runinterminal",
}
_CODE_EXEC_NAMES = {"exec", "js", "execute"}
_FILE_READ_NAMES = {
    "read",
    "read_file",
    "view_file",
    "read_many_files",
    "copilot_readfile",
}
_FILE_CHANGE_NAMES = {
    "edit",
    "write",
    "apply_patch",
    "edit_file",
    "write_file",
    "replace",
    "search_replace",
    "replace_in_file",
    "write_to_file",
    "apply_diff",
    "copilot_replacestring",
    "copilot_insertfile",
}
_CODE_SEARCH_NAMES = {
    "grep",
    "glob",
    "grep_search",
    "search_files",
    "codebase_search",
    "file_search",
    "list_dir",
    "list_directory",
    "list_files",
    "copilot_findfiles",
    "copilot_findtextinfiles",
}
_WEB_SEARCH_NAMES = {"websearch", "web_search", "google_web_search"}
_WEB_FETCH_NAMES = {"webfetch", "web_fetch"}
_PLAN_NAMES = {
    "manage_task",
    "todowrite",
    "taskcreate",
    "taskupdate",
    "update_plan",
    "enterplanmode",
    "exitplanmode",
    "tasklist",
    "taskget",
    "get_goal",
    "create_goal",
    "update_goal",
}
_AGENT_SPAWN_NAMES = {
    "subagent", "invoke_subagent", "browser_subagent",
    "agent",
    "task",
    "new_task",
    "spawn_agent",
    "create_thread",
}
_AGENT_MESSAGE_NAMES = {
    "agent_message",
    "sendmessage",
    "send_message",
    "followup_task",
}
_AGENT_CONTROL_NAMES = {
    "taskstop",
    "close_agent",
    "interrupt_agent",
    "list_agents",
    "teamcreate",
    "teamdelete",
}
_AGENT_WAIT_NAMES = {"taskoutput", "wait_agent", "subagent_result"}
_TOOL_DISCOVERY_NAMES = {
    "toolsearch",
    "tool_search",
    "search_tool_bm25",
}
_SKILL_NAMES = {"skill"}
_RESOURCE_NAMES = {
    "listmcpresourcestool",
    "list_mcp_resources",
    "list_mcp_resource_templates",
    "read_mcp_resource",
}
_IMAGE_NAMES = {
    "image_generation",
    "imagegen",
    "view_image",
}
_USER_INPUT_NAMES = {
    "askuserquestion",
    "request_user_input",
    "question",
    "ask_question",
    "ask_followup_question",
}
_PROCESS_INPUT_NAMES = {"write_stdin", "send_input"}
_PROCESS_WAIT_NAMES = {"wait"}
_CODE_INTELLIGENCE_NAMES = {"lsp"}
_SCHEDULER_NAMES = {
    "croncreate",
    "crondelete",
    "cronlist",
    "schedulewakeup",
}

_CORE_ARGUMENT_KEYS = (
    "query",
    "pattern",
    "path",
    "file_path",
    "url",
    "uri",
    "ref_id",
    "selector",
    "source",
    "project",
    "target",
    "session",
    "session_id",
    "threadId",
    "thread_id",
    "cell_id",
    "pageno",
    "q",
    "prompt",
    "ticker",
    "location",
    "team",
    "date_from",
    "date_to",
)


def decode_arguments(raw: Any) -> Any:
    """Decode JSON-encoded tool arguments without guessing other formats."""
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def trim_summary(value: Any, limit: int = SUMMARY_LIMIT) -> str:
    """Render and cap a summary without ever serializing an unknown object."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "…"


def _leaf_name(raw_name: str) -> str:
    if raw_name.startswith("mcp__"):
        return raw_name.rsplit("__", 1)[-1].lower()
    return raw_name.rsplit(".", 1)[-1].lower()


def _web_action_kind(arguments: Any) -> str | None:
    if not isinstance(arguments, dict):
        return None
    action = str(arguments.get("type") or "").lower()
    if action in {"search", "search_query"}:
        return "web_search"
    if action in {"image_query"}:
        return "image_search"
    if action in {"open", "click", "find"}:
        return "web_fetch"
    if action in {"screenshot"}:
        return "browser"
    if action in {"finance", "weather", "sports", "time"}:
        return "structured_lookup"
    return None


def _web_run_kind(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return "web_fetch"
    if arguments.get("search_query"):
        return "web_search"
    if arguments.get("image_query"):
        return "image_search"
    if any(arguments.get(key) for key in ("open", "click", "find")):
        return "web_fetch"
    if any(
        arguments.get(key)
        for key in ("finance", "weather", "sports", "time")
    ):
        return "structured_lookup"
    return "web_fetch"


def classify_tool(
    raw_name: str,
    raw_arguments: Any = None,
    *,
    namespace: str | None = None,
) -> str:
    """Map source-specific names to a stable cross-agent operation kind."""
    name = _leaf_name(raw_name)
    arguments = decode_arguments(raw_arguments)
    namespace_name = str(namespace or "").lower()

    if raw_name.startswith("mcp__") and name.startswith("browser_"):
        return "browser"
    if name.startswith("browser_") or name.startswith("computer_"):
        return "browser"
    if name == "run" and namespace_name == "web":
        return _web_run_kind(arguments)
    if name in _COMMAND_NAMES:
        return "command"
    if name == "run_command":
        return "command"
    if name == "call_mcp_tool":
        return "mcp"
    if name in _CODE_EXEC_NAMES:
        return "code_exec"
    if name in _FILE_READ_NAMES:
        return "file_read"
    if name in _FILE_CHANGE_NAMES:
        return "file_change"
    if name in _CODE_SEARCH_NAMES:
        return "code_search"
    if name in _WEB_SEARCH_NAMES:
        return _web_action_kind(arguments) or "web_search"
    if name in _WEB_FETCH_NAMES:
        return "web_fetch"
    if name in _PLAN_NAMES:
        return "plan"
    if name in _AGENT_SPAWN_NAMES:
        return "agent_spawn"
    if name in _AGENT_MESSAGE_NAMES:
        return "agent_message"
    if name in _AGENT_CONTROL_NAMES:
        return "agent_control"
    if name in _AGENT_WAIT_NAMES:
        return "agent_wait"
    if name in _TOOL_DISCOVERY_NAMES:
        return "tool_discovery"
    if name in _SKILL_NAMES:
        return "skill"
    if name in _RESOURCE_NAMES:
        return "resource_read"
    if name in _IMAGE_NAMES:
        return "image"
    if name in _USER_INPUT_NAMES:
        return "user_input"
    if name in _PROCESS_INPUT_NAMES:
        return "process_input"
    if name in _PROCESS_WAIT_NAMES:
        return "process_wait"
    if name in _CODE_INTELLIGENCE_NAMES:
        return "code_intelligence"
    if name in _SCHEDULER_NAMES:
        return "scheduler"
    if raw_name.startswith("mcp__"):
        return "mcp"
    if namespace_name and namespace_name not in {
        "collaboration",
        "functions",
        "image_gen",
        "web",
    }:
        # Codex stores deferred plugin/App/MCP provenance separately from the
        # raw function name (for example name=list_threads,
        # namespace=codex_app). Keep the raw name, but classify it as MCP.
        return "mcp"
    return "unknown"


def retains_agent_result(tool_kind: str) -> bool:
    """Whether a tool output is sub-agent conversation data, not tool noise."""
    return tool_kind.startswith("agent_")


def _string_value(value: Any) -> str:
    if value in (None, "", [], {}):
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    if isinstance(value, list):
        scalar_values = [
            str(item)
            for item in value
            if isinstance(item, (str, int, float, bool))
        ]
        return ", ".join(scalar_values)
    return ""


def _core_argument_summary(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    selected = []
    for key in _CORE_ARGUMENT_KEYS:
        value = _string_value(arguments.get(key))
        if value:
            selected.append(f"{key}={value}")
    return trim_summary(" ".join(selected))


def _web_run_summary(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    selected = []
    field_keys = {
        "search_query": ("q",),
        "image_query": ("q",),
        "open": ("ref_id",),
        "click": ("ref_id", "id"),
        "find": ("ref_id", "pattern"),
        "finance": ("ticker",),
        "weather": ("location",),
        "sports": ("team", "opponent", "date_from", "date_to"),
        "time": ("utc_offset",),
    }
    for action, keys in field_keys.items():
        items = arguments.get(action)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            values = [
                f"{key}={item[key]}"
                for key in keys
                if item.get(key) not in (None, "")
            ]
            if values:
                selected.append(f"{action}({', '.join(values)})")
    return trim_summary(" | ".join(selected))


def _plan_summary(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    plan = arguments.get("plan")
    if isinstance(plan, list):
        steps = [
            str(item.get("step") or item.get("content") or "")
            for item in plan
            if isinstance(item, dict)
            and (item.get("step") or item.get("content"))
        ]
        if steps:
            return trim_summary(" | ".join(steps))
    todos = arguments.get("todos")
    if isinstance(todos, list):
        steps = [
            str(item.get("content") or item.get("subject") or "")
            for item in todos
            if isinstance(item, dict)
            and (item.get("content") or item.get("subject"))
        ]
        if steps:
            return trim_summary(" | ".join(steps))
    return trim_summary(
        arguments.get("description")
        or arguments.get("subject")
        or arguments.get("step")
        or arguments.get("objective")
        or arguments.get("status")
        or ""
    )


def _question_summary(arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return ""
    questions = arguments.get("questions")
    if isinstance(questions, list):
        texts = [
            str(item.get("question") or "")
            for item in questions
            if isinstance(item, dict) and item.get("question")
        ]
        if texts:
            return trim_summary(" | ".join(texts))
    return trim_summary(arguments.get("question") or arguments.get("prompt") or "")


def _summary_for_kind(
    raw_name: str,
    tool_kind: str,
    arguments: Any,
) -> str:
    name = _leaf_name(raw_name)

    if tool_kind == "command":
        if not isinstance(arguments, dict):
            return trim_summary(arguments)
        return trim_summary(
            arguments.get("description")
            or arguments.get("cmd")
            or arguments.get("command")
            or ""
        )

    if tool_kind == "code_exec":
        if isinstance(arguments, dict):
            return trim_summary(
                arguments.get("code")
                or arguments.get("script")
                or arguments.get("input")
                or ""
            )
        return trim_summary(arguments)

    if tool_kind in {"file_read", "file_change"}:
        if name == "apply_patch" and isinstance(arguments, str):
            files = _PATCH_FILE_RE.findall(arguments)
            return trim_summary(", ".join(files))
        if isinstance(arguments, dict):
            if name == "apply_patch":
                patch = arguments.get("patch") or arguments.get("input")
                if isinstance(patch, str):
                    files = _PATCH_FILE_RE.findall(patch)
                    return trim_summary(", ".join(files))
            return trim_summary(
                arguments.get("file_path")
                or arguments.get("path")
                or ""
            )
        return ""

    if tool_kind == "code_search":
        if not isinstance(arguments, dict):
            return trim_summary(arguments)
        pattern = arguments.get("pattern") or arguments.get("query") or ""
        path = arguments.get("path") or ""
        return trim_summary(f"{pattern} in {path}" if path else pattern)

    if tool_kind in {
        "web_search",
        "image_search",
        "web_fetch",
        "structured_lookup",
    }:
        if not isinstance(arguments, dict):
            return trim_summary(arguments)
        if name == "run":
            return _web_run_summary(arguments)
        return trim_summary(
            arguments.get("query")
            or arguments.get("q")
            or arguments.get("url")
            or arguments.get("ref_id")
            or _core_argument_summary(arguments)
        )

    if tool_kind == "plan":
        return _plan_summary(arguments)

    if tool_kind.startswith("agent_"):
        if not isinstance(arguments, dict):
            return ""
        return trim_summary(
            arguments.get("description")
            or arguments.get("task_name")
            or arguments.get("target")
            or arguments.get("agent_type")
            or ""
        )

    if tool_kind == "process_input":
        if not isinstance(arguments, dict):
            return ""
        chars = arguments.get("chars")
        if chars in (None, ""):
            chars = arguments.get("input")
        if chars in (None, ""):
            return ""
        prefix = (
            f"session={arguments.get('session_id')} "
            if arguments.get("session_id") is not None
            else ""
        )
        return f"{prefix}input_chars={len(str(chars))}".strip()

    if tool_kind == "user_input":
        return _question_summary(arguments)

    if tool_kind == "skill":
        if isinstance(arguments, dict):
            return trim_summary(
                arguments.get("skill")
                or arguments.get("name")
                or arguments.get("path")
                or ""
            )
        return trim_summary(arguments)

    if tool_kind in {
        "mcp",
        "browser",
        "tool_discovery",
        "resource_read",
        "image",
        "process_wait",
        "code_intelligence",
        "scheduler",
    }:
        return _core_argument_summary(arguments)

    # Unknown tools keep the raw name in ``tool_name`` but no arguments.
    return ""


def normalize_tool_call(
    source: str,
    raw_name: str,
    raw_arguments: Any,
    *,
    namespace: str | None = None,
) -> dict[str, Any] | None:
    """Normalize one tool call, returning ``None`` for empty process polls."""
    raw_name = str(raw_name or "")
    arguments = decode_arguments(raw_arguments)
    if source == "opencode" and isinstance(arguments, dict) and "filePath" in arguments:
        arguments = {**arguments, "file_path": arguments["filePath"]}
    if source == "cursor" and isinstance(arguments, dict):
        if "target_file" in arguments:
            arguments = {**arguments, "file_path": arguments["target_file"]}
        elif "relative_workspace_path" in arguments:
            arguments = {**arguments, "path": arguments["relative_workspace_path"]}
    if source == "antigravity" and isinstance(arguments, dict):
        # These names come from the native tool schemas. Keep only parameters
        # used by the shared summary functions; never copy Content/Replacement.
        arguments = dict(arguments)
        aliases = {
            "Path": "path", "AbsolutePath": "path", "TargetFile": "file_path",
            "CommandLine": "command", "Query": "query", "SearchQuery": "query",
            "Prompt": "prompt", "Message": "message", "TaskId": "target",
            "toolSummary": "description", "Action": "status",
        }
        for key, alias in aliases.items():
            if key in arguments:
                arguments.setdefault(alias, arguments[key])
        if raw_name == "call_mcp_tool":
            nested = decode_arguments(arguments.get("Arguments", {}))
            arguments = {
                **(nested if isinstance(nested, dict) else {}),
                "target": f"{arguments.get('ServerName', '')}/{arguments.get('ToolName', '')}",
            }
    tool_kind = classify_tool(
        raw_name,
        arguments,
        namespace=namespace,
    )

    if tool_kind == "process_input" and isinstance(arguments, dict):
        chars = arguments.get("chars")
        if chars in (None, ""):
            chars = arguments.get("input")
        if chars in (None, ""):
            return None

    agent_prompt = None
    if tool_kind.startswith("agent_") and isinstance(arguments, dict):
        prompt = arguments.get("message") or arguments.get("prompt")
        if prompt not in (None, ""):
            agent_prompt = str(prompt)

    return {
        "tool_name": raw_name,
        "tool_kind": tool_kind,
        "summary": _summary_for_kind(raw_name, tool_kind, arguments),
        "agent_prompt": agent_prompt,
        "agent_result": None,
        "is_error": False,
    }
