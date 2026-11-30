import json
import os
from pathlib import Path
import subprocess

import pytest
from scripts.mcphub import github_pool as pool
from utils.mcp import workspace_credentials as credentials


class Response:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self.data = data or {'enabled': True, 'login': 'fixture-user', 'id': '123'}
    def json(self):
        return {'success': self.status_code == 200, 'data': self.data}


@pytest.fixture
def task(tmp_path, monkeypatch):
    task = tmp_path/'finalpool/task'
    task.mkdir(parents=True)
    (task/'task_config.json').write_text(json.dumps({'needed_mcp_servers': ['github']}))
    config = tmp_path/'pool.json'
    config.write_text('{"enabled":true}')
    monkeypatch.setattr(pool, 'run_config_file', lambda _: config)
    monkeypatch.delenv('TOOLATHLON_GITHUB_POOL_WAIT_SECONDS', raising=False)
    for key, value in {'MCP_TOOL_TRANSPORT': 'hub', 'MCPHUB_URL': 'http://hub.local',
                       'MCPHUB_TOKEN': 'fixture', 'MCPHUB_RUN_ID': 'run',
                       'MCPHUB_RUN_TOKEN': 'run-fixture', 'MCPHUB_TASK_ID': 'finalpool/task'}.items():
        monkeypatch.setenv(key, value)
    return task


def test_waiting_keeps_one_holder_and_release_uses_the_same_generation(task, tmp_path, monkeypatch):
    calls = []
    replies = iter([Response(409), Response(), Response()])
    def request(client, method, holder, **kwargs):
        calls.append((method, holder))
        return next(replies)
    monkeypatch.setattr(pool, 'request', request)
    monkeypatch.setattr(pool.time, 'sleep', lambda _: None)
    receipt = tmp_path/'receipt.json'
    pool.acquire(task, receipt)
    assert receipt.stat().st_mode & 0o777 == 0o600
    pool.release(receipt)
    assert [method for method, _ in calls] == ['POST', 'POST', 'DELETE']
    assert len({holder for _, holder in calls}) == 1
    assert not receipt.exists()


