"""Task-scoped Hub access backed by credentials held in the evaluation runner."""
from __future__ import annotations

from dataclasses import dataclass
import hmac
import json
import os
import re
from urllib.parse import unquote

from aiohttp import ClientError, ClientSession, web
from multidict import CIMultiDict
from yarl import URL

from scripts.platform.model_relay import task_token
from utils.answer_material_policy import protected_source

# Keep this list importable before the benchmark workspace has been prepared.
from utils.mcp.private_tools import LOCAL_SERVERS

_PHASES = {'prepare', 'tool', 'agent', 'evaluate'}
_TASK = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
_NAME = r'[A-Za-z0-9_-]+'
_SERVER = r'[A-Za-z0-9_.-]+'
_RESERVED_REQUEST_HEADERS = {
    'host', 'x-mcphub-run-token',
    'x-mcphub-task-id', 'x-mcphub-stage', 'x-mcphub-target',
}
_HOP_BY_HOP_HEADERS = {
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailer', 'transfer-encoding', 'upgrade', 'proxy-connection',
}
_CREDENTIAL_HEADERS = {
    'cookie', 'authorization', 'x-api-key', 'api-key', 'apikey',
    'x-auth-token', 'x-access-token', 'access-token', 'x-refresh-token', 'x-session-token',
}


def _connection_headers(headers):
    return _HOP_BY_HOP_HEADERS | {
        part.strip().lower() for name, value in headers.items()
        if name.lower() == 'connection' for part in value.split(',')
    }


def _request_headers(headers):
    blocked = _connection_headers(headers) | _RESERVED_REQUEST_HEADERS | _CREDENTIAL_HEADERS
    return CIMultiDict((name, value) for name, value in headers.items()
                       if name.lower() not in blocked)


def _response_headers(headers, credentials):
    blocked = _connection_headers(headers) | _CREDENTIAL_HEADERS | {'set-cookie'}
    return CIMultiDict((name, value) for name, value in headers.items()
                       if name.lower() not in blocked
                       and not name.lower().startswith('x-mcphub-')
                       and not any(secret and secret in value for secret in credentials))


def hub_capability(secret: str, phase: str, task: str) -> str:
    if phase not in _PHASES or not _TASK.fullmatch(task):
        raise ValueError('Invalid Hub task scope')
    return f'{phase}:{task}:{task_token(secret, f"hub:{phase}:{task}")}'


@dataclass(frozen=True)
class HubSettings:
    root: str
    key: str
    run_id: str
    run_token: str
    catalog: str
    workspace: str
    callback_url: str


