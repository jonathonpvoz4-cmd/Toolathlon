import sys
from pathlib import Path
import requests
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.mcp.huggingface_download import HuggingFaceAccountAdapter, HuggingFaceAssetAdapter


@pytest.fixture
def routed(monkeypatch):
    for name, value in {'MCP_TOOL_TRANSPORT': 'hub', 'MCPHUB_URL': 'http://hub.test',
                        'MCPHUB_TOKEN': 'group-key', 'MCPHUB_RUN_ID': 'run-one',
                        'MCPHUB_RUN_TOKEN': 'run-token', 'MCPHUB_CATALOG': 'toolathlon'}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr('utils.mcp.huggingface_download.time.sleep', lambda _: None)
    monkeypatch.setattr('utils.mcp.hub_sdk_http.mapping', lambda *a, **kw:
                        ('http://hub.test/api/workspace-runs/run-one/http/huggingface/assets',
                         {'Authorization': 'Bearer group-key', 'X-MCPHub-Run-Token': 'run-token'}))


def response(status, request):
    result = requests.Response()
    result.status_code = status
    result._content = b'bytes'
    result._content_consumed = True
    result.request = request
    return result


@pytest.mark.parametrize('kind', ['api', 'assets'])
def test_download_uses_larger_finite_budget_and_retries_gateway_failure(routed, monkeypatch, kind):
    calls, closed = [], []
    def send(self, request, **kwargs):
        calls.append((request, kwargs))
        r = response(504 if len(calls) == 1 else 200, request)
        r.close = lambda: closed.append(r)
        return r
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    adapter = HuggingFaceAccountAdapter('huggingface', 'api') if kind == 'api' else HuggingFaceAssetAdapter('huggingface')
    original = requests.Request('GET', 'https://huggingface.co/repo/resolve/main/file?signature=secret', headers={'Range': 'bytes=12-'}).prepare()
    result = adapter.send(original, timeout=10, stream=True)
    assert result.status_code == 200 and len(calls) == 2 and len(closed) == 1
    for mapped, kwargs in calls:
        assert mapped.url.startswith('http://hub.test/')
        assert mapped.headers['Authorization'] == 'Bearer group-key'
        assert kwargs['proxies'] == {}
    # Platform transport separates admission from execution; local standalone keeps its old adapter deadline.
    if 'X-MCPHub-Upstream-Timeout-Ms' in calls[0][0].headers:
        assert calls[0][0].headers['X-MCPHub-Upstream-Timeout-Ms'] == '120000'
        assert calls[0][1]['timeout'] == (15, 735)
    else:
        assert calls[0][1]['timeout'] == (10, 120)
    assert original.url.endswith('signature=secret')
    if kind == 'api':
        assert next(v for k, v in calls[0][0].headers.items() if k.lower() == 'range') == 'bytes=12-'
        assert calls[0][0].url.endswith('signature=secret')


@pytest.mark.parametrize('status', [401, 403, 404, 429])
def test_auth_permission_and_rate_errors_are_not_retried(routed, monkeypatch, status):
    calls = []
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', lambda self, req, **kw:
                        calls.append(req) or response(status, req))
    adapter = HuggingFaceAccountAdapter('huggingface', 'api')
    assert adapter.send(requests.Request('GET', 'https://huggingface.co/file').prepare(), stream=True, timeout=10).status_code == status
    assert len(calls) == 1


@pytest.mark.parametrize('method,stream', [('POST', True), ('PUT', True), ('DELETE', True), ('GET', False)])
def test_writes_and_non_download_requests_are_not_retried_or_extended(routed, monkeypatch, method, stream):
    calls = []
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', lambda self, req, **kw:
                        calls.append((req, kw)) or response(504, req))
    adapter = HuggingFaceAccountAdapter('huggingface', 'api')
    adapter.send(requests.Request(method, 'https://huggingface.co/api/repos/delete', data=b'opaque').prepare(), stream=stream, timeout=10)
    assert len(calls) == 1
    if 'X-MCPHub-Upstream-Timeout-Ms' in calls[0][0].headers:
        assert calls[0][0].headers['X-MCPHub-Upstream-Timeout-Ms'] == '10000'
    else:
        assert calls[0][1]['timeout'] == 10


def test_retry_exhaustion_and_longer_caller_budget(routed, monkeypatch):
    calls = []
    def send(self, request, **kwargs):
        calls.append((request, kwargs))
        return response(504, request)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    adapter = HuggingFaceAccountAdapter('huggingface', 'api')
    result = adapter.send(requests.Request('GET', 'https://huggingface.co/file').prepare(), stream=True, timeout=(5, 240))
    assert result.status_code == 504 and len(calls) == 3
    if 'X-MCPHub-Upstream-Timeout-Ms' in calls[0][0].headers:
        assert calls[0][0].headers['X-MCPHub-Upstream-Timeout-Ms'] == '240000'
    else:
        assert calls[0][1]['timeout'] == (5, 240)


def test_network_timeouts_retry_three_times_but_direct_mode_is_unchanged(routed, monkeypatch):
    calls = []
    def send(self, request, **kwargs):
        calls.append(request)
        raise requests.ReadTimeout('temporary')
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    adapter = HuggingFaceAccountAdapter('huggingface', 'api')
    req = requests.Request('GET', 'https://huggingface.co/file').prepare()
    with pytest.raises(requests.ReadTimeout): adapter.send(req, stream=True, timeout=10)
    assert len(calls) == 3
    calls.clear()
    monkeypatch.setenv('MCP_TOOL_TRANSPORT', 'direct')
    with pytest.raises(requests.ReadTimeout): adapter.send(req, stream=True, timeout=10)
    assert len(calls) == 1 and calls[0].url == req.url


def test_real_streaming_http_retries_504_then_delivers_unchanged_bytes(routed, monkeypatch):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace
    calls = []
    payload = b'\x00model-download\xff' * 200
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(dict(self.headers))
            if len(calls) == 1:
                self.send_response(504); self.send_header('Content-Length', '0'); self.end_headers()
                return
            time.sleep(.05)
            self.send_response(200); self.send_header('Content-Length', str(len(payload))); self.end_headers()
            self.wfile.write(payload)
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    target = f'http://127.0.0.1:{server.server_port}/download'
    monkeypatch.setattr('utils.mcp.workspace_http.endpoint', lambda *args:
                        (SimpleNamespace(key='group-key', token='run-token'), target))
    try:
        with requests.Session() as session:
            session.mount('https://huggingface.co/', HuggingFaceAccountAdapter('huggingface', 'api'))
            with session.get('https://huggingface.co/repo/resolve/main/model.bin', stream=True, timeout=.01) as result:
                assert result.status_code == 200
                assert b''.join(result.iter_content(37)) == payload
                assert result.url == 'https://huggingface.co/repo/resolve/main/model.bin'
        assert len(calls) == 2
        assert calls[0]['Authorization'] == 'Bearer group-key'
    finally:
        server.shutdown(); server.server_close(); thread.join(2)


def test_download_accepts_urllib3_total_timeout_before_connect():
    from urllib3.util import Timeout
    from utils.mcp.huggingface_download import download_timeout
    assert download_timeout(Timeout(total=240)) == (240, 240)
    assert download_timeout(Timeout(connect=5, read=180)) == (5, 180)
