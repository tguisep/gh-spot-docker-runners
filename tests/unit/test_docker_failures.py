"""How the Docker adapter fails when the socket drops or a call times out.

docker-py wraps what the Engine answers in `DockerException`, but a socket that goes away or
a call that runs past the client's timeout comes through as a raw `requests` exception.
Anything that escapes the adapter that way skips every `except GhSpotError` above it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout

from ghspot.domain.errors import BackendError
from ghspot.domain.ports.backend import PruneRequest
from ghspot.infrastructure.docker.backend import DockerRunnerBackend


def _raises(error: Exception) -> Any:
    def call(*args: object, **kwargs: object) -> None:
        raise error

    return call


def _unreachable_client(error: Exception) -> Any:
    """A docker-py client whose every call fails the way a dropped socket does."""
    return SimpleNamespace(
        containers=SimpleNamespace(list=_raises(error), get=_raises(error), prune=_raises(error)),
        images=SimpleNamespace(prune=_raises(error), get=_raises(error)),
        volumes=SimpleNamespace(prune=_raises(error)),
        api=SimpleNamespace(prune_builds=_raises(error)),
        info=_raises(error),
        ping=_raises(error),
    )


DROPPED = RequestsConnectionError("('Connection aborted.', FileNotFoundError(2, 'No such file'))")
TIMED_OUT = ReadTimeout("UnixHTTPConnectionPool(host='localhost', port=None): Read timed out.")


@pytest.mark.parametrize("error", [DROPPED, TIMED_OUT], ids=["dropped", "timed-out"])
async def test_a_dropped_socket_is_a_backend_error(error: Exception) -> None:
    backend = DockerRunnerBackend(client=_unreachable_client(error))

    with pytest.raises(BackendError):
        await backend.list_owned({"io.ghspot.managed": "true"})
    with pytest.raises(BackendError):
        await backend.stop("abc")


async def test_a_prune_that_times_out_is_reported_not_raised() -> None:
    """Each sweep is attempted on its own; one that times out is an error in the report."""
    backend = DockerRunnerBackend(client=_unreachable_client(TIMED_OUT))

    report = await backend.prune(PruneRequest(volumes=True))

    assert report.volumes == 0
    assert len(report.errors) == 1
    assert report.errors[0].startswith("volumes:")


async def test_the_load_probe_survives_a_dropped_socket() -> None:
    """The probe degrades to the configured ceilings rather than stopping the tick."""
    backend = DockerRunnerBackend(client=_unreachable_client(DROPPED))

    load = await backend.host_load()

    assert load.cores is None
