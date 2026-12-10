"""The control loop, driven through every way reality can diverge from the plan.

Each of these would otherwise need a Docker daemon, a live repository and a well-timed
`kill -9`. Instead they are a fixture and a few lines.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta

import pytest

from ghspot.application import bookkeeping
from ghspot.application.commands.provision import (
    JIT_CONFIG_ENV,
    ProvisionRunner,
    RunnerTemplate,
)
from ghspot.application.commands.retire import RetireRunner
from ghspot.application.reconciliation import (
    POOL_DEADLINE,
    CredentialGroup,
    PoolConfiguration,
    ReconciliationService,
)
from ghspot.domain.errors import BackendError, GhSpotError
from ghspot.domain.model.pool import PoolSpec
from ghspot.domain.model.runner import Runner, RunnerId, RunnerState
from ghspot.domain.model.target import RepositoryTarget
from ghspot.domain.policy.admission import CapacityLimits
from ghspot.domain.ports.backend import ContainerSpec, ContainerStatus, HostLoad
from ghspot.domain.ports.forge import ForgeRunner
from tests.fakes.adapters import (
    FakeBackend,
    FakeClock,
    FakeForge,
    InMemoryQueueSnapshots,
    InMemoryRunnerLogs,
    InMemoryRunnerRepository,
    RecordingPublisher,
    SequentialIds,
)
from tests.unit.conftest import LABELS, REPO, T0, make_job, make_spec

TEMPLATE = RunnerTemplate(image="ghspot/runner:test", mount_docker_socket=True)


@dataclass
class Harness:
    """Everything wired together with fakes, plus the knobs a test needs."""

    service: ReconciliationService
    provision: ProvisionRunner
    forge: FakeForge
    backend: FakeBackend
    repository: InMemoryRunnerRepository
    clock: FakeClock
    events: RecordingPublisher
    spec: PoolSpec
    retire: RetireRunner
    runner_logs: InMemoryRunnerLogs
    queue: InMemoryQueueSnapshots

    def runner_states(self) -> dict[str, RunnerState]:
        return {str(r.id): r.state for r in self.repository.saved.values()}


def build(
    *specs: PoolSpec,
    capacity: CapacityLimits | None = None,
    host: str = "box-a",
    pool_deadline: timedelta = POOL_DEADLINE,
) -> Harness:
    spec = specs[0] if specs else make_spec()
    clock = FakeClock(T0)
    forge = FakeForge()
    backend = FakeBackend(now=T0)
    repository = InMemoryRunnerRepository()
    events = RecordingPublisher()
    ids = SequentialIds()

    provision = ProvisionRunner(forge, backend, repository, clock, ids, events, host=host)
    runner_logs = InMemoryRunnerLogs()
    queue = InMemoryQueueSnapshots()
    retire = RetireRunner(forge, backend, repository, clock, events, archive=runner_logs)
    service = ReconciliationService(
        pools=[PoolConfiguration(spec=s, template=TEMPLATE) for s in (specs or (spec,))],
        credentials={"default": CredentialGroup(forge=forge, provision=provision, retire=retire)},
        backend=backend,
        runners=repository,
        clock=clock,
        events=events,
        capacity=capacity,
        host=host,
        queue=queue,
        pool_deadline=pool_deadline,
    )
    return Harness(
        service,
        provision,
        forge,
        backend,
        repository,
        clock,
        events,
        spec,
        retire,
        runner_logs,
        queue,
    )


@pytest.fixture
def harness() -> Harness:
    return build()


# ---------------------------------------------------------------- provisioning


async def test_provisioning_puts_only_the_jit_blob_in_the_container(harness: Harness) -> None:
    """The property the whole design rests on: no token ever reaches a container."""
    runner = await harness.provision(harness.spec, TEMPLATE)

    spec = harness.backend.created[0]
    assert spec.environment[JIT_CONFIG_ENV] == f"jit-{runner.github_runner_id}"
    assert not any("token" in key.casefold() or "pat" in key.casefold() for key in spec.environment)
    assert runner.state is RunnerState.STARTING
    assert runner.container_id is not None


async def test_provisioning_registers_before_it_starts_a_container(harness: Harness) -> None:
    """The ordering that makes the crash window recoverable rather than invisible."""
    await harness.provision(harness.spec, TEMPLATE)

    kinds = [type(event).__name__ for event in harness.events.events]
    assert kinds == ["RunnerRegistered", "RunnerStarted"]


async def test_a_container_that_will_not_start_takes_its_registration_with_it(
    harness: Harness,
) -> None:
    """Otherwise GitHub keeps an Offline runner that nothing will ever clear."""
    harness.backend.fail_on.add("create")

    with pytest.raises(Exception, match="fake backend failure"):
        await harness.provision(harness.spec, TEMPLATE)

    assert harness.forge.deleted == [100]
    assert harness.forge.runners == {}
    saved = next(iter(harness.repository.saved.values()))
    assert saved.state is RunnerState.FAILED
    assert saved.failure_reason is not None and "container creation failed" in saved.failure_reason


async def test_the_container_carries_the_labels_that_let_it_be_found_again(
    harness: Harness,
) -> None:
    runner = await harness.provision(harness.spec, TEMPLATE)

    labels = harness.backend.created[0].labels
    assert labels["io.ghspot.managed"] == "true"
    assert labels["io.ghspot.runner-id"] == str(runner.id)
    assert labels["io.ghspot.pool"] == "default"
    assert labels["io.ghspot.github-runner-id"] == str(runner.github_runner_id)


# ---------------------------------------------------------------- scaling


async def test_a_queued_job_gets_a_runner(harness: Harness) -> None:
    harness.forge.queued[REPO] = [make_job(1)]

    report = await harness.service.tick()

    assert report.launched == 1
    assert report.queued_jobs == 1
    assert len(harness.backend.containers) == 1


async def test_an_empty_queue_starts_nothing(harness: Harness) -> None:
    report = await harness.service.tick()

    assert report.launched == 0
    assert not report.changed_anything
    assert harness.backend.created == []


async def test_a_second_tick_does_not_double_up_on_the_same_job(harness: Harness) -> None:
    """The runner from tick one is capacity in tick two, even before it comes online."""
    harness.forge.queued[REPO] = [make_job(1)]

    await harness.service.tick()
    second = await harness.service.tick()

    assert second.launched == 0
    assert len(harness.backend.containers) == 1


# ---------------------------------------------------------------- observation


async def test_a_runner_that_connects_becomes_idle(harness: Harness) -> None:
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id)

    await harness.service.tick()

    assert harness.runner_states()[str(runner.id)] is RunnerState.IDLE


async def test_a_runner_that_takes_a_job_becomes_busy(harness: Harness) -> None:
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id, busy=True)

    await harness.service.tick()

    assert harness.runner_states()[str(runner.id)] is RunnerState.BUSY


async def test_a_finished_runner_is_cleaned_up_on_both_sides(harness: Harness) -> None:
    """The normal end of life: the runner de-registers itself, we remove the container."""
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.deregister(runner.github_runner_id)

    await harness.service.tick()

    assert harness.runner_states()[str(runner.id)] is RunnerState.RETIRED
    assert harness.backend.containers == {}
    assert runner.container_id in harness.backend.removed


async def test_an_exited_container_is_retired(harness: Harness) -> None:
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.container_id is not None
    harness.backend.exit_container(runner.container_id)

    await harness.service.tick()

    assert harness.runner_states()[str(runner.id)] is RunnerState.RETIRED


async def test_a_container_removed_behind_our_back_is_repaired(harness: Harness) -> None:
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.container_id is not None and runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id)
    harness.backend.vanish(runner.container_id)

    report = await harness.service.tick()

    assert harness.runner_states()[str(runner.id)] is RunnerState.RETIRED
    assert report.repaired == 1
    assert harness.forge.deleted == [runner.github_runner_id]


async def test_a_runner_reported_idle_after_its_job_stays_busy(harness: Harness) -> None:
    """A just-in-time runner that finished its job shows online and not busy for a few
    seconds before it de-registers. BUSY to IDLE is refused, and that refusal used to abort
    the whole pool's tick — no launch, no reap, no overrun kill."""
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id, busy=True)
    await harness.service.tick()

    harness.forge.bring_online(runner.github_runner_id, busy=False)
    report = await harness.service.tick()

    assert report.errors == []
    assert harness.runner_states()[str(runner.id)] is RunnerState.BUSY


