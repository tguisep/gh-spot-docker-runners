"""The control loop.

One pass observes what actually exists — containers in Docker, runners on GitHub, records in
the store — reconstructs the fleet from that, and moves it toward what was declared. It is the
whole design in one method: nothing is remembered that cannot be re-derived, so a crash costs
at most one tick.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ghspot.application import bookkeeping
from ghspot.application.commands.housekeeping import parse_size
from ghspot.application.commands.provision import ProvisionRunner, RunnerTemplate
from ghspot.application.commands.retire import RetireRunner
from ghspot.application.dto import TickReport
from ghspot.domain.errors import GhSpotError
from ghspot.domain.model.job import QueuedJob
from ghspot.domain.model.pool import PoolSpec, RunnerPool
from ghspot.domain.model.runner import Runner, RunnerId, RunnerState, owner_prefix
from ghspot.domain.model.target import GitHubTarget, OrganizationTarget, RepositoryTarget
from ghspot.domain.policy.admission import (
    Admission,
    CapacityLimits,
    LaunchRequest,
    admit,
)
from ghspot.domain.policy.queue import PoolStanding, explain_queue
from ghspot.domain.policy.scaling import BOOT_TIMEOUT, ScalePlan, plan_scaling
from ghspot.domain.ports.backend import ContainerStatus, HostLoad, RunnerBackend
from ghspot.domain.ports.forge import ForgeClient, ForgeRunner
from ghspot.domain.ports.repository import QueueSnapshots, RunnerRepository
from ghspot.domain.ports.system import Clock, EventPublisher

#: How long a runner may sit registered-but-containerless before it is treated as the debris
#: of a crash. Generous enough to never race a slow container start.
REGISTRATION_GRACE = timedelta(minutes=5)

#: How long one pool's share of a tick may run before the tick gives up on it and moves on to
#: the next pool. Every Docker and GitHub call under it has a timeout of its own; this is the
#: backstop for when they add up, so one stuck pool cannot hold up the others. The daemon adds
#: its `stop_timeout`, which a pool's retirements may each spend waiting for a runner to exit.
POOL_DEADLINE = timedelta(minutes=2)

#: Runner names this daemon mints all start here, so a foreign runner in the same repository
#: is never mistaken for our orphan and deleted.
NAME_PREFIX = "ghspot-"


def _memory_bytes(memory: str | None) -> int | None:
    """A pool's reserved memory, in bytes, for the capacity arithmetic.

    An unparseable value is treated as no reservation rather than raised on: the daemon
    already validated this at load time, and a ceiling is not worth failing a tick over.
    """
    if not memory:
        return None
    try:
        return parse_size(memory)
    except ValueError:
        return None


def _known_watch_list(
    spec: PoolSpec,
    repositories_by_org: Mapping[OrganizationTarget, Sequence[RepositoryTarget]],
) -> Sequence[RepositoryTarget]:
    """What this pool watches, without asking the forge again.

    Used only to decide whether a failed tick left a pool's queue completely unread. A
    repository pool always knows its one target; an organization pool with an explicit list
    knows it outright; a discovering one knows only what an *earlier*, successful resolution
    already cached — which is the honest answer when discovery itself is what just failed.
    """
    if isinstance(spec.target, RepositoryTarget):
        return (spec.target,)
    if spec.repositories:
        return spec.repositories
    return repositories_by_org.get(spec.target, ())


@dataclass(frozen=True, slots=True)
class PoolConfiguration:
    """One pool as configured: the declared shape plus how to build its containers."""

    spec: PoolSpec
    template: RunnerTemplate
    credential: str = "default"
    """Which configured GitHub credential this pool's forge calls go through — the name of a
    `[github]` or `[[github.credentials]]` entry."""


@dataclass(frozen=True, slots=True)
class CredentialGroup:
    """Everything built from one GitHub credential: its client and the machinery that acts
    through it.

    Every pool names one of these by `PoolConfiguration.credential`. There is still exactly
    one `ReconciliationService` and one tick — this is what lets a pool on one credential and
    a pool on another still compete for the same host capacity ceiling in the same admission
    pass, rather than each silently getting its own `max_containers`.
    """

    forge: ForgeClient
    provision: ProvisionRunner
    retire: RetireRunner


@dataclass(frozen=True, slots=True)
class _Listing:
    """One target's runner list as the forge reported it this tick, and how it was read."""

    group: CredentialGroup
    target: GitHubTarget
    runners: Mapping[int, ForgeRunner]


