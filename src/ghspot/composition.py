"""The composition root.

The one place that knows which concrete adapter satisfies which port. Every other module
takes its dependencies as constructor arguments and never imports an adapter, which is what
lets the whole reconciliation loop run against fakes in the test suite.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field

from ghspot.application.commands.housekeeping import ReclaimHostSpace, parse_size
from ghspot.application.commands.provision import ProvisionRunner
from ghspot.application.commands.retire import RetireRunner
from ghspot.application.dto import TickReport
from ghspot.application.reconciliation import (
    POOL_DEADLINE,
    CredentialGroup,
    ReconciliationService,
)
from ghspot.domain.model.runner import Runner
from ghspot.domain.model.target import GitHubTarget
from ghspot.domain.ports.backend import PruneRequest
from ghspot.domain.ports.forge import ForgeClient
from ghspot.infrastructure.config.settings import GitHubSettings, Settings
from ghspot.infrastructure.docker.backend import DockerRunnerBackend
from ghspot.infrastructure.github.auth import (
    GitHubAppTokenProvider,
    StaticTokenProvider,
    TokenProvider,
)
from ghspot.infrastructure.github.client import GitHubClient
from ghspot.infrastructure.persistence.sqlite import (
    SqliteEventLog,
    SqliteQueueSnapshots,
    SqliteRunnerLogs,
    SqliteRunnerRepository,
)
from ghspot.infrastructure.system import SystemClock, UuidGenerator


@dataclass(slots=True)
class Application:
    """Everything wired together, ready to use.

    Also the one place the fleet is changed from. A tick, a retirement asked for by the API or
    the CLI, a reload and the shutdown all go through here and take turns: each of them reads
    the fleet, decides, and writes it back, and two of them interleaved act on a picture the
    other has already changed. Two ticks at once both see the same headroom and both launch
    into it; one tick's stray sweep deletes the registration the other has just made.
    """

    settings: Settings
    credentials: dict[str, CredentialGroup]
    """One entry per configured GitHub credential. A pool routes through whichever one its
    `credential` names — see `forge_for` and `retire`, the two ways anything outside the
    reconciler reaches a pool's own forge."""

    backend: DockerRunnerBackend
    runners: SqliteRunnerRepository
    events: SqliteEventLog
    runner_logs: SqliteRunnerLogs
    queue: SqliteQueueSnapshots
    reconciler: ReconciliationService
    housekeeping: ReclaimHostSpace
    clock: SystemClock
    _turn: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _stopping: bool = field(default=False, repr=False)

    async def tick(self) -> TickReport:
        """One reconciliation pass, never alongside another or alongside a retirement.

        Once the fleet is being taken down it refuses, rather than starting runners the
        shutdown has already stopped looking for.
        """
        async with self._turn:
            if self._stopping:
                return TickReport(
                    started_at=self.clock.now(),
                    errors=["the daemon is stopping: no tick runs while it retires the fleet"],
                )
            return await self.reconciler.tick()

    async def reload(self, fresh: Settings) -> None:
        """Swap in a freshly read configuration, between ticks rather than during one."""
        async with self._turn:
            self.reconciler.replace_pools(fresh.pools, fresh.capacity)
            self.settings = fresh

    async def aclose(self) -> None:
        for group in self.credentials.values():
            await group.forge.aclose()

    def _credential_name_for(self, pool_name: str) -> str:
        """Which credential a pool uses, from the settings this application was built with.

        Falls back to the default credential for a runner whose pool has since been removed
        from configuration — the same "adopted or reaped from its own container labels" orphan
        case reconciliation already has, now also orphaned from a credential's point of view.
        Retiring such a runner still tears down its container regardless of forge; only the
        best-effort GitHub-side deletion could use the wrong one, and that is already wrapped
        in a swallowed `GhSpotError`.
        """
        for pool in self.settings.pools:
            if pool.spec.name == pool_name:
                return pool.credential
        return "default"

    def forge_for(self, pool_name: str) -> ForgeClient:
        """The forge client the given pool's credential resolves to."""
        return self.credentials[self._credential_name_for(pool_name)].forge

    async def retire(self, runner: Runner, reason: str, *, force: bool = False) -> Runner:
        """Retire a runner through its own pool's credential, between ticks.

        The record is read again once it is this call's turn: a tick that ran in the meantime
        may have retired the runner already, and saving the copy the caller read earlier would
        put back a state the fleet has moved past. Returns the runner as it now stands.
        """
        async with self._turn:
            current = await self.runners.get(runner.id) or runner
            if not current.is_terminal:
                await self._retire_now(current, reason, force=force)
            return current

    async def retire_many(
        self, runners: Sequence[Runner], reason: str, *, force: bool = False
    ) -> list[BaseException]:
        """Retire several runners concurrently, in one turn. Returns what failed.

        One turn for all of them rather than one each: each container is given its stop
        timeout, and queued behind one another they would take that long once per runner.
        """
        async with self._turn:
            return await self._retire_concurrently(runners, reason, force=force)

    async def retire_fleet(self, reason: str) -> tuple[int, list[BaseException]]:
        """Take every runner down and refuse any tick after it. Returns how many, and what
        failed.

        The refusal is part of the same turn on purpose. A tick asked for through the API while
        the daemon shuts down would otherwise start runners nothing is left to retire.
        """
        async with self._turn:
            self._stopping = True
            runners = [r for r in await self.runners.list_active() if not r.is_terminal]
            return len(runners), await self._retire_concurrently(runners, reason, force=False)

    async def _retire_concurrently(
        self, runners: Sequence[Runner], reason: str, *, force: bool
    ) -> list[BaseException]:
        results = await asyncio.gather(
            *(self._retire_now(runner, reason, force=force) for runner in runners),
            return_exceptions=True,
        )
        return [result for result in results if isinstance(result, BaseException)]

    async def _retire_now(self, runner: Runner, reason: str, *, force: bool) -> None:
        group = self.credentials[self._credential_name_for(runner.pool)]
        await group.retire(runner, reason, force=force)


