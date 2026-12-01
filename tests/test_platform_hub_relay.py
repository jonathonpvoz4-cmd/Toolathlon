import asyncio
import json
from pathlib import Path
import sys
import types

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
from yarl import URL

from scripts.platform.hub_relay import HubSettings, hub_capability, install_hub_routes


@pytest.mark.asyncio
@pytest.mark.parametrize('encoding', ['gzip', 'deflate', 'gzip, gzip', 'custom'])
@pytest.mark.parametrize('chunked', [False, True])
async def test_compressed_post_forwards_matching_headers_and_body(chunked, encoding):
    import gzip
    import zlib
    payload = b'{"message": "compressed request"}'
    encoded = {
        'gzip': gzip.compress(payload), 'deflate': zlib.compress(payload),
        'gzip, gzip': gzip.compress(gzip.compress(payload)), 'custom': payload,
    }[encoding]
    decoded = encoding in {'gzip', 'deflate'}

    async def handler(request):
        if decoded:
            assert 'Content-Encoding' not in request.headers
        else:
            assert request.headers['Content-Encoding'] == encoding
        expected = payload if decoded else encoded
        assert request.content_length in (None, len(expected))
        received = await request.read()
        assert received == expected
        if encoding == 'gzip, gzip':
            assert gzip.decompress(gzip.decompress(received)) == payload
        return web.Response(text='ok')

    async def chunks():
        yield encoded[:10]
        yield encoded[10:]

    hub = web.Application()
    hub.router.add_post('/api/workspace-runs/runner/http/huggingface/api/upload', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            async with client.post('/hub/api/workspace-runs/runner/http/huggingface/api/upload',
                    headers={'Authorization': 'Bearer ' + hub_capability(
                        'runner-secret', 'tool', 'finalpool/huggingface-upload'),
                        'Content-Encoding': encoding, 'Content-Type': 'application/json'},
                    data=chunks() if chunked else encoded) as response:
                assert response.status == 200
                assert await response.text() == 'ok'


@pytest.mark.asyncio
async def test_preparation_slot_is_available_only_to_trusted_preprocessing():
    observed = []
    async def handler(request):
        observed.append(request.headers.copy())
        return web.json_response({'success': True})
    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            for phase in ['prepare', 'evaluate', 'tool', 'agent']:
                for method in ['POST', 'DELETE']:
                    before = len(observed)
                    async with client.request(method, '/hub/api/workspace-runs/runner/preparations/github',
                            headers={'Authorization': 'Bearer ' + hub_capability('runner-secret', phase, 'finalpool/task'),
                                     'X-MCPHub-Stage': 'prepare', 'X-MCPHub-Preparation-Id': 'a' * 32}) as response:
                        assert response.status == (200 if phase == 'prepare' else 403)
                        await response.read()
                    if phase == 'prepare':
                        assert observed[-1]['X-MCPHub-Preparation-Id'] == 'a' * 32
                        assert observed[-1]['X-MCPHub-Task-Id'] == 'finalpool/task'
                        assert observed[-1]['X-MCPHub-Stage'] == 'prepare'
                    else:
                        assert len(observed) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(('status', 'error_headers', 'exception'), [
    (404, {'X-Error-Code': 'RepoNotFound'}, 'RepositoryNotFoundError'),
    (403, {'X-Error-Code': 'GatedRepo'}, 'GatedRepoError'),
    (403, {'X-Error-Message': 'Access to this resource is disabled.'}, 'DisabledRepoError'),
    (401, {'X-Error-Message': 'Invalid credentials in Authorization header'}, 'HfHubHTTPError'),
    (404, {}, 'HfHubHTTPError'),
])
async def test_huggingface_delete_retains_sdk_error_classification(status, error_headers, exception):
    huggingface = pytest.importorskip('huggingface_hub')
    from huggingface_hub import errors

    async def handler(request):
        assert request.method == 'DELETE'
        assert request.path == '/api/workspace-runs/runner/http/huggingface/api/api/repos/delete'
        assert request.headers['Authorization'] == 'Bearer hub-secret'
        assert (await request.json())['name'] == 'model'
        return web.json_response({'error': 'fixture upstream error'}, status=status, headers=error_headers)

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            api = huggingface.HfApi(
                endpoint=str(client.make_url('/hub/api/workspace-runs/runner/http/huggingface/api')),
                token=hub_capability('runner-secret', 'prepare', 'finalpool/huggingface-upload'))
            with pytest.raises(getattr(errors, exception)) as caught:
                await asyncio.to_thread(api.delete_repo, 'fixture/model')
            assert type(caught.value) is getattr(errors, exception)
            assert caught.value.response.status_code == status
            assert caught.value.response.json() == {'error': 'fixture upstream error'}


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['plain', 'redirect', 'compressed'])
async def test_huggingface_sdk_download_preserves_file_metadata(tmp_path, mode):
    import gzip
    huggingface = pytest.importorskip('huggingface_hub')
    payload = b'fixture model contents\n'
    observed = []
    asset_url = None

    async def handler(request):
        observed.append((request.method, request.path))
        assert request.headers['Authorization'] == 'Bearer hub-secret'
        headers = {'X-Repo-Commit': 'a' * 40, 'ETag': '"' + 'b' * 40 + '"',
                   'Content-Type': 'application/octet-stream'}
        if request.method == 'HEAD':
            assert request.headers['Accept-Encoding'] == 'identity'
            if mode == 'redirect':
                return web.Response(status=302, headers={
                    **headers, 'Location': asset_url, 'X-Linked-ETag': '"' + 'c' * 64 + '"',
                    'X-Linked-Size': str(len(payload)),
                })
        if request.method == 'GET' and mode == 'compressed':
            return web.Response(body=gzip.compress(payload),
                                headers={**headers, 'Content-Encoding': 'gzip'})
        return web.Response(body=payload, headers=headers)

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            prefix = '/hub/api/workspace-runs/runner/http/huggingface'
            asset_url = str(client.make_url(prefix + '/assets/file'))
            path = await asyncio.to_thread(
                huggingface.hf_hub_download, repo_id='fixture/model', filename='README.md',
                endpoint=str(client.make_url(prefix + '/api')),
                token=hub_capability('runner-secret', 'evaluate', 'finalpool/huggingface-upload'),
                local_dir=tmp_path / 'download', cache_dir=tmp_path / 'cache',
            )
            assert Path(path).read_bytes() == payload
            assert observed[0][0] == 'HEAD'
            assert observed[-1] == ('GET', (prefix + '/assets/file' if mode == 'redirect'
                                           else prefix + '/api/fixture/model/resolve/main/README.md').removeprefix('/hub'))


