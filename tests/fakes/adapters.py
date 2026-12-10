"""In-memory stand-ins for every port.

These exist so the reconciliation loop can be driven through drift and crash scenarios that
would otherwise need a Docker daemon, a live repository and a well-timed `kill -9`.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from ghspot.domain.errors import GhSpotError
from ghspot.domain.model.events import DomainEvent
from ghspot.domain.model.job import QueuedJob
from ghspot.domain.model.labels import LabelSet
from ghspot.domain.model.queue import QueueSnapshot
from ghspot.domain.model.runner import Runner, RunnerId
from ghspot.domain.model.target import GitHubTarget, OrganizationTarget, RepositoryTarget
from ghspot.domain.ports.backend import (
    ContainerSpec,
    ContainerStatus,
    ContainerUsage,
    HostLoad,
    PruneReport,
    PruneRequest,
)
from ghspot.domain.ports.forge import ForgeRunner, JitRegistration


class FakeClock:
    """A clock that only moves when a test says so."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **offset: float) -> datetime:
        self._now += timedelta(**offset)
        return self._now


class SequentialIds:
    def __init__(self, prefix: str = "runner") -> None:
        self._counter = itertools.count(1)
        self._prefix = prefix

    def new_runner_id(self) -> RunnerId:
        return RunnerId(f"{self._prefix}{next(self._counter):04d}")


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, events: Sequence[DomainEvent]) -> None:
        self.events.extend(events)

    async def append(self, events: Sequence[DomainEvent]) -> None:
        self.events.extend(events)

    async def recent(self, limit: int = 100) -> Sequence[DomainEvent]:
        return self.events[-limit:]

    async def since(self, moment: datetime | None = None) -> Sequence[DomainEvent]:
        if moment is None:
            return list(self.events)
        return [event for event in self.events if event.occurred_at >= moment]

    def of_type(self, kind: type[DomainEvent]) -> list[DomainEvent]:
        return [event for event in self.events if isinstance(event, kind)]


class InMemoryRunnerRepository:
    def __init__(self) -> None:
        self.saved: dict[RunnerId, Runner] = {}

    async def save(self, runner: Runner) -> None:
        self.saved[runner.id] = runner

    async def get(self, runner_id: RunnerId) -> Runner | None:
        return self.saved.get(runner_id)

    async def list_active(self) -> Sequence[Runner]:
        return [runner for runner in self.saved.values() if not runner.is_terminal]

    async def list_all(self) -> Sequence[Runner]:
        return list(self.saved.values())

    async def list_for_pool(self, pool: str, *, include_terminal: bool = False) -> Sequence[Runner]:
        return [
            runner
            for runner in self.saved.values()
            if runner.pool == pool and (include_terminal or not runner.is_terminal)
        ]

    async def prune(self, keep_last: int = 500) -> int:
        terminal = sorted(
            (runner for runner in self.saved.values() if runner.is_terminal),
            key=lambda runner: runner.state_changed_at or runner.created_at,
            reverse=True,
        )
        for runner in terminal[keep_last:]:
            del self.saved[runner.id]
        return len(terminal[keep_last:])

    async def delete(self, runner_id: RunnerId) -> None:
        self.saved.pop(runner_id, None)


