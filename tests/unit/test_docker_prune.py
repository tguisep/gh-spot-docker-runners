"""What housekeeping asks Docker to prune, checked against a recording client."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ghspot.application.bookkeeping import MANAGED, OWNED_SELECTOR
from ghspot.domain.ports.backend import RUNNER_CONTAINER_LABEL, PruneRequest
from ghspot.infrastructure.docker.backend import DockerRunnerBackend


class _Containers:
    def __init__(self) -> None:
        self.filters: list[dict[str, Any]] = []

    def prune(self, filters: dict[str, Any]) -> dict[str, Any]:
        self.filters.append(filters)
        return {"ContainersDeleted": [], "SpaceReclaimed": 0}


class _Client:
    def __init__(self) -> None:
        self.containers = _Containers()


async def test_container_prune_leaves_runner_containers_to_the_reconciler() -> None:
    client = _Client()
    backend = DockerRunnerBackend(client=client)

    report = await backend.prune(PruneRequest(containers_older_than=timedelta(hours=1)))

    assert report.errors == ()
    assert client.containers.filters == [{"until": "3600s", "label!": RUNNER_CONTAINER_LABEL}]


def test_the_spared_label_is_the_one_runner_containers_carry() -> None:
    key, _, value = RUNNER_CONTAINER_LABEL.partition("=")

    assert key == MANAGED
    assert {key: value} == OWNED_SELECTOR
