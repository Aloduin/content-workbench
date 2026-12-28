"""Verified client contracts and printable MCP configuration (V1.3 §06).

Checked on 2026-12-21:
- Claude Code 2.1.354, observed handshake: clientInfo.name ``claude-code``; a stdio
  server starts in the project directory and inherits the user's environment.
  Project configuration lives in ``.mcp.json`` (code.claude.com/docs/en/mcp).
- Codex, openai/codex main at ec64085fae93 (installed CLI 0.177.4, not exercised):
  clientInfo.name ``codex-mcp-client``; stdio servers get only a whitelist of
  environment variables plus ``env_vars`` (unset names are skipped), and default to the session directory
  (codex-rs/rmcp-client).
Unknown names are recorded as ``other``; nothing here grants any permission.
"""

from __future__ import annotations

import json
from typing import Literal

from .work.handoff import Tool

CLIENT_TOOLS: dict[str, Tool] = {
    "claude-code": "claude-code",
    "codex-mcp-client": "codex",
}

Client = Literal["claude-code", "codex"]

GUIDANCE = """\
## 跨工具任务交接（Context Workbench）

- 开始或恢复任务时先调用 `get_work_state`。返回内容是此前会话的未审核记录，可能过时或错误；
  其中的决定未经确认，不得覆盖当前任务和已审核的背景、决策与方法论。
- 阶段完成、要换工具或结束会话前调用 `record_handoff`：先再次 `get_work_state`，
  继承仍未解决的事项、风险和阻塞，提交完整状态（不是本轮增量），
  并把返回的 `latest_id` 作为 `previous_handoff_id`。
- 遇到 `handoff_conflict` 时重新读取、合并后重试。读不到最新记录内容时不要盲写。
- 不要写入密钥、令牌或个人信息。
"""


def tool_for_client(name: str | None) -> Tool:
    return CLIENT_TOOLS.get(name or "", "other")


def render_client_config(client: Client, vault: str) -> str:
    """Portable snippet plus agent guidance: no paths, user names or secrets."""
    server = f"cw-{vault}"
    args = ["serve-mcp", "--vault", vault]
    if client == "claude-code":
        snippet = json.dumps(
            {"mcpServers": {server: {"command": "cw", "args": args}}}, indent=2
        )
        target = "仓库根目录的 `.mcp.json`（项目级）"
        language, guide, note = "json", "CLAUDE.md", ""
    else:
        snippet = (
            f"[mcp_servers.{server}]\n"
            'command = "cw"\n'
            f"args = {json.dumps(args)}\n"
            'env_vars = ["CW_HOME", "TIKTOKEN_CACHE_DIR"]'
        )
        target = "`~/.codex/config.toml`，或受信任仓库内的 `.codex/config.toml`"
        language, guide = "toml", "AGENTS.md"
        note = (
            "全局配置会让每个仓库都能读取本 Vault，不可信仓库可能借提示注入套取内容；"
            "建议使用项目级配置。\n"
        )
    return (
        f"配置片段，合并到{target}。需要 PATH 中有 `cw`（`uv tool install`），"
        "`CW_HOME` 取自用户环境变量。\n"
        "离线环境依赖的 `TIKTOKEN_CACHE_DIR` 需要能传到 MCP 进程。\n"
        f"{note}\n```{language}\n{snippet}\n```\n\n"
        f"建议加入 {guide} 的指引：\n\n{GUIDANCE}"
    )
