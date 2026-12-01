import json
import subprocess
import signal

import pytest
from scripts.mcphub import github_preparation as preparation


class Response:
    def __init__(self, status):
        self.status_code = status
        self.headers = {'Retry-After': '60'}
    def json(self):
        return {'success': self.status_code == 200}


@pytest.fixture
def task(tmp_path, monkeypatch):
    tmp_path = tmp_path / 'finalpool' / 'email-paper-homepage'
    tmp_path.mkdir(parents=True)
    (tmp_path/'task_config.json').write_text(json.dumps({'needed_mcp_servers': ['github']}))
    monkeypatch.setattr(preparation, 'completion_record', lambda *args: 0)
    for key, value in {'MCP_TOOL_TRANSPORT': 'hub', 'MCPHUB_URL': 'http://hub.local',
                       'MCPHUB_TOKEN': 'fixture', 'MCPHUB_RUN_ID': 'run',
                       'MCPHUB_RUN_TOKEN': 'run-fixture', 'MCPHUB_TASK_ID': 'finalpool/task'}.items():
        monkeypatch.setenv(key, value)
    return tmp_path


def test_preprocessing_occupies_slot_until_child_exits(task, monkeypatch):
    events = []
    class Child:
        def wait(self):
            events.append('preprocess')
            return 0
        def poll(self): return 0
    monkeypatch.setattr(preparation.requests, 'request',
                        lambda method, *a, **kw: events.append(method) or Response(200))
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 0
    assert events == ['POST', 'preprocess', 'DELETE']


def test_waiting_claim_does_not_start_preprocess(task, monkeypatch):
    responses = iter([409, 200, 200]); calls = []
    monkeypatch.setattr(preparation.requests, 'request', lambda method, *a, **kw: calls.append(method) or Response(next(responses)))
    monkeypatch.setattr(preparation.time, 'sleep', lambda seconds: calls.append('wait'))
    class Child:
        def wait(self): calls.append('preprocess'); return 0
        def poll(self): return 0
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 0
    assert calls == ['POST', 'wait', 'POST', 'preprocess', 'DELETE']


@pytest.mark.parametrize('status', [404, 503])
def test_unavailable_admission_never_starts_child(task, monkeypatch, status):
    calls = []
    monkeypatch.setattr(preparation.requests, 'request', lambda method, *a, **kw: calls.append(method) or Response(status if method == 'POST' else 200))
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda *_: pytest.fail('child must not start'))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 1
    assert calls == ['POST', 'DELETE']


@pytest.mark.parametrize('retry_after,delay', [('18', 18), ('38', 38), ('0', 1), ('', 5), ('invalid', 5)])
def test_cooldown_waits_before_starting_preprocess(task, monkeypatch, retry_after, delay):
    events = []; now = [0]
    monkeypatch.setattr(preparation.time, 'monotonic', lambda: now[0])
    def sleep(seconds):
        events.append(('wait', seconds)); now[0] += seconds
    monkeypatch.setattr(preparation.time, 'sleep', sleep)
    limited = Response(429); limited.headers = {'Retry-After': retry_after}
    responses = iter([limited, Response(409), Response(200), Response(200)])
    monkeypatch.setattr(preparation.requests, 'request',
                        lambda method, *a, **kw: events.append(method) or next(responses))
    class Child:
        def wait(self): events.append('preprocess'); return 0
        def poll(self): return 0
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 0
    assert events == ['POST', ('wait', delay), 'POST', ('wait', 5), 'POST', 'preprocess', 'DELETE']


@pytest.mark.parametrize('retry_after,expected_claims', [('60', 10), ('3600', 1)])
def test_cooldown_has_one_bounded_admission_budget(task, monkeypatch, retry_after, expected_claims):
    now = [0]; methods = []
    monkeypatch.setattr(preparation.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(preparation.time, 'sleep', lambda seconds: now.__setitem__(0, now[0] + seconds))
    def request(method, *args, **kwargs):
        methods.append(method)
        response = Response(429 if method == 'POST' else 200)
        response.headers = {'Retry-After': retry_after}
        return response
    monkeypatch.setattr(preparation.requests, 'request', request)
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda *_: pytest.fail('child must not start'))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 75
    assert methods == ['POST'] * expected_claims + ['DELETE']
    assert now[0] < 600


def test_cancel_during_cooldown_does_not_start_initializer(task, monkeypatch):
    handlers = {}; methods = []
    monkeypatch.setattr(preparation.signal, 'signal', lambda sig, handler: handlers.setdefault(sig, handler))
    monkeypatch.setattr(preparation.requests, 'request',
                        lambda method, *a, **kw: methods.append(method) or Response(429 if method == 'POST' else 200))
    monkeypatch.setattr(preparation.time, 'sleep', lambda _: handlers[signal.SIGTERM](signal.SIGTERM, None))
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda *_: pytest.fail('child must not start'))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 130
    assert methods == ['POST', 'DELETE']


