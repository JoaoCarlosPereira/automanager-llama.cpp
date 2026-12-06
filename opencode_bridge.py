"""Experimental text-only API bridge for a locally running OpenCode server.

Run with: OPENCODE_BRIDGE_KEY=... .venv/bin/uvicorn opencode_bridge:app
The OpenCode server must be bound to loopback and use a separate password.
"""
import asyncio
import hmac
import os
import time
import uuid

import httpx
from fastapi import FastAPI, Header, HTTPException, Request

app = FastAPI(title="OpenCode experimental bridge")
SERVER = os.environ.get("OPENCODE_SERVER_URL", "http://127.0.0.1:14096").rstrip("/")
PASSWORD = os.environ.get("OPENCODE_SERVER_PASSWORD")
KEY = os.environ.get("OPENCODE_BRIDGE_KEY", "")
TIMEOUT = 90


def _authenticate(authorization: str | None):
    if not KEY:
        raise HTTPException(503, "OPENCODE_BRIDGE_KEY is not configured")
    if not authorization or not hmac.compare_digest(authorization, f"Bearer {KEY}"):
        raise HTTPException(401, "Invalid API key")


def _client():
    from urllib.parse import urlsplit
    url = urlsplit(SERVER)
    if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost", "::1") or url.username or url.password:
        raise HTTPException(503, "OpenCode server must use a loopback HTTP address")
    auth = (os.environ.get("OPENCODE_SERVER_USERNAME", "opencode"), PASSWORD) if PASSWORD else None
    return httpx.AsyncClient(base_url=SERVER, auth=auth, timeout=TIMEOUT, trust_env=False)


async def _catalog(client):
    response = await client.get('/provider')
    response.raise_for_status()
    data = response.json()
    connected = set(data.get('connected', []))
    result = {}
    for provider in data.get('all', []):
        pid = provider.get('id')
        if pid not in ('opencode', 'opencode-go') or pid not in connected:
            continue
        for mid, model in provider.get('models', {}).items():
            cost = model.get('cost') or {}
            if cost.get('input') == 0 and cost.get('output') == 0:
                result[f'{pid}/{mid}'] = model
    return result


@app.get('/v1/models')
async def models(authorization: str | None = Header(default=None)):
    _authenticate(authorization)
    try:
        async with _client() as client:
            catalog = await _catalog(client)
        return {'object': 'list', 'data': [{'id': mid, 'object': 'model', 'created': 0, 'owned_by': mid.split('/')[0]} for mid in catalog]}
    except httpx.HTTPError as exc:
        raise HTTPException(502, 'OpenCode server unavailable') from exc


@app.post('/v1/chat/completions')
async def chat(request: Request, authorization: str | None = Header(default=None)):
    _authenticate(authorization)
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(400, 'Expected a JSON object')
    allowed = {'model', 'messages', 'stream'}
    if set(payload) - allowed or payload.get('stream'):
        raise HTTPException(400, 'Experimental bridge supports text without streaming or tools only')
    messages = payload.get('messages')
    if not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict) or messages[0].get('role') != 'user' or not isinstance(messages[0].get('content'), str):
        raise HTTPException(400, 'Exactly one user text message is supported')
    model = payload.get('model')
    if not isinstance(model, str):
        raise HTTPException(400, 'A model ID is required')
    async with _client() as client:
        try:
            if model not in await _catalog(client):
                raise HTTPException(404, 'Free model not found in connected providers')
            provider, model_id = model.split('/', 1)
            created = await client.post('/session', json={'title': 'AutoManager API', 'permission': [{'permission': '*', 'pattern': '*', 'action': 'ask'}]})
            created.raise_for_status()
            sid = created.json()['id']
            task = None
            try:
                task = asyncio.create_task(client.post(f'/session/{sid}/message', json={'model': {'providerID': provider, 'modelID': model_id}, 'parts': [{'type': 'text', 'text': messages[0]['content']}]}))
                deadline = asyncio.get_running_loop().time() + TIMEOUT
                while not task.done():
                    if await request.is_disconnected():
                        raise HTTPException(499, 'Client disconnected')
                    if asyncio.get_running_loop().time() >= deadline:
                        raise HTTPException(504, 'OpenCode response timed out')
                    permissions = await client.get('/permission')
                    permissions.raise_for_status()
                    if any(p.get('sessionID') == sid for p in permissions.json()):
                        raise HTTPException(422, 'OpenCode requested a local tool; request cancelled')
                    status = await client.get('/session/status')
                    status.raise_for_status()
                    current = status.json().get(sid, {})
                    if current.get('type') == 'retry':
                        raise HTTPException(429, str(current.get('message') or 'OpenCode request is being retried'))
                    await asyncio.sleep(0.25)
                response = await task
                response.raise_for_status()
                result = response.json()
                error = result.get('info', {}).get('error')
                if error:
                    raise HTTPException(502, 'OpenCode failed to generate a response')
                text = ''.join(p.get('text', '') for p in result.get('parts', []) if p.get('type') == 'text')
                if not text:
                    raise HTTPException(502, 'OpenCode returned no text')
                return {'id': 'chatcmpl-' + uuid.uuid4().hex, 'object': 'chat.completion', 'created': int(time.time()), 'model': model, 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text}, 'finish_reason': 'stop'}]}
            finally:
                if task and not task.done():
                    try:
                        await client.post(f'/session/{sid}/abort', json={})
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                await client.delete(f'/session/{sid}')
        except httpx.HTTPError as exc:
            raise HTTPException(502, 'OpenCode server unavailable') from exc