def install_hub_routes(app: web.Application, session: ClientSession, hub: HubSettings,
                       secret: str, check_callback_owner) -> None:
    connections: dict[str, tuple[str, str]] = {}
    arxiv_relays: dict[tuple[str, str], tuple[str, str]] = {}

    async def relay(request: web.Request) -> web.StreamResponse:
        capability = (request.headers.get('Authorization', '').removeprefix('Bearer ')
                      or request.headers.get('X-API-Key', ''))
        phase, _, tail = capability.partition(':')
        task, _, _ = tail.partition(':')
        if (len(capability) > 512 or phase not in _PHASES or not _TASK.fullmatch(task)
                or not hmac.compare_digest(capability.encode(), hub_capability(secret, phase, task).encode())):
            raise web.HTTPForbidden()
        raw_path = request.rel_url.raw_path.removeprefix('/hub')
        workspace_prefix = re.fullmatch(
            rf'(/api/workspace-runs/{re.escape(hub.run_id)}/http/({_SERVER})/({_NAME}))(?:/.*)?',
            raw_path,
        )
        path = workspace_prefix[1] if workspace_prefix else unquote(raw_path)
        # Object names are owned by the upstream. Only route identities are decoded.
        if (re.search(r'%[0-9A-Fa-f]{2}|[\\\x00-\x1f\x7f]', path)
                or any(part in {'.', '..'} for part in path.split('/'))):
            raise web.HTTPBadRequest()

        method = request.method
        headers = _request_headers(request.headers)
        headers.update({'Authorization': 'Bearer ' + hub.key,
                        'X-MCPHub-Run-Token': hub.run_token,
                        'X-MCPHub-Task-Id': task,
                        'X-MCPHub-Stage': phase})
        url = hub.root.rstrip('/') + raw_path
        if request.rel_url.raw_query_string:
            url += '?' + request.rel_url.raw_query_string
        body = request.content if request.can_read_body else None
        if request.headers.get('Content-Encoding', '').lower() in {'gzip', 'deflate', 'br'}:
            # aiohttp decodes these single encodings, but leaves stacked/unknown encodings intact.
            headers.popall('Content-Encoding', None)
            headers.popall('Content-Length', None)
        elif request.content_length is not None:
            headers['content-length'] = str(request.content_length)
        registration = method == 'POST' and path == '/api/task-connections'
        connection = re.fullmatch(rf'/api/task-connections/({_NAME})', path)
        call = re.fullmatch(rf'/gateway/v1/tasks/({_NAME})/(list-tools|call-tool)', path)
        runtime = re.fullmatch(rf'/api/servers/{re.escape(hub.catalog)}::(arxiv_local|arxiv-latex)/runtime', path)
        arxiv = re.fullmatch(r'/egress/(arxiv_local|arxiv-latex)/v1/fetch', path)
        shared = re.fullmatch(rf'/mcp/{re.escape(hub.catalog)}/{_SERVER}', path)
        if registration and phase in {'tool', 'agent'}:
            try:
                data = await request.json()
            except (ValueError, ClientError):
                raise web.HTTPBadRequest() from None
            if not isinstance(data, dict):
                raise web.HTTPBadRequest()
            server, callback, token, instance = (data.get(key) for key in ('server', 'url', 'token', 'taskId'))
            if (not isinstance(server, str) or not re.fullmatch(_SERVER, server)
                    or not isinstance(callback, str)
                    or not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{64}', token)
                    or not isinstance(instance, str) or not re.fullmatch(r'[a-f0-9]{32}', instance)):
                raise web.HTTPBadRequest()
            if phase == 'agent' and server not in LOCAL_SERVERS:
                raise web.HTTPForbidden()
            match = re.fullmatch(re.escape(hub.callback_url.rstrip('/')) +
                                 r'/callbacks/([a-f0-9]{12,64})/(\d{4,5})/bridge/[a-f0-9]{32}', callback)
            if (not match or not 1024 <= int(match[2]) <= 65535
                    or not await check_callback_owner(match[1], task, request.remote)):
                raise web.HTTPForbidden()
            body = json.dumps({'server': server, 'catalog': hub.catalog, 'taskId': instance,
                               'url': callback, 'token': token, 'runId': hub.run_id}).encode()
            headers.pop('content-length', None)
            headers['content-type'] = 'application/json'
        elif connection and method in {'PUT', 'DELETE'}:
            if connections.get(connection[1], (None, None))[0] != capability:
                raise web.HTTPForbidden()
        elif call and method == 'POST':
            owner, token = connections.get(call[1], (None, None))
            if owner != capability:
                raise web.HTTPForbidden()
            headers['Authorization'] = 'Bearer ' + token
        elif runtime and method == 'GET' and phase == 'tool' and not request.query_string:
            pass
        elif arxiv and method == 'POST':
            relay_config = arxiv_relays.get((capability, arxiv[1]))
            if not relay_config or request.query_string:
                raise web.HTTPForbidden()
            origin, token = relay_config
            url = origin.rstrip('/') + '/v1/fetch'
            headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
            if request.content_length is not None and 'Content-Encoding' not in request.headers:
                headers['Content-Length'] = str(request.content_length)
        elif shared and method in {'POST', 'GET', 'DELETE'} and phase == 'tool':
            headers['X-MCPHub-Target'] = hub.workspace
        elif path == f'/api/workspace-runs/{hub.run_id}/preparations/github' and phase == 'prepare' and method in {'POST', 'DELETE'}:
            pass
        elif workspace_prefix and phase != 'agent' and method in {'GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'}:
            _, service, binding = workspace_prefix.groups()
            # Both trusted stages use the source and evaluation Notion accounts.
            if (service == 'notion' and binding in {'prepare', 'evaluate'}
                    and phase not in {'prepare', 'evaluate'}):
                raise web.HTTPForbidden()
            if phase == 'tool' and service.casefold() in {'bigquery', 'google-cloud'}:
                resource = unquote(raw_path[len(workspace_prefix[1]):]).rstrip('/')
                if method == 'GET' and re.fullmatch(r'/projects/[^/]+/jobs', resource, re.I):
                    raise web.HTTPForbidden()
                if method == 'POST' and resource.rsplit('/', 1)[-1].casefold() in {'jobs', 'queries'}:
                    body = await request.read()
                    try:
                        arguments = json.loads(body)
                    except (ValueError, RecursionError):
                        raise web.HTTPBadRequest() from None
                    if protected_source(arguments):
                        raise web.HTTPForbidden()
                    headers.pop('content-length', None)
        elif path == '/http/serper/search' and method == 'POST' and phase in {'tool', 'agent'}:
            headers['X-API-Key'] = hub.key
        else:
            raise web.HTTPForbidden()

        rewrite_json = bool(registration or runtime)
        try:
            upstream = await session.request(method, URL(url, encoded=True), data=body, headers=headers,
                                             allow_redirects=False, auto_decompress=rewrite_json)
        except (ClientError, OSError):
            raise web.HTTPBadGateway() from None
        async with upstream:
            if upstream.status == 200 and (registration or runtime):
                try:
                    result = await upstream.json()
                    data = result['data']
                    if registration:
                        key, token = data['id'], data['token']
                        if (not re.fullmatch(_NAME, key) or not isinstance(token, str) or not token
                                or data['path'] != f'/gateway/v1/tasks/{key}'):
                            raise ValueError()
                        connections[key] = (capability, token)
                        return web.json_response({'success': result['success'], 'data': {
                            'id': key, 'token': capability, 'path': data['path'],
                            'expiresAt': data.get('expiresAt'),
                        }})
                    env = data.get('env', {})
                    origin, token = env.get('MCP_RELAY_URL'), env.get('MCP_RELAY_TOKEN')
                    safe_env = {}
                    arxiv_relays.pop((capability, runtime[1]), None)
                    if origin and token:
                        host, port = request.transport.get_extra_info('sockname')[:2]
                        arxiv_relays[(capability, runtime[1])] = (origin, token)
                        safe_env = {
                            'MCP_RELAY_URL': f'http://{host}:{port}/hub/egress/{runtime[1]}',
                            'MCP_RELAY_TOKEN': capability,
                            'MCP_RELAY_TIMEOUT_SECONDS': env.get('MCP_RELAY_TIMEOUT_SECONDS', '90'),
                        }
                    elif origin or token:
                        raise ValueError()
                    return web.json_response({'success': result['success'], 'data': {'env': safe_env}})
                except (AttributeError, KeyError, TypeError, ValueError, ClientError):
                    raise web.HTTPBadGateway() from None
            if connection and method == 'DELETE' and upstream.status < 400:
                connections.pop(connection[1], None)
            response_headers = _response_headers(upstream.headers, (
                hub.key, hub.run_token, headers.get('Authorization', '').removeprefix('Bearer '),
            ))
            # JSON rewrite endpoints retain decoding, including their error responses.
            if rewrite_json and upstream.headers.get('Content-Encoding'):
                response_headers.popall('Content-Encoding', None)
                response_headers.popall('Content-Length', None)
            response = web.StreamResponse(status=upstream.status, headers=response_headers)
            await response.prepare(request)
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
            return response

    app.router.add_route('*', '/hub/{path:.*}', relay)


if __name__ == '__main__':
    import sys

    print(hub_capability(os.environ['TOOLATHLON_RELAY_SECRET'], sys.argv[1], sys.argv[2]))
