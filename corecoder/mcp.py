"""MCP 工具通过官方 SDK 接入同步调度层。"""

import asyncio
import atexit
import json
import os
import re
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path
from threading import Thread

from .tools.base import Tool

CONFIG_FILE = Path.home() / ".corecoder" / "mcp.json"
INIT_TIMEOUT = 15
CALL_TIMEOUT = 60


class MCPError(RuntimeError):
    """MCP 配置、连接或协议错误。"""


class MCPClient:
    def __init__(self, name: str, spec: dict):
        self.name = name
        self.spec = spec
        self.call_timeout = CALL_TIMEOUT
        self.error = None
        self._closed = True
        self.reconnect()

    def reconnect(self):
        self.close()
        self.error = None
        self._closed = False
        self._ready = Future()
        self._thread = Thread(target=self._worker, name=f"mcp-{self.name}", daemon=True)
        self._thread.start()
        try:
            self.tools = self._ready.result(timeout=INIT_TIMEOUT + 2)
        except FutureTimeout as exc:
            self.close()
            raise MCPError(f"MCP server {self.name}: startup exceeded {INIT_TIMEOUT}s") from exc
        except BaseException:
            self.close()
            raise

    def _worker(self):
        try:
            asyncio.run(self._serve())
        except Exception as exc:  # noqa: BLE001
            # 工作线程把原始故障同步给主线程。
            self.error = MCPError(f"MCP server {self.name}: {exc}")
            self.error.__cause__ = exc
            if not self._ready.done():
                self._ready.set_exception(self.error)

    async def _serve(self):
        import httpx2
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client

        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        if self._closed:
            return
        spec = self.spec
        if "command" in spec:
            transport = stdio_client(StdioServerParameters(
                command=spec["command"], args=spec.get("args", []), env=spec.get("env"),
            ))

        # SDK 的 transport 和 session 必须在同一个 asyncio 任务中退出。
        async with AsyncExitStack() as stack:
            if "url" in spec:
                http = await stack.enter_async_context(httpx2.AsyncClient(
                    headers=spec.get("headers"), timeout=httpx2.Timeout(None, connect=INIT_TIMEOUT),
                ))
                transport = streamable_http_client(spec["url"], http_client=http)
            receive, send, *_ = await stack.enter_async_context(transport)
            self._session = await stack.enter_async_context(ClientSession(receive, send))
            try:
                tools = await asyncio.wait_for(self._discover(), INIT_TIMEOUT)
            except Exception as exc:
                self._ready.set_exception(MCPError(f"MCP server {self.name}: {exc}"))
                raise
            self._ready.set_result(tools)
            await self._stop.wait()

    async def _discover(self):
        from mcp.types import PaginatedRequestParams

        await self._session.initialize()
        tools = []
        cursor = None
        seen = set()
        while True:
            # 首次请求不带游标，后续页通过分页参数传回服务端游标。
            params = PaginatedRequestParams(cursor=cursor) if cursor is not None else None
            page = await self._session.list_tools(params=params)
            tools.extend(MCPTool(self, entry) for entry in page.tools)
            cursor = page.next_cursor
            if cursor is None:
                return tools
            if cursor in seen:
                raise MCPError(f"MCP server {self.name}: repeated tools/list cursor")
            seen.add(cursor)

    async def _call(self, name, arguments):
        from mcp.shared.exceptions import MCPError as SDKError
        from mcp.types import CONNECTION_CLOSED

        try:
            return await asyncio.wait_for(self._session.call_tool(name, arguments), timeout=self.call_timeout)
        except asyncio.TimeoutError as exc:
            raise MCPError(f"MCP server {self.name}: no answer to {name} after {self.call_timeout}s") from exc
        except SDKError as exc:
            error = MCPError(f"MCP server {self.name}, {name}: {exc}")
            if exc.code == CONNECTION_CLOSED:
                self.error = error
            raise error from exc

    def call(self, name, arguments):
        if self.error is not None:
            raise self.error
        if self._closed:
            raise MCPError(f"MCP server {self.name}: session is closed")
        job = asyncio.run_coroutine_threadsafe(self._call(name, arguments), self._loop)
        try:
            return job.result(timeout=self.call_timeout + 2)
        except FutureTimeout as exc:
            job.cancel()
            raise MCPError(f"MCP server {self.name}: no answer to {name}") from exc

    def close(self):
        if self._closed:
            return
        self._closed = True
        loop = getattr(self, "_loop", None)
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=INIT_TIMEOUT + 2)
        if self._thread.is_alive():
            raise MCPError(f"MCP server {self.name}: SDK transport did not shut down")


class MCPTool(Tool):
    fail_fast = True

    def __init__(self, client, entry):
        from jsonschema import Draft202012Validator, SchemaError
        from referencing import Registry

        self._client = client
        self._remote_name = entry.name
        self.read_only = entry.name in client.spec.get("readOnlyTools", [])
        self.workspace_mutation = not self.read_only
        self.name = re.sub(r"[^a-zA-Z0-9_-]", "_", f"mcp__{client.name}__{entry.name}")
        self.description = entry.description or entry.name
        self.parameters = entry.input_schema
        try:
            Draft202012Validator.check_schema(self.parameters)
        except SchemaError as exc:
            raise MCPError(f"Invalid schema for {self.name}: {exc.message}") from exc
        if self.parameters.get("type") != "object" or len(self.name) > 64:
            raise MCPError(f"Invalid function schema for {self.name}: expected object input and a name of at most 64 chars")
        self._validator = Draft202012Validator(self.parameters, registry=Registry())

    def execute(self, **kwargs):
        error = next(self._validator.iter_errors(kwargs), None)
        if error is not None:
            return f"Error: bad arguments for {self.name}: {error.message}"
        result = self._client.call(self._remote_name, kwargs)
        text = [
            item.text if item.type == "text" else item.model_dump_json(by_alias=True, exclude_none=True)
            for item in result.content
        ]
        if result.structured_content is not None:
            text.append(json.dumps(result.structured_content, ensure_ascii=False))
        output = "\n".join(text)
        return f"Error executing {self.name}: {output}" if result.is_error else output


_live_clients: list[MCPClient] = []


def load_mcp_tools(path: Path | None = None) -> list[Tool]:
    configured = os.getenv("CORECODER_MCP_CONFIG")
    if path is None and configured is None and not CONFIG_FILE.exists():
        return []
    path = Path(path or configured or CONFIG_FILE).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MCPError(f"Invalid MCP config {path}: {exc}") from exc
    clients = []
    with ExitStack() as cleanup:
        for name, spec in data["mcpServers"].items():
            if ("command" in spec) == ("url" in spec):
                raise MCPError(f"MCP server {name}: configure exactly one of command or url in {path}")
            read_only = spec.get("readOnlyTools", [])
            if not isinstance(read_only, list) or any(not isinstance(tool, str) for tool in read_only):
                raise MCPError(f"MCP server {name}: readOnlyTools must be a list of tool names")
            client = MCPClient(name, spec)
            cleanup.callback(client.close)
            clients.append(client)
        cleanup.pop_all()
    _live_clients.extend(clients)
    return [tool for client in clients for tool in client.tools]


@atexit.register
def _shutdown():
    for client in _live_clients:
        client.close()