async def test_the_rest_of_the_pool_is_reconciled_past_a_finishing_runner() -> None:
    """The aborted tick took the pool's launches with it, so a queued job waited too."""
    harness = build(make_spec(max_runners=4))
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id, busy=True)
    await harness.service.tick()
    harness.forge.bring_online(runner.github_runner_id, busy=False)
    harness.forge.queued[REPO] = [make_job(1)]

    report = await harness.service.tick()

    assert report.launched == 1


# ---------------------------------------------------------------- crash recovery


async def test_a_record_left_registered_with_a_running_container_is_caught_up(
    harness: Harness,
) -> None:
    """The daemon died after starting the container and before recording it. The record
    says REGISTERED, which can move to neither IDLE nor BUSY, so every tick of the pool failed
    until the runner left on its own."""
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None and runner.container_id is not None
    stale = await harness.repository.get(runner.id)
    assert stale is not None
    stale.state = RunnerState.REGISTERED
    await harness.repository.save(stale)
    harness.forge.bring_online(runner.github_runner_id)

    report = await harness.service.tick()

    assert report.errors == []
    assert report.repaired == 1
    assert harness.runner_states()[str(runner.id)] is RunnerState.IDLE


async def test_a_registration_left_by_a_failed_start_is_reaped(harness: Harness) -> None:
    """The container never started and even the compensating delete failed.

    No active record claims the registration any more, so the stray sweep can reap it at
    once — there is nothing it could be confused with.
    """
    harness.backend.fail_on.add("create")
    harness.forge.fail_on.add("delete_runner")
    with pytest.raises(Exception, match="fake backend failure"):
        await harness.provision(harness.spec, TEMPLATE)
    harness.forge.fail_on.clear()

    report = await harness.service.tick()

    assert harness.forge.deleted == [100]
    assert report.repaired == 1


