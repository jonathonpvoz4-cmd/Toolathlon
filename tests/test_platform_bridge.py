import asyncio
import contextlib
import importlib.util
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer


def bridge_module():
    spec = importlib.util.spec_from_file_location('platform_bridge', Path(__file__).resolve().parents[1] / 'scripts/platform/task_bridge.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_service_ports_include_kind_api_but_exclude_task_owned_web_port(tmp_path):
    module = bridge_module()
    root = Path(__file__).resolve().parents[1]
    path = tmp_path / 'global_preparation/deploy_containers.sh'
    path.parent.mkdir()
    path.write_text((root / 'global_preparation/deploy_containers.sh').read_text())
    configs = tmp_path / 'deployment/k8s/configs'
    configs.mkdir(parents=True)
    (configs / 'cluster.yaml').write_text('server: https://127.0.0.1:46321')
    ports = module.service_ports(tmp_path)
    assert 46321 in ports
    assert 11001 in ports
    assert 31137 not in ports
    assert 31123 not in ports
    assert 31124 not in ports


def test_kind_bridge_uses_private_node_address_and_keeps_tls_validation(tmp_path, monkeypatch):
    import yaml
    spec = importlib.util.spec_from_file_location('kind_bridge', Path(__file__).resolve().parents[1] / 'scripts/platform/kind_bridge.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.socket, 'gethostname', lambda: 'task-container')
    config = tmp_path/'config.yaml'
    config.write_text(yaml.safe_dump({'clusters': [{'name': 'kind-test', 'cluster': {
        'server': 'https://127.0.0.1:38123', 'certificate-authority-data': 'original-ca'}}]}))
    def inspect(args):
        if args[-1] == 'test-control-plane':
            return json.dumps([{'NetworkSettings': {'Networks': {'kind': {'IPAddress': '172.25.0.2'}}},
                                'HostConfig': {'PortBindings': {
                                    '6443/tcp': [{'HostPort': '38123'}],
                                    '31123/tcp': [{'HostPort': '31123'}],
                                }}}]).encode()
        return json.dumps([{'NetworkSettings': {'Networks': {'toolathlon-tasks': {}}}}]).encode()
    connected = []
    spawned = []
    monkeypatch.setattr(module.subprocess, 'check_output', inspect)
    monkeypatch.setattr(module.subprocess, 'run', lambda args, **kw: connected.append(args))
    monkeypatch.setattr(module.subprocess, 'Popen', lambda args, **kw: spawned.append((args, kw)))
    module.adapt_cluster('test', config)
    cluster = yaml.safe_load(config.read_text())['clusters'][0]['cluster']
    assert cluster['server'] == 'https://172.25.0.2:6443'
    assert cluster['tls-server-name'] == '127.0.0.1'
    assert cluster['certificate-authority-data'] == 'original-ca'
    assert 'insecure-skip-tls-verify' not in cluster
    assert connected[0] == ['docker', 'network', 'connect', 'kind', 'task-container']
    assert connected[1][-2:] == ['--wait', '31123']
    assert spawned[0][0][-4:] == ['--forward', '31123', '--destination', '172.25.0.2']
    # A long-lived forwarder must not keep preprocess.communicate() pipes open.
    assert spawned[0][1] == {
        'start_new_session': True, 'stdin': module.subprocess.DEVNULL,
        'stdout': module.subprocess.DEVNULL, 'stderr': module.subprocess.DEVNULL,
    }


def test_task_loopback_proxy_preserves_bytes():
    module = bridge_module()

    async def run():
        async def echo(reader, writer):
            writer.write(await reader.read(100))
            await writer.drain()
            writer.close()

        service = await asyncio.start_server(echo, '127.0.0.1', 0)
        port = service.sockets[0].getsockname()[1]
        proxy = asyncio.create_task(module.forward([port], bind='127.0.0.2', destination='127.0.0.1'))
        try:
            for _ in range(50):
                try:
                    reader, writer = await asyncio.open_connection('127.0.0.2', port)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(.01)
            writer.write(b'original-bytes\x00\xff')
            await writer.drain()
            assert await asyncio.wait_for(reader.read(100), 3) == b'original-bytes\x00\xff'
            writer.close()
            await writer.wait_closed()
        finally:
            proxy.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await proxy
            service.close()
            await service.wait_closed()

    asyncio.run(run())


def test_repeated_bridge_readiness_checks_do_not_connect_to_mail_service():
    module = bridge_module()

    async def run():
        connections = []

        async def smtp(reader, writer):
            connections.append(True)
            writer.close()
            await writer.wait_closed()

        service = await asyncio.start_server(smtp, '127.0.0.2', 0)
        port = service.sockets[0].getsockname()[1]
        proxy = asyncio.create_task(module.forward([port], destination='127.0.0.2'))
        try:
            await asyncio.to_thread(module.wait_for_listeners, [port], timeout=1)
            for _ in range(108):
                module.wait_for_listeners([port], timeout=1)
            await asyncio.sleep(.05)
            assert not connections
        finally:
            proxy.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await proxy
            service.close()
            await service.wait_closed()

    asyncio.run(run())


def test_bridge_readiness_rejects_a_port_without_a_listener():
    import socket
    module = bridge_module()
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        with pytest.raises(RuntimeError, match='bridge did not start'):
            module.wait_for_listeners([reserved.getsockname()[1]], timeout=0)


@pytest.mark.asyncio
async def test_mysql_diagnostics_keep_first_failure_and_exclude_pod_credentials(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('mysql_diagnostics', Path(__file__).resolve().parents[1] / 'scripts/platform/run.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rounds = [0]
    async def command(*args):
        if args[1] == 'ps':
            return b'cluster-mysql-control-plane\n'
        if 'get' in args:
            return json.dumps({'status': {'phase': 'Running'}, 'spec': {'private_key': 'never-log'}}).encode()
        return b'first initialization error' if rounds[0] == 0 or '--previous' in args else b'data directory is not empty'
    async def sleep(seconds):
        rounds[0] += 1
        if rounds[0] == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(module, 'command', command)
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    output = tmp_path / 'runtime_logs/k8s/mysql-startup.log'
    with pytest.raises(asyncio.CancelledError):
        await module.capture_mysql_diagnostics(output)
    text = output.read_text()
    assert 'first initialization error' in text and 'data directory is not empty' in text
    assert 'never-log' not in text and 'private_key' not in text


@pytest.mark.asyncio
async def test_callback_keeps_task_auth_and_rejects_other_run(monkeypatch):
    spec = importlib.util.spec_from_file_location('platform_run', Path(__file__).resolve().parents[1] / 'scripts/platform/run.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv('MCPHUB_RUN_ID', 'our-run')
    seen = []

    async def task(request):
        seen.append((request.headers.get('Authorization'), await request.read()))
        return web.Response(body=b'{"result":"task-result"}', content_type='application/json')

    backend = web.Application()
    backend.router.add_post('/bridge/{binding}/call-tool', task)
    async with TestServer(backend, host='127.0.0.1') as target:
        owner = 'our-run'

        async def inspect(*args):
            return json.dumps([{'Config': {'Labels': {'toolathlon.hub-run': owner}},
                                'NetworkSettings': {'Networks': {'toolathlon-tasks': {'IPAddress': '127.0.0.1'}}}}]).encode()

        monkeypatch.setattr(module, 'command', inspect)
        app = web.Application()
        async with module.ClientSession() as upstream:
            app['client'] = upstream
            app.router.add_post('/callbacks/{container}/{port}/{path:.*}', module.callback)
            async with TestClient(TestServer(app)) as client:
                route = '/callbacks/' + 'a' * 12 + f'/{target.port}/bridge/' + 'b' * 32 + '/call-tool'
                response = await client.post(route, data=b'{"name":"read"}', headers={'Authorization': 'Bearer task-binding'})
                assert response.status == 200
                assert await response.json() == {'result': 'task-result'}
                assert seen == [('Bearer task-binding', b'{"name":"read"}')]
                owner = 'another-run'
                response = await client.post(route)
                assert response.status == 403
                assert len(seen) == 1
