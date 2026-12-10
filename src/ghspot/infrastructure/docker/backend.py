"""The Docker adapter.

The Docker SDK is synchronous, so every call is pushed onto a worker thread: the reconciler's
calls on one pool, usage sampling on another, so a burst of slow samples cannot hold up a tick
(see :mod:`ghspot.infrastructure.workers`). The port is async because the daemon is, not
because Docker is.

A missing image is pulled in the background, never inside the call that found it missing:
Docker's own ``containers.run`` pulls inline, and a large image would hold the whole tick.

Removal is deliberately ours rather than ``auto_remove``: a container that deletes itself the
instant it exits takes its exit code with it, and the reconciler needs to see that a runner
finished before deciding what to do about it.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.types import DeviceRequest

from ghspot.domain.errors import BackendError, ImageNotFoundError
from ghspot.domain.ports.backend import (
    PROTECTED_IMAGE_LABEL,
    RUNNER_CONTAINER_LABEL,
    ContainerSpec,
    ContainerStatus,
    ContainerUsage,
    HostLoad,
    PruneReport,
    PruneRequest,
)
from ghspot.infrastructure.workers import DOCKER, DOCKER_USAGE
from ghspot.paths import build_command

DOCKER_SOCKET = "/var/run/docker.sock"

# What a Docker call raises when it fails. docker-py wraps what the Engine answers in
# `DockerException`, but a socket that drops or a call that runs past the client's timeout
# reaches us as a raw `requests` exception. Those subclass `OSError`, which is how they are
# caught here without depending on requests directly.
_DOCKER_FAILURES = (APIError, DockerException, OSError)

# Pruning images or the build cache on a busy host can take minutes, well past docker-py's
# 60-second default. It runs on its own client so that long wait never applies to the calls
# a tick makes.
PRUNE_TIMEOUT_SECONDS = 900


#: How long a usage sample is reused. The dashboard asks every five seconds, so one tab still
#: gets a fresh sample each time, while tabs that ask within the same few seconds share one.
USAGE_MAX_AGE_SECONDS = 3.0


class DockerRunnerBackend:
    """A :class:`~ghspot.domain.ports.backend.RunnerBackend` backed by a Docker daemon."""

    def __init__(self, client: Any | None = None) -> None:
        self._connected: Any | None = client
        self._connecting = threading.Lock()
        # A client handed in (tests, mostly) is used for pruning too.
        self._prune_client: Any | None = client
        # Disk utilisation is a rate, and /proc gives counters. The previous reading is what
        # turns one into the other, so the backend has to remember it between probes — the
        # only state on this adapter, and losing it costs one tick of one gauge.
        self._io_sample: _IoSample | None = None
        # Images being pulled, or whose last pull failed, by reference.
        self._pulls: dict[str, _Pull] = {}
        self._pulls_lock = threading.Lock()
        # Usage samples by container: when each was started, and the task taking it. Every
        # open dashboard asks for every container, so callers inside the same window share one
        # sample rather than each costing Docker a second or two.
        self._samples: dict[str, tuple[float, asyncio.Task[ContainerUsage | None]]] = {}

    @property
    def _client(self) -> Any:
        """The docker-py client, connected on first use and again until that succeeds.

        Not at construction: docker-py asks the Engine for its API version when the client is
        made, so connecting eagerly made Docker being down at boot fatal. The daemon would
        exit, systemd would give up after five tries, and the fleet would stay down after
        Docker came back. Connecting here turns that into a tick that fails and a next tick
        that tries again. Called from executor threads, hence the lock.
        """
        client = self._connected
        if client is None:
            with self._connecting:
                if self._connected is None:
                    self._connected = _connect()
                client = self._connected
        return client

    async def create(self, spec: ContainerSpec) -> str:
        def run() -> str:
            try:
                # Create, then start: what `containers.run` does, minus the inline pull.
                container = self._client.containers.create(**_run_arguments(spec))
                container.start()
            except ImageNotFound as error:
                pulling = self._pull_in_background(spec.image)
                raise ImageNotFoundError(
                    f"the runner image {spec.image!r} is not present; {pulling}. "
                    "If it is not in a registry, build it with: "
                    f"{build_command(spec.image.rpartition(':')[2])}"
                ) from error
            except _DOCKER_FAILURES as error:
                raise BackendError(f"could not start {spec.name!r}: {error}") from error
            return str(container.id)

        return await DOCKER.run(run)

    async def stop(self, container_id: str, timeout_seconds: int = 30) -> None:
        await self._act(container_id, lambda c: c.stop(timeout=timeout_seconds), "stop")

    async def kill(self, container_id: str) -> None:
        await self._act(container_id, lambda c: c.kill(), "kill")

    async def remove(self, container_id: str) -> None:
        await self._act(container_id, lambda c: c.remove(force=True, v=True), "remove")

    async def inspect(self, container_id: str) -> ContainerStatus | None:
        def run() -> ContainerStatus | None:
            try:
                return _to_status(self._client.containers.get(container_id))
            except NotFound:
                return None
            except _DOCKER_FAILURES as error:
                raise BackendError(f"could not inspect {container_id}: {error}") from error

        return await DOCKER.run(run)

    async def list_owned(self, label_selector: Mapping[str, str]) -> Sequence[ContainerStatus]:
        filters = {"label": [f"{key}={value}" for key, value in label_selector.items()]}

        def run() -> list[ContainerStatus]:
            try:
                # Docker lists, then inspects each container. One removed in between
                # (a retirement, a stop from the API, housekeeping) is skipped rather than
                # failing the whole listing, and with it the tick.
                containers = self._client.containers.list(
                    all=True, filters=filters, ignore_removed=True
                )
            except _DOCKER_FAILURES as error:
                raise BackendError(f"could not list containers: {error}") from error
            return [_to_status(container) for container in containers]

        return await DOCKER.run(run)

    async def host_load(self) -> HostLoad:
        """What the machine looks like right now.

        Two sources, because neither is enough alone. The Engine knows the shape of the host
        it manages — cores, total memory, how many containers are up — but not how hard it is
        working. `/proc` knows that, and is where the daemon already runs.

        Nothing here raises. A load reading that fails must degrade the decision to the
        configured ceilings, not stop the fleet: the whole point of the probe is to be
        careful, and a careful thing that breaks the daemon is worse than no probe at all.
        """

        def run() -> HostLoad:
            cores: int | None = None
            total: int | None = None
            containers: int | None = None
            try:
                info = self._client.info()
            except (*_DOCKER_FAILURES, BackendError):
                info = {}
            if isinstance(info, dict):
                cores = _positive(info.get("NCPU"))
                total = _positive(info.get("MemTotal"))
                containers = _positive(info.get("ContainersRunning"), allow_zero=True)
                root = info.get("DockerRootDir")

            path = str(root) if isinstance(root, str) else None
            used = _memory_used(total)
            disk_used, disk_total = _disk(path)
            return HostLoad(
                cpu_percent=_cpu_percent(cores),
                memory_used_bytes=used,
                memory_total_bytes=total,
                containers_running=containers,
                cores=cores,
                disk_used_bytes=disk_used,
                disk_total_bytes=disk_total,
                io_percent=self._io_percent(path),
            )

        return await DOCKER.run(run)

    def _io_percent(self, root: str | None) -> float | None:
        """How busy Docker's disk has been since the last time this was asked.

        `iostat`'s `%util`: the share of wall time the device spent with at least one request
        in flight. The kernel counts that in `/proc/diskstats` as a monotonic millisecond
        counter, so a percentage only exists between two readings — the first probe of a
        process has nothing to subtract from and honestly says it does not know.

        Never raises. Every failure path — no `/proc/diskstats`, a device that is not in it, a
        window too short or too long to mean anything — returns ``None``, which the admission
        policy treats as no reason to hold back.
        """
        taken = _io_sample(root)
        previous, self._io_sample = self._io_sample, taken
        if taken is None or previous is None:
            return None

        elapsed = taken.at - previous.at
        if not _MIN_IO_WINDOW_SECONDS <= elapsed <= _MAX_IO_WINDOW_SECONDS:
            return None

        busy_ms = taken.io_ticks - previous.io_ticks
        if busy_ms < 0:
            # The counter went backwards: the device was replaced under us, or the machine
            # was suspended. Nothing to report, and the sample just stored is the new base.
            return None

        # Clamped rather than trusted. io_ticks should never exceed wall time, but the clock
        # this is measured against is not the one the kernel increments it with, and a gauge
        # reading 104% is a gauge nobody believes.
        return round(min(100.0, busy_ms / (elapsed * 1000.0) * 100.0), 1)

    async def usage(self, container_ids: Sequence[str]) -> Mapping[str, ContainerUsage]:
        """Sample CPU and memory for each container.

        One `stats(stream=False)` call per container, run together on their own pool. The
        Engine takes one to two seconds per sample, since it waits for a second reading to
        compute CPU; sampling a fleet serially would make the whole listing feel broken. A
        sample started less than :data:`USAGE_MAX_AGE_SECONDS` ago, finished or not, is reused.

        A container that has gone between the listing and this call is skipped rather than
        raising: with ephemeral runners that is the expected case, not a fault.
        """
        if not container_ids:
            return {}

        def sample(container_id: str) -> ContainerUsage | None:
            try:
                raw = self._client.containers.get(container_id).stats(stream=False)
            except (NotFound, *_DOCKER_FAILURES, BackendError):
                return None
            return _usage_from_stats(container_id, raw)

        now = time.monotonic()
        loop = asyncio.get_running_loop()
        # Kept: samples still running, or recent enough to reuse. A sample from another event
        # loop is dropped whatever its age; nothing could await it from this one.
        self._samples = {
            container_id: (started, task)
            for container_id, (started, task) in self._samples.items()
            if task.get_loop() is loop
            and (now - started < USAGE_MAX_AGE_SECONDS or not task.done())
        }

        def one(container_id: str) -> asyncio.Future[ContainerUsage | None]:
            held = self._samples.get(container_id)
            if held is None:
                task = asyncio.ensure_future(DOCKER_USAGE.run(sample, container_id))
                held = self._samples[container_id] = (now, task)
            # Shielded: a caller that goes away, such as a closed dashboard tab, must not
            # cancel the sample the other callers are waiting on.
            return asyncio.shield(held[1])

        sampled = await asyncio.gather(*(one(cid) for cid in container_ids))
        return {usage.container_id: usage for usage in sampled if usage is not None}

    async def logs(self, container_id: str, tail: int = 200) -> str:
        def run() -> str:
            try:
                container = self._client.containers.get(container_id)
                raw = container.logs(tail=tail, stdout=True, stderr=True)
            except NotFound:
                return ""
            except _DOCKER_FAILURES as error:
                raise BackendError(f"could not read logs for {container_id}: {error}") from error
            return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)

        return await DOCKER.run(run)

    async def image_exists(self, image: str) -> bool:
        def run() -> bool:
            try:
                self._client.images.get(image)
            except (ImageNotFound, NotFound):
                return False
            except _DOCKER_FAILURES as error:
                raise BackendError(f"could not inspect the image {image!r}: {error}") from error
            return True

        return await DOCKER.run(run)

    async def prune(self, request: PruneRequest) -> PruneReport:
        """Reclaim what jobs left behind.

        Jobs reach the host's daemon through the mounted socket, so what they build, pull and
        create is the host's to clean up. Docker's own prune endpoints do the work; the care
        here is entirely in what is *excluded*.
        """
        if request.is_noop:
            return PruneReport()

        def run() -> PruneReport:
            if self._prune_client is None:
                self._prune_client = _connect(timeout=PRUNE_TIMEOUT_SECONDS)
            client = self._prune_client
            containers = images = volumes = 0
            reclaimed = 0
            cache_bytes = 0
            errors: list[str] = []

            def attempt(what: str, action: Any) -> Any:
                try:
                    return action()
                except _DOCKER_FAILURES as error:
                    errors.append(f"{what}: {error}")
                    return None

            if request.containers_older_than is not None:
                # Stopped only — Docker's container prune never touches a running one. Runner
                # containers are left to the reconciler, which keeps their output first.
                result = attempt(
                    "containers",
                    lambda: client.containers.prune(
                        filters={
                            "until": _duration(request.containers_older_than),
                            "label!": RUNNER_CONTAINER_LABEL,
                        }
                    ),
                )
                if result:
                    containers = len(result.get("ContainersDeleted") or [])
                    reclaimed += int(result.get("SpaceReclaimed") or 0)

            if request.images_older_than is not None:
                # `dangling: False` widens this to unused *tagged* images, which is where a
                # job's build output lives. The label filter is what stops it reclaiming the
                # runner images themselves.
                label_key, _, label_value = PROTECTED_IMAGE_LABEL.partition("=")
                result = attempt(
                    "images",
                    lambda: client.images.prune(
                        filters={
                            "until": _duration(request.images_older_than),
                            "dangling": False,
                            "label!": f"{label_key}={label_value}",
                        }
                    ),
                )
                if result:
                    images = len(result.get("ImagesDeleted") or [])
                    reclaimed += int(result.get("SpaceReclaimed") or 0)

            if request.volumes:
                # Anonymous volumes only. A named volume is something somebody chose to
                # create, including any cache a pool is configured with.
                result = attempt(
                    "volumes",
                    lambda: client.volumes.prune(filters={"all": "false"}),
                )
                if result:
                    volumes = len(result.get("VolumesDeleted") or [])
                    reclaimed += int(result.get("SpaceReclaimed") or 0)

            if request.build_cache_older_than is not None or request.keep_build_cache_bytes:
                arguments: dict[str, Any] = {}
                if request.build_cache_older_than is not None:
                    arguments["filters"] = {"until": _duration(request.build_cache_older_than)}
                if request.keep_build_cache_bytes is not None:
                    arguments["keep_storage"] = request.keep_build_cache_bytes
                result = attempt("build cache", lambda: client.api.prune_builds(**arguments))
                if result:
                    cache_bytes = int(result.get("SpaceReclaimed") or 0)
                    reclaimed += cache_bytes

            return PruneReport(
                containers=containers,
                images=images,
                volumes=volumes,
                build_cache_bytes=cache_bytes,
                reclaimed_bytes=reclaimed,
                errors=tuple(errors),
            )

        return await DOCKER.run(run)

    async def ping(self) -> bool:
        """Whether the daemon is reachable — used by ``ghspot doctor``."""

        def run() -> bool:
            try:
                return bool(self._client.ping())
            except _DOCKER_FAILURES as error:
                raise BackendError(f"the Docker daemon is not reachable: {error}") from error

        return await DOCKER.run(run)

    def _pull_in_background(self, image: str) -> str:
        """Start pulling ``image`` unless a pull is already running, and say which happened.

        On a daemon thread, so a pull still running does not hold up the process's exit. The
        launch that found the image missing fails now. One on a later tick finds it present.
        """
        with self._pulls_lock:
            current = self._pulls.get(image)
            if current is not None and not current.finished.is_set():
                return "it is still being pulled"
            failed = current.error if current is not None else None
            pull = self._pulls[image] = _Pull()

        def run() -> None:
            try:
                self._client.images.pull(image)
            except (*_DOCKER_FAILURES, BackendError) as error:
                pull.error = str(error)
            finally:
                pull.finished.set()

        threading.Thread(target=run, name=f"ghspot-pull-{image}", daemon=True).start()
        if failed is not None:
            return f"the last pull failed ({failed}), pulling it again"
        return "pulling it in the background"

    async def _act(self, container_id: str, action: Any, verb: str) -> None:
        """Apply an action to a container, treating an absent container as success.

        Every lifecycle operation is called by the reconciler on things it merely suspects are
        stale, so 'already gone' is the expected outcome as often as not.
        """

        def run() -> None:
            try:
                action(self._client.containers.get(container_id))
            except NotFound:
                return
            except _DOCKER_FAILURES as error:
                raise BackendError(f"could not {verb} {container_id}: {error}") from error

        await DOCKER.run(run)


@dataclass
class _Pull:
    finished: threading.Event = field(default_factory=threading.Event)
    error: str | None = None


def _connect(timeout: int | None = None) -> Any:
    try:
        if timeout is None:
            return docker.from_env()
        return docker.from_env(timeout=timeout)
    except _DOCKER_FAILURES as error:
        raise BackendError(
            f"could not reach the Docker daemon: {error}. "
            "Is it running, and is this user in the 'docker' group?"
        ) from error


def _run_arguments(spec: ContainerSpec) -> dict[str, Any]:
    volumes: dict[str, dict[str, str]] = {
        source: {"bind": destination, "mode": "rw"} for source, destination in spec.volumes.items()
    }
    if spec.mount_docker_socket:
        volumes[DOCKER_SOCKET] = {"bind": DOCKER_SOCKET, "mode": "rw"}

    arguments: dict[str, Any] = {
        "image": spec.image,
        "name": spec.name,
        "detach": True,
        "labels": dict(spec.labels),
        "environment": dict(spec.environment),
        "volumes": volumes,
        # The daemon owns the lifecycle. A restart policy would resurrect a just-in-time
        # runner whose config is already spent, and it would come up unable to register.
        "restart_policy": {"Name": "no"},
        "auto_remove": False,
    }
    request = _gpu_request(spec.gpus)
    if request is not None:
        arguments["device_requests"] = [request]
    if spec.cpus is not None:
        arguments["nano_cpus"] = int(spec.cpus * 1_000_000_000)
    if spec.memory is not None:
        arguments["mem_limit"] = spec.memory
    if spec.network is not None:
        arguments["network"] = spec.network
    if spec.extra_hosts:
        arguments["extra_hosts"] = dict(spec.extra_hosts)
    return arguments


def _to_status(container: Any) -> ContainerStatus:
    state = container.attrs.get("State", {}) if isinstance(container.attrs, dict) else {}
    return ContainerStatus(
        id=str(container.id),
        name=str(container.name),
        state=str(container.status),
        labels=dict(container.labels or {}),
        started_at=_parse_time(state.get("StartedAt")),
        finished_at=_parse_time(state.get("FinishedAt")),
        exit_code=state.get("ExitCode") if isinstance(state.get("ExitCode"), int) else None,
    )


def _parse_time(value: object) -> datetime | None:
    """Docker reports an unset timestamp as a zero date rather than omitting it."""
    if not isinstance(value, str) or value.startswith("0001-01-01"):
        return None
    try:
        # Docker's nanosecond precision is finer than fromisoformat accepts before 3.11's
        # relaxations cover it; truncating to microseconds is lossless for our purposes.
        cleaned = value.replace("Z", "+00:00")
        if "." in cleaned:
            head, _, tail = cleaned.partition(".")
            fraction, sign, offset = _split_offset(tail)
            cleaned = f"{head}.{fraction[:6]}{sign}{offset}"
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _split_offset(tail: str) -> tuple[str, str, str]:
    for sign in ("+", "-"):
        if sign in tail:
            fraction, _, offset = tail.partition(sign)
            return fraction, sign, offset
    return tail, "", ""


def _duration(delta: timedelta) -> str:
    """Docker's `until` filter wants a Go duration, and rejects fractional hours."""
    seconds = max(1, int(delta.total_seconds()))
    return f"{seconds}s"