async def test_a_registration_orphaned_by_a_hard_kill_is_reaped(harness: Harness) -> None:
    """SIGKILL landed between minting the config and starting the container.

    This is the runner that gets stuck `Offline` in the shell-script approach. The record
    survives as REGISTERED, so the stray sweep deliberately leaves it alone — from outside
    it is indistinguishable from a container that is merely slow to boot. The grace period
    is what tells them apart.
    """
    registration = await harness.forge.create_jit_registration(
        REPO, "ghspot-default-orphan", LABELS
    )
    runner = Runner(
        id=RunnerId("orphan"),
        name="ghspot-default-orphan",
        pool="default",
        target=REPO,
        labels=LABELS,
        created_at=T0,
    )
    runner.register(registration.github_runner_id, at=T0)
    runner.pull_events()
    await harness.repository.save(runner)

    harness.clock.advance(minutes=1)
    assert (await harness.service.tick()).repaired == 0
    assert registration.github_runner_id in harness.forge.runners

    harness.clock.advance(minutes=10)
    report = await harness.service.tick()

    assert report.repaired == 1
    assert registration.github_runner_id not in harness.forge.runners
    assert harness.runner_states()["orphan"] is RunnerState.RETIRED


async def test_a_container_with_no_record_is_adopted(harness: Harness) -> None:
    """Losing the database must cost history, not the fleet."""
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id, busy=True)
    harness.repository.saved.clear()

    report = await harness.service.tick()

    assert report.repaired == 1
    adopted = next(iter(harness.repository.saved.values()))
    assert adopted.id == runner.id
    assert adopted.github_runner_id == runner.github_runner_id
    assert adopted.state is RunnerState.BUSY
    assert report.launched == 0


async def test_a_stray_registration_of_ours_is_deleted(harness: Harness) -> None:
    harness.forge.runners[900] = ForgeRunner(
        id=900, name="ghspot-box-a-default-deadbeef", status="offline", busy=False, labels=LABELS
    )

    report = await harness.service.tick()

    assert harness.forge.deleted == [900]
    assert report.repaired == 1


@pytest.mark.parametrize(
    ("name", "status", "busy"),
    [
        ("my-laptop", "offline", False),  # not ours: no prefix
        ("ghspot-box-a-default-abc", "online", False),  # ours, but alive
        ("ghspot-box-a-default-abc", "online", True),  # ours, and working
    ],
)
async def test_runners_that_are_not_ours_to_delete_are_left_alone(
    harness: Harness, name: str, status: str, busy: bool
) -> None:
    """Deleting someone else's runner, or one mid-job, is worse than leaving debris."""
    harness.forge.runners[900] = ForgeRunner(
        id=900, name=name, status=status, busy=busy, labels=LABELS
    )

    await harness.service.tick()

    assert harness.forge.deleted == []


# ---------------------------------------------------------------- reaping