@dataclass
class FakeForge:
    """A GitHub stand-in that remembers what it was told.

    ``fail_on`` makes any method raise, which is how the crash-recovery tests put the daemon
    down at a chosen instant.
    """

    runners: dict[int, ForgeRunner] = field(default_factory=dict)
    queued: dict[RepositoryTarget, list[QueuedJob]] = field(default_factory=dict)
    fail_on: set[str] = field(default_factory=set)
    unreachable: set[GitHubTarget] = field(default_factory=set)
    """Targets that answer with an error — a deleted repo, or a token missing a scope."""

    organization_repositories: dict[OrganizationTarget, list[RepositoryTarget]] = field(
        default_factory=dict
    )
    """What `list_organization_repositories` answers, for `discover_repositories` pools."""

    deleted: list[int] = field(default_factory=list)
    minted: list[str] = field(default_factory=list)
    minted_runner_groups: list[str | None] = field(default_factory=list)
    """The `runner_group` passed to every `create_jit_registration` call, in order."""

    job_output: dict[int, str] = field(default_factory=dict)

    job_by_runner_name: dict[str, int] = field(default_factory=dict)
    """What `find_job_for_runner` answers, keyed by runner name."""

    searched_for: list[str] = field(default_factory=list)
    """Every name searched for, so a test can prove the answer was remembered not re-asked."""
    """What `job_logs()` returns, keyed by job id. Empty means no job has finished."""

    _next_id: itertools.count[int] = field(default_factory=lambda: itertools.count(100))

    def _guard(self, method: str, target: GitHubTarget | None = None) -> None:
        if method in self.fail_on:
            raise GhSpotError(f"fake forge failure in {method}")
        if target is not None and target in self.unreachable:
            raise GhSpotError(f"{target} is not reachable")

    async def create_jit_registration(
        self,
        target: GitHubTarget,
        name: str,
        labels: LabelSet,
        work_folder: str = "_work",
        runner_group: str | None = None,
    ) -> JitRegistration:
        self._guard("create_jit_registration")
        github_id = next(self._next_id)
        self.runners[github_id] = ForgeRunner(
            id=github_id, name=name, status="offline", busy=False, labels=labels
        )
        self.minted.append(name)
        self.minted_runner_groups.append(runner_group)
        return JitRegistration(
            github_runner_id=github_id, name=name, encoded_config=f"jit-{github_id}"
        )

    async def list_runners(self, target: GitHubTarget) -> Sequence[ForgeRunner]:
        self._guard("list_runners", target)
        return list(self.runners.values())

    async def delete_runner(self, target: GitHubTarget, github_runner_id: int) -> None:
        self._guard("delete_runner")
        self.runners.pop(github_runner_id, None)
        self.deleted.append(github_runner_id)

    async def list_queued_jobs(self, repository: RepositoryTarget) -> Sequence[QueuedJob]:
        self._guard("list_queued_jobs", repository)
        return list(self.queued.get(repository, []))

    async def list_organization_repositories(
        self, organization: OrganizationTarget
    ) -> Sequence[RepositoryTarget]:
        self._guard("list_organization_repositories", organization)
        return list(self.organization_repositories.get(organization, []))

    async def find_job_for_runner(
        self, repository: RepositoryTarget, runner_name: str, limit: int = 30
    ) -> int | None:
        """Whatever a test put in ``job_by_runner_name``. Absent means the search came back
        empty, which is the ordinary answer for a runner that never took a job."""
        self._guard("find_job_for_runner")
        self.searched_for.append(runner_name)
        return self.job_by_runner_name.get(runner_name)

    async def job_logs(
        self, repository: RepositoryTarget, job_id: int, tail: int = 500
    ) -> str | None:
        """Whatever a test put in ``job_output``. Absent means the job has not finished, the
        state a running job is actually in."""
        self._guard("job_logs")
        return self.job_output.get(job_id)

    async def rate_limit_reset_at(self) -> datetime | None:
        return None

    async def aclose(self) -> None:
        return None

    # -- helpers a test uses to simulate GitHub's side --------------------------------

    def bring_online(self, github_runner_id: int, *, busy: bool = False) -> None:
        listed = self.runners[github_runner_id]
        self.runners[github_runner_id] = replace(listed, status="online", busy=busy)

    def deregister(self, github_runner_id: int) -> None:
        """What a just-in-time runner does to itself the moment its job ends."""
        self.runners.pop(github_runner_id, None)


