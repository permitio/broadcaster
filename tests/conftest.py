from collections.abc import AsyncGenerator

import pytest

from broadcaster._backends.postgres import PostgresBackend


@pytest.fixture(autouse=True)
async def _close_postgres_pools() -> AsyncGenerator[None]:
    # Each test has its own event loop. Close pooled connections before it exits.
    yield
    for pool in PostgresBackend._pools.values():
        await pool.close()
    PostgresBackend._pools.clear()