async def test_an_idle_runner_is_reaped_after_its_timeout(harness: Harness) -> None:
    spec = make_spec(idle_timeout=timedelta(minutes=10))
    harness_ = build(spec)
    runner = await harness_.provision(spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness_.forge.bring_online(runner.github_runner_id)

    await harness_.service.tick()
    harness_.clock.advance(minutes=30)
    report = await harness_.service.tick()

    assert report.retired == 1
    assert harness_.runner_states()[str(runner.id)] is RunnerState.RETIRED
    assert harness_.forge.deleted == [runner.github_runner_id]


async def test_a_hung_job_is_killed(harness: Harness) -> None:
    spec = make_spec(max_job_duration=timedelta(hours=1))
    harness_ = build(spec)
    runner = await harness_.provision(spec, TEMPLATE)
    assert runner.github_runner_id is not None and runner.container_id is not None
    harness_.forge.bring_online(runner.github_runner_id, busy=True)
    await harness_.service.tick()

    harness_.clock.advance(hours=2)
    report = await harness_.service.tick()

    assert report.terminated == 1
    assert runner.container_id in harness_.backend.killed


async def test_idle_runners_are_reaped_together_not_one_after_another() -> None:
    """Each graceful stop may wait `stop_timeout`. In sequence, a big reap holds the tick."""
    spec = make_spec(min_idle=0, idle_timeout=timedelta(minutes=10))
    harness_ = build(spec)
    for _ in range(3):
        runner = await harness_.provision(spec, TEMPLATE)
        assert runner.github_runner_id is not None
        harness_.forge.bring_online(runner.github_runner_id)
    await harness_.service.tick()

    stop = harness_.backend.stop
    stopping = 0
    all_stopping = asyncio.Event()

    async def slow_stop(container_id: str, timeout_seconds: int = 30) -> None:
        nonlocal stopping
        stopping += 1
        if stopping == 3:
            all_stopping.set()
        await asyncio.wait_for(all_stopping.wait(), 1)  # in sequence, the first one waits alone
        await stop(container_id, timeout_seconds)

    harness_.backend.stop = slow_stop  # type: ignore[method-assign]
    harness_.clock.advance(minutes=30)
    report = await harness_.service.tick()

    assert report.retired == 3
    assert report.errors == []


async def test_a_pool_past_its_deadline_is_given_up_and_the_next_one_still_reconciled() -> None:
    stuck = make_spec(name="stuck", min_idle=0, idle_timeout=timedelta(minutes=10))
    healthy = make_spec(name="healthy", min_idle=1)
    harness_ = build(stuck, pool_deadline=timedelta(milliseconds=50))
    runner = await harness_.provision(stuck, TEMPLATE)
    assert runner.github_runner_id is not None
    harness_.forge.bring_online(runner.github_runner_id)
    await harness_.service.tick()  # idle from now
    harness_.service.replace_pools(
        [PoolConfiguration(spec=spec, template=TEMPLATE) for spec in (stuck, healthy)]
    )

    async def hung_stop(container_id: str, timeout_seconds: int = 30) -> None:
        await asyncio.Event().wait()

    harness_.backend.stop = hung_stop  # type: ignore[method-assign]
    harness_.clock.advance(minutes=30)
    report = await harness_.service.tick()

    assert any(error.startswith("[stuck] gave up after") for error in report.errors)
    assert report.launched == 1
    assert [spec.labels[bookkeeping.POOL] for spec in harness_.backend.created] == [
        "stuck",
        "healthy",
    ]


async def test_a_launch_past_its_deadline_is_given_up_and_the_next_pool_still_launches() -> None:
    stuck = make_spec(name="stuck", min_idle=1)
    healthy = make_spec(name="healthy", min_idle=1)
    harness_ = build(stuck, healthy, pool_deadline=timedelta(milliseconds=50))
    create = harness_.backend.create

    async def create_unless_stuck(spec: ContainerSpec) -> str:
        if spec.labels[bookkeeping.POOL] == "stuck":
            await asyncio.Event().wait()
        return await create(spec)

    harness_.backend.create = create_unless_stuck  # type: ignore[method-assign]
    report = await harness_.service.tick()

    assert any(error.startswith("[stuck] gave up after") for error in report.errors)
    assert report.launched == 1


async def test_lowering_max_runners_on_reload_reaps_the_idle_surplus() -> None:
    """Rebuilding the pool refused runners beyond the new ceiling, so every tick of the pool
    failed and nothing — idle timeout included — ever brought it back under."""
    harness = build(make_spec(min_idle=4, max_runners=4))
    await harness.service.tick()
    for github_runner_id in list(harness.forge.runners):
        harness.forge.bring_online(github_runner_id)
    await harness.service.tick()

    harness.service.replace_pools(
        [PoolConfiguration(spec=make_spec(min_idle=1, max_runners=2), template=TEMPLATE)]
    )
    report = await harness.service.tick()

    assert report.errors == []
    assert report.retired == 2
    assert report.launched == 0


# ---------------------------------------------------------------- resilience


async def test_one_broken_pool_does_not_stop_the_others() -> None:
    """A repository that is unreachable must not starve every other pool on the host."""
    broken = make_spec(name="broken", target=RepositoryTarget("someone", "gone"))
    working = make_spec(name="working")
    harness_ = build(broken, working)
    harness_.forge.unreachable.add(broken.target)
    harness_.forge.queued[REPO] = [make_job(1)]

    report = await harness_.service.tick()

    assert report.errors and "broken" in report.errors[0]
    assert report.launched == 1


async def test_an_unreachable_container_backend_is_reported_not_raised(
    harness: Harness,
) -> None:
    harness.backend.fail_on.add("list_owned")

    report = await harness.service.tick()

    assert any("container backend unreachable" in error for error in report.errors)


async def test_a_tick_that_cannot_see_containers_destroys_nothing(harness: Harness) -> None:
    """The bug this test exists for tore down a whole fleet mid-job.

    Retirement is decided by comparing runners against the containers backing them. A failed
    Docker query used to yield an empty list, which is indistinguishable from "no containers
    exist" — so every runner looked abandoned, and the loop deleted the lot. The jobs then
    hung with no logs, because their runners had been removed from under them.
    """
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None and runner.container_id is not None
    harness.forge.bring_online(runner.github_runner_id, busy=True)
    await harness.service.tick()
    assert harness.runner_states()[str(runner.id)] is RunnerState.BUSY

    # Docker goes away mid-job.
    harness.backend.fail_on.add("list_owned")
    report = await harness.service.tick()

    assert report.errors, "a blind tick should say so"
    assert harness.runner_states()[str(runner.id)] is RunnerState.BUSY, (
        "the runner was retired while running a job"
    )
    assert runner.container_id in harness.backend.containers, "its container was removed"
    assert harness.forge.deleted == [], "its registration was deleted from under the job"
    assert not report.changed_anything, "a blind tick must change nothing at all"


async def test_a_blind_tick_does_not_start_anything_either(harness: Harness) -> None:
    """Launching without seeing the fleet would double up on every runner already running."""
    harness.forge.queued[REPO] = [make_job(1), make_job(2)]
    harness.backend.fail_on.add("list_owned")

    report = await harness.service.tick()

    assert report.launched == 0
    assert harness.backend.created == []


async def test_the_loop_recovers_once_docker_returns(harness: Harness) -> None:
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id)

    harness.backend.fail_on.add("list_owned")
    await harness.service.tick()
    harness.backend.fail_on.discard("list_owned")

    report = await harness.service.tick()

    assert not report.errors
    assert harness.runner_states()[str(runner.id)] is RunnerState.IDLE


