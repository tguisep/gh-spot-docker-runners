"""Listing containers while some of them are being removed.

docker-py lists, then inspects each container in turn. Removals are routine here, so one
container going between the two calls must not fail the listing a tick depends on.
"""

from __future__ import annotations

from typing import Any

from docker.errors import NotFound
from docker.models.containers import ContainerCollection

from ghspot.infrastructure.docker.backend import DockerRunnerBackend


class _Api:
    """The low-level API under docker-py's real ContainerCollection."""

    def __init__(self, listed: list[str], gone: set[str]) -> None:
        self.listed = listed
        self.gone = gone

    def containers(self, **kwargs: object) -> list[dict[str, str]]:
        return [{"Id": container_id} for container_id in self.listed]

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        if container_id in self.gone:
            raise NotFound(f"No such container: {container_id}")
        return {
            "Id": container_id,
            "Name": f"/{container_id}",
            "Config": {"Labels": {"io.ghspot.managed": "true"}},
            "State": {"Status": "running"},
        }


class _Client:
    def __init__(self, api: _Api) -> None:
        self.api = api
        self.containers = ContainerCollection(client=self)


async def test_a_container_removed_while_listing_is_skipped() -> None:
    api = _Api(listed=["kept", "retired-meanwhile", "also-kept"], gone={"retired-meanwhile"})
    backend = DockerRunnerBackend(client=_Client(api))

    listed = await backend.list_owned({"io.ghspot.managed": "true"})

    assert [status.id for status in listed] == ["kept", "also-kept"]
