"""Serve the prepared task's account-backed tools over a Unix socket."""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
from pathlib import Path

from aiohttp import web
from mcp.types import CallToolResult, TextContent

from scripts.containerized.container_agent import consume_task_bundle
from utils.answer_material_policy import (
    DENIED, MERGE_TASK, filtered_output, license_targets_from_bundle,
    license_task_targets, merge_source_policy, request_denied,
)
from utils.mcp.private_tools import BROKER_DIR, LOCAL_SERVERS, SOCKET
from utils.mcp.task_transport_error import HubTaskTransportError
from utils.mcp.tool_servers import MCPServerManager


def references_private_file(value, workspace: Path) -> bool:
    if isinstance(value, dict):
        return any(references_private_file(item, workspace) for item in value.values())
    if isinstance(value, list):
        return any(references_private_file(item, workspace) for item in value)
    if not isinstance(value, str) or len(value) > 4096 or '\n' in value:
        return False
    # Account-backed tools may take local file arguments. Follow existing
    # workspace links for this check without treating resource URLs as files.
    if '://' in value and not value.startswith('file://'):
        return False
    candidate = value.removeprefix('file://')
    if not candidate or candidate.isspace():
        return False
    try:
        path = (workspace / candidate).resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    return any(path.is_relative_to(root) for root in (
        '/workspace/configs', '/workspace/tasks', '/workspace/logs',
        '/proc', '/sys', '/dev', '/root', '/run', '/mnt', '/etc', '/private',
    ))


def tool_app(manager, names, workspace, *, credentials=()):
    app = web.Application(client_max_size=4 * 1024 * 1024)
    tools = {}
    locks = {name: asyncio.Lock() for name in names}

    async def handle(request):
        name = request.match_info['server']
        if name not in names:
            raise web.HTTPNotFound()
        try:
            async with locks[name]:
                if name not in tools:
                    await manager.connect_servers([name])
                    server = manager.connected_servers[name]
                    tools[name] = {tool.name: tool for tool in await server.list_tools()}
            if request.match_info['operation'] == 'list':
                return web.json_response([tool.model_dump(mode='json', by_alias=True, exclude_none=True)
                                          for tool in tools[name].values()])
            payload = await request.json()
            if not isinstance(payload, dict):
                raise web.HTTPBadRequest()
            tool, args = payload.get('name'), payload.get('arguments')
            if not isinstance(tool, str) or tool not in tools[name] or not isinstance(args, dict):
                raise web.HTTPBadRequest()
            if request_denied(args, tool) or references_private_file(args, workspace):
                result = CallToolResult(content=[TextContent(type='text', text=DENIED)], isError=True)
            else:
                result = await manager.connected_servers[name].call_tool(tool, args)
                data = result.model_dump(mode='json', by_alias=True, exclude_none=True)
                if any(secret and secret in str(data) for secret in credentials):
                    result = CallToolResult(content=[TextContent(type='text', text=DENIED)], isError=True)
                else:
                    safe = await filtered_output(data, tool, args)
                    if safe != data:
                        result = CallToolResult(content=[TextContent(type='text', text=safe)], isError=True)
            return web.json_response(result.model_dump(mode='json', by_alias=True, exclude_none=True))
        except web.HTTPException:
            raise
        except HubTaskTransportError:
            raise web.HTTPServiceUnavailable() from None
        except Exception:
            raise web.HTTPBadGateway() from None

    app.router.add_post('/{server}/{operation:list|call}', handle)
    return app


async def run(bundle):
    config = bundle['resolved_task_config']
    names = set(config.get('needed_mcp_servers') or ()) - LOCAL_SERVERS
    workspace = Path(config['agent_workspace'])
    settings = bundle['eval_config']['mcp']
    task_dir = config['task_dir'].rstrip('/')
    license_task_targets.set(license_targets_from_bundle(bundle))
    merge_source_policy.set(task_dir == MERGE_TASK)
    manager = MCPServerManager(agent_workspace=str(workspace), config_dir=settings['server_config_path'],
                               local_token_key_session=config.get('local_token_key_session'),
                               use_hub=True, server_names=names)
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    BROKER_DIR.mkdir(mode=0o755)
    secrets = (os.environ.get('MCPHUB_TOKEN'), os.environ.get('MCPHUB_RUN_TOKEN'))
    server = web.AppRunner(tool_app(manager, names, workspace, credentials=secrets),
                           access_log=None, handler_cancellation=True, shutdown_timeout=3)
    try:
        await server.setup()
        await web.UnixSite(server, str(SOCKET)).start()
        SOCKET.chmod(0o666)
        (BROKER_DIR / 'ready').touch()
        while not stop.is_set() and not (BROKER_DIR / 'stop').exists():
            await asyncio.sleep(.1)
    finally:
        await server.cleanup()
        await manager.ensure_all_disconnected()
        SOCKET.unlink(missing_ok=True)
        (BROKER_DIR / 'stopped').touch()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--bundle_file', required=True)
    args = parser.parse_args()
    asyncio.run(run(consume_task_bundle(args.bundle_file)))
