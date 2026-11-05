"""Hub transport waits are bounded by task cancellation, not direct MCP read timers.

A Hub request can wait for account/Relay admission before any upstream work starts.
Keep finite connection/control deadlines, but do not charge that queue to the
original direct-mode MCP session timeout. scripts/run_parallel.sh retains its
existing per-task wall clock limit, including preparation and grading.
"""
from __future__ import annotations

from datetime import timedelta
import httpx

HUB_CONNECTION_TIMEOUT_SECONDS = 15.0
HUB_CONTROL_TIMEOUT_SECONDS = 15.0
HUB_STARTUP_TIMEOUT_SECONDS = 300.0
# The pinned streaming SDK requires a timedelta rather than None. Match the
# existing harness task limit; cancellation still closes the stream earlier.
HUB_STREAM_IDLE_TIMEOUT = timedelta(seconds=36000)


def hub_http_timeout() -> httpx.Timeout:
    return httpx.Timeout(connect=HUB_CONNECTION_TIMEOUT_SECONDS, read=None,
                         write=None, pool=HUB_CONNECTION_TIMEOUT_SECONDS)


def hub_requests_timeout() -> tuple[float, None]:
    return HUB_CONNECTION_TIMEOUT_SECONDS, None
