"""Expose the selected replay tool API through an MCP stdio server."""

import argparse
import asyncio
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server


async def serve(api):
    def request(path, arguments=None):
        body = None if arguments is None else json.dumps(arguments).encode()
        with urlopen(Request(api + path, data=body, headers={"Content-Type": "application/json"}),
                     timeout=35) as result:
            return json.load(result)

    tools = [types.Tool.model_validate(item) for item in request("/tools")]
    names = {item.name for item in tools}

    async def list_tools(_context, _params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(_context, params):
        is_error = False
        if params.name not in names:
            result = {"error": f"Unknown tool: {params.name}"}
            is_error = True
        else:
            try:
                result = await asyncio.to_thread(request, f"/tools/{params.name}", params.arguments or {})
            except HTTPError as error:
                result = {"error": error.read(4000).decode(errors="replace"), "status": error.code}
                is_error = True
            except (URLError, TimeoutError) as error:
                result = {"error": f"Replay tool API unavailable: {error}"}
                is_error = True
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, separators=(",", ":")))],
            isError=is_error,
        )

    server = Server("cloudopsbench-suite", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("api", help="Base URL of the running case tool API")
    asyncio.run(serve(parser.parse_args().api.rstrip("/")))
