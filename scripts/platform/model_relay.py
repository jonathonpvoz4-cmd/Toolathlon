"""Forward task model requests using credentials held by the evaluation runner."""
from __future__ import annotations

import hmac
import os
import re

from aiohttp import ClientError, ClientSession, web

from utils.api_model.request_limits import MODEL_API_MAX_ATTEMPTS, TASK_MODEL_BUDGET_EXHAUSTED


def task_token(secret: str, task_id: str) -> str:
    return hmac.digest(secret.encode(), task_id.encode(), 'sha256').hex()


def model_relay(client: ClientSession, *, proxy_url: str, upstream_url: str,
                api_key: str, run_id: str, model: str, secret: str,
                max_steps: int, max_output_tokens: int) -> web.Application:
    if max_steps < 1 or max_output_tokens < 1:
        raise ValueError('Task model limits must be positive')
    app = web.Application(client_max_size=64 * 1024 * 1024)
    # Each step can consume every request attempt. Reserve one round for
    # SDK bookkeeping around the final step as well.
    request_budget = (max_steps + 1) * MODEL_API_MAX_ATTEMPTS
    attempts: dict[str, int] = {}

    async def completion(request: web.Request) -> web.StreamResponse:
        task_id = request.headers.get('X-Task-ID', '')
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,256}', task_id):
            raise web.HTTPForbidden()
        expected = 'Bearer ' + task_token(secret, task_id)
        if not hmac.compare_digest(request.headers.get('Authorization', '').encode(), expected.encode()):
            raise web.HTTPForbidden()
        try:
            body = await request.json()
        except (ValueError, ClientError):
            raise web.HTTPBadRequest() from None
        if not isinstance(body, dict) or body.get('model') != model:
            raise web.HTTPBadRequest()
        output_limits = [body[field] for field in ('max_tokens', 'max_completion_tokens') if field in body]
        if not output_limits or any(type(limit) is not int or not 1 <= limit <= max_output_tokens
                                    for limit in output_limits):
            raise web.HTTPBadRequest(reason='Invalid task model output token limit')
        choices = body.get('n', 1)
        if type(choices) is not int or choices != 1:
            raise web.HTTPBadRequest(reason='Task model requests must generate one completion')
        used = attempts.get(task_id, 0)
        if used >= request_budget:
            return web.json_response({'error': {
                'message': 'Toolathlon task model request budget exhausted',
                'code': TASK_MODEL_BUDGET_EXHAUSTED,
            }}, status=429)
        # Reserve before awaiting the upstream call. Failed attempts and
        # disconnected clients can still have incurred upstream usage.
        attempts[task_id] = used + 1
        headers = {
            'X-Run-ID': run_id,
            'X-Task-ID': task_id,
            'X-Real-Base-URL': upstream_url,
            'X-Real-API-Key': api_key,
        }
        try:
            upstream = await client.post(
                proxy_url.rstrip('/') + '/chat/completions', json=body, headers=headers,
                allow_redirects=False,
            )
        except (ClientError, OSError):
            raise web.HTTPBadGateway() from None
        async with upstream:
            response = web.StreamResponse(status=upstream.status)
            for name in ('Content-Type', 'Retry-After'):
                if name in upstream.headers:
                    response.headers[name] = upstream.headers[name]
            await response.prepare(request)
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
            await response.write_eof()
            return response

    app.router.add_post('/v1/chat/completions', completion)
    return app


if __name__ == '__main__':
    import sys

    print(task_token(os.environ['TOOLATHLON_RELAY_SECRET'], sys.argv[1]))