PROC_LOADAVG = Path("/proc/loadavg")
PROC_MEMINFO = Path("/proc/meminfo")
PROC_DISKSTATS = Path("/proc/diskstats")

#: Position of `ms doing I/O` in a /proc/diskstats line, after major, minor and name.
#: The kernel has only ever appended to this format, so the index is stable.
_IO_TICKS_FIELD = 12

#: The shortest gap two readings may be taken over. Below it the ratio is mostly rounding:
#: two forced reconciles a fifth of a second apart would report anything between 0 and 300%.
_MIN_IO_WINDOW_SECONDS = 1.0

#: The longest gap a reading may span. The probe only runs when a launch is wanted and a
#: mark is set, so a quiet host can leave hours between samples — and an hour's average
#: utilisation is not an answer to "is the disk busy now". Past this the sample becomes a
#: fresh baseline and the reading is unknown, which never blocks.
_MAX_IO_WINDOW_SECONDS = 300.0


def _cpu_percent(cores: int | None) -> float | None:
    """Load average over one minute, as a percentage of the machine's cores.

    Load average rather than an instantaneous sample: it already covers everything on the
    box, not only containers, and it is the number that says whether work is *queueing* for
    the CPU. An instantaneous reading would let a burst between two ticks go unnoticed.

    It counts uninterruptible sleep too, so heavy disk IO shows here as load. For deciding
    whether to add more work to a struggling machine, that is a feature.
    """
    try:
        first = PROC_LOADAVG.read_text(encoding="utf-8").split()[0]
        load = float(first)
    except (OSError, ValueError, IndexError):
        return None
    if not cores or cores <= 0:
        return None
    return round(100.0 * load / cores, 1)


