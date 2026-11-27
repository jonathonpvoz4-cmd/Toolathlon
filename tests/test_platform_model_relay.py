import asyncio
import json

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from scripts.platform.model_relay import model_relay, task_token
from scripts.platform import run
from utils.api_model.request_limits import MODEL_API_MAX_ATTEMPTS, TASK_MODEL_BUDGET_EXHAUSTED


@pytest.mark.asyncio
async def test_model_relay_uses_runner_credentials_and_forwards_sse_incrementally():
    continue_stream = asyncio.Event()
    requests = []

    async def completion(request):
        requests.append((dict(request.headers), await request.json()))
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
        await response.prepare(request)
        await response.write(b'data: first\n\n')
        await continue_stream.wait()
        await response.write(b'data: [DONE]\n\n')
        return response

    proxy = web.Application()
    proxy.router.add_post('/v1/chat/completions', completion)
    async with TestServer(proxy) as upstream, ClientSession() as session:
        app = model_relay(
            session, proxy_url=str(upstream.make_url('/v1')),
            upstream_url='https://model.example/v1', api_key='runner-only',
            run_id='job/run', model='model', secret='scope-secret',
            max_steps=200, max_output_tokens=262144,
        )
        async with TestClient(TestServer(app)) as sandbox:
            path = '/v1/chat/completions'
            body = {'model': 'model', 'stream': True, 'messages': [], 'max_tokens': 262144}
            headers = {'X-Task-ID': 'task__run1', 'X-Run-ID': 'spoofed',
                       'X-Real-API-Key': 'spoofed', 'X-Real-Base-URL': 'https://other.example',
                       'Authorization': 'Bearer ' + task_token('scope-secret', 'task__run1')}
            try:
                response = await sandbox.post(path, json=body, headers={**headers, 'X-Task-ID': 'other'})
                assert response.status == 403
                response = await sandbox.post(path, json={**body, 'model': 'other'}, headers=headers)
                assert response.status == 400
                assert not requests
                async with sandbox.post(path, json=body, headers=headers) as response:
                    assert await asyncio.wait_for(response.content.readexactly(13), 2) == b'data: first\n\n'
                    continue_stream.set()
                    assert await response.read() == b'data: [DONE]\n\n'
            finally:
                continue_stream.set()
    assert len(requests) == 1
    received, payload = requests[0]
    assert received['X-Real-API-Key'] == 'runner-only'
    assert received['X-Real-Base-URL'] == 'https://model.example/v1'
    assert received['X-Run-ID'] == 'job/run'
    assert received['X-Task-ID'] == 'task__run1'
    assert 'Authorization' not in received
    assert payload == body


@pytest.mark.asyncio
async def test_model_relay_enforces_task_attempts_and_both_token_limits():
    forwarded = []

    async def completion(request):
        forwarded.append(request.headers['X-Task-ID'])
        return web.Response(status=504)

    proxy = web.Application()
    proxy.router.add_post('/v1/chat/completions', completion)
    async with TestServer(proxy) as upstream, ClientSession() as session:
        app = model_relay(
            session, proxy_url=str(upstream.make_url('/v1')),
            upstream_url='https://model.example/v1', api_key='runner-only',
            run_id='job/run', model='model', secret='scope-secret',
            max_steps=1, max_output_tokens=512,
        )
        async with TestClient(TestServer(app)) as sandbox:
            async def request(task_id, **parameters):
                return await sandbox.post('/v1/chat/completions', json={'model': 'model', **parameters},
                                          headers={'X-Task-ID': task_id, 'Authorization': 'Bearer ' +
                                                   task_token('scope-secret', task_id)})

            for invalid in ({}, {'max_tokens': 513}, {'max_completion_tokens': 513},
                            {'max_tokens': 512, 'max_completion_tokens': 513},
                            {'max_tokens': True}, {'max_tokens': 0}, {'max_tokens': 1, 'n': 2}):
                assert (await request('task__run1', **invalid)).status == 400
            assert not forwarded
            budget = 2 * MODEL_API_MAX_ATTEMPTS
            responses = await asyncio.gather(*[request('task__run1', max_completion_tokens=512)
                                               for _ in range(budget + 2)])
            assert [response.status for response in responses].count(504) == budget
            refused = [response for response in responses if response.status == 429]
            assert len(refused) == 2
            for response in refused:
                assert (await response.json())['error']['code'] == TASK_MODEL_BUDGET_EXHAUSTED
            assert forwarded == ['task__run1'] * budget
            assert (await request('task__run1_retry', max_tokens=512, n=1)).status == 504
            assert forwarded[-1] == 'task__run1_retry'


@pytest.mark.asyncio
async def test_task_egress_blocks_external_private_services(monkeypatch):
    commands = []

    async def command(*args):
        commands.append(args)
        if args[-2:] == ('scope', 'link'):
            return json.dumps([{'dst': '172.80.0.0/24'}]).encode()
        return json.dumps([{'dev': 'eth0'}]).encode()

    monkeypatch.setattr(run, 'command', command)
    await run.restrict_task_egress({'Id': '1234567890abcd', 'Driver': 'bridge', 'EnableIPv6': False})
    rules = [command[2:] for command in commands if command[0] == 'iptables']
    assert all('RETURN' not in rule for rule in rules)
    assert ('-A', 'TOOLATHLON-TASK-EGRESS', '-d', '192.168.0.0/16', '-j', 'REJECT',
            '--reject-with', 'icmp-admin-prohibited') in rules
    assert ('-A', 'TOOLATHLON-TASK-EGRESS', '-d', '172.80.0.0/24', '-j', 'REJECT',
            '--reject-with', 'icmp-admin-prohibited') in rules
    assert rules[-1] == ('-I', 'DOCKER-USER', '1', '-i', 'br-1234567890ab', '-o', 'eth0',
                         '-m', 'conntrack', '--ctstate', 'NEW', '-j', 'TOOLATHLON-TASK-EGRESS')
