"""Hold the account's GitHub initialization slot only while preprocessing runs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import uuid

import requests


DEPENDENCIES = Path(__file__).with_name('preprocess_dependencies.json')


def needs_github(task_dir: Path) -> bool:
    dependencies = json.loads(DEPENDENCIES.read_text())
    task = f'{task_dir.parent.name}/{task_dir.name}'
    return 'github' in dependencies.get(task, [])


def completion_record(runtime, container, marker):
    try:
        result = subprocess.run([runtime, 'exec', container, 'cat', marker],
                                capture_output=True, text=True, check=True, timeout=10)
        value = result.stdout.strip()
        return int(value) if value.isdigit() and 0 <= int(value) <= 255 else None
    except (subprocess.SubprocessError, OSError):
        return None


def stop_initializer(runtime, container):
    subprocess.run([runtime, 'kill', container], check=False, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # A failed kill may mean the container has already stopped; inspect either way.
    result = subprocess.run([runtime, 'inspect', '--format', '{{.State.Running}}', container],
                            check=True, capture_output=True, text=True, timeout=10)
    if result.stdout.strip() != 'false':
        raise RuntimeError('Initializer container is not confirmed stopped')


def run(command, task_dir, container, runtime):
    if os.getenv('MCP_TOOL_TRANSPORT', 'direct') != 'hub' or not needs_github(Path(task_dir)):
        return subprocess.call(command)
    from utils.mcp.workspace_credentials import WorkspaceClient, write_private
    client = WorkspaceClient.from_env()
    url = f'{client.root}{client.path}/preparations/github'
    headers = {'Authorization': 'Bearer ' + client.key, 'X-MCPHub-Run-Token': client.token,
               'X-MCPHub-Task-Id': os.environ['MCPHUB_TASK_ID'], 'X-MCPHub-Stage': 'prepare',
               'X-MCPHub-Preparation-Id': uuid.uuid4().hex}
    if os.getenv('MCPHUB_GITHUB_LEASE'):
        headers['X-MCPHub-Github-Lease'] = os.environ['MCPHUB_GITHUB_LEASE']
    deadline = time.monotonic() + 600
    process = None
    stopped = False
    safe_release = True
    acquired = False
    completed = False
    next_notice = 0
    previous = {}

    def cancel(signum, _frame):
        nonlocal stopped
        stopped = True
        raise InterruptedError('GitHub preprocessing cancelled')

    def limited():
        state_path = os.getenv('TOOLATHLON_GITHUB_PREPROCESS_STATE')
        if state_path and os.getenv('MCPHUB_GITHUB_LEASE'):
            path = Path(state_path)
            state = json.loads(path.read_text())
            state['retryable'] = True
            write_private(path, json.dumps(state))
        return 75

    def call(method):
        return requests.request(method, url, headers=headers, timeout=(10, 20), allow_redirects=False)

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, cancel)
        while True:
            if time.monotonic() >= deadline:
                print('[github-preparation] admission wait exceeded 600s; preprocessing deferred', flush=True)
                return 75
            response = call('POST')
            if response.status_code == 200 and response.json().get('success') is True:
                acquired = True
                print('[github-preparation] acquired account slot', flush=True)
                break
            if response.status_code == 429:
                if os.getenv('TOOLATHLON_GITHUB_PREPROCESS_STATE') and os.getenv('MCPHUB_GITHUB_LEASE'):
                    print('[github-preparation] assigned account cooling down; preprocessing deferred', flush=True)
                    return limited()
                retry_after = response.headers.get('Retry-After', '')
                delay = max(1, int(retry_after)) if retry_after.isascii() and retry_after.isdigit() else 5
                if delay >= deadline - time.monotonic():
                    print('[github-preparation] account cooldown exceeds remaining 600s admission budget; '
                          'preprocessing deferred', flush=True)
                    return limited()
                print(f'[github-preparation] account cooling down; waiting {delay}s before requesting slot', flush=True)
                time.sleep(delay)
                continue
            if response.status_code != 409:
                raise RuntimeError(f'GitHub preparation admission failed (HTTP {response.status_code})')
            if time.monotonic() >= deadline:
                raise RuntimeError('GitHub preparation slot wait exceeded 600s')
            if time.monotonic() >= next_notice:
                print('[github-preparation] waiting for another task to finish initialization', flush=True)
                next_notice = time.monotonic() + 30
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        marker = '/run/toolathlon-preprocess-' + uuid.uuid4().hex + '.exit'
        index = command.index(container) + 1
        wrapped = [*command[:index], '/bin/sh', '-c',
                   'marker=$1; shift; "$@"; result=$?; printf "%s\\n" "$result" > "$marker"; exit "$result"',
                   'toolathlon-preprocess', marker, *command[index:]]
        process = subprocess.Popen(wrapped)
        client_result = process.wait()
        result = completion_record(runtime, container, marker)
        completed = result is not None
        if not completed:
            print('[github-preparation] Docker client exited without a confirmed initializer result', flush=True)
            return client_result or 1
        if result and call('POST').status_code == 429:
            print('[github-preparation] rate limited during initialization; preprocessing deferred', flush=True)
            return limited()
        return result
    except InterruptedError:
        return 130
    except (requests.RequestException, ValueError, RuntimeError) as error:
        print('[github-preparation] ' + type(error).__name__ + '; initialization did not complete', flush=True)
        return 1
    finally:
        if process is not None and (stopped or not completed or process.poll() is None):
            # docker exec cancellation alone does not stop the in-container initializer.
            try:
                stop_initializer(runtime, container)
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
            except (subprocess.SubprocessError, OSError, RuntimeError):
                safe_release = False
                print('[github-preparation] cleanup incomplete; slot retained until run cleanup', flush=True)
        if safe_release:
            try:
                response = call('DELETE')
                if response.status_code != 200 and not (response.status_code == 409 and not acquired):
                    raise RuntimeError('release failed')
                if acquired:
                    print('[github-preparation] released account slot', flush=True)
            except (requests.RequestException, ValueError, RuntimeError):
                print('[github-preparation] slot release unconfirmed; run cleanup must release it', flush=True)
                # Never report successful initialization while release is unconfirmed.
                if acquired and not stopped:
                    raise RuntimeError('GitHub preparation release unconfirmed') from None
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-dir', required=True)
    parser.add_argument('--container', required=True)
    parser.add_argument('--runtime', required=True)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command:
        parser.error('preprocess command is required')
    return run(command, args.task_dir, args.container, args.runtime)


if __name__ == '__main__':
    raise SystemExit(main())