@pytest.mark.asyncio
async def test_business_headers_and_compressed_bytes_pass_through_without_private_headers():
    import gzip
    payload = gzip.compress(b'fixture content')

    async def handler(request):
        assert request.headers['Authorization'] == 'Bearer hub-secret'
        assert request.headers['X-MCPHub-Run-Token'] == 'run-secret'
        assert request.headers['X-MCPHub-Task-Id'] == 'finalpool/huggingface-upload'
        assert request.headers['X-MCPHub-Stage'] == 'evaluate'
        assert request.headers['X-SDK-New-Option'] == 'new-value'
        assert request.headers['User-Agent'] == 'fixture-sdk'
        assert request.headers.getall('X-SDK-Tag') == ['first', 'second']
        for name in ['X-API-Key', 'X-MCPHub-Target', 'X-Hop-Request', 'Cookie',
                     'X-Auth-Token', 'API-Key', 'ApiKey', 'X-Access-Token',
                     'Access-Token', 'X-Refresh-Token', 'X-Session-Token']:
            assert name not in request.headers
        assert request.headers['Host'] != 'client.invalid'
        headers = CIMultiDict([
            ('Content-Encoding', 'gzip'), ('X-New-SDK-Metadata', 'fixture-value'),
            ('Link', '</first>; rel="first"'), ('Link', '</last>; rel="last"'),
            ('Connection', 'keep-alive, X-Hop-Only'), ('X-Hop-Only', 'connection-local'),
            ('Set-Cookie', 'session=private'), ('Set-Cookie', 'another=private'),
            ('Authorization', 'Bearer private-upstream'), ('X-API-Key', 'private-upstream'),
            ('X-MCPHub-Run-Token', 'private-capability'), ('X-Debug', 'echo hub-secret'),
        ])
        return web.Response(body=payload, headers=headers)

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            async with client.get('/hub/api/workspace-runs/runner/http/huggingface/api/file',
                    auto_decompress=False, headers=CIMultiDict([
                        ('Authorization', 'Bearer ' + hub_capability(
                            'runner-secret', 'evaluate', 'finalpool/huggingface-upload')),
                        ('X-API-Key', 'client-capability'), ('Host', 'client.invalid'),
                        ('X-MCPHub-Run-Token', 'spoofed'), ('X-MCPHub-Task-Id', 'spoofed'),
                        ('X-MCPHub-Stage', 'agent'), ('X-MCPHub-Target', 'account-b'),
                        ('X-SDK-New-Option', 'new-value'), ('User-Agent', 'fixture-sdk'),
                        ('X-SDK-Tag', 'first'), ('X-SDK-Tag', 'second'),
                        ('Cookie', 'session=private'), ('X-Auth-Token', 'private'),
                        ('API-Key', 'private'), ('ApiKey', 'private'),
                        ('X-Access-Token', 'private'), ('Access-Token', 'private'),
                        ('X-Refresh-Token', 'private'), ('X-Session-Token', 'private'),
                        ('Connection', 'keep-alive, X-Hop-Request'), ('X-Hop-Request', 'local'),
                    ])) as response:
                assert response.status == 200
                assert await response.read() == payload
                assert response.headers['Content-Length'] == str(len(payload))
                assert response.headers['Content-Encoding'] == 'gzip'
                assert response.headers['X-New-SDK-Metadata'] == 'fixture-value'
                assert response.headers.getall('Link') == ['</first>; rel="first"', '</last>; rel="last"']
                for name in ['Set-Cookie', 'Authorization', 'X-API-Key', 'X-MCPHub-Run-Token', 'X-Debug', 'X-Hop-Only']:
                    assert name not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [200, 429])
