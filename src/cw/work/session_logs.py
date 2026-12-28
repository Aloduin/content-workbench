"""Version 1 adapters for explicitly selected local transcripts."""

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..core.exceptions import WorkbenchError
from ..core.redaction import Redactor
from .project import find_declaration_dir

Tool = Literal["claude-code", "codex", "manual"]

# Claude Code events without conversation text. Unknown types are rejected.
CLAUDE_METADATA = frozenset(
    """agent-color agent-name agent-setting ai-title api-request api-request-blob
    api-request-route api-request-shape atis-latch attachment call-started cost-state
    custom-title data-flow-records derived-from file-history-snapshot last-prompt mode
    pr-link progress queue-operation session-owner summary system tag tools-used
    worktree-state""".split()  # noqa: SIM905
)
# Of those, the ones that carry a ``message`` field of their own.
CLAUDE_WITH_MESSAGE = frozenset(
    {"api-request-blob", "attachment", "progress", "system"}
)


class Event(BaseModel):
    model_config = ConfigDict(strict=True)
    type: str
    timestamp: str | None = None
    sessionId: str | None = None
    cwd: str | None = None
    message: dict | None = None
    payload: dict | None = None
    isMeta: bool = False


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def string(value):
    if not isinstance(value, str):
        raise TypeError
    return value


def user_text(text: str) -> str:
    """Strip leading Codex context blocks, retaining an appended question."""
    while True:
        value = text.lstrip()
        if value.startswith("# AGENTS.md instructions for "):
            end = "</INSTRUCTIONS>"
        elif value.startswith("<environment_context>"):
            end = "</environment_context>"
        else:
            return text
        _, found, rest = value.partition(end)
        if not found:
            return text  # a mention of the tag, not an injected block
        text = rest.lstrip("\r\n")


def blocks(value):
    if not isinstance(value, list):
        raise TypeError
    return value


def output(value):
    if value is None:
        return ""
    if isinstance(value, list):
        value = "\n".join(
            string(x["text"])
            for x in value
            if x["type"] in ("text", "input_text", "output_text")
        )
    value = string(value)
    return value if len(value) <= 2000 else "[output omitted]"


def call(item, args):
    name = string(item["name"])
    if not name.strip() or len(name) > 256 or not name.isprintable():
        raise ValueError
    summary = (
        f"{len(args)} fields"
        if isinstance(args, dict)
        else f"{len(string(args))} characters"
    )
    return f"{name} ({summary})"


@dataclass
class Transcript:
    redactor: Redactor
    ids: set[str] = field(default_factory=set)
    directories: set[str] = field(default_factory=set)
    lines: list[str] = field(default_factory=list)
    turns: int = 0
    messages: int = 0

    def add(self, event, role, text):
        if not text.strip():
            return
        stamp = string(event.timestamp)
        datetime.fromisoformat(stamp)
        if role == "user" or not self.turns:
            self.turns += 1
            self.lines.append(f"## Turn {self.turns}")
        if role in ("user", "assistant"):
            self.messages += 1
        # Quote untrusted Markdown so headings and fences cannot hide later turns.
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = self.redactor.redact(text)
        quoted = "\n".join("> " + line for line in text.split("\n"))
        self.lines.append(f"**{role}** {stamp}\n\n{quoted}")

    def codex(self, e):
        p = e.payload
        if e.type == "session_meta":
            self.ids.add(string(p["id"]))
            if p.get("cwd") is not None:
                self.directories.add(string(p["cwd"]))
        elif e.type == "turn_context":
            if p.get("cwd") is not None:
                self.directories.add(string(p["cwd"]))
        elif e.type == "response_item":
            kind = p["type"]
            if kind == "message":
                role = p["role"]
                if role in ("developer", "system"):
                    return
                if role not in ("assistant", "user"):
                    raise ValueError
                parts = []
                for block in blocks(p["content"]):
                    if block["type"] in ("input_text", "output_text"):
                        text = string(block["text"])
                        if role == "user":
                            text = user_text(text)
                        if text:
                            parts.append(text)
                    elif block["type"] not in (
                        "input_image",
                        "input_file",
                        "output_image",
                    ):
                        raise ValueError
                self.add(e, role, "\n".join(parts))
            elif kind in ("function_call", "custom_tool_call"):
                self.add(
                    e,
                    "tool",
                    call(p, p["arguments" if kind == "function_call" else "input"]),
                )
            elif kind in ("function_call_output", "custom_tool_call_output"):
                self.add(e, "result", output(p["output"]))
            elif kind not in (
                "reasoning",
                "additional_tools",
                "web_search_call",
                "image_generation_call",
                "compaction",
                "local_shell_call",
                "configuration_update",
                "tool_search_call",
                "tool_search_output",
            ):
                raise ValueError
        elif e.type not in (
            "event_msg",
            "configuration_update",
            "world_state",
            "token_usage_record",
            "compacted",
        ):
            raise ValueError

    def claude(self, e):
        if e.cwd is not None:
            self.directories.add(e.cwd)
        if e.sessionId is not None:
            self.ids.add(e.sessionId)
        if e.type not in ("user", "assistant"):
            if e.type not in CLAUDE_METADATA or (
                e.message and e.type not in CLAUDE_WITH_MESSAGE
            ):
                raise ValueError
            return
        if not e.sessionId or e.message["role"] != e.type:
            raise ValueError
        if e.isMeta:
            return
        content = e.message["content"]
        if isinstance(content, str):
            self.add(e, e.type, content)
            return
        parts = []

        def flush():  # keep text ahead of the tool calls that follow it
            if parts:
                self.add(e, e.type, "\n".join(parts))
                parts.clear()

        for block in blocks(content):
            kind = block["type"]
            if kind == "text":
                parts.append(string(block["text"]))
            elif kind == "tool_use":
                flush()
                self.add(e, "tool", call(block, block["input"]))
            elif kind == "tool_result":
                flush()
                self.add(e, "result", output(block.get("content", "")))
            elif kind not in (
                "thinking",
                "redacted_thinking",
                "image",
                "document",
                "tool_addition",
                "tool_removal",
                "server_tool_use",
                "web_search_tool_result",
            ):
                raise ValueError
        flush()


def parse_log(text: str, tool: Tool, root: Path, redactor: Redactor) -> tuple[str, str]:
    log = Transcript(redactor)
    try:
        for line in text.split("\n"):
            if not line.strip():
                continue
            event = Event.model_validate(json.loads(line, object_pairs_hook=unique))
            if tool == "codex":
                log.codex(event)
            else:
                log.claude(event)
        if (
            not log.messages
            or len(log.ids) != 1
            or not (identity := log.ids.pop()).strip()
        ):
            raise ValueError
        for cwd in log.directories:
            directory = Path(cwd)
            if (
                not directory.is_absolute()
                or directory.anchor.startswith("\\\\")
                or ".." in directory.parts
                or not directory.is_relative_to(root)
                or (directory != root and find_declaration_dir(directory) != root)
            ):
                raise WorkbenchError("Session project mismatch")
        return "\n\n".join(log.lines) + "\n", identity
    except WorkbenchError:
        raise WorkbenchError("Session project mismatch") from None
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        raise WorkbenchError(
            "Invalid or unsupported session JSONL (parser v1)"
        ) from None
