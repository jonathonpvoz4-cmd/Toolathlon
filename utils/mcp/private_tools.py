"""Keep account-backed MCPs outside the model UID."""
from __future__ import annotations

import os
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, UnixConnector
from agents.mcp import MCPServer
from mcp.types import CallToolResult, Tool

BROKER_DIR = Path('/run/toolathlon-tools')
SOCKET = BROKER_DIR / 'mcp.sock'
# These MCPs operate on the model's filesystem, browser, or task-local services.
# Leave arbitrary code and filesystem execution under the model UID.
LOCAL_SERVERS = frozenset({
    'excel', 'fetch', 'filesystem', 'git', 'k8s', 'memory', 'pdf-tools',
    'playwright_with_chunk', 'pptx', 'terminal', 'time', 'word',
})


class PrivateToolServer(MCPServer):
    def __init__(self, name: str, timeout: float):
        self._name = name
        self.timeout = timeout
        self.client = None

    @property
    def name(self):
        return self._name

    async def connect(self):
        self.client = ClientSession(connector=UnixConnector(path=str(SOCKET)),
                                    timeout=ClientTimeout(total=self.timeout))
        try:
            await self.list_tools()
        except BaseException:
            await self.cleanup()
            raise

    async def cleanup(self):
        if self.client:
            await self.client.close()
            self.client = None

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, *_):
        await self.cleanup()

    async def request(self, operation, request=None):
        async with self.client.post(f'http://task/{self.name}/{operation}', json=request) as response:
            if response.status == 503:
                from utils.mcp.task_transport_error import FAILURE_MARKER, HubTaskTransportError
                raise HubTaskTransportError(f'{FAILURE_MARKER}: {self.name}')
            response.raise_for_status()
            return await response.json()

    async def list_tools(self, *args, **kwargs):
        return [Tool.model_validate(tool) for tool in await self.request('list')]

    async def call_tool(self, tool_name, arguments):
        return CallToolResult.model_validate(
            await self.request('call', {'name': tool_name, 'arguments': arguments or {}}))


def isolated_agent() -> bool:
    return os.environ.get('TOOLATHLON_PRIVATE_TOOLS') == '1' and os.geteuid() == 65532