async def test_rewritten_registration_still_handles_compressed_json(status):
    import gzip
    payload = {'success': status == 200, 'data': {
        'id': 'connection', 'token': 'upstream-connection-secret',
        'path': '/gateway/v1/tasks/connection', 'expiresAt': 123,
    }} if status == 200 else {'error': 'fixture rate limit'}

    async def handler(request):
        return web.Response(body=gzip.compress(json.dumps(payload).encode()), status=status,
                            headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'})

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        async def check_owner(*_): return True
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', check_owner)
        async with TestClient(TestServer(app)) as client:
            token = hub_capability('runner-secret', 'tool', 'finalpool/task')
            async with client.post('/hub/api/task-connections',
                    headers={'Authorization': 'Bearer ' + token}, json={
                        'server': 'github', 'taskId': 'a' * 32, 'token': 'b' * 64,
                        'url': 'http://callback.local:32819/callbacks/' + 'a' * 12 + '/12345/bridge/' + 'b' * 32,
                    }) as response:
                assert response.status == status
                result = await response.json()
                assert 'Content-Encoding' not in response.headers
                if status == 200:
                    assert result['data']['token'] == token
                else:
                    assert result == payload


@pytest.mark.asyncio
async def test_notion_http_client_credentials_reach_both_trusted_stages(monkeypatch, tmp_path):
    from utils.mcp.workspace_http import notion_requests

    (tmp_path / 'hub-account-values.json').write_text(json.dumps({
        'notion_integration_key': 'source-fixture',
        'notion_integration_key_eval': 'evaluation-fixture',
    }))
    monkeypatch.setitem(sys.modules, 'configs', types.SimpleNamespace(__path__=[str(tmp_path)]))
    observed = []

    async def handler(request):
        observed.append((request.path, request.headers['X-MCPHub-Stage']))
        assert request.headers['Authorization'] == 'Bearer hub-secret'
        return web.json_response({'results': []})

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            for name, value in {
                'MCP_TOOL_TRANSPORT': 'hub', 'MCPHUB_URL': str(client.make_url('/hub')),
                'MCPHUB_RUN_ID': 'runner', 'MCPHUB_RUN_TOKEN': 'run-secret',
                'MCPHUB_CATALOG': 'toolathlon', 'MCPHUB_TARGET': 'account-a',
            }.items():
                monkeypatch.setenv(name, value)
            for phase in ['prepare', 'evaluate']:
                monkeypatch.setenv('MCPHUB_TOKEN', hub_capability(
                    'runner-secret', phase, 'finalpool/notion-movies'))
                for key, binding in [('source-fixture', 'prepare'), ('evaluation-fixture', 'evaluate')]:
                    for method, path in [('GET', '/v1/blocks/page/children'),
                                         ('POST', '/v1/search'), ('POST', '/v1/databases/database/query')]:
                        response = await asyncio.to_thread(
                            notion_requests.request, method, 'https://api.notion.com' + path,
                            headers={'Authorization': 'Bearer ' + key}, timeout=5)
                        assert response.status_code == 200
                        assert observed[-1] == (
                            f'/api/workspace-runs/runner/http/notion/{binding}{path}', phase)


@pytest.mark.asyncio
async def test_notion_trusted_stages_can_use_both_accounts_without_granting_model_access():
    observed = []

    async def handler(request):
        observed.append((request.method, request.path, request.headers['X-MCPHub-Stage']))
        return web.json_response({'results': []})

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', None)
        async with TestClient(TestServer(app)) as client:
            for phase, bindings in {
                'prepare': {'prepare', 'evaluate'},
                'evaluate': {'prepare', 'evaluate'},
                'agent': set(),
                'tool': set(),
            }.items():
                headers = {'Authorization': 'Bearer ' + hub_capability(
                    'runner-secret', phase, 'finalpool/notion-movies'),
                    'X-MCPHub-Stage': 'prepare'}
                for binding in ['prepare', 'evaluate']:
                    for method in ['GET', 'POST', 'PATCH', 'DELETE']:
                        before = len(observed)
                        path = f'/hub/api/workspace-runs/runner/http/notion/{binding}/v1/blocks/parent/children'
                        async with client.request(method, path, headers=headers, json={}) as response:
                            assert response.status == (200 if binding in bindings else 403)
                            await response.read()
                        if binding in bindings:
                            assert observed[-1] == (method, path.removeprefix('/hub'), phase)
                        else:
                            assert len(observed) == before


@pytest.mark.asyncio
async def test_hub_relay_preserves_tool_lifecycle_without_exposing_hub_credentials():
    observed = []

    async def hub_handler(request):
        observed.append((request.method, request.raw_path, request.headers.copy(), await request.read()))
        if request.path == '/api/task-connections':
            return web.json_response({'success': True, 'data': {
                'id': 'connection', 'token': 'upstream-connection-secret',
                'path': '/gateway/v1/tasks/connection', 'expiresAt': 123,
            }})
        if request.path.endswith('/runtime'):
            return web.json_response({'success': True, 'data': {
                'startupEnv': {'PRIVATE': 'startup-secret'}, 'env': {
                    'MCP_RELAY_URL': str(request.url.origin()), 'MCP_RELAY_TOKEN': 'egress-secret',
                },
            }})
        if request.path.startswith('/mcp/'):
            return web.Response(body=b'data: test\n\n', headers={
                'Content-Type': 'text/event-stream', 'Mcp-Session-Id': 'session-id',
            })
        if request.headers.get('Content-Type') == 'application/grpc':
            return web.Response(body=b'frame', headers={
                'Content-Type': 'application/grpc', 'grpc-status': '0', 'grpc-encoding': 'gzip',
                'grpc-message': 'status', 'grpc-status-details-bin': 'AA==',
            })
        return web.json_response({'success': True})

    async def check_owner(container, task, source):
        return (container, task, source) == ('a' * 12, 'finalpool/task', '127.0.0.1')

    hub = web.Application()
    hub.router.add_route('*', '/{path:.*}', hub_handler)
    async with TestServer(hub) as upstream, ClientSession() as session:
        app = web.Application()
        install_hub_routes(app, session, HubSettings(
            root=str(upstream.make_url('/')).rstrip('/'), key='hub-secret',
            run_id='runner', run_token='run-secret', catalog='toolathlon',
            workspace='account-a', callback_url='http://callback.local:32819',
        ), 'runner-secret', check_owner)
        token = hub_capability('runner-secret', 'tool', 'finalpool/task')
        headers = {'Authorization': 'Bearer ' + token, 'X-MCPHub-Run-Token': 'spoofed',
                   'X-MCPHub-Task-Id': 'spoofed', 'X-MCPHub-Stage': 'evaluate'}
        other = {'Authorization': 'Bearer ' + hub_capability('runner-secret', 'tool', 'finalpool/other')}
        agent = {'Authorization': 'Bearer ' + hub_capability('runner-secret', 'agent', 'finalpool/task')}
        evaluate = {'Authorization': 'Bearer ' + hub_capability('runner-secret', 'evaluate', 'finalpool/task')}
        registration = {
            'server': 'github', 'taskId': 'b' * 32, 'token': 'c' * 64,
            'catalog': 'spoofed', 'runId': 'spoofed',
            'url': 'http://callback.local:32819/callbacks/' + 'a' * 12 + '/43210/bridge/' + 'd' * 32,
        }
        async with TestClient(TestServer(app)) as task:
            assert (await task.get('/hub/api/workspace-runs/runner', headers=headers)).status == 403
            assert (await task.get('/hub/api/workspace-runs/different/http/github/api/user', headers=headers)).status == 403
            assert (await task.get('/hub/api/workspace-runs/runner/http/notion/evaluate/page', headers=headers)).status == 403
            assert (await task.post('/hub/api/task-connections', headers=other, json=registration)).status == 403
            assert (await task.post('/hub/api/task-connections', headers=agent, json=registration)).status == 403
            jobs = '/hub/api/workspace-runs/runner/http/bigquery/api/projects/sample/jobs'
            assert (await task.get(jobs, headers=agent)).status == 403
            assert (await task.get(jobs, headers=headers)).status == 403
            assert (await task.post(jobs, headers=headers, json={'configuration': {'query': {
                'query': 'SELECT * FROM region.INFORMATION_SCHEMA.JOBS_BY_PROJECT',
            }}})).status == 403
            assert not observed
            result = await task.post('/hub/api/task-connections', headers=headers, json=registration)
            assert result.status == 200
            connection = (await result.json())['data']
            assert connection['token'] == token
            assert b'spoofed' not in observed[-1][3]
            assert observed[-1][2]['Authorization'] == 'Bearer hub-secret'
            assert observed[-1][2]['X-MCPHub-Run-Token'] == 'run-secret'
            assert observed[-1][2]['X-MCPHub-Task-Id'] == 'finalpool/task'
            assert observed[-1][2]['X-MCPHub-Stage'] == 'tool'

            assert (await task.put('/hub/api/task-connections/connection', headers=other)).status == 403
            assert (await task.put('/hub/api/task-connections/connection', headers=headers)).status == 200
            assert (await task.post('/hub' + connection['path'] + '/call-tool',
                                    headers=headers, json={'tool_name': 'example'})).status == 200
            assert observed[-1][2]['Authorization'] == 'Bearer upstream-connection-secret'
            assert (await task.delete('/hub/api/task-connections/connection', headers=headers)).status == 200
            assert (await task.put('/hub/api/task-connections/connection', headers=headers)).status == 403
            assert (await task.post('/hub/api/task-connections', headers=agent,
                                    json={**registration, 'server': 'terminal'})).status == 200
            assert (await task.put('/hub/api/task-connections/connection', headers=agent)).status == 200
            assert (await task.delete('/hub/api/task-connections/connection', headers=agent)).status == 200

            result = await task.post('/hub/mcp/toolathlon/google_map', headers=headers, json={})
            assert await result.read() == b'data: test\n\n'
            assert result.headers['Mcp-Session-Id'] == 'session-id'
            assert observed[-1][2]['X-MCPHub-Target'] == 'account-a'
            agent_token = hub_capability('runner-secret', 'agent', 'finalpool/task')
            assert (await task.post('/hub/http/serper/search', headers={'X-API-Key': agent_token},
                                    data=b'search-body')).status == 200
            assert observed[-1][2]['X-API-Key'] == 'hub-secret'
            assert observed[-1][3] == b'search-body'
            path = '/hub/api/workspace-runs/runner/http/notion/evaluate/page'
            assert (await task.get(path, headers=evaluate)).status == 200
            assert observed[-1][2]['X-MCPHub-Stage'] == 'evaluate'

            result = await task.get('/hub/api/servers/toolathlon%3A%3Aarxiv_local/runtime', headers=headers)
            config = await result.json()
            assert 'startupEnv' not in config['data']
            assert config['data']['env']['MCP_RELAY_TOKEN'] == token
            assert config['data']['env']['MCP_RELAY_URL'] == str(task.make_url('/hub/egress/arxiv_local'))
            assert (await task.post('/hub/egress/arxiv_local/v1/fetch', headers=headers, json={})).status == 200
            assert observed[-1][2]['Authorization'] == 'Bearer egress-secret'
            assert 'X-MCPHub-Run-Token' not in observed[-1][2]
            assert (await task.post(jobs, headers=headers, json={'configuration': {'query': {
                'query': 'SELECT * FROM sample.business_table',
            }}})).status == 200
            assert (await task.post(jobs, headers=agent, json={})).status == 403
            resource = '/hub/api/workspace-runs/runner/http/gcs/storage/b/task/o/folder%2Fa%2520%3F%23?alt=media'
            assert (await session.get(URL(str(task.make_url('/')).rstrip('/') + resource, encoded=True),
                                      headers=headers)).status == 200
            assert observed[-1][1] == resource.removeprefix('/hub')
            response = await task.post('/hub/api/workspace-runs/runner/http/logging/grpc/ListLogEntries',
                                       headers={**headers, 'Content-Type': 'application/grpc',
                                                'grpc-accept-encoding': 'gzip'}, data=b'call')
            assert response.status == 200
            assert await response.read() == b'frame'
            assert response.headers['grpc-status'] == '0'
            assert response.headers['grpc-encoding'] == 'gzip'
            assert response.headers['grpc-message'] == 'status'
            assert response.headers['grpc-status-details-bin'] == 'AA=='
            assert observed[-1][2]['grpc-accept-encoding'] == 'gzip'