async def test_the_report_describes_what_happened(harness: Harness) -> None:
    harness.forge.queued[REPO] = [make_job(1), make_job(2)]

    report = await harness.service.tick()

    assert report.started_at == T0
    assert report.changed_anything
    assert report.queued_jobs == 2
    assert any("queued job" in note for note in report.notes)


# ---------------------------------------------------------------- conformance


def test_the_fakes_still_satisfy_the_ports() -> None:
    """If a port grows a method, the fakes must grow it too or the tests lie."""
    from ghspot.domain.ports.backend import RunnerBackend
    from ghspot.domain.ports.forge import ForgeClient
    from ghspot.domain.ports.repository import RunnerRepository
    from ghspot.domain.ports.system import Clock, EventPublisher, IdGenerator

    forge: ForgeClient = FakeForge()
    backend: RunnerBackend = FakeBackend()
    repository: RunnerRepository = InMemoryRunnerRepository()
    clock: Clock = FakeClock(T0)
    ids: IdGenerator = SequentialIds()
    events: EventPublisher = RecordingPublisher()

    assert all(x is not None for x in (forge, backend, repository, clock, ids, events))


def test_container_status_reports_its_own_lifecycle() -> None:
    running = ContainerStatus(id="c1", name="n", state="running", labels={})
    exited = ContainerStatus(id="c2", name="n", state="exited", labels={})

    assert running.is_running and not running.has_exited
    assert exited.has_exited and not exited.is_running


async def test_a_burst_is_launched_together_not_one_at_a_time() -> None:
    """Each runner costs two round trips. In sequence a burst trickles in.

    Measured on a real host: a tick serving a backlog took over three minutes against a
    fifteen second poll interval, so the daemon was reacting to a queue it could not read
    fast enough.

    Tested with a barrier rather than by watching the order of calls: every launch waits for
    all of them to arrive, so a serial implementation cannot get past the first and the test
    times out instead of quietly passing.
    """
    wanted = 5
    spec = make_spec(max_runners=8, max_launch_per_tick=8)
    harness_ = build(spec)
    harness_.forge.queued[REPO] = [make_job(n) for n in range(wanted)]

    arrived = asyncio.Barrier(wanted)
    original = harness_.backend.create

    async def wait_for_the_others(spec: ContainerSpec) -> str:
        await arrived.wait()
        return await original(spec)

    harness_.backend.create = wait_for_the_others  # type: ignore[method-assign]

    report = await asyncio.wait_for(harness_.service.tick(), timeout=5)

    assert report.launched == wanted


async def test_one_failed_launch_does_not_abandon_the_rest(harness: Harness) -> None:
    """A partly served burst beats an unserved one."""
    spec = make_spec(max_runners=4, max_launch_per_tick=4)
    harness_ = build(spec)
    harness_.forge.queued[REPO] = [make_job(n) for n in range(3)]

    calls = {"n": 0}
    original = harness_.backend.create

    async def fail_the_second(spec: ContainerSpec) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            raise BackendError("no space left on device")
        return await original(spec)

    harness_.backend.create = fail_the_second  # type: ignore[method-assign]

    report = await harness_.service.tick()

    assert report.launched == 2, "the surviving launches should still have happened"


async def test_a_refused_registration_is_reported_and_holds_no_slot() -> None:
    """A wrong runner group or a missing permission used to fail silently and leave PENDING
    records holding the pool's slots for five minutes, so the pool looked idle and full."""
    harness = build(make_spec(max_runners=2, max_launch_per_tick=2))
    harness.forge.queued[REPO] = [make_job(1), make_job(2)]
    harness.forge.fail_on.add("create_jit_registration")

    report = await harness.service.tick()

    assert report.launched == 0
    assert report.errors == [
        "[default] launch failed (2x): fake forge failure in create_jit_registration"
    ]
    assert set(harness.runner_states().values()) == {RunnerState.FAILED}

    harness.forge.fail_on.clear()
    harness.clock.advance(seconds=15)
    report = await harness.service.tick()

    assert report.launched == 2, "the failed records must not hold the pool's slots"


async def test_a_runner_that_never_comes_online_is_failed_and_replaced(harness: Harness) -> None:
    """Its container is killed, its last log lines are kept, and the job it seemed to cover
    gets a runner that works."""
    harness.forge.queued[REPO] = [make_job(1)]
    await harness.service.tick()
    (stuck,) = harness.repository.saved.values()
    assert harness.runner_states() == {str(stuck.id): RunnerState.STARTING}
    assert stuck.container_id is not None
    harness.backend.logs_by_container[stuck.container_id] = "Http response code: Unauthorized"

    harness.clock.advance(minutes=6)
    report = await harness.service.tick()

    assert stuck.state is RunnerState.RETIRED
    assert stuck.failure_reason == "not online after 300s of booting"
    assert stuck.container_id in harness.backend.killed
    assert "Unauthorized" in (await harness.runner_logs.fetch(stuck.id) or "")
    assert any("not online after 300s" in error for error in report.errors)
    assert report.launched == 1
    kinds = [type(event).__name__ for event in harness.events.events]
    assert "RunnerFailed" in kinds


