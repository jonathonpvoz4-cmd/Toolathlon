"""Run Toolathlon inside one private, bridge-attached evaluation container.

The Docker socket in this container belongs to its own dockerd. No deployment,
port cleanup or Kind command is sent to the worker's Docker socket.
"""
from __future__ import annotations

import asyncio
import contextlib
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout, DummyCookieJar, web

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.platform.model_relay import model_relay
from scripts.platform.hub_relay import HubSettings, install_hub_routes


async def command(*args):
    process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await process.communicate()
        if process.returncode:
            raise RuntimeError(f'{args[0]} failed')
        return out
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def restrict_task_egress(network: dict) -> None:
    """Block private destinations outside the runner's Docker namespace."""
    bridge = 'br-' + network['Id'][:12]
    if network['Driver'] != 'bridge' or network['EnableIPv6']:
        raise RuntimeError('Toolathlon requires an IPv4 task bridge')
    routes = json.loads(await command('ip', '-j', '-4', 'route', 'show', 'default'))
    devices = {route['dev'] for route in routes}
    if len(devices) != 1:
        raise RuntimeError('Cannot identify the Toolathlon runner uplink')
    uplink = devices.pop()
    link_routes = json.loads(await command('ip', '-j', '-4', 'route', 'show', 'dev', uplink, 'scope', 'link'))
    private_destinations = {'0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8',
                            '169.254.0.0/16', '172.16.0.0/12', '192.168.0.0/16'}
    # Some workers use non-RFC1918 addresses for their outer Docker subnet.
    private_destinations.update(str(IPv4Network(route['dst'])) for route in link_routes
                                if route.get('dst') not in {None, 'default', '0.0.0.0/0'})
    chain = 'TOOLATHLON-TASK-EGRESS'
    await command('iptables', '-w', '-N', chain)
    for subnet in sorted(private_destinations):
        await command('iptables', '-w', '-A', chain, '-d', subnet,
                      '-j', 'REJECT', '--reject-with', 'icmp-admin-prohibited')
    await command('iptables', '-w', '-I', 'DOCKER-USER', '1', '-i', bridge, '-o', uplink,
                  '-m', 'conntrack', '--ctstate', 'NEW', '-j', chain)


async def capture_mysql_diagnostics(output):
    """Retain the first MySQL startup failure before kubelet rotates its logs."""
    previous = {}
    while True:
        try:
            nodes = (await asyncio.wait_for(command(
                'docker', 'ps', '--filter', 'name=cluster-mysql',
                '--filter', 'label=io.x-k8s.kind.role=control-plane', '--format', '{{.Names}}'), 10)).decode().splitlines()
            for node in nodes:
                base = ('docker', 'exec', node, 'kubectl', '--kubeconfig=/etc/kubernetes/admin.conf', '-n', 'data')
                for mode, args in [('current', ('logs', 'mysql-f1-0', '--tail=200')),
                                   ('previous', ('logs', 'mysql-f1-0', '--previous', '--tail=200')),
                                   ('status', ('get', 'pod', 'mysql-f1-0', '-o', 'json'))]:
                    try:
                        data = await asyncio.wait_for(command(*base, *args), 10)
                        if mode == 'status':
                            data = json.dumps(json.loads(data).get('status', {}), sort_keys=True).encode()
                        key = (node, mode)
                        if data and previous.get(key) != data:
                            output.parent.mkdir(parents=True, exist_ok=True)
                            with output.open('a', encoding='utf-8') as handle:
                                handle.write(f'\n{datetime.now(timezone.utc).isoformat()} {node} {mode}\n')
                                handle.write(data.decode(errors='replace') + '\n')
                            previous[key] = data
                    except (RuntimeError, asyncio.TimeoutError, ValueError):
                        pass
        except (RuntimeError, asyncio.TimeoutError, OSError):
            pass
        await asyncio.sleep(2)


