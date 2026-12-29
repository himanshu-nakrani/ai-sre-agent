"""The tools of one environment as an MCP server (SPEC §5.1). None of them can change anything (SRE-04)."""

from __future__ import annotations

import json
import logging
from typing import Any

import mcp_types as types
from mcp.server import Server
from mcp.server.context import ServerRequestContext

from sre_agent import __version__
from sre_agent.tools.service import TOOLS, ToolError, ToolService

log = logging.getLogger(__name__)

_READ_ONLY = types.ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def build_server(service: ToolService, environment: str) -> Server[Any]:
    """A server that answers for this environment only. The service checks the arguments, not this layer."""
    offered = types.ListToolsResult(
        tools=[
            types.Tool(
                name=spec.name,
                description=spec.description,
                input_schema=spec.arguments.model_json_schema(),
                output_schema=spec.result.model_json_schema(mode="serialization"),
                annotations=_READ_ONLY,
            )
            for spec in TOOLS.values()
        ]
    )

    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return offered

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        try:
            result = await service.call(params.name, params.arguments or {})
        except ToolError as e:
            return _refusal(e)
        except Exception as e:
            log.exception("tool %s failed", params.name)
            return _refusal(ToolError("internal_error", f"the tool failed ({type(e).__name__})"))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=result.model_dump_json())],
            structured_content=result.model_dump(mode="json"),
        )

    return Server(
        "sre-agent",
        version=__version__,
        instructions=(
            f"Read-only telemetry of the environment {environment!r}. Times are epoch seconds. "
            f"Its services: {', '.join(service.services)}."
        ),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def _refusal(error: ToolError) -> types.CallToolResult:
    """As text, because an error is not what the tool's output schema describes."""
    said = {"code": error.code, "message": str(error), "retryable": error.retryable}
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(said))], is_error=True
    )
