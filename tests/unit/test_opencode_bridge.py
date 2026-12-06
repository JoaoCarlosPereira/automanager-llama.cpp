import httpx
import pytest

import opencode_bridge


@pytest.mark.asyncio
async def test_bridge_lists_only_connected_free_models_and_rejects_unsupported(monkeypatch):
    monkeypatch.setattr(opencode_bridge, 'KEY', 'secret')
    async def handler(request):
        assert request.url.path == '/provider'
        return httpx.Response(200, json={'connected': ['opencode'], 'all': [
            {'id': 'opencode', 'models': {'free': {'cost': {'input': 0, 'output': 0}}, 'paid': {'cost': {'input': 1, 'output': 2}}}},
            {'id': 'opencode-go', 'models': {'other': {'cost': {'input': 0, 'output': 0}}}},
        ]})
    monkeypatch.setattr(opencode_bridge, '_client', lambda: httpx.AsyncClient(base_url='http://opencode', transport=httpx.MockTransport(handler)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=opencode_bridge.app), base_url='http://bridge') as client:
        assert (await client.get('/v1/models')).status_code == 401
        headers = {'Authorization': 'Bearer secret'}
        response = await client.get('/v1/models', headers=headers)
        assert [m['id'] for m in response.json()['data']] == ['opencode/free']
        response = await client.post('/v1/chat/completions', headers=headers, json={'model': 'opencode/free', 'messages': [{'role': 'user', 'content': 'hi'}], 'tools': []})
        assert response.status_code == 400
        response = await client.post('/v1/chat/completions', headers=headers, json={'model': 'opencode/free', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True})
        assert response.status_code == 400
