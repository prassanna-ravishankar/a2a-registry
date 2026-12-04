"""Exercise the built production image with networking disabled and fake databases.

Run as a standalone script inside the image, not in the pytest/dev environment.
"""

import asyncio
import importlib.metadata
import re
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import admin_app
import run
import run_admin
import worker
from app import main


def check_locked_packages():
    lock = tomllib.loads(Path('/app/uv.lock').read_text())
    def normalize(name):
        return re.sub(r'[-_.]+', '-', name).lower()

    versions = {}
    for package in lock['package']:
        versions.setdefault(normalize(package['name']), set()).add(package['version'])
    installed = {}
    for distribution in importlib.metadata.distributions():
        name = normalize(distribution.metadata['Name'])
        assert distribution.version in versions.get(name, set()), (name, distribution.version)
        installed[name] = distribution.version
    assert 'pytest' not in installed, 'Production image must not install dev extras'
    # Importing each entrypoint verifies its runtime dependencies are present.
    assert run.Granian and run_admin.Granian and worker
    print(f'Lock parity: {len(installed)} installed distributions match uv.lock')
    print({name: installed[name] for name in ('fastapi', 'fastmcp', 'granian', 'a2a-sdk')})


async def check_startup_and_requests():
    with patch.object(main.db, 'connect', new_callable=AsyncMock) as connect, \
         patch.object(main.db, 'disconnect', new_callable=AsyncMock) as disconnect, \
         patch.object(main, 'prune', new_callable=AsyncMock), \
         patch.object(admin_app.admin_db, 'connect', new_callable=AsyncMock), \
         patch.object(admin_app.admin_db, 'disconnect', new_callable=AsyncMock):
        async with main.app.router.lifespan_context(main.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://fixture') as client:
                for path in ('/health', '/api/health'):
                    response = await client.get(path)
                    assert response.status_code == 200, response.text
                    assert response.json() == {'status': 'healthy'}
        connect.assert_awaited_once()
        disconnect.assert_awaited_once()
        async with admin_app.app.router.lifespan_context(admin_app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app), base_url='http://fixture') as client:
                response = await client.get('/login')
                assert response.status_code == 200, response.text
    print('API/MCP and admin startup, health and login requests passed without external services')


async def check_runtime():
    async with asyncio.timeout(30):
        await check_startup_and_requests()


check_locked_packages()
asyncio.run(check_runtime())