def build_auth(credential: GitHubSettings, discovery_target: GitHubTarget | None) -> TokenProvider:
    """Choose how to authenticate, from what one credential's configuration provides.

    A GitHub App is used when one is configured, since it is the better credential in every
    respect that matters here. A personal access token remains supported because it is the
    faster thing to set up when trying the project out.
    """
    if not credential.uses_app:
        return StaticTokenProvider(credential.resolve_token())

    assert credential.app_id is not None
    return GitHubAppTokenProvider(
        app_id=credential.app_id,
        private_key=credential.resolve_private_key(),
        installation_id=credential.installation_id,
        base_url=credential.api_url,
        # Falling back to the first pool using this credential lets an operator skip
        # installation_id entirely in the common single-installation case.
        discovery_target=discovery_target,
    )


def build_forge(credential: GitHubSettings, discovery_target: GitHubTarget | None) -> GitHubClient:
    """Just one credential's forge client, with no Docker connection.

    ``ghspot doctor`` checks GitHub and Docker independently, and must still be able to
    report on one when the other is unreachable — that is the situation it exists for.
    """
    return GitHubClient(
        auth=build_auth(credential, discovery_target),
        base_url=credential.api_url,
        timeout_seconds=credential.request_timeout.total_seconds(),
    )


def discovery_target_for(settings: Settings, credential_name: str) -> GitHubTarget | None:
    """The first pool (declaration order) using this credential, for installation discovery."""
    for pool in settings.pools:
        if pool.credential == credential_name:
            return pool.spec.target
    return None


def build(settings: Settings, *, backend: DockerRunnerBackend | None = None) -> Application:
    """Assemble the application from validated settings.

    ``backend`` is injectable so ``ghspot doctor`` can report a broken Docker connection
    rather than failing to construct.
    """
    clock = SystemClock()
    ids = UuidGenerator()

    container_backend = backend or DockerRunnerBackend()
    runners = SqliteRunnerRepository(settings.daemon.state_db)
    events = SqliteEventLog(settings.daemon.state_db)
    runner_logs = SqliteRunnerLogs(settings.daemon.state_db)
    queue = SqliteQueueSnapshots(settings.daemon.state_db)

    credentials: dict[str, CredentialGroup] = {}
    for credential in settings.credentials:
        forge = build_forge(credential, discovery_target_for(settings, credential.name))
        provision = ProvisionRunner(
            forge=forge,
            backend=container_backend,
            runners=runners,
            clock=clock,
            ids=ids,
            events=events,
            host=settings.daemon.host,
        )
        retire = RetireRunner(
            forge=forge,
            backend=container_backend,
            runners=runners,
            clock=clock,
            events=events,
            stop_timeout_seconds=int(settings.daemon.stop_timeout.total_seconds()),
            archive=runner_logs,
        )
        credentials[credential.name] = CredentialGroup(
            forge=forge, provision=provision, retire=retire
        )

    reconciler = ReconciliationService(
        pools=settings.pools,
        credentials=credentials,
        backend=container_backend,
        runners=runners,
        clock=clock,
        events=events,
        capacity=settings.capacity,
        host=settings.daemon.host,
        queue=queue,
        pool_deadline=POOL_DEADLINE + settings.daemon.stop_timeout,
    )

    keep = settings.housekeeping
    housekeeping = ReclaimHostSpace(
        backend=container_backend,
        clock=clock,
        runners=runners,
        every=keep.every,
        enabled=keep.enabled,
        request=PruneRequest(
            containers_older_than=keep.containers_older_than,
            images_older_than=keep.images_older_than,
            volumes=keep.volumes,
            build_cache_older_than=keep.build_cache_older_than,
            keep_build_cache_bytes=(
                parse_size(keep.keep_build_cache) if keep.keep_build_cache else None
            ),
        ),
    )

    return Application(
        settings=settings,
        credentials=credentials,
        backend=container_backend,
        runners=runners,
        events=events,
        runner_logs=runner_logs,
        queue=queue,
        reconciler=reconciler,
        housekeeping=housekeeping,
        clock=clock,
    )


def read_only_store(settings: Settings) -> SqliteRunnerRepository:
    """Just the projection, with no token and no Docker connection.

    Query commands read from here, so an expired token or a stopped Docker daemon does not
    also take away the operator's ability to see what the fleet was doing.
    """
    return SqliteRunnerRepository(settings.daemon.state_db)


def read_only_events(settings: Settings) -> SqliteEventLog:
    """The history, on the same terms: no token, no Docker, read from the file."""
    return SqliteEventLog(settings.daemon.state_db)


def read_only_runner_logs(settings: Settings) -> SqliteRunnerLogs:
    """What retired containers said, on the same read-only terms as the projection."""
    return SqliteRunnerLogs(settings.daemon.state_db)


def read_only_queue(settings: Settings) -> SqliteQueueSnapshots:
    """The last queue reading the daemon wrote down.

    Read-only on the same terms as the rest: `ghspot queue` shows a real queue without ever
    holding a GitHub token, because the daemon already paid for the request and left the
    answer in the projection.
    """
    return SqliteQueueSnapshots(settings.daemon.state_db)