def _disk(root: str | None) -> tuple[int | None, int | None]:
    """How full the filesystem holding Docker's data is.

    `DockerRootDir` rather than `/`: on a host that gave Docker its own volume — which is the
    arrangement anybody who has filled a root partition ends up with — those are different
    filesystems and only one of them matters here.

    Counts what is used against what is *usable*, not the raw total: the reserved blocks root
    keeps back are not space a container can have, and counting them makes a disk look emptier
    than it is at exactly the moment that matters.
    """
    path = root or "/var/lib/docker"
    try:
        stats = os.statvfs(path)
    except OSError:
        return None, None

    usable = (stats.f_bavail + (stats.f_blocks - stats.f_bfree)) * stats.f_frsize
    used = (stats.f_blocks - stats.f_bfree) * stats.f_frsize
    return used, usable or None


@dataclass(frozen=True, slots=True)
class _IoSample:
    """One reading of the busy counter, and when it was taken."""

    at: float
    io_ticks: int


def _io_sample(root: str | None) -> _IoSample | None:
    """Read the busy-time counter for the device holding Docker's data.

    The device is found through the directory rather than by parsing `/proc/mounts`: `st_dev`
    is already the answer the kernel would give, and it follows the filesystem wherever it
    lives — a bind mount, LVM, a separate volume — without this having to understand any of
    those arrangements.
    """
    path = root or "/var/lib/docker"
    try:
        device = Path(path).stat().st_dev
        lines = PROC_DISKSTATS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    major, minor = os.major(device), os.minor(device)
    ticks = _io_ticks_for(lines, major, minor)
    if ticks is None:
        return None
    # The monotonic clock, not the wall one: a machine that steps its clock mid-window would
    # otherwise report a device 4000% busy, or negatively so.
    return _IoSample(at=time.monotonic(), io_ticks=ticks)