@pytest.mark.parametrize('limited', [True, False])
def test_only_confirmed_limits_mark_account_rotation(task, tmp_path, monkeypatch, limited):
    state = tmp_path/'retry-state.json'
    state.write_text('{}')
    monkeypatch.setenv('TOOLATHLON_GITHUB_PREPROCESS_STATE', str(state))
    monkeypatch.setenv('MCPHUB_GITHUB_LEASE', 'fixture')
    monkeypatch.setattr(preparation, 'completion_record', lambda *args: 75)
    responses = iter([200, 429 if limited else 200, 200]); methods = []
    monkeypatch.setattr(preparation.requests, 'request', lambda method, *a, **kw: methods.append(method) or Response(next(responses)))
    class Child:
        def wait(self): return 1
        def poll(self): return 1
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 75
    assert methods == ['POST', 'POST', 'DELETE']
    assert (json.loads(state.read_text()).get('retryable') is True) is limited


def test_pooled_account_cooldown_rotates_without_waiting(task, tmp_path, monkeypatch):
    state = tmp_path/'retry-state.json'
    state.write_text('{}')
    monkeypatch.setenv('TOOLATHLON_GITHUB_PREPROCESS_STATE', str(state))
    monkeypatch.setenv('MCPHUB_GITHUB_LEASE', 'fixture')
    methods = []
    monkeypatch.setattr(preparation.requests, 'request',
                        lambda method, *a, **kw: methods.append(method) or Response(429 if method == 'POST' else 200))
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda *_: pytest.fail('must not start preprocessing'))
    monkeypatch.setattr(preparation.time, 'sleep', lambda _: pytest.fail('must rotate without waiting'))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 75
    assert json.loads(state.read_text())['retryable'] is True
    assert methods == ['POST', 'DELETE']


@pytest.mark.parametrize('kill_fails', [False, True])
def test_cancel_stops_container_before_release(task, monkeypatch, kill_fails):
    events = []; handlers = {}
    monkeypatch.setattr(preparation.signal, 'signal', lambda sig, handler: handlers.setdefault(sig, handler))
    monkeypatch.setattr(preparation.requests, 'request', lambda method, *a, **kw: events.append(method) or Response(200))
    class Child:
        done = False
        def wait(self, timeout=None):
            if timeout is None: handlers[signal.SIGTERM](signal.SIGTERM, None)
            self.done = True
            return -15
        def poll(self): return -15 if self.done else None
        def terminate(self): events.append('terminate')
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    def stop(command, **kw):
        events.append('kill-container')
        if kill_fails: raise subprocess.TimeoutExpired(command, 30)
    monkeypatch.setattr(preparation, 'stop_initializer', lambda *args: stop(None))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 130
    assert events == (['POST', 'kill-container'] if kill_fails else ['POST', 'kill-container', 'terminate', 'DELETE'])


def test_direct_or_non_github_tasks_do_not_claim_slot(task, monkeypatch):
    monkeypatch.setattr(preparation.requests, 'request', lambda *a, **kw: pytest.fail('no Hub calls'))
    monkeypatch.setattr(preparation.subprocess, 'call', lambda command: 0)
    monkeypatch.setenv('MCP_TOOL_TRANSPORT', 'direct')
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 0
    monkeypatch.setenv('MCP_TOOL_TRANSPORT', 'hub')
    other = task.with_name('cooking-guidance')
    other.mkdir()
    (other/'task_config.json').write_text(json.dumps({'needed_mcp_servers': ['github']}))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], other, 'container', 'docker') == 0


