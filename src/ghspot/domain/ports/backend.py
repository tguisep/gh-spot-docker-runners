"""The port to whatever actually runs a runner. Docker today; the shape allows others."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """How to start one runner container.

    Everything variable about a runner lives here, which is what makes an alternative
    isolation model — Docker-in-Docker, a VM, a different host — a new adapter rather than a
    change to the calling code.
    """

    image: str
    name: str
    labels: Mapping[str, str]
    """Bookkeeping labels stamped onto the container so the daemon can find its own work again
    after a restart."""

    environment: Mapping[str, str] = field(default_factory=dict)
    """Includes the just-in-time config blob. Never a token."""

    cpus: float | None = None
    memory: str | None = None

    gpus: str | int | tuple[str, ...] | None = None
    """Which GPUs the job may use.

    ``"all"``, a count, or specific device ids as the host numbers them. ``None`` means no
    GPU access at all, which is the right default: a container given a GPU it does not need
    still holds it against every other runner on the machine.
    """

    mount_docker_socket: bool = False
    volumes: Mapping[str, str] = field(default_factory=dict)
    network: str | None = None
    extra_hosts: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class HostLoad:
    """The machine, right now. Any field may be ``None`` where it could not be read.

    Unknown never blocks: a probe that cannot see the host must not be able to stop the
    fleet. It degrades to the ceilings, which need no measurement.
    """

    cpu_percent: float | None = None
    memory_used_bytes: int | None = None
    memory_total_bytes: int | None = None
    containers_running: int | None = None
    cores: int | None = None

    disk_used_bytes: int | None = None
    disk_total_bytes: int | None = None
    """The filesystem holding Docker's data, which is the one that fills. Images, layers and
    volumes outlive the jobs that made them, and a full disk stops the Engine dead — every
    launch fails, and the failure names neither the disk nor the cause."""

    io_percent: float | None = None
    """How busy the device under Docker's data directory is: the share of wall time it spent
    with at least one request in flight, which is what `iostat` prints as `%util`.

    A rate rather than a level, so unlike everything else here it needs two readings to exist
    at all — the first probe of a process has nothing to subtract from and reports ``None``.

    Distinct from `disk_percent`, which is how *full* that filesystem is. A disk can be a
    tenth full and completely saturated, and a machine in that state will take a new runner
    and then serve every container on it badly.
    """

    @property
    def disk_percent(self) -> float | None:
        """How full Docker's filesystem is, or ``None`` when it could not be read."""
        if not self.disk_total_bytes or self.disk_used_bytes is None:
            return None
        return self.disk_used_bytes / self.disk_total_bytes * 100

    @property
    def memory_percent(self) -> float | None:
        if self.memory_used_bytes is None or not self.memory_total_bytes:
            return None
        return 100.0 * self.memory_used_bytes / self.memory_total_bytes


@dataclass(frozen=True, slots=True)
class ContainerUsage:
    """What one container is consuming right now.

    A sample, not a history: the daemon keeps no time series, and the question an operator
    is asking — "is this box full?" — is answered by the current numbers.
    """

    container_id: str
    cpu_percent: float
    """Across all cores, as `docker stats` reports it: 200% means two cores saturated."""

    memory_bytes: int
    memory_limit_bytes: int | None = None
    """The container's limit, or the host's total when the pool set none."""

    @property
    def memory_percent(self) -> float:
        if not self.memory_limit_bytes:
            return 0.0
        return 100.0 * self.memory_bytes / self.memory_limit_bytes


@dataclass(frozen=True, slots=True)
class ContainerStatus:
    """A container as the backend currently reports it."""

    id: str
    name: str
    state: str
    """``created``, ``running``, ``exited``, ``dead`` — the backend's own vocabulary."""

    labels: Mapping[str, str]
    started_at: datetime | None = None
    finished_at: datetime | None = None
    exit_code: int | None = None

    @property
    def is_running(self) -> bool:
        return self.state == "running"

    @property
    def has_exited(self) -> bool:
        return self.state in {"exited", "dead"}