# ---------------------------------------------------------------- host capacity


async def test_a_global_ceiling_holds_back_a_pool_with_a_free_slot() -> None:
    """The pool has room by its own max_runners; the host does not. That is the whole point:
    max_runners bounds one pool, and nothing bounded the machine."""
    harness = build(
        make_spec(name="a", min_idle=3, max_runners=5),
        make_spec(name="b", min_idle=3, max_runners=5),
        capacity=CapacityLimits(max_containers=2),
    )

    report = await harness.service.tick()

    assert report.launched == 2
    assert any("max_containers=2" in note for note in report.notes)


async def test_a_heavier_pool_takes_more_of_the_slots_and_a_lighter_one_still_runs() -> None:
    """A weight, not a rank: the light pool starts something rather than waiting for the
    heavy one to be satisfied, which on a busy fleet would be never."""
    harness = build(
        make_spec(name="batch", min_idle=3, priority=1),
        make_spec(name="release", min_idle=3, priority=3),
        capacity=CapacityLimits(max_containers=4),
    )

    await harness.service.tick()

    started: dict[str, int] = {}
    for runner in harness.repository.saved.values():
        started[runner.pool] = started.get(runner.pool, 0) + 1
    assert started == {"release": 3, "batch": 1}


async def test_a_loaded_host_starts_nothing_even_with_slots_free() -> None:
    """Backpressure: the slot is available and the host is still not in a state to use it."""
    harness = build(
        make_spec(min_idle=2),
        capacity=CapacityLimits(cpu_high_water=80),
    )
    harness.backend.load = HostLoad(cpu_percent=95.0, cores=4)

    report = await harness.service.tick()

    assert report.launched == 0
    assert any("high water" in note for note in report.notes)


async def test_the_host_is_not_probed_when_no_backpressure_is_configured() -> None:
    """A fleet with no limits should pay for neither the Engine call nor the /proc read."""
    harness = build(make_spec(min_idle=1))
    harness.backend.fail_on.add("host_load")

    report = await harness.service.tick()

    assert report.launched == 1
    assert report.errors == []


async def test_a_probe_that_fails_does_not_stop_the_fleet() -> None:
    """Unmeasured is not blocked. A careful thing that breaks the daemon is worse than none."""
    harness = build(make_spec(min_idle=1), capacity=CapacityLimits(cpu_high_water=50))
    harness.backend.fail_on.add("host_load")

    report = await harness.service.tick()

    assert report.launched == 1


async def test_a_full_host_may_still_retire_so_it_can_recover() -> None:
    """Refusing the operations that free capacity is what turns a busy host into a stuck one."""
    spec = make_spec(min_idle=0, idle_timeout=timedelta(minutes=10))
    harness = build(spec, capacity=CapacityLimits(cpu_high_water=10))
    runner = await harness.provision(spec, TEMPLATE)
    assert runner.github_runner_id is not None
    harness.forge.bring_online(runner.github_runner_id)
    await harness.service.tick()

    # Only now is the host reported as overloaded, so the runner exists and is idle.
    harness.backend.load = HostLoad(cpu_percent=99.0, cores=4)
    harness.clock.advance(minutes=30)
    report = await harness.service.tick()

    assert report.retired == 1


@pytest.mark.anyio
async def test_retiring_keeps_the_container_s_last_words(harness: Harness) -> None:
    """Removal is the moment a container's output stops existing, so the copy is taken
    between stopping it and removing it — a runner that failed leaves no job log on GitHub,
    and without this the record says it failed and nothing about why."""
    runner = await harness.provision(harness.spec, TEMPLATE)
    assert runner.container_id is not None
    harness.backend.logs_by_container[runner.container_id] = "boom\n"

    await harness.retire(runner, reason="test")

    assert await harness.runner_logs.fetch(runner.id) == "boom\n"


@pytest.mark.anyio
async def test_a_log_that_cannot_be_read_does_not_block_the_retirement(
    harness: Harness,
) -> None:
    """Cleanup that fails because a diagnostic could not be saved leaves a container running
    and a registration behind — much worse than the missing log it was trying to keep."""
    runner = await harness.provision(harness.spec, TEMPLATE)
    harness.backend.fail_on.add("logs")

    await harness.retire(runner, reason="test")

    assert runner.state is RunnerState.RETIRED
    assert runner.container_id in harness.backend.removed


# ---------------------------------------------------------------- more than one host


@pytest.mark.anyio
async def test_another_host_s_runner_is_left_alone() -> None:
    """The bug this exists to prevent: matching only `ghspot-` meant every daemon saw every
    other daemon's registrations as strays. A reaps B's, B re-registers, and the two fight for
    as long as both are up — on a repository they were both configured to serve."""
    harness = build(host="box-a")
    harness.forge.runners[901] = ForgeRunner(
        id=901, name="ghspot-box-b-default-deadbeef", status="offline", busy=False, labels=LABELS
    )

    report = await harness.service.tick()

    assert harness.forge.deleted == []
    assert report.repaired == 0


