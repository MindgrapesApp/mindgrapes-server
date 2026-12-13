# ABOUTME: Fixtures for MCP integration tests on the dev Postgres: rolled-back txn,
# ABOUTME: and call_tool, which drives a tool through the real FastMCP server.
"""Fixtures for MCP integration tests against the real brain.* schema.

Mirrors openbrain/brain/tests/integration/conftest.py: these tests talk to the
EXISTING dev Postgres (brain.* + the schema_migrations ledger already loaded)
rather than a pytest-django-managed test database. The write fixture wraps each
test in one transaction that is always rolled back, so the shared dev database is
never mutated.
"""

import asyncio
import os

import pytest
from django.db import connections, transaction
from fastmcp import Client
from fastmcp.tools import function_tool

from openbrain.mcp import guards as guards_mod
from openbrain.mcp.server import build_server

# call_tool runs the tool on the test's own DB connection, so it sees rows the
# test seeded inside the rolled-back transaction. Django's async guard would
# refuse those queries under the event loop; the e2e conftest sets the same flag.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")


@pytest.fixture
def brain_write_txn(django_db_blocker):
    with django_db_blocker.unblock(), transaction.atomic():
        yield
        transaction.set_rollback(True)


@pytest.fixture
def call_tool(monkeypatch):
    """Call one MCP tool through the real server as member 'itest'.

    Returns the tool's structured content; a tool error raises ToolError.
    """

    class _Token:
        claims = {"sub": "itest"}

    monkeypatch.setattr(guards_mod, "get_access_token", lambda: _Token())

    async def inline(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    # FastMCP 4 sends sync handlers to a threadpool; keep them on this thread,
    # which owns the connection. FastMCP 3 already runs them inline.
    monkeypatch.setattr(
        function_tool, "call_sync_fn_in_threadpool", inline, raising=False
    )
    server = build_server()

    def call(name, args):
        conn = connections["default"]

        async def go():
            # Django keys connections by async context: a coroutine would open a
            # fresh one outside the test transaction. Hand it the test's own,
            # before the server's tasks copy this context.
            connections["default"] = conn
            async with Client(server) as client:
                return await client.call_tool(name, args)

        return asyncio.run(go()).structured_content

    return call
