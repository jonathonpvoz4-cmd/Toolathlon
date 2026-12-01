"""Retry rate-limited GitHub preparation only after the launcher confirms cleanup."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

from utils.mcp.workspace_credentials import write_private


def run(command):
    with tempfile.TemporaryDirectory(prefix='toolathlon-github-preprocess-') as directory:
        state_file = Path(directory) / 'state.json'
        excluded = []
        for attempt in range(1, 4):
            write_private(state_file, json.dumps({'attempt': attempt, 'excluded': excluded}))
            env = {**os.environ, 'TOOLATHLON_GITHUB_PREPROCESS_STATE': str(state_file)}
            process = None
            stopped = None
            previous = {}

            def cancel(signum, _frame):
                nonlocal stopped
                stopped = signum
                if process is not None and process.poll() is None:
                    process.send_signal(signum)

            try:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    previous[sig] = signal.signal(sig, cancel)
                if stopped is not None:
                    return 128 + stopped
                process = subprocess.Popen(command, env=env)
                if stopped is not None and process.poll() is None:
                    process.send_signal(stopped)
                code = process.wait()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
            if stopped is not None:
                return 128 + stopped
            # Cleanup failures replace exit 75 with an error. The marker is
            # written only for confirmed GitHub preparation rate limits.
            if code != 75:
                return code if code >= 0 else 128 - code
            state = json.loads(state_file.read_text())
            if state.get('retryable') is not True:
                return code
            account = state.get('account')
            if not account or account in excluded:
                return 75
            excluded.append(account)
            if attempt < 3:
                print(f'[github-preprocess] attempt {attempt}/3 rate limited; '
                      'cleanup confirmed, requesting another account', flush=True)
        print('[github-preprocess] all 3 attempts rate limited; deferring task', flush=True)
        return 75


if __name__ == '__main__':
    raise SystemExit(run(['bash', *sys.argv[1:]]))