def test_lost_admission_response_retains_holder_for_cleanup(task, tmp_path, monkeypatch):
    receipt = tmp_path/'receipt.json'
    monkeypatch.setattr(pool, 'request', lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        pool.acquire(task, receipt)
    assert len(json.loads(receipt.read_text())['holder']) == 32


@pytest.mark.parametrize('configured', [False, True])
def test_admission_timeout_stops_polling_and_can_release_without_a_container(task, tmp_path, monkeypatch, configured):
    now = [0.0]
    calls = []
    monkeypatch.setattr(pool.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(pool.time, 'sleep', lambda delay: now.__setitem__(0, now[0] + delay))
    if configured:
        monkeypatch.setenv('TOOLATHLON_GITHUB_POOL_WAIT_SECONDS', '7')
    def request(client, method, holder, **kwargs):
        calls.append((method, holder, kwargs))
        return Response(409 if method == 'POST' else 200)
    monkeypatch.setattr(pool, 'request', request)
    receipt = tmp_path/'receipt.json'
    with pytest.raises(TimeoutError, match='account allocation timed out'):
        pool.acquire(task, receipt)
    assert now[0] == (7 if configured else 3600)
    count = len(calls)
    pool.release(receipt)
    assert len(calls) == count + 1
    assert calls[-1][0] == 'DELETE'
    assert len({call[1] for call in calls}) == 1
    assert not receipt.exists()


@pytest.mark.parametrize('value', ['0', '-1', 'nan', 'inf', 'invalid'])
def test_invalid_admission_wait_fails_before_creating_a_receipt(task, tmp_path, monkeypatch, value):
    monkeypatch.setenv('TOOLATHLON_GITHUB_POOL_WAIT_SECONDS', value)
    monkeypatch.setattr(pool, 'request', lambda *a, **kw: pytest.fail('must not request a lease'))
    receipt = tmp_path/'receipt.json'
    with pytest.raises(ValueError, match='positive finite'):
        pool.acquire(task, receipt)
    assert not receipt.exists()


def test_explicit_wait_overrides_environment_and_bounds_request_timeout(task, tmp_path, monkeypatch):
    monkeypatch.setenv('TOOLATHLON_GITHUB_POOL_WAIT_SECONDS', 'invalid')
    monkeypatch.setattr(pool.time, 'monotonic', lambda: 0)
    def request(client, method, holder, **kwargs):
        assert kwargs['timeout'] == (3, 3)
        return Response()
    monkeypatch.setattr(pool, 'request', request)
    pool.acquire(task, tmp_path/'receipt', wait_seconds=3)


def test_release_failure_keeps_receipt(task, tmp_path, monkeypatch):
    receipt = tmp_path/'receipt.json'
    receipt.write_text('{"holder":"same"}')
    monkeypatch.setattr(pool, 'request', lambda *a: Response(503))
    with pytest.raises(RuntimeError, match='retained'):
        pool.release(receipt)
    assert receipt.exists()


@pytest.mark.parametrize('mode,enabled', [('direct', True), ('hub', False)])
def test_unconfigured_or_direct_runs_keep_original_account(task, tmp_path, monkeypatch, mode, enabled):
    config = tmp_path/'disabled.json'
    config.write_text(json.dumps({'enabled': enabled}))
    monkeypatch.setattr(pool, 'run_config_file', lambda _: config)
    monkeypatch.setenv('MCP_TOOL_TRANSPORT', mode)
    monkeypatch.setattr(pool, 'request', lambda *a: pytest.fail('must not call pool'))
    receipt = tmp_path/'receipt'
    pool.acquire(task, receipt)
    assert not receipt.exists()


def test_pool_snapshot_never_exports_pool_or_original_github_token(tmp_path):
    credentials.materialize(tmp_path, {'githubPool': True,
        'values': {'github_token': 'original-token', 'notion_integration_key': 'unchanged'}, 'files': {}})
    values = json.loads((tmp_path/'configs/hub-account-values.json').read_text())
    assert values == {'github_token': 'hub-task-credential', 'notion_integration_key': 'unchanged'}
    assert json.loads((tmp_path/'configs/hub-github-pool.json').read_text()) == {'enabled': True}


@pytest.mark.parametrize('stop_confirmed', [True, False, 'docker_disconnected'])
def test_shell_releases_only_after_container_removal(tmp_path, stop_confirmed):
    script = Path('scripts/run_single_containerized.sh').read_text()
    cleanup = script[script.index('cleanup() {'):script.index('trap cleanup EXIT')]
    receipt = tmp_path/'receipt'
    receipt.write_text('{"holder":"fixture"}')
    events = tmp_path/'events'
    fake_runtime = tmp_path/'docker'
    fake_runtime.write_text('#!/bin/bash\necho "$*" >> "$EVENTS"\n'
        'if [[ "$1 $2" == "container ls" && "$*" == *--filter* ]]; then\n'
        f'  {"exit 1" if stop_confirmed == "docker_disconnected" else "exit 0" if stop_confirmed else "echo container-id"}\nfi\n'
        'if [[ "$1" == "ps" ]]; then echo container-id; fi\nexit 0\n')
    fake_runtime.chmod(0o755)
    (tmp_path/'.venv/bin').mkdir(parents=True)
    python = tmp_path/'.venv/bin/python'
    python.write_text('#!/bin/bash\nif [[ "$MCPHUB_TOKEN" != trusted-token ]]; then exit 2; fi\necho release >> "$EVENTS"\n')
    python.chmod(0o755)
    env = {**os.environ, 'EVENTS': str(events)}
    command = cleanup + f'\nCONTAINER_RUNTIME="{fake_runtime}"\nCONTAINER_NAME=task\nSETUP_CONTAINER_NAME=\nGITHUB_POOL_HUB_URL=http://hub\nGITHUB_POOL_HUB_TOKEN=trusted-token\nGITHUB_POOL_RUN_TOKEN=trusted-run\nMCPHUB_TOKEN=agent-token\nGITHUB_POOL_RECEIPT="{receipt}"\ncleanup\n'
    result = subprocess.run(['bash', '-c', command], cwd=tmp_path, env=env, capture_output=True, text=True)
    lines = events.read_text().splitlines()
    assert ('release' in lines) is (stop_confirmed is True)
    if stop_confirmed is True:
        assert lines.index('rm task') < lines.index('release')
        assert result.returncode == 0
    else:
        assert result.returncode == 1
        assert 'retained' in result.stderr