@pytest.mark.anyio
async def test_our_own_stray_is_still_reaped() -> None:
    """Narrowing the sweep must not stop it sweeping."""
    harness = build(host="box-a")
    harness.forge.runners[900] = ForgeRunner(
        id=900, name="ghspot-box-a-default-deadbeef", status="offline", busy=False, labels=LABELS
    )

    await harness.service.tick()

    assert harness.forge.deleted == [900]


@pytest.mark.anyio
async def test_pools_sharing_a_repository_leave_each_other_s_booting_runners_alone() -> None:
    """The sweep used to check a listing against one pool's records. Two pools on one
    repository share one runner list, so pool B saw pool A's runner as a stray and deleted its
    registration while it booted — the one moment a runner of ours is always offline."""
    harness = build(make_spec(name="small", min_idle=1), make_spec(name="large"))

    await harness.service.tick()
    assert len(harness.backend.created) == 1
    await harness.service.tick()

    assert harness.forge.deleted == []


@pytest.mark.anyio
async def test_a_stray_on_a_shared_repository_is_deleted_once() -> None:
    """Sweeping per target rather than per pool must still sweep — and only once."""
    harness = build(make_spec(name="small"), make_spec(name="large"), host="box-a")
    harness.forge.runners[900] = ForgeRunner(
        id=900, name="ghspot-box-a-small-deadbeef", status="offline", busy=False, labels=LABELS
    )

    report = await harness.service.tick()

    assert harness.forge.deleted == [900]
    assert report.repaired == 1


@pytest.mark.anyio
async def test_a_runner_registers_under_this_host_s_name() -> None:
    """The name is what makes ownership decidable, so it has to carry the host."""
    harness = build(host="box-a")

    runner = await harness.provision(harness.spec, TEMPLATE)

    assert runner.name.startswith("ghspot-box-a-")


@pytest.mark.anyio
async def test_registrations_from_before_the_host_was_in_the_name_are_left(
    harness: Harness,
) -> None:
    """A runner minted by an older version carries `ghspot-{pool}-{id}` and no longer matches
    this host's prefix. Left alone rather than reaped: the alternative is guessing, and guessing
    wrong deletes another machine's runner — the very thing this change is for."""
    harness.forge.runners[902] = ForgeRunner(
        id=902, name="ghspot-default-deadbeef", status="offline", busy=False, labels=LABELS
    )

    await harness.service.tick()

    assert harness.forge.deleted == []


# ---------------------------------------------------------------- the queue snapshot


@pytest.mark.anyio
async def test_a_tick_writes_down_what_it_saw_queued(harness: Harness) -> None:
    """The fix for a `queued` column that always read zero.

    Only the daemon can see the forge. Everything else — the CLI, the API, the dashboard —
    reads the projection, and until a tick wrote the queue into it there was nothing there
    to read but a default.
    """
    harness.forge.queued[REPO] = [make_job(1), make_job(2)]

    await harness.service.tick()

    snapshot = await harness.queue.latest()
    assert snapshot is not None
    assert snapshot.total == 2
    assert snapshot.counts_by_pool() == {"default": 2}


@pytest.mark.anyio
async def test_the_snapshot_says_which_limit_deferred_a_launch() -> None:
    harness = build(make_spec(max_runners=8), capacity=CapacityLimits(cpu_high_water=10))
    harness.backend.load = HostLoad(cpu_percent=95.0)
    harness.forge.queued[REPO] = [make_job(1)]

    await harness.service.tick()

    snapshot = await harness.queue.latest()
    assert snapshot is not None
    assert snapshot.entries[0].reason.value == "host-busy"
    assert "high water 10%" in snapshot.entries[0].detail
    assert snapshot.host.cpu_percent == 95.0


@pytest.mark.anyio
async def test_a_repository_that_could_not_be_read_is_named_in_the_snapshot() -> None:
    """Otherwise an unreadable queue and an empty one render identically."""
    harness = build()
    harness.forge.unreachable.add(REPO)

    await harness.service.tick()

    snapshot = await harness.queue.latest()
    assert snapshot is not None
    assert snapshot.unreadable == (str(REPO),)


@pytest.mark.anyio
async def test_the_snapshot_describes_the_fleet_the_reader_will_find(harness: Harness) -> None:
    """Recorded after the launches, so a job a runner was just started for reads as
    `starting` rather than as an unexplained backlog."""
    harness.forge.queued[REPO] = [make_job(1)]

    await harness.service.tick()

    snapshot = await harness.queue.latest()
    assert snapshot is not None
    assert snapshot.entries[0].reason.value == "starting"
    assert snapshot.pools[0].launching == 1


@pytest.mark.anyio
async def test_a_job_no_pool_serves_still_reaches_the_snapshot(harness: Harness) -> None:
    from ghspot.domain.model.labels import LabelSet

    harness.forge.queued[REPO] = [make_job(1, labels=LabelSet.of("self-hosted", "windows"))]

    await harness.service.tick()

    snapshot = await harness.queue.latest()
    assert snapshot is not None
    assert snapshot.entries[0].reason.value == "no-pool"
    # It is not this pool's demand, so it must not inflate the pool's count.
    assert snapshot.counts_by_pool() == {"default": 0}