async def callback(request):
    container = request.match_info['container']
    port = int(request.match_info['port'])
    if not re.fullmatch(r'[a-f0-9]{12,64}', container) or not 1024 <= port <= 65535:
        raise web.HTTPNotFound()
    records = json.loads(await command('docker', 'inspect', container))
    record = records[0]
    if record['Config'].get('Labels', {}).get('toolathlon.hub-run') != os.environ.get('MCPHUB_RUN_ID'):
        raise web.HTTPForbidden()
    ip = record['NetworkSettings']['Networks'].get('toolathlon-tasks', {}).get('IPAddress')
    if not ip:
        raise web.HTTPNotFound()
    path = request.match_info['path']
    if not re.fullmatch(r'bridge/[a-f0-9]{32}/(?:list-tools|call-tool)', path):
        raise web.HTTPNotFound()
    async with request.app['client'].post(
        f'http://{ip}:{port}/{path}', data=request.content,
        headers={'Authorization': request.headers.get('Authorization', ''),
                 'Content-Type': request.headers.get('Content-Type', 'application/json')},
    ) as upstream:
        response = web.StreamResponse(status=upstream.status,
                                      headers={'Content-Type': upstream.headers.get('Content-Type', 'application/json')})
        await response.prepare(request)
        async for chunk in upstream.content.iter_chunked(65536):
            await response.write(chunk)
        await response.write_eof()
        return response


async def check_callback_owner(container: str, task: str, source: str | None) -> bool:
    if not source:
        return False
    try:
        records = json.loads(await command('docker', 'inspect', container))
    except RuntimeError:
        return False
    record = records[0]
    labels = record['Config'].get('Labels') or {}
    network = record['NetworkSettings']['Networks'].get('toolathlon-tasks') or {}
    return (labels.get('toolathlon.task-id') == task
            and labels.get('toolathlon.hub-run') == os.environ['MCPHUB_RUN_ID']
            and network.get('IPAddress') == source)