def test_two_runner_processes_serialize_preprocessing_through_http_slot(task, tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    import os
    import sys
    import threading

    state = {'holder': None, 'active': 0, 'peak': 0, 'acquired': 0}
    lock = threading.Lock()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            holder = self.headers['X-MCPHub-Preparation-Id']
            with lock:
                granted = state['holder'] in {None, holder}
                if granted and state['holder'] is None:
                    state['holder'] = holder
                    state['active'] += 1
                    state['peak'] = max(state['peak'], state['active'])
                    state['acquired'] += 1
            self.send_response(200 if granted else 409)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'success': granted}).encode())
        def do_DELETE(self):
            with lock:
                if state['holder'] == self.headers['X-MCPHub-Preparation-Id']:
                    state['holder'] = None
                    state['active'] -= 1
            self.send_response(200)
            self.end_headers()
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    runtime = tmp_path / 'fixture-docker'
    runtime.write_text('#!' + sys.executable + '\n' +
        'import sys, subprocess\nfrom pathlib import Path\n' +
        'args=sys.argv[1:]\nassert args[:2]==["exec","fixture"]\n' +
        f'base=Path({str(tmp_path)!r})\n' +
        'cmd=[str(base/Path(a).name) if a.startswith("/run/toolathlon-preprocess-") else a for a in args[2:]]\n' +
        'raise SystemExit(subprocess.call(cmd))\n')
    runtime.chmod(0o755)
    env = {**os.environ, 'MCPHUB_URL': f'http://127.0.0.1:{server.server_port}'}
    root = Path(__file__).resolve().parents[1]
    processes = []
    try:
        for _ in range(2):
            processes.append(subprocess.Popen([
                sys.executable, '-m', 'scripts.mcphub.github_preparation',
                '--task-dir', str(task), '--container', 'fixture', '--runtime', str(runtime), '--',
                str(runtime), 'exec', 'fixture', sys.executable, '-c', 'import time; time.sleep(0.2)',
            ], cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        for process in processes:
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, (stdout, stderr)
        assert state == {'holder': None, 'active': 0, 'peak': 1, 'acquired': 2}
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        server.shutdown()
        server.server_close()
        thread.join()


def test_cancel_still_stops_container_when_docker_exec_has_already_exited(task, monkeypatch):
    events = []; handlers = {}
    monkeypatch.setattr(preparation.signal, 'signal', lambda sig, handler: handlers.setdefault(sig, handler))
    monkeypatch.setattr(preparation.requests, 'request', lambda method, *a, **kw: events.append(method) or Response(200))
    class Child:
        def wait(self): handlers[signal.SIGTERM](signal.SIGTERM, None)
        def poll(self): return -15
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    monkeypatch.setattr(preparation, 'stop_initializer', lambda *a: events.append('kill-container'))
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') == 130
    assert events == ['POST', 'kill-container', 'DELETE']


@pytest.mark.parametrize('client_code', [0, 125, -9])
@pytest.mark.parametrize('confirmed_stopped', [False, True])
def test_lost_exec_client_does_not_release_until_container_is_confirmed_stopped(task, monkeypatch, client_code, confirmed_stopped):
    events = []
    class Child:
        def wait(self): return client_code
        def poll(self): return client_code
    monkeypatch.setattr(preparation.subprocess, 'Popen', lambda command: Child())
    monkeypatch.setattr(preparation, 'completion_record', lambda *args: None)
    monkeypatch.setattr(preparation.requests, 'request', lambda method, *a, **kw: events.append(method) or Response(200))
    def stop(*args):
        events.append('confirm-stopped')
        if not confirmed_stopped: raise RuntimeError('still running')
    monkeypatch.setattr(preparation, 'stop_initializer', stop)
    assert preparation.run(['docker', 'exec', 'container', 'preprocess'], task, 'container', 'docker') != 0
    assert events == (['POST', 'confirm-stopped', 'DELETE'] if confirmed_stopped else ['POST', 'confirm-stopped'])


def test_preparation_dependency_is_independent_of_model_tools(task):
    (task/'task_config.json').write_text(json.dumps({'needed_mcp_servers': []}))
    assert preparation.needs_github(task)
    milestone = task.with_name('git-milestone')
    milestone.mkdir()
    (milestone/'task_config.json').write_text(json.dumps({'needed_mcp_servers': ['terminal']}))
    assert preparation.needs_github(milestone)


@pytest.mark.parametrize('value, expected', [('0\n', 0), ('1\n', 1), ('255\n', 255), ('', None), ('256', None), ('invalid', None)])
def test_completion_record_requires_a_valid_exit_code(monkeypatch, value, expected):
    monkeypatch.setattr(preparation.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=value))
    assert preparation.completion_record('docker', 'container', '/run/unique.exit') == expected


@pytest.mark.parametrize('running', ['true', 'false', 'unknown'])
def test_stop_initializer_checks_container_state_even_after_kill(monkeypatch, running):
    calls = []
    def execute(command, **kwargs):
        calls.append(command[1])
        return subprocess.CompletedProcess(command, 1 if command[1] == 'kill' else 0, stdout=running)
    monkeypatch.setattr(preparation.subprocess, 'run', execute)
    if running == 'false':
        preparation.stop_initializer('docker', 'container')
    else:
        with pytest.raises(RuntimeError, match='not confirmed stopped'):
            preparation.stop_initializer('docker', 'container')
    assert calls == ['kill', 'inspect']
