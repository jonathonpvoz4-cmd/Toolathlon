"""Acquire one GitHub identity before task setup; release only after container cleanup."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import time
import uuid

import requests

from scripts.mcphub.github_preparation import needs_github
from utils.mcp.run_config import run_config_file
from utils.mcp.workspace_credentials import CredentialError, WorkspaceClient, write_private


def acquire(task_dir: Path, receipt: Path, *, wait_seconds=None, excluded_accounts=(), wait_available=True):
    if os.getenv('MCP_TOOL_TRANSPORT', 'direct') != 'hub':
        return
    config = json.loads((task_dir/'task_config.json').read_text())
    if 'github' not in config['needed_mcp_servers'] and not needs_github(task_dir):
        return
    # Old snapshots predate this optional capability and keep their original account.
    try:
        enabled = json.loads(run_config_file('hub-github-pool.json').read_text())['enabled']
    except (CredentialError, OSError, ValueError, KeyError):
        client = WorkspaceClient.from_env()
        enabled = bool(client.credentials().get('githubPool'))
    if not enabled:
        return
    if wait_seconds is None:
        wait_seconds = os.getenv('TOOLATHLON_GITHUB_POOL_WAIT_SECONDS', '3600')
    try:
        wait_seconds = float(wait_seconds)
    except (TypeError, ValueError):
        raise ValueError('GitHub pool wait must be a positive finite number of seconds') from None
    if not math.isfinite(wait_seconds) or wait_seconds <= 0:
        raise ValueError('GitHub pool wait must be a positive finite number of seconds')
    client = WorkspaceClient.from_env()
    holder = uuid.uuid4().hex
    # Persist before POST so a lost response can be retried/released idempotently.
    write_private(receipt, json.dumps({'holder': holder}))
    deadline = time.monotonic() + wait_seconds
    next_notice = 0
    rejected = set()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'GitHub account allocation timed out after {wait_seconds:g}s; task was not started')
        response = request(client, 'POST', holder, timeout=(min(10, remaining), min(20, remaining)))
        if response.status_code == 200:
            data = response.json()['data']
            if data.get('enabled') is not True:
                raise RuntimeError('GitHub pool snapshot mismatch')
            if data['id'] in excluded_accounts:
                release(receipt)
                if data['id'] in rejected:
                    return False
                rejected.add(data['id'])
                holder = uuid.uuid4().hex
                write_private(receipt, json.dumps({'holder': holder}))
                continue
            state_path = os.getenv('TOOLATHLON_GITHUB_PREPROCESS_STATE')
            if state_path:
                state_file = Path(state_path)
                state = json.loads(state_file.read_text())
                state['account'] = data['id']
                write_private(state_file, json.dumps(state))
            print(f"[github-pool] assigned {data['login']} (id={data['id']}, revision={data.get('revision', 'unknown')}); "
                  "fixed until task cleanup", flush=True)
            return True
        if response.status_code != 409:
            raise RuntimeError(f'GitHub task account admission failed (HTTP {response.status_code})')
        if not wait_available:
            release(receipt)
            return False
        if time.monotonic() >= next_notice:
            print('[github-pool] waiting for an available GitHub account', flush=True)
            next_notice = time.monotonic() + 30
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def request(client, method, holder, *, timeout=(10, 20)):
    return requests.request(method, f'{client.root}{client.path}/github-lease',
        headers={'Authorization': 'Bearer ' + client.key, 'X-MCPHub-Run-Token': client.token,
                 'X-MCPHub-Task-Id': os.environ['MCPHUB_TASK_ID'], 'X-MCPHub-Stage': 'prepare',
                 'X-MCPHub-Github-Lease': holder}, timeout=timeout, allow_redirects=False)


def release(receipt: Path):
    if not receipt.is_file():
        return
    holder = json.loads(receipt.read_text())['holder']
    response = request(WorkspaceClient.from_env(), 'DELETE', holder)
    if response.status_code != 200 or response.json().get('success') is not True:
        raise RuntimeError('GitHub task account release unconfirmed; retained for run cleanup')
    receipt.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['acquire', 'release'])
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--task-dir', type=Path)
    parser.add_argument('--wait-seconds', type=float,
                        help='Account admission wait limit; defaults to TOOLATHLON_GITHUB_POOL_WAIT_SECONDS or 3600')
    args = parser.parse_args()
    if args.operation == 'acquire':
        if args.task_dir is None:
            parser.error('--task-dir is required')
        state_path = os.getenv('TOOLATHLON_GITHUB_PREPROCESS_STATE')
        state = json.loads(Path(state_path).read_text()) if state_path else {}
        acquired = acquire(args.task_dir, args.receipt, wait_seconds=args.wait_seconds,
                           excluded_accounts=state.get('excluded', []),
                           wait_available=state.get('attempt', 1) == 1)
        if acquired is False:
            print('[github-pool] no untried account available; deferring preprocessing', flush=True)
            raise SystemExit(75)
    else:
        release(args.receipt)


if __name__ == '__main__':
    main()