async def main():
    out = Path('/out')
    assets = out / 'runtime_assets'
    options = json.loads((assets / 'toolathlon.json').read_text())
    for _ in range(60):
        if (assets / 'callback.json').exists():
            break
        await asyncio.sleep(.5)
    callback_url = json.loads((assets / 'callback.json').read_text())['url']
    # Enable localhost port forwarding from sibling task bridges to this job.
    daemon = subprocess.Popen(['dind', 'dockerd', '--host=unix:///var/run/docker.sock',
                               '--data-root=/var/lib/docker', '--storage-driver=fuse-overlayfs',
                               '--iptables=true'],
                              stdout=open(os.environ.get('TOOLATHLON_DOCKERD_LOG_PATH', '/tmp/dockerd.log'), 'a'),
                              stderr=subprocess.STDOUT)
    app = web.Application(client_max_size=0)
    app['client'] = ClientSession(timeout=ClientTimeout(total=None), cookie_jar=DummyCookieJar())
    app.router.add_post('/callbacks/{container}/{port}/{path:.*}', callback)
    server = web.AppRunner(app, access_log=None, handler_cancellation=True)
    model_server = None
    child = None
    diagnostics = None
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        for _ in range(120):
            try:
                await command('docker', 'info', '--format', '{{.ID}}')
                break
            except RuntimeError:
                if daemon.poll() is not None:
                    raise RuntimeError('Private Docker daemon failed; inspect runtime log')
                await asyncio.sleep(1)
        else:
            raise RuntimeError('Private Docker daemon did not become ready')
        (assets / 'daemon-ready').touch()
        diagnostics = asyncio.create_task(capture_mysql_diagnostics(out / 'runtime_logs/k8s/mysql-startup.log'))
        while not (assets / 'images-ready').exists():
            if stop.is_set():
                return 130
            await asyncio.sleep(.5)
        await command('docker', 'network', 'create', 'toolathlon-tasks')
        task_network = json.loads(await command('docker', 'network', 'inspect', 'toolathlon-tasks'))[0]
        await restrict_task_egress(task_network)
        gateway = task_network['IPAM']['Config'][0]['Gateway']
        relay_secret = secrets.token_hex(32)
        max_steps = options.get('max_steps', 200)
        generation = {'max_tokens': 262144, **options.get('generation', {})}
        relay_app = model_relay(
            app['client'], proxy_url=os.environ['TOOLATHLON_OPENAI_BASE_URL'],
            upstream_url=os.environ['TOOLATHLON_REAL_BASE_URL'],
            api_key=os.environ['TOOLATHLON_REAL_API_KEY'],
            run_id=os.environ['TOOLATHLON_PLATFORM_RUN_ID'],
            model=options['model'], secret=relay_secret,
            max_steps=max_steps, max_output_tokens=generation['max_tokens'],
        )
        install_hub_routes(relay_app, app['client'], HubSettings(
            root=os.environ['MCPHUB_URL'], key=os.environ['MCPHUB_TOKEN'],
            run_id=os.environ['MCPHUB_RUN_ID'], run_token=os.environ['MCPHUB_RUN_TOKEN'],
            catalog=os.environ['MCPHUB_CATALOG'], workspace=os.environ['MCPHUB_TARGET'],
            callback_url=callback_url,
        ), relay_secret, check_callback_owner)
        model_server = web.AppRunner(relay_app, access_log=None, handler_cancellation=True)
        await model_server.setup()
        await web.TCPSite(model_server, gateway, 0).start()
        await server.setup()
        await web.TCPSite(server, '0.0.0.0', 19840).start()
        relay_url = f'http://{gateway}:{model_server.addresses[0][1]}'
        env = {**os.environ, 'TOOLATHLON_TASK_NETWORK': 'toolathlon-tasks',
               'TOOLATHLON_MODEL_RELAY_URL': relay_url + '/v1',
               'TOOLATHLON_HUB_RELAY_URL': relay_url + '/hub',
               'TOOLATHLON_RELAY_SECRET': relay_secret,
               'TOOLATHLON_CALLBACK_BASE_URL': callback_url,
               'TOOLATHLON_SKIP_GLOBAL_PRUNE': '1'}
        # Use the benchmark's known schema; model/runtime defaults are supplied
        # by its original configuration, never by model-specific example files.
        original = json.loads(Path('scripts/formal_run_v0.json').read_text())
        original['agent']['model'] = {'short_name': options['model'], 'provider': 'unified'}
        original['agent']['generation'].update(generation)
        # The generated model configuration travels with the run snapshot.
        config_path = Path('scripts/platform-model.json')
        config_path.write_text(json.dumps(original))
        config_path.chmod(0o600)
        task_list = Path('scripts/platform-tasks.txt')
        task_list.write_text('\n'.join(options['tasks']) + '\n')
        args = ['.venv/bin/python', 'scripts/mcphub/run_with_workspace.py', '--state-dir', '/private',
                '--', '.venv/bin/python', 'scripts/platform/single_run.py',
                '--model', options['model'], '--output', '/out/results',
                '--workers', str(options['concurrency']), '--config', str(config_path),
                '--repetitions', str(options.get('repetitions', 1)), '--task-list', str(task_list.resolve()),
                '--max-steps', str(max_steps)]
        (assets / 'workspace-started').touch()
        child = await asyncio.create_subprocess_exec(*args, env=env, start_new_session=True)
        waiter = asyncio.create_task(child.wait())
        cancelled = asyncio.create_task(stop.wait())
        await asyncio.wait([waiter, cancelled], return_when=asyncio.FIRST_COMPLETED)
        if not waiter.done():
            os.killpg(child.pid, signal.SIGTERM)
        result = await child.wait()
        statuses = list(Path('/private').glob('*/workspace-status.json'))
        if statuses and all(json.loads(path.read_text()).get('state') == 'released' for path in statuses):
            (assets / 'account-released').touch()
        return result
    finally:
        if child and child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
            await child.wait()
        if diagnostics:
            diagnostics.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await diagnostics
        if model_server:
            await model_server.cleanup()
        await server.cleanup()
        await app['client'].close()
        daemon.terminate()
        await asyncio.to_thread(daemon.wait)


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
