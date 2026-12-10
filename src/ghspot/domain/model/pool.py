"""Runner pools: the declared shape of a fleet, and the live fleet itself."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum

from ghspot.domain.errors import InvalidPoolSpecError, PoolAtCapacityError
from ghspot.domain.model.job import QueuedJob
from ghspot.domain.model.labels import LabelSet
from ghspot.domain.model.runner import Runner, RunnerId, RunnerState
from ghspot.domain.model.target import GitHubTarget, RepositoryTarget

_POOL_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")


class ProcessManager(StrEnum):
    """How many runners to keep, and when.

    "Keep four warm", "keep a band warm" and "start one only when there is work" are three
    different intentions, and a pool that spells out which it means is a pool whose behaviour
    you can predict from its configuration.
    """

    STATIC = "static"
    """Exactly `max_runners`, always up. Nothing is reaped for being idle. The fastest possible
    first job, paid for continuously."""

    DYNAMIC = "dynamic"
    """Keep between `min_idle` and `max_idle` warm, growing to cover the queue and shrinking
    when it empties. The default, and what the daemon has always done."""

    ONDEMAND = "ondemand"
    """Nothing warm. A runner starts when a job is queued and goes away after `idle_timeout`.
    Cheapest, and every job pays container boot time."""


@dataclass(frozen=True, slots=True)
class PoolSpec:
    """What the operator asked for: one pool's desired shape.

    This is configuration turned into a value object, so a malformed ``config.toml`` fails
    at load time with a domain error rather than halfway through a reconciliation tick.
    """

    name: str
    target: GitHubTarget
    labels: LabelSet
    pm: ProcessManager = ProcessManager.DYNAMIC
    """How runners are kept.

    The three shapes an operator actually wants, named rather than assembled by hand out of
    `min_idle` and `idle_timeout` — where the same intent could be written three ways and
    two of them would be subtly wrong."""

    min_idle: int = 0
    max_idle: int | None = None
    """Warm runners above this are reaped without waiting for `idle_timeout` — an upper bound
    on the warm band. ``None`` means only the timeout bounds them, which is what the
    daemon did before this existed — a burst could leave the whole pool warm for the full
    timeout."""

    max_runners: int = 2
    idle_timeout: timedelta = timedelta(minutes=10)
    max_job_duration: timedelta = timedelta(hours=2)
    priority: int = 1
    """This pool's **share** of scarce host capacity, relative to the others.

    A weight, not a rank: a pool at 10 gets twice as many of the contested slots as one at 5,
    not all of them. Slots are interleaved rather than handed out in blocks, so the lighter
    pool starts runners throughout instead of waiting for the heavier one to be satisfied —
    on a fleet that is always busy, "wait your turn" and "never" would otherwise be the same
    thing.

    Only consulted when the host cannot satisfy every pool at once; with capacity to spare it
    changes nothing. A pool that stops wanting runners drops out and its share is
    redistributed, so this describes how contention is settled, not a fixed quota."""

    max_launch_per_tick: int = 2
    """Ceiling on how many runners may be started in a single tick, to avoid a thundering herd
    when a large matrix lands all at once."""

    requires_labels: LabelSet | None = None
    """Labels a job must ask for *by name* before this pool will serve it.

    Label matching is a subset rule, so a pool carrying extra labels serves jobs that never
    mentioned them: a pool labelled ``self-hosted, linux, x64, gpu`` will happily take a job
    asking only for ``self-hosted, linux, x64``. For an ordinary pool that is the point. For
    a scarce or expensive one — a GPU, a machine with a licence attached — it means the thing
    you were protecting gets spent on work that never wanted it.

    Naming a label here inverts the rule for that label: the job must have asked."""

    repositories: tuple[RepositoryTarget, ...] = ()
    """Organization pools only: the repositories whose queues this pool watches.

    GitHub has no organization-scoped "queued jobs" endpoint — that demand signal is
    inherently per-repository regardless of what a runner is registered against. Mutually
    exclusive with ``discover_repositories``: an organization pool sets exactly one of them,
    naming its cost either explicitly (this list) or by polling for it every tick."""

    discover_repositories: bool = False
    """Organization pools only: poll ``GET /orgs/{org}/repos`` each tick and watch every
    repository found, instead of a fixed ``repositories`` list.

    Zero-config coverage of the whole organization, at a cost that scales with its size — an
    explicit ``repositories`` list is bounded and predictable; this is not."""

    runner_group: str | None = None
    """Organization pools only: the runner group new registrations join, by name or numeric
    id. Unset uses the organization's Default group (id 1) — the same group a repository
    pool's runners always land in, since only an organization plan has more than one."""

    def __post_init__(self) -> None:
        if not _POOL_NAME.match(self.name):
            raise InvalidPoolSpecError(
                f"pool name {self.name!r} must be lowercase alphanumeric with hyphens, "
                "1 to 32 characters"
            )
        if self.min_idle < 0:
            raise InvalidPoolSpecError(f"pool {self.name!r}: min_idle cannot be negative")
        if self.max_runners < 1:
            raise InvalidPoolSpecError(f"pool {self.name!r}: max_runners must be at least 1")
        if self.min_idle > self.max_runners:
            raise InvalidPoolSpecError(
                f"pool {self.name!r}: min_idle ({self.min_idle}) exceeds "
                f"max_runners ({self.max_runners})"
            )
        if self.idle_timeout <= timedelta(0):
            raise InvalidPoolSpecError(f"pool {self.name!r}: idle_timeout must be positive")
        if self.max_job_duration <= timedelta(0):
            raise InvalidPoolSpecError(f"pool {self.name!r}: max_job_duration must be positive")
        if self.max_launch_per_tick < 1:
            raise InvalidPoolSpecError(
                f"pool {self.name!r}: max_launch_per_tick must be at least 1"
            )
        # A required label the pool does not carry can never match, so the pool would sit
        # idle while its jobs queued — a configuration mistake worth catching at load.
        if self.requires_labels is not None and not self.labels.satisfies(self.requires_labels):
            missing = [label for label in self.requires_labels if label not in self.labels]
            raise InvalidPoolSpecError(
                f"pool {self.name!r}: requires_labels names {missing}, which this pool does "
                "not carry, so it could never serve anything"
            )

        if isinstance(self.target, RepositoryTarget):
            org_only = [
                key
                for key, value in (
                    ("repositories", self.repositories),
                    ("discover_repositories", self.discover_repositories),
                    ("runner_group", self.runner_group),
                )
                if value
            ]
            if org_only:
                raise InvalidPoolSpecError(
                    f"pool {self.name!r}: {', '.join(org_only)} does nothing for a repository "
                    "pool — it only applies when 'organization' is set"
                )
        else:
            if bool(self.repositories) == bool(self.discover_repositories):
                raise InvalidPoolSpecError(
                    f"pool {self.name!r}: an organization pool needs exactly one of "
                    "'repositories' (an explicit list to watch) or 'discover_repositories = "
                    "true' (poll the organization for every repository it has), because "
                    "GitHub has no organization-scoped queued-jobs endpoint"
                )
            org_name = self.target.name.casefold()
            foreign = [repo for repo in self.repositories if repo.owner.casefold() != org_name]
            if foreign:
                raise InvalidPoolSpecError(
                    f"pool {self.name!r}: repositories {[str(repo) for repo in foreign]} do "
                    f"not belong to organization {self.target.name!r}"
                )

    def can_serve(self, job: QueuedJob) -> bool:
        """Whether a job belongs to this pool.

        Same repository (or, for an organization pool, the same organization), labels this
        pool carries, and — if the pool demands any — labels the job asked for explicitly.
        """
        if isinstance(self.target, RepositoryTarget):
            if job.repository != self.target:
                return False
        elif job.repository.owner.casefold() != self.target.name.casefold():
            return False
        if not self.labels.satisfies(job.labels):
            return False
        if self.requires_labels is None:
            return True
        return job.labels.satisfies(self.requires_labels)