def _io_ticks_for(lines: Sequence[str], major: int, minor: int) -> int | None:
    """The `ms doing I/O` counter for one device, falling back to the whole disk.

    A filesystem on `sda1` reports minor 1, and partitions carry their own statistics on any
    kernel this project runs on. The fallback to minor 0 is for the arrangements where they do
    not — an answer about the whole disk is a slightly wider question than was asked, and much
    better than reporting a busy device as idle.
    """
    whole_disk: int | None = None
    for line in lines:
        parts = line.split()
        if len(parts) <= _IO_TICKS_FIELD:
            continue
        try:
            line_major, line_minor = int(parts[0]), int(parts[1])
            ticks = int(parts[_IO_TICKS_FIELD])
        except ValueError:
            continue
        if line_major != major:
            continue
        if line_minor == minor:
            return ticks
        if line_minor == 0:
            whole_disk = ticks
    return whole_disk


def describe_io_device(root: str | None = None) -> str | None:
    """The device the busy probe would read, named as `/proc/diskstats` names it.

    For `ghspot doctor`, which cannot usefully *measure* utilisation — that is a rate over a
    window and doctor runs once — but can say whether there is anything to measure. A mark set
    on a host with no matching row is a gate that never fires and never explains itself.
    """
    path = root or "/var/lib/docker"
    try:
        device = Path(path).stat().st_dev
        lines = PROC_DISKSTATS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    major, minor = os.major(device), os.minor(device)
    fallback: str | None = None
    for line in lines:
        parts = line.split()
        if len(parts) <= _IO_TICKS_FIELD:
            continue
        try:
            line_major, line_minor = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if line_major != major:
            continue
        if line_minor == minor:
            return parts[2]
        if line_minor == 0:
            fallback = parts[2]
    return fallback