#: Images carrying this label are what runners start from, so housekeeping must never
#: reclaim them however long they sit unused.
PROTECTED_IMAGE_LABEL = "io.ghspot.image=runner"

#: Runner containers carry this label. The reconciler keeps a runner's last log lines when it
#: retires the runner, so housekeeping leaves these containers to the reconciler: pruning an
#: exited one first would lose that output.
RUNNER_CONTAINER_LABEL = "io.ghspot.managed=true"


@dataclass(frozen=True, slots=True)
class PruneRequest:
    """What housekeeping is allowed to reclaim.

    Every age is a floor, not a target: nothing younger is touched, so a job that is still
    running cannot have the image it is using pulled out from under it.
    """

    containers_older_than: timedelta | None = None
    """Stopped containers. Running ones are never touched — a job may have started something
    deliberately, and guessing which is rubbish is how you delete somebody's database."""

    images_older_than: timedelta | None = None
    volumes: bool = False
    build_cache_older_than: timedelta | None = None
    keep_build_cache_bytes: int | None = None

    @property
    def is_noop(self) -> bool:
        return not any(
            (
                self.containers_older_than,
                self.images_older_than,
                self.volumes,
                self.build_cache_older_than,
                self.keep_build_cache_bytes is not None,
            )
        )


@dataclass(frozen=True, slots=True)
class PruneReport:
    """What housekeeping actually reclaimed."""

    containers: int = 0
    images: int = 0
    volumes: int = 0
    build_cache_bytes: int = 0
    reclaimed_bytes: int = 0
    errors: tuple[str, ...] = ()
    records: int = 0
    """Terminal runner records forgotten from the state database, with their kept logs."""

    @property
    def removed_anything(self) -> bool:
        return bool(
            self.containers or self.images or self.volumes or self.reclaimed_bytes or self.records
        )


class RunnerBackend(Protocol):
    """Container lifecycle operations, all of them idempotent where that is meaningful."""

    async def create(self, spec: ContainerSpec) -> str:
        """Create and start a container, returning its id."""
        ...

    async def stop(self, container_id: str, timeout_seconds: int = 30) -> None:
        """Signal the container to stop, allowing it to drain. Quiet if already gone."""
        ...

    async def kill(self, container_id: str) -> None:
        """Stop the container immediately. Quiet if already gone."""
        ...

    async def remove(self, container_id: str) -> None:
        """Delete the container and its writable layer. Quiet if already gone."""
        ...

    async def inspect(self, container_id: str) -> ContainerStatus | None:
        """The container's current status, or ``None`` if it no longer exists."""
        ...

    async def list_owned(self, label_selector: Mapping[str, str]) -> Sequence[ContainerStatus]:
        """Every container carrying the given labels, running or not.

        This is how the daemon rediscovers its own fleet after a restart.
        """
        ...

    async def host_load(self) -> HostLoad:
        """What the machine looks like right now.

        Any field may be ``None`` where it could not be read: an unreadable host degrades the
        decision to the configured ceilings rather than stopping the fleet.
        """
        ...

    async def usage(self, container_ids: Sequence[str]) -> Mapping[str, ContainerUsage]:
        """Current CPU and memory for each container that is still running.

        Absent ids are simply missing from the result: a container that exited between the
        listing and this call is the normal case, not an error.
        """
        ...

    async def logs(self, container_id: str, tail: int = 200) -> str:
        """Recent output from a container, for the CLI and the API."""
        ...

    async def image_exists(self, image: str) -> bool:
        """Whether the runner image is present locally."""
        ...

    async def prune(self, request: PruneRequest) -> PruneReport:
        """Reclaim what jobs left behind on the host.

        Implementations must never remove an image carrying
        :data:`PROTECTED_IMAGE_LABEL`, nor any running container.
        """
        ...