@dataclass(slots=True)
class RunnerPool:
    """A pool's declared shape together with the runners currently in it.

    Assembled fresh each tick from what Docker and GitHub actually report, so it is a view of
    reality rather than a cache of it.
    """

    spec: PoolSpec
    _runners: dict[RunnerId, Runner] = field(default_factory=dict)

    @classmethod
    def of(cls, spec: PoolSpec, runners: Iterable[Runner] = ()) -> RunnerPool:
        pool = cls(spec=spec)
        for runner in runners:
            pool.admit(runner)
        return pool

    @property
    def name(self) -> str:
        return self.spec.name

    def admit(self, runner: Runner) -> None:
        """Add a runner to the pool, refusing to exceed the ceiling."""
        if runner.id in self._runners:
            self._runners[runner.id] = runner
            return
        if runner.is_active and self.active_count >= self.spec.max_runners:
            raise PoolAtCapacityError(self.spec.name, self.spec.max_runners)
        self._runners[runner.id] = runner

    def include(self, runner: Runner) -> None:
        """Add a runner that already exists, whether or not the pool has room for it.

        `admit` guards a decision; this records a fact. Rebuilding a pool from what Docker and
        GitHub report can find more runners than `max_runners` allows — after a reload lowered
        it, or a restart with a smaller value — and refusing to count them does not make them
        go away. It only stops the loop that would retire them. The plan sees the surplus as
        zero headroom and reaps idle runners above the ceiling.
        """
        self._runners[runner.id] = runner

    def discard(self, runner_id: RunnerId) -> None:
        """Forget a runner, whether or not it was known."""
        self._runners.pop(runner_id, None)

    def get(self, runner_id: RunnerId) -> Runner | None:
        return self._runners.get(runner_id)

    def __iter__(self) -> Iterator[Runner]:
        return iter(self._runners.values())

    def __len__(self) -> int:
        return len(self._runners)

    # -- counts the scaling policy reads -------------------------------------------

    def in_state(self, *states: RunnerState) -> list[Runner]:
        wanted = frozenset(states)
        return [runner for runner in self._runners.values() if runner.state in wanted]

    @property
    def active(self) -> list[Runner]:
        """Runners still occupying a slot."""
        return [runner for runner in self._runners.values() if runner.is_active]

    @property
    def available(self) -> list[Runner]:
        """Runners that can take a queued job now or very shortly."""
        return [runner for runner in self._runners.values() if runner.is_available]

    @property
    def active_count(self) -> int:
        return len(self.active)

    @property
    def available_count(self) -> int:
        return len(self.available)

    @property
    def headroom(self) -> int:
        """How many more runners the pool may start before hitting its ceiling."""
        return max(0, self.spec.max_runners - self.active_count)