def _memory_used(total: int | None) -> int | None:
    """Memory in use, taking MemAvailable as the kernel's own answer to "what is free".

    Not `MemTotal - MemFree`: that counts the page cache as used, and a Linux box doing any
    work at all looks 95% full by that measure. MemAvailable is the kernel's estimate of what
    a new process could actually get.
    """
    try:
        lines = PROC_MEMINFO.read_text(encoding="utf-8").splitlines()
        fields = {
            parts[0].rstrip(":"): parts[1]
            for parts in (line.split() for line in lines)
            if len(parts) >= 2
        }
        available = int(fields["MemAvailable"]) * 1024
        readable_total = int(fields["MemTotal"]) * 1024
    except (OSError, KeyError, ValueError):
        return None

    return max(0, (total or readable_total) - available)


def _positive(value: Any, *, allow_zero: bool = False) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if value < 0 or (value == 0 and not allow_zero):
        return None
    return value


def _usage_from_stats(container_id: str, raw: Any) -> ContainerUsage | None:
    """Turn one `docker stats` sample into a usage reading.

    CPU is a rate and the Engine reports counters, so it has to be derived from the two
    snapshots every sample carries:

        cpu% = (container delta / system delta) * cores * 100

    A first sample on a just-started container has identical snapshots, making the system
    delta zero. That is reported as 0%, not as a division error.

    Memory subtracts the page cache. Without that a job that merely read a large file looks
    like a job that leaked, because Linux charges cache to the cgroup until something else
    needs the pages.
    """
    if not isinstance(raw, dict):
        return None

    cpu = raw.get("cpu_stats") or {}
    previous = raw.get("precpu_stats") or {}
    memory = raw.get("memory_stats") or {}

    used = _number(cpu.get("cpu_usage", {}).get("total_usage"))
    used_before = _number(previous.get("cpu_usage", {}).get("total_usage"))
    cpu_delta = used - used_before
    system_delta = _number(cpu.get("system_cpu_usage")) - _number(previous.get("system_cpu_usage"))
    cores = _number(cpu.get("online_cpus")) or len(
        cpu.get("cpu_usage", {}).get("percpu_usage") or []
    )

    percent = 0.0
    if cpu_delta > 0 and system_delta > 0:
        percent = (cpu_delta / system_delta) * max(1.0, cores) * 100.0

    cache = _number((memory.get("stats") or {}).get("inactive_file"))
    resident = max(0.0, _number(memory.get("usage")) - cache)
    limit = _number(memory.get("limit"))

    return ContainerUsage(
        container_id=container_id,
        cpu_percent=round(percent, 1),
        memory_bytes=int(resident),
        memory_limit_bytes=int(limit) if limit > 0 else None,
    )


def _number(value: Any) -> float:
    """Docker omits a field rather than sending zero, so a missing one must read as zero."""
    return float(value) if isinstance(value, int | float) else 0.0


def _gpu_request(gpus: str | int | tuple[str, ...] | None) -> DeviceRequest | None:
    """Translate a pool's ``gpus`` setting into what the Engine expects.

    The same thing `docker run --gpus` produces. Reaching the GPU still requires the NVIDIA
    Container Toolkit on the host: without it the Engine rejects the request outright, which
    is better than a container starting with no GPU and a job failing later for reasons that
    point nowhere near the configuration.
    """
    if gpus is None:
        return None

    capabilities = [["gpu"]]

    if isinstance(gpus, tuple):
        if not gpus:
            return None
        return DeviceRequest(device_ids=list(gpus), capabilities=capabilities)

    if isinstance(gpus, int):
        # -1 is the Engine's spelling of "every GPU on the host".
        return DeviceRequest(count=gpus, capabilities=capabilities)

    if gpus.strip().casefold() == "all":
        return DeviceRequest(count=-1, capabilities=capabilities)

    raise BackendError(
        f'{gpus!r} is not a GPU selection. Use "all", a count, or a list of device ids.'
    )