@dataclass
class FakeBackend:
    """A Docker stand-in holding containers in a dict."""

    containers: dict[str, ContainerStatus] = field(default_factory=dict)
    fail_on: set[str] = field(default_factory=set)
    created: list[ContainerSpec] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    killed: list[str] = field(default_factory=list)
    images: set[str] = field(default_factory=lambda: {"ghspot/runner:test"})
    pruned: list[PruneRequest] = field(default_factory=list)
    load: HostLoad = field(default_factory=HostLoad)
    """What `host_load()` reports."""

    samples: dict[str, ContainerUsage] = field(default_factory=dict)
    """What `usage()` reports, keyed by container id."""

    logs_by_container: dict[str, str] = field(default_factory=dict)
    """What `logs()` returns, keyed by container id, for tests that care what was said."""

    now: datetime = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    _next_id: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def _guard(self, method: str) -> None:
        if method in self.fail_on:
            raise GhSpotError(f"fake backend failure in {method}")

    async def create(self, spec: ContainerSpec) -> str:
        self._guard("create")
        container_id = f"c{next(self._next_id):04d}"
        self.created.append(spec)
        self.containers[container_id] = ContainerStatus(
            id=container_id,
            name=spec.name,
            state="running",
            labels=dict(spec.labels),
            started_at=self.now,
        )
        return container_id

    async def stop(self, container_id: str, timeout_seconds: int = 30) -> None:
        self._guard("stop")
        existing = self.containers.get(container_id)
        if existing is not None:
            self.containers[container_id] = replace(existing, state="exited", exit_code=0)

    async def kill(self, container_id: str) -> None:
        self._guard("kill")
        self.killed.append(container_id)
        existing = self.containers.get(container_id)
        if existing is not None:
            self.containers[container_id] = replace(existing, state="exited", exit_code=137)

    async def remove(self, container_id: str) -> None:
        self._guard("remove")
        self.removed.append(container_id)
        self.containers.pop(container_id, None)

    async def inspect(self, container_id: str) -> ContainerStatus | None:
        self._guard("inspect")
        return self.containers.get(container_id)

    async def list_owned(self, label_selector: Mapping[str, str]) -> Sequence[ContainerStatus]:
        self._guard("list_owned")
        return [
            status
            for status in self.containers.values()
            if all(status.labels.get(key) == value for key, value in label_selector.items())
        ]

    async def host_load(self) -> HostLoad:
        """Whatever a test set. The default reads as an unmeasurable host, which is the
        state that must never block a launch."""
        return self.load

    async def usage(self, container_ids: Sequence[str]) -> Mapping[str, ContainerUsage]:
        """Whatever a test put in ``samples``, for the ids that are still running.

        Absent ids are simply missing, which is what the real backend does when a container
        went away between the listing and the sample.
        """
        return {
            container_id: self.samples[container_id]
            for container_id in container_ids
            if container_id in self.samples
        }

    async def logs(self, container_id: str, tail: int = 200) -> str:
        self._guard("logs")
        # Removed containers answer with nothing, the way the real one does — that is the
        # whole condition the archive exists to survive.
        if container_id in self.removed:
            return ""
        if container_id in self.logs_by_container:
            return self.logs_by_container[container_id]
        return f"logs for {container_id}"

    async def image_exists(self, image: str) -> bool:
        return image in self.images

    async def ping(self) -> bool:
        self._guard("ping")
        return True

    async def prune(self, request: PruneRequest) -> PruneReport:
        self._guard("prune")
        self.pruned.append(request)
        return PruneReport(containers=1, images=2, volumes=1, reclaimed_bytes=1_000_000)

    # -- helpers a test uses to simulate Docker's side --------------------------------

    def exit_container(self, container_id: str, exit_code: int = 0) -> None:
        existing = self.containers[container_id]
        self.containers[container_id] = replace(
            existing, state="exited", exit_code=exit_code, finished_at=self.now
        )

    def vanish(self, container_id: str) -> None:
        """Someone ran `docker rm -f` behind the daemon's back."""
        self.containers.pop(container_id, None)


class InMemoryRunnerLogs:
    """A :class:`~ghspot.domain.ports.repository.RunnerLogArchive` in a dict.

    No foreign key, so unlike the SQLite one it will happily keep a log for a runner that was
    never saved — which is what a test wants and what production must not do.
    """

    def __init__(self) -> None:
        self.kept: dict[str, str] = {}

    async def store(self, runner_id: str, lines: str) -> None:
        self.kept[str(runner_id)] = lines

    async def fetch(self, runner_id: str) -> str | None:
        return self.kept.get(str(runner_id))


class InMemoryQueueSnapshots:
    """The queue view the daemon leaves for the read side, without the file.

    Keeps every snapshot it is given rather than only the last one, so a test can assert on
    what a particular tick concluded instead of only on the state it ended in.
    """

    def __init__(self) -> None:
        self.recorded: list[QueueSnapshot] = []

    async def record(self, snapshot: QueueSnapshot) -> None:
        self.recorded.append(snapshot)

    async def latest(self) -> QueueSnapshot | None:
        return self.recorded[-1] if self.recorded else None
