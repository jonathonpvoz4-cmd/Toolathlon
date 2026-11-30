from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from mcp.types import CallToolResult, TextContent, Tool

from scripts.containerized.private_mcp import references_private_file, tool_app
from utils.mcp import private_tools


@pytest.mark.asyncio
async def test_account_broker_limits_tools_and_preserves_business_calls(tmp_path):
    private = tmp_path / 'alias'
    private.symlink_to('/workspace/configs/google_credentials.json')
    assert references_private_file(str(private), tmp_path)
    assert not references_private_file('https://example.org/object.csv', tmp_path)
    query = Tool(name='query', description='Business query', inputSchema={'type': 'object'})
    backend = SimpleNamespace(
        list_tools=AsyncMock(return_value=[query]),
        call_tool=AsyncMock(return_value=CallToolResult(content=[TextContent(type='text', text='ok')])),
    )
    manager = SimpleNamespace(connect_servers=AsyncMock(), connected_servers={'google-cloud': backend})
    async with TestClient(TestServer(tool_app(manager, {'google-cloud'}, tmp_path))) as model:
        assert (await model.post('/terminal/list')).status == 404
        result = await model.post('/google-cloud/list')
        assert (await result.json())[0]['name'] == 'query'
        manager.connect_servers.assert_awaited_once_with(['google-cloud'])
        for args in [{'sql': 'SELECT * FROM region.INFORMATION_SCHEMA.JOBS_BY_USER'},
                     {'path': str(private)}]:
            result = await model.post('/google-cloud/call', json={'name': 'query', 'arguments': args})
            assert (await result.json())['isError']
        backend.call_tool.assert_not_awaited()
        args = {'sql': 'SELECT * FROM sales.orders'}
        result = await model.post('/google-cloud/call', json={'name': 'query', 'arguments': args})
        assert (await result.json())['content'][0]['text'] == 'ok'
        backend.call_tool.assert_awaited_once_with('query', args)

        # The private bridge must preserve native STDIO's large tool arguments.
        large_args = {'text': 'x' * (5 * 1024 * 1024)}
        result = await model.post('/google-cloud/call', json={'name': 'query', 'arguments': large_args})
        assert result.status == 200
        assert (await result.json())['content'][0]['text'] == 'ok'
        backend.call_tool.assert_awaited_with('query', large_args)


@pytest.mark.asyncio
async def test_account_tool_client_uses_unix_socket(tmp_path, monkeypatch):
    socket = tmp_path / 'tool.sock'
    monkeypatch.setattr(private_tools, 'SOCKET', socket)
    query = Tool(name='query', inputSchema={'type': 'object'})
    result = CallToolResult(content=[TextContent(type='text', text='ok')])
    backend = SimpleNamespace(list_tools=AsyncMock(return_value=[query]),
                              call_tool=AsyncMock(return_value=result))
    manager = SimpleNamespace(connect_servers=AsyncMock(), connected_servers={'google-cloud': backend})
    runner = web.AppRunner(tool_app(manager, {'google-cloud'}, tmp_path))
    await runner.setup()
    try:
        await web.UnixSite(runner, str(socket)).start()
        async with private_tools.PrivateToolServer('google-cloud', 5) as server:
            assert (await server.list_tools())[0].name == 'query'
            assert await server.call_tool('query', {'sql': 'SELECT 1'}) == result
    finally:
        await runner.cleanup()
