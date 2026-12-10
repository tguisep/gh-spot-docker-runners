"""Slow usage samples must not hold up the reconciler, and callers share one sample."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from ghspot.domain.model.runner import RunnerId
from ghspot.infrastructure.docker import backend as backend_module
from ghspot.infrastructure.docker.backend import DockerRunnerBackend
from ghspot.infrastructure.persistence.sqlite import SqliteRunnerRepository

#: More than the default pool ever has (32), so on the old code every thread is taken.
BURST = 40


class _Container:
    def __init__(self, client: _Client) -> None:
        self._client = client

    def stats(self, stream: bool) -> dict[str, Any]:
        self._client.sampled += 1
        self._client.release.wait(timeout=10)
        return {}


class _Containers:
    def __init__(self, client: _Client) -> None:
        self._client = client

    def get(self, container_id: str) -> _Container:
        return _Container(self._client)

    def list(self, **arguments: Any) -> list[Any]:
        return []


class _Client:
    def __init__(self, *, blocked: bool) -> None:
        self.release = threading.Event()
        if not blocked:
            self.release.set()
        self.sampled = 0
        self.containers = _Containers(self)


async def test_a_burst_of_usage_samples_leaves_docker_and_sqlite_free(tmp_path: Path) -> None:
    client = _Client(blocked=True)
    backend = DockerRunnerBackend(client=client)
    repository = SqliteRunnerRepository(tmp_path / "state.db")

    burst = asyncio.ensure_future(backend.usage([f"c{n}" for n in range(BURST)]))
    try:
        while client.sampled < 4:  # the usage pool is busy
            await asyncio.sleep(0.01)

        assert await asyncio.wait_for(backend.list_owned({"io.ghspot.managed": "true"}), 2) == []
        assert await asyncio.wait_for(repository.get(RunnerId("r1")), 2) is None
    finally:
        client.release.set()
        await burst


async def test_concurrent_callers_share_one_sample() -> None:
    client = _Client(blocked=False)
    backend = DockerRunnerBackend(client=client)

    await asyncio.gather(backend.usage(["c1"]), backend.usage(["c1"]))
    await backend.usage(["c1"])

    assert client.sampled == 1


async def test_a_sample_past_its_age_is_taken_again(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client(blocked=False)
    backend = DockerRunnerBackend(client=client)
    monkeypatch.setattr(backend_module, "USAGE_MAX_AGE_SECONDS", 0.0)

    await backend.usage(["c1"])
    await backend.usage(["c1"])

    assert client.sampled == 2


async def test_a_caller_that_goes_away_does_not_cancel_the_shared_sample() -> None:
    client = _Client(blocked=True)
    backend = DockerRunnerBackend(client=client)

    leaving = asyncio.ensure_future(backend.usage(["c1"]))
    staying = asyncio.ensure_future(backend.usage(["c1"]))
    while client.sampled < 1:
        await asyncio.sleep(0.01)
    leaving.cancel()
    client.release.set()

    assert set(await staying) == {"c1"}
    assert client.sampled == 1