@pytest.mark.anyio
async def test_a_reconciler_with_no_queue_store_still_ticks() -> None:
    """A database written by an older version has no snapshot table until it is prepared."""
    harness = build()
    harness.service._queue = None
    harness.forge.queued[REPO] = [make_job(1)]

    report = await harness.service.tick()

    assert report.queued_jobs == 1


@pytest.mark.anyio
async def test_a_saturated_disk_defers_launches_and_says_so() -> None:
    """The device is a tenth full and completely busy: every other ceiling is comfortable and
    the machine still cannot take more work."""
    harness = build(make_spec(max_runners=8), capacity=CapacityLimits(io_high_water=90))
    harness.backend.load = HostLoad(io_percent=98.0)
    harness.forge.queued[REPO] = [make_job(1)]

    report = await harness.service.tick()

    assert report.launched == 0
    assert any("disk busy 98%" in note for note in report.notes)

    snapshot = await harness.queue.latest()
    assert snapshot is not None
    assert snapshot.entries[0].reason.value == "host-busy"
    assert snapshot.host.io_percent == 98.0
    assert snapshot.host.io_high_water == 90.0


# ---------------------------------------------------------------- multiple credentials


OTHER = RepositoryTarget("tguisep", "second-repository")


def _two_credentials(
    spec_a: PoolSpec, spec_b: PoolSpec, *, capacity: CapacityLimits | None = None
) -> tuple[ReconciliationService, FakeForge, FakeForge, InMemoryRunnerRepository]:
    """Two pools, each on its own named credential with its own forge.

    Everything else — Docker, the store, the clock — is still shared, the same as it is for a
    real daemon: one host, one set of containers, several GitHub credentials.
    """
    clock = FakeClock(T0)
    backend = FakeBackend(now=T0)
    repository = InMemoryRunnerRepository()
    events = RecordingPublisher()

    forge_a = FakeForge()
    forge_b = FakeForge()
    groups = {
        "a": CredentialGroup(
            forge=forge_a,
            provision=ProvisionRunner(
                forge_a, backend, repository, clock, SequentialIds(prefix="a"), events
            ),
            retire=RetireRunner(forge_a, backend, repository, clock, events),
        ),
        "b": CredentialGroup(
            forge=forge_b,
            provision=ProvisionRunner(
                forge_b, backend, repository, clock, SequentialIds(prefix="b"), events
            ),
            retire=RetireRunner(forge_b, backend, repository, clock, events),
        ),
    }
    service = ReconciliationService(
        pools=[
            PoolConfiguration(spec=spec_a, template=TEMPLATE, credential="a"),
            PoolConfiguration(spec=spec_b, template=TEMPLATE, credential="b"),
        ],
        credentials=groups,
        backend=backend,
        runners=repository,
        clock=clock,
        events=events,
        capacity=capacity,
    )
    return service, forge_a, forge_b, repository


@pytest.mark.anyio
async def test_a_shared_ceiling_is_enforced_across_credentials_not_per_one() -> None:
    """The whole reason there is one ReconciliationService and not one per credential: a host
    ceiling has to see every pool's demand at once, whichever credential each pool uses.

    Each pool alone would fit comfortably under max_containers=3 asked for 3; together they
    ask for 6 against a host that can only take 3 — if capacity were tracked per credential
    instead of per host, both would be granted their full 3 and the ceiling would do nothing.
    """
    spec_a = make_spec(name="a", target=REPO, min_idle=3, max_runners=3)
    spec_b = make_spec(name="b", target=OTHER, min_idle=3, max_runners=3)
    service, _forge_a, _forge_b, repository = _two_credentials(
        spec_a, spec_b, capacity=CapacityLimits(max_containers=3)
    )

    report = await service.tick()

    assert report.launched == 3
    assert len(repository.saved) == 3
    assert any("max_containers=3" in note for note in report.notes)


@pytest.mark.anyio
async def test_each_pool_provisions_and_reads_its_own_credential_s_forge() -> None:
    """Pool a's runner is minted on forge a, never forge b, and vice versa — the routing
    `_group()` does has to land on the right forge, not just any forge."""
    spec_a = make_spec(name="a", target=REPO, min_idle=1, max_runners=1)
    spec_b = make_spec(name="b", target=OTHER, min_idle=1, max_runners=1)
    service, forge_a, forge_b, _repository = _two_credentials(spec_a, spec_b)

    await service.tick()

    assert len(forge_a.minted) == 1
    assert len(forge_b.minted) == 1
    assert forge_a.minted[0].startswith("ghspot-")
    assert forge_b.minted[0].startswith("ghspot-")


@pytest.mark.anyio
async def test_a_pool_naming_an_unknown_credential_is_refused_not_crashed_into() -> None:
    """Reload can swap pools without a restart; it cannot introduce a credential the daemon
    was never given a token or App key for."""
    spec_a = make_spec(name="a", target=REPO)
    service, _forge_a, _forge_b, _repository = _two_credentials(spec_a, make_spec(name="b"))

    unknown = PoolConfiguration(spec=make_spec(name="c"), template=TEMPLATE, credential="ghost")

    with pytest.raises(GhSpotError, match="ghost"):
        service.replace_pools([unknown])
