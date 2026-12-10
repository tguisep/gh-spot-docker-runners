"""A missing runner image is pulled in the background, not inside the launch that needs it."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from docker.errors import APIError, ImageNotFound

from ghspot.domain.errors import ImageNotFoundError
from ghspot.domain.ports.backend import ContainerSpec
from ghspot.infrastructure.docker.backend import DockerRunnerBackend

IMAGE = "registry.example/runner:big"


class _Container:
    id = "c0ffee"

    def start(self) -> None:
        return None


class _Containers:
    def __init__(self, client: _Client) -> None:
        self._client = client

    def create(self, **arguments: Any) -> _Container:
        if not self._client.present:
            raise ImageNotFound(f"No such image: {IMAGE}")
        return _Container()


class _Images:
    def __init__(self, client: _Client) -> None:
        self._client = client

    def pull(self, image: str) -> None:
        self._client.pulls.append(image)
        self._client.release.wait(timeout=10)
        if self._client.pull_error is not None:
            raise APIError(self._client.pull_error)
        self._client.present = True


class _Client:
    def __init__(self) -> None:
        self.present = False
        self.pulls: list[str] = []
        self.pull_error: str | None = None
        self.release = threading.Event()
        self.containers = _Containers(self)
        self.images = _Images(self)


def spec() -> ContainerSpec:
    return ContainerSpec(image=IMAGE, name="ghspot-default-abc", labels={})


async def finished(backend: DockerRunnerBackend) -> None:
    while any(not pull.finished.is_set() for pull in backend._pulls.values()):
        await asyncio.sleep(0.01)


async def test_a_missing_image_fails_the_launch_at_once_and_is_pulled_behind_it() -> None:
    client = _Client()
    backend = DockerRunnerBackend(client=client)

    with pytest.raises(ImageNotFoundError, match="is not present; pulling it in the background"):
        await asyncio.wait_for(backend.create(spec()), 1)  # the pull is still blocked
    with pytest.raises(ImageNotFoundError, match="still being pulled"):
        await backend.create(spec())

    client.release.set()
    await finished(backend)

    assert await backend.create(spec()) == "c0ffee"
    assert client.pulls == [IMAGE]


async def test_a_failed_pull_is_reported_on_the_next_launch_and_tried_again() -> None:
    client = _Client()
    client.pull_error = "pull access denied"
    client.release.set()
    backend = DockerRunnerBackend(client=client)

    with pytest.raises(ImageNotFoundError, match="ghspot image build"):
        await backend.create(spec())
    await finished(backend)
    with pytest.raises(ImageNotFoundError, match=r"the last pull failed \(pull access denied\)"):
        await backend.create(spec())

    assert client.pulls == [IMAGE, IMAGE]