class ReconciliationService:
    def __init__(
        self,
        pools: Sequence[PoolConfiguration],
        credentials: Mapping[str, CredentialGroup],
        backend: RunnerBackend,
        runners: RunnerRepository,
        clock: Clock,
        events: EventPublisher,
        capacity: CapacityLimits | None = None,
        host: str = "",
        queue: QueueSnapshots | None = None,
        pool_deadline: timedelta = POOL_DEADLINE,
    ) -> None:
        self._pools = list(pools)
        self._pool_deadline = pool_deadline.total_seconds()
        self._host = host
        self._credentials = dict(credentials)
        self._backend = backend
        self._runners = runners
        self._clock = clock
        self._events = events
        self._capacity = capacity or CapacityLimits()
        self._queue = queue

    def replace_pools(
        self, pools: Sequence[PoolConfiguration], capacity: CapacityLimits | None = None
    ) -> None:
        """Swap in a freshly read configuration, between ticks.

        Only what a tick re-derives anyway. Runners are untouched: a pool removed here stops
        being reconciled, and the runners it left behind are adopted or reaped by the next
        tick from their own container labels — the same path a restart takes.

        A pool naming a credential this service was not built with is refused: reload swaps
        pools and capacity without a restart, but a *new* credential needs one, the same
        boundary an App's own `app_id` or private key already have.
        """
        missing = {pool.credential for pool in pools} - set(self._credentials)
        if missing:
            raise GhSpotError(
                f"reload refused: {', '.join(sorted(missing))} is not a credential this "
                "daemon was started with — new credentials need a restart"
            )
        self._pools = list(pools)
        self._capacity = capacity or CapacityLimits()

    def _group(self, configuration: PoolConfiguration) -> CredentialGroup:
        return self._credentials[configuration.credential]

    async def tick(self) -> TickReport:
        """One reconciliation pass over every configured pool.

        Failures are collected rather than raised: one unreachable repository must not stop
        the other pools from being reconciled.
        """
        started = self._clock.now()
        launched = retired = terminated = repaired = 0
        queued_total = 0
        errors: list[str] = []
        notes: list[str] = []

        # Observed first, and fatal to the tick if it fails.
        #
        # Everything below decides what to retire by comparing runners against the containers
        # backing them. If that list is wrong — and a failed query yields an empty one — then
        # every runner looks abandoned, and the loop tears down the whole fleet mid-job. The
        # jobs then hang with no logs, because their runners were deleted from under them.
        #
        # A tick that cannot see is a tick that must not act.
        try:
            containers = await self._owned_containers()
        except GhSpotError as error:
            # Reported rather than logged here: the daemon logs a report's errors, and the
            # application layer has no business knowing how logging works.
            return TickReport(
                started_at=started,
                duration_seconds=(self._clock.now() - started).total_seconds(),
                errors=[f"container backend unreachable, doing nothing this tick: {error}"],
            )

        demand_by_repository: dict[RepositoryTarget, Sequence[QueuedJob]] = {}
        repositories_by_org: dict[OrganizationTarget, Sequence[RepositoryTarget]] = {}
        listings: dict[tuple[str, GitHubTarget], _Listing] = {}
        tracked: set[int] = set()
        unreadable: list[str] = []

        # Every pool is planned before anything acts, because how many runners the host can
        # take is a question about all of them at once. Retiring and terminating happen here
        # too: they release capacity, so doing them first is what lets a full host recover.
        planned: list[tuple[PoolConfiguration, RunnerPool, ScalePlan]] = []

        for configuration in self._pools:
            spec = configuration.spec
            deadline = asyncio.timeout(self._pool_deadline)
            try:
                async with deadline:
                    demand = await self._demand_for(
                        configuration, demand_by_repository, repositories_by_org
                    )
                    pool, repairs = await self._observe(
                        configuration, containers, listings, tracked
                    )
                    repaired += repairs

                    servable = [job for job in demand if spec.can_serve(job)]
                    queued_total += len(servable)

                    plan = plan_scaling(pool, demand, self._clock.now())
                    notes.extend(f"[{spec.name}] {reason}" for reason in plan.reasons)

                    count, failures = await self._retire_all(
                        configuration, pool, plan.terminate, "job overran", force=True
                    )
                    terminated += count
                    errors.extend(f"[{spec.name}] {failure}" for failure in failures)

                    for runner_id in plan.stalled:
                        stalled = await self._fail_stalled(configuration, pool, runner_id)
                        if stalled is not None:
                            terminated += 1
                            errors.append(f"[{spec.name}] {stalled}")

                    count, failures = await self._retire_all(
                        configuration, pool, plan.retire, "idle timeout", force=False
                    )
                    retired += count
                    errors.extend(f"[{spec.name}] {failure}" for failure in failures)

                planned.append((configuration, pool, plan))

            except (GhSpotError, TimeoutError) as error:
                errors.append(f"[{spec.name}] {self._failure(error, deadline)}")
                # Whether *anything* this pool watches was actually read this tick. A pool
                # whose repositories were all already cached by an earlier pool has no gap —
                # only a pool that found nothing readable does.
                watched = _known_watch_list(spec, repositories_by_org)
                if not any(repo in demand_by_repository for repo in watched):
                    # The queue was never read, so anything waiting in it is invisible to this
                    # tick. Said out loud in the snapshot, because an empty queue view and an
                    # unread one look identical to whoever reads it.
                    unreadable.append(str(spec.target))

        # After every pool, not inside each one: a target can be watched by several pools, and
        # its runner list holds all of their runners. Only the whole host knows which are ours.
        repaired += await self._delete_stray_registrations(listings, tracked)

        admission, load = await self._admit(planned)
        notes.extend(admission.reasons)

        for configuration, _pool, _plan in planned:
            spec = configuration.spec
            allowed = admission.for_pool(spec.name)
            if allowed == 0:
                continue
            deadline = asyncio.timeout(self._pool_deadline)
            try:
                async with deadline:
                    started_now, failures = await self._launch(configuration, allowed)
                launched += started_now
                errors.extend(f"[{spec.name}] {failure}" for failure in failures)
            except (GhSpotError, TimeoutError) as error:
                errors.append(f"[{spec.name}] {self._failure(error, deadline)}")

        await self._record_queue(planned, demand_by_repository, admission, load, notes, unreadable)

        return TickReport(
            started_at=started,
            duration_seconds=(self._clock.now() - started).total_seconds(),
            launched=launched,
            retired=retired,
            terminated=terminated,
            repaired=repaired,
            queued_jobs=queued_total,
            errors=errors,
            notes=notes,
        )

    async def _admit(
        self, planned: Sequence[tuple[PoolConfiguration, RunnerPool, ScalePlan]]
    ) -> tuple[Admission, HostLoad]:
        """How much of what the pools want the host will take this tick, and what it looked like.

        The load probe is asked for only when something wants to start and a limit is
        configured — it is a call to the Engine and a read of /proc, and a fleet with no
        limits should not pay for either. A probe that fails degrades to an unmeasured host,
        which the policy treats as "no reason to hold back".

        The reading is returned alongside the decision because the queue view reports it: an
        operator told a launch was deferred needs the number that deferred it, and taking a
        second sample to show them would be a different machine a moment later.
        """
        requests = [
            LaunchRequest(
                pool=configuration.spec.name,
                wanted=plan.launch,
                priority=configuration.spec.priority,
                cpus=configuration.template.cpus,
                memory_bytes=_memory_bytes(configuration.template.memory),
                committed=pool.active_count,
            )
            for configuration, pool, plan in planned
        ]

        if not any(request.wanted for request in requests):
            return Admission(granted={request.pool: 0 for request in requests}), HostLoad()

        load = HostLoad()
        if self._capacity.has_backpressure:
            try:
                load = await self._backend.host_load()
            except GhSpotError:
                # Unmeasured, not blocked. A probe that cannot see the host must not be able
                # to stop the fleet.
                load = HostLoad()

        return admit(requests, load, self._capacity), load

    async def _record_queue(
        self,
        planned: Sequence[tuple[PoolConfiguration, RunnerPool, ScalePlan]],
        demand: Mapping[RepositoryTarget, Sequence[QueuedJob]],
        admission: Admission,
        load: HostLoad,
        notes: Sequence[str],
        unreadable: Sequence[str],
    ) -> None:
        """Leave behind why every queued job is still queued.

        Last in the tick, and after the launches, so the snapshot describes the fleet the
        reader will actually find rather than the one that existed before it acted.

        Everything here was computed above; nothing is asked of Docker or the forge again.
        A pool that raised is absent from `planned` and so absent from the snapshot — its
        repository is named in `unreadable` instead, which is the honest answer.
        """
        if self._queue is None:
            return

        standings = [
            PoolStanding(
                spec=configuration.spec,
                available=pool.available_count,
                active=pool.active_count,
                wanted=plan.launch,
            )
            for configuration, pool, plan in planned
        ]
        snapshot = explain_queue(
            standings,
            demand,
            admission,
            load,
            self._capacity,
            self._clock.now(),
            notes=notes,
            unreadable=unreadable,
        )
        await self._queue.record(snapshot)

    # -- observation ----------------------------------------------------------------

    async def _observe(
        self,
        configuration: PoolConfiguration,
        containers: Mapping[RunnerId, ContainerStatus],
        listings: dict[tuple[str, GitHubTarget], _Listing],
        tracked: set[int],
    ) -> tuple[RunnerPool, int]:
        """Rebuild one pool from reality, repairing drift as it is found.

        Returns the reconstructed pool and how many divergences were corrected. The forge's
        runner list is read once per credential and target and kept in ``listings``, which is
        what the stray sweep works from once every pool has been observed. The GitHub ids of
        the records seen here go into ``tracked``, so a runner this tick retires is not then
        swept as a stray it no longer has a record for.
        """
        spec = configuration.spec
        group = self._group(configuration)
        now = self._clock.now()
        repaired = 0

        records = {
            runner.id: runner
            for runner in await self._runners.list_for_pool(spec.name)
            if not runner.is_terminal
        }
        key = (configuration.credential, spec.target)
        if key not in listings:
            listed_runners = await group.forge.list_runners(spec.target)
            listings[key] = _Listing(
                group=group,
                target=spec.target,
                runners={runner.id: runner for runner in listed_runners},
            )
        forge_runners = listings[key].runners
        pool_containers = {
            runner_id: status
            for runner_id, status in containers.items()
            if bookkeeping.pool_from(status.labels) == spec.name
        }

        # A container we own with no record behind it: the store was lost or rolled back.
        # Adopting it is what makes the database a projection rather than the truth.
        for runner_id, status in pool_containers.items():
            if runner_id not in records:
                adopted = self._adopt(spec, runner_id, status, now)
                await self._runners.save(adopted)
                records[runner_id] = adopted
                repaired += 1

        tracked.update(
            runner.github_runner_id
            for runner in records.values()
            if runner.github_runner_id is not None
        )

        pool = RunnerPool(spec=spec)
        for runner in records.values():
            container = pool_containers.get(runner.id)
            listed = (
                forge_runners.get(runner.github_runner_id)
                if runner.github_runner_id is not None
                else None
            )
            if await self._settle(group, runner, container, listed, now):
                repaired += 1
            if not runner.is_terminal:
                pool.include(runner)

        return pool, repaired

    async def _settle(
        self,
        group: CredentialGroup,
        runner: Runner,
        status: ContainerStatus | None,
        listed: ForgeRunner | None,
        now: datetime,
    ) -> bool:
        """Move one record onto what was actually observed.

        Returns whether this counted as repairing drift, as opposed to routine progress.
        """
        # Registered, no container, and past the grace period: the daemon died in the window
        # between minting the config and starting the container. GitHub is holding a runner
        # that will never come online — exactly the stuck-Offline entry the shell script had
        # to be run by hand to clear.
        if runner.state is RunnerState.REGISTERED and status is None:
            if runner.time_in_state(now) > REGISTRATION_GRACE.total_seconds():
                await self._retire(group, runner, "registered but never started")
                return True
            return False

        if runner.state is RunnerState.PENDING:
            if runner.time_in_state(now) > REGISTRATION_GRACE.total_seconds():
                await self._retire(group, runner, "never registered")
                return True
            return False

        if status is None:
            # The container is gone. If GitHub has also dropped the runner, the job finished
            # normally; otherwise something removed the container behind our back.
            await self._retire(group, runner, "container gone" if listed else "job finished")
            return listed is not None

        if status.has_exited:
            await self._retire(group, runner, "container exited")
            return False

        # From here on the container is running. A record still REGISTERED means the daemon
        # died between starting it and writing that down: catch the record up first, or every
        # move below is refused and the pool stops reconciling until the runner leaves.
        caught_up = False
        if runner.state is RunnerState.REGISTERED:
            runner.attach_container(status.id, at=now)
            caught_up = True

        if listed is None:
            # Running container, but GitHub no longer lists the runner: a just-in-time runner
            # de-registers itself the moment its job ends, so this is the normal end of life
            # seen a moment before the process exits.
            await self._retire(group, runner, "de-registered by the forge")
            return False

        # What GitHub reports is a fact, so only the moves the state machine allows are taken
        # from it. A busy runner reported online and idle has just finished its job: a
        # just-in-time runner shows that for a few seconds before it de-registers. It stays
        # BUSY until it is gone; moving it back to IDLE is refused, and that refusal used to
        # abort the whole pool's tick.
        if listed.busy:
            if runner.state in {RunnerState.STARTING, RunnerState.IDLE}:
                runner.assign_job(None, at=now)
        elif listed.is_online and runner.state is RunnerState.STARTING:
            runner.mark_online(at=now)

        await self._runners.save(runner)
        await self._flush(runner)
        return caught_up

    async def _delete_stray_registrations(
        self, listings: Mapping[tuple[str, GitHubTarget], _Listing], tracked: set[int]
    ) -> int:
        """Delete runners GitHub lists that **this daemon** minted but no longer tracks.

        Scoped to this host's own prefix, and to offline runners, so a runner someone
        registered by hand — or one that is mid-job — is never touched.

        The host in the prefix is what makes this safe on a repository served by more than one
        machine. Matching only `ghspot-` meant every daemon saw every other daemon's runners as
        strays: A reaps B's registration, B re-registers, and the two fight for as long as both
        are up.

        What counts as tracked is every record this tick observed plus every active one in the
        store, across all pools on this host — not one pool's. Several
        pools can watch one target, and its runner list holds all of their runners. Checked
        against one pool's records, pool B saw pool A's runners as strays and deleted each one
        while it booted, which is exactly when a runner is offline. A's container then failed
        to connect, was replaced, and the replacement met the same end.

        A daemon with no host configured falls back to `ghspot-`, which is the old behaviour
        and the old hazard — but `[daemon].host` defaults to the system hostname, so reaching
        that requires setting it to something empty on purpose.
        """
        if not listings:
            return 0

        known = set(tracked)
        known.update(
            runner.github_runner_id
            for runner in await self._runners.list_active()
            if runner.github_runner_id is not None
        )
        mine = owner_prefix(self._host)
        swept: set[tuple[GitHubTarget, int]] = set()
        repaired = 0

        for listing in listings.values():
            for listed in listing.runners.values():
                if listed.id in known or not listed.name.startswith(mine):
                    continue
                if listed.is_online or listed.busy:
                    continue
                # Two credentials can list the same target; the registration goes once.
                if (listing.target, listed.id) in swept:
                    continue
                swept.add((listing.target, listed.id))
                try:
                    await listing.group.forge.delete_runner(listing.target, listed.id)
                    repaired += 1
                except GhSpotError:
                    pass

        return repaired

    def _adopt(
        self,
        spec: PoolSpec,
        runner_id: RunnerId,
        status: ContainerStatus,
        now: datetime,
    ) -> Runner:
        """Rebuild a record from what the container itself carries."""
        return Runner(
            id=runner_id,
            name=status.name,
            pool=spec.name,
            target=spec.target,
            labels=spec.labels,
            created_at=bookkeeping.created_at_from(status.labels) or now,
            state=RunnerState.IDLE if status.is_running else RunnerState.FAILED,
            state_changed_at=status.started_at or now,
            github_runner_id=bookkeeping.github_runner_id_from(status.labels),
            container_id=status.id,
        )

    # -- helpers --------------------------------------------------------------------

    async def _owned_containers(self) -> dict[RunnerId, ContainerStatus]:
        """Every container this daemon owns.

        Raises rather than returning nothing when Docker cannot be reached. An empty answer
        from a failed question is not evidence that there are no containers, and the caller
        cannot tell the two apart.
        """
        listed = await self._backend.list_owned(bookkeeping.OWNED_SELECTOR)

        found: dict[RunnerId, ContainerStatus] = {}
        for status in listed:
            runner_id = bookkeeping.runner_id_from(status.labels)
            if runner_id is not None:
                found[runner_id] = status
        return found

    async def _demand_for(
        self,
        configuration: PoolConfiguration,
        demand: dict[RepositoryTarget, Sequence[QueuedJob]],
        repositories_by_org: dict[OrganizationTarget, Sequence[RepositoryTarget]],
    ) -> Sequence[QueuedJob]:
        """Queued jobs across everything this pool watches.

        A repository-scoped pool watches just itself. An organization pool watches its
        `repositories` list, or — with `discover_repositories` — every repository
        `list_organization_repositories` currently reports for the org, resolved once per
        organization per tick the same way a repository's queue is fetched once however many
        pools share it.
        """
        group = self._group(configuration)
        watched = await self._resolve_watched(group, configuration.spec, repositories_by_org)

        combined: list[QueuedJob] = []
        seen: set[int] = set()
        for repository in watched:
            if repository not in demand:
                demand[repository] = await group.forge.list_queued_jobs(repository)
            for job in demand[repository]:
                if job.id not in seen:
                    seen.add(job.id)
                    combined.append(job)
        return combined

    async def _resolve_watched(
        self,
        group: CredentialGroup,
        spec: PoolSpec,
        repositories_by_org: dict[OrganizationTarget, Sequence[RepositoryTarget]],
    ) -> Sequence[RepositoryTarget]:
        if isinstance(spec.target, RepositoryTarget):
            return (spec.target,)
        if spec.repositories:
            return spec.repositories
        org = spec.target
        if org not in repositories_by_org:
            repositories_by_org[org] = await group.forge.list_organization_repositories(org)
        return repositories_by_org[org]

    async def _launch(self, configuration: PoolConfiguration, count: int) -> tuple[int, list[str]]:
        """Start ``count`` runners, together rather than one after another.

        Each one is a round trip to mint its configuration and another to create its
        container. In sequence that is the difference between a pool absorbing a burst and a
        pool trickling into it — and max_launch_per_tick already bounds how many there can
        be, so there is no separate limit to impose here.

        One failure does not stop the others: a partly-served burst beats an unserved one.
        Returns how many started, and one line per distinct failure for the tick's errors. A
        pool that cannot launch has to say why: a wrong runner group or a missing permission
        otherwise looks exactly like a pool with nothing to do.
        """
        if count <= 0:
            return 0, []

        provision = self._group(configuration).provision
        outcomes = await asyncio.gather(
            *(provision(configuration.spec, configuration.template) for _ in range(count)),
            return_exceptions=True,
        )
        failures = Counter(
            str(outcome) or type(outcome).__name__
            for outcome in outcomes
            if isinstance(outcome, BaseException)
        )
        started = count - sum(failures.values())
        return started, [
            f"launch failed{f' ({times}x)' if times > 1 else ''}: {message}"
            for message, times in failures.items()
        ]

    async def _fail_stalled(
        self, configuration: PoolConfiguration, pool: RunnerPool, runner_id: RunnerId
    ) -> str | None:
        """Record a runner that never came online as failed, then kill it.

        Failed first, so the event log and ``ghspot stats`` count it as a failure rather
        than an ordinary retirement. Retiring keeps the container's last log lines, which is
        where the reason it never connected is written. Returns the line for the tick's
        errors, or ``None`` if the runner was already gone.
        """
        runner = pool.get(runner_id)
        if runner is None:
            return None
        reason = f"not online after {int(BOOT_TIMEOUT.total_seconds())}s of booting"
        runner.fail(at=self._clock.now(), reason=reason)
        await self._retire_by_id(configuration, pool, runner_id, reason, force=True)
        return f"{runner.name} {reason}; its last log lines are kept: ghspot runner logs"

    def _failure(self, error: Exception, deadline: asyncio.Timeout) -> str:
        """What to report for a pool that failed. A ``TimeoutError`` that is not the pool's
        own deadline is a bug somewhere below, and is raised like any other."""
        if isinstance(error, TimeoutError):
            if not deadline.expired():
                raise error
            return (
                f"gave up after {self._pool_deadline:.0f}s; "
                "what was left of this pool's work waits for the next tick"
            )
        return str(error)

    async def _retire_all(
        self,
        configuration: PoolConfiguration,
        pool: RunnerPool,
        runner_ids: Sequence[RunnerId],
        reason: str,
        *,
        force: bool,
    ) -> tuple[int, list[str]]:
        """Retire several runners together: how many went, and why the others did not.

        A graceful stop waits up to ``stop_timeout`` for its runner to exit. In sequence, ten
        idle runners reaped at once would hold the tick for five minutes.
        """
        outcomes = await asyncio.gather(
            *(
                self._retire_by_id(configuration, pool, runner_id, reason, force=force)
                for runner_id in runner_ids
            ),
            return_exceptions=True,
        )
        failures: list[str] = []
        for outcome in outcomes:
            if isinstance(outcome, GhSpotError):
                failures.append(str(outcome))
            elif isinstance(outcome, BaseException):
                raise outcome
        return sum(1 for outcome in outcomes if outcome is True), failures

    async def _retire_by_id(
        self,
        configuration: PoolConfiguration,
        pool: RunnerPool,
        runner_id: RunnerId,
        reason: str,
        *,
        force: bool,
    ) -> bool:
        runner = pool.get(runner_id)
        if runner is None:
            return False
        await self._retire(self._group(configuration), runner, reason, force=force)
        pool.discard(runner_id)
        return True

    async def _retire(
        self, group: CredentialGroup, runner: Runner, reason: str, *, force: bool = False
    ) -> None:
        await group.retire(runner, reason, force=force)

    async def _flush(self, runner: Runner) -> None:
        events = runner.pull_events()
        if events:
            await self._events.publish(events)
