"""The worker's side of the MCP connection: answers become results again, and refusals ``ToolError``s."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import mcp_types as types
from mcp import Client, MCPError
from mcp.server import Server
from pydantic import ValidationError

from sre_agent.tools.results import ToolResult
from sre_agent.tools.service import TOOLS, ToolError


class McpTools:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def call(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
        spec = TOOLS.get(tool)
        if spec is None:  # nothing outside the allowlist is ever sent
            raise ToolError("unknown_tool", f"there is no tool named {tool!r}")
        try:
            answer = await self._client.call_tool(tool, dict(args))
        except MCPError as e:
            raise ToolError(
                "tools_unavailable", "the tool server did not answer the call", retryable=True
            ) from e
        if answer.is_error:
            raise _error(answer)
        try:
            return spec.result.model_validate(answer.structured_content)
        except ValidationError:
            raise ToolError("invalid_result", "the tool server's answer is not what it promises") from None


def _error(answer: types.CallToolResult) -> ToolError:
    try:
        [block] = answer.content
        assert isinstance(block, types.TextContent)
        said = json.loads(block.text)
        return ToolError(said["code"], said["message"], retryable=said["retryable"])
    except (AssertionError, ValueError, KeyError, TypeError):
        return ToolError("tool_failed", "the tool failed without saying why")


@asynccontextmanager
async def connect(server: Server[Any]) -> AsyncIterator[McpTools]:
    """Talk to a server in this process. Open and close the connection in the same task.

    What goes wrong in the work comes out as it is. Raised inside the connection it would arrive wrapped in an
    exception group, and the worker tells a lost lease from a failure by its type.
    """
    failed: Exception | None = None
    # Answers are parsed strictly above, which covers what the client's own schema check would.
    async with Client(server, validate_tool_results=False) as client:
        try:
            yield McpTools(client)
        except Exception as e:
            failed = e
    if failed is not None:
        raise failed
