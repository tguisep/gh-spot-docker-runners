"""Docker being down when the daemon starts.

docker-py asks the Engine for its API version when a client is made. Connecting at
construction made that fatal: the daemon exited, systemd gave up after five tries, and the
fleet stayed down after Docker came back.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from docker.errors import DockerException

from ghspot.domain.errors import BackendError
from ghspot.infrastructure.docker.backend import DockerRunnerBackend


class _Engine:
    """Stands in for `docker.from_env`, down until told otherwise."""

    def __init__(self) -> None:
        self.up = False
        self.attempts = 0

    def from_env(self, **kwargs: object) -> Any:
        self.attempts += 1
        if not self.up:
            raise DockerException("Error while fetching server API version: No such file")
        return SimpleNamespace(containers=SimpleNamespace(list=lambda **_: []))


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _Engine:
    engine = _Engine()
    monkeypatch.setattr("docker.from_env", engine.from_env)
    return engine


async def test_the_backend_is_built_while_docker_is_down(engine: _Engine) -> None:
    DockerRunnerBackend()  # must not raise

    assert engine.attempts == 0


async def test_each_call_tries_again_until_docker_answers(engine: _Engine) -> None:
    backend = DockerRunnerBackend()

    with pytest.raises(BackendError, match="could not reach the Docker daemon"):
        await backend.list_owned({"io.ghspot.managed": "true"})

    engine.up = True
    assert await backend.list_owned({"io.ghspot.managed": "true"}) == []
    assert await backend.list_owned({"io.ghspot.managed": "true"}) == []
    assert engine.attempts == 2  # connected once, then kept


async def test_the_load_probe_does_not_raise_while_docker_is_down(engine: _Engine) -> None:
    """It degrades to the configured ceilings, as it does for any other failed reading."""
    load = await DockerRunnerBackend().host_load()

    assert load.cores is None
