"""The SQLite projection.

What matters here is that a record survives a round trip intact, and that losing the file is
survivable — the reconciler rebuilds from Docker and the forge either way.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ghspot.domain.model.events import RunnerRegistered, RunnerRetired
from ghspot.domain.model.job import WorkClass
from ghspot.domain.model.labels import LabelSet
from ghspot.domain.model.queue import (
    HostPressure,
    PoolPressure,
    QueueEntry,
    QueueSnapshot,
    WaitReason,
)
from ghspot.domain.model.runner import Runner, RunnerId, RunnerState
from ghspot.domain.model.target import RepositoryTarget
from ghspot.infrastructure.persistence.sqlite import (
    SqliteEventLog,
    SqliteQueueSnapshots,
    SqliteRunnerLogs,
    SqliteRunnerRepository,
)

REPO = RepositoryTarget("tguisep", "gh-spot-docker-runners")
T0 = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def repository(tmp_path: Path) -> SqliteRunnerRepository:
    return SqliteRunnerRepository(tmp_path / "state.db")


@pytest.fixture
def events(tmp_path: Path) -> SqliteEventLog:
    return SqliteEventLog(tmp_path / "state.db")


def make_runner(runner_id: str = "r1", **overrides: object) -> Runner:
    defaults: dict[str, object] = {
        "id": RunnerId(runner_id),
        "name": f"ghspot-default-{runner_id}",
        "pool": "default",
        "target": REPO,
        "labels": LabelSet.of("self-hosted", "linux", "x64"),
        "created_at": T0,
        "state": RunnerState.IDLE,
        "state_changed_at": T0,
        "github_runner_id": 42,
        "container_id": "c0ffee",
    }
    defaults.update(overrides)
    return Runner(**defaults)  # type: ignore[arg-type]


async def test_a_runner_survives_a_round_trip(repository: SqliteRunnerRepository) -> None:
    original = make_runner(current_job_id=777)

    await repository.save(original)
    restored = await repository.get(RunnerId("r1"))

    assert restored is not None
    assert restored.id == original.id
    assert restored.name == original.name
    assert restored.target == REPO
    assert restored.labels.as_list() == ["self-hosted", "linux", "x64"]
    assert restored.state is RunnerState.IDLE
    assert restored.created_at == T0
    assert restored.github_runner_id == 42
    assert restored.container_id == "c0ffee"
    assert restored.current_job_id == 777


async def test_saving_the_same_runner_twice_updates_it(
    repository: SqliteRunnerRepository,
) -> None:
    """Every tick re-saves the runners it observed; this must not accumulate rows."""
    runner = make_runner()
    await repository.save(runner)

    runner.assign_job(5, at=T0)
    await repository.save(runner)

    assert len(await repository.list_for_pool("default")) == 1
    restored = await repository.get(RunnerId("r1"))
    assert restored is not None and restored.state is RunnerState.BUSY


async def test_active_runners_exclude_the_terminal_ones(
    repository: SqliteRunnerRepository,
) -> None:
    await repository.save(make_runner("live", state=RunnerState.IDLE))
    await repository.save(make_runner("done", state=RunnerState.RETIRED))
    await repository.save(make_runner("bad", state=RunnerState.FAILED))

    assert {str(r.id) for r in await repository.list_active()} == {"live"}


async def test_runners_are_listed_per_pool(repository: SqliteRunnerRepository) -> None:
    await repository.save(make_runner("a", pool="default"))
    await repository.save(make_runner("b", pool="heavy"))

    assert {str(r.id) for r in await repository.list_for_pool("heavy")} == {"b"}


async def test_getting_and_deleting_an_unknown_runner_is_quiet(
    repository: SqliteRunnerRepository,
) -> None:
    assert await repository.get(RunnerId("nobody")) is None
    await repository.delete(RunnerId("nobody"))


async def test_deleting_removes_the_record(repository: SqliteRunnerRepository) -> None:
    await repository.save(make_runner())

    await repository.delete(RunnerId("r1"))

    assert await repository.get(RunnerId("r1")) is None


async def test_pruning_keeps_recent_history_and_never_touches_live_runners(
    repository: SqliteRunnerRepository,
) -> None:
    for index in range(10):
        await repository.save(
            make_runner(
                f"old{index}",
                state=RunnerState.RETIRED,
                state_changed_at=datetime(2026, 8, 26, 12, index, tzinfo=UTC),
            )
        )
    await repository.save(make_runner("live", state=RunnerState.IDLE))

    removed = await repository.prune(keep_last=3)

    assert removed == 7
    assert len(await repository.list_for_pool("default", include_terminal=True)) == 4
    assert await repository.get(RunnerId("live")) is not None


async def test_a_pool_lists_its_live_runners_unless_asked_for_history(
    repository: SqliteRunnerRepository,
) -> None:
    """Every tick reads this for every pool. Filtering history out in SQL keeps that read
    the size of the fleet, not the size of everything the pool ever ran."""
    await repository.save(make_runner("gone", state=RunnerState.RETIRED))
    await repository.save(make_runner("broken", state=RunnerState.FAILED))
    await repository.save(make_runner("live", state=RunnerState.IDLE))

    live = await repository.list_for_pool("default")
    everything = await repository.list_for_pool("default", include_terminal=True)

    assert [str(r.id) for r in live] == ["live"]
    assert {str(r.id) for r in everything} == {"gone", "broken", "live"}


async def test_the_database_is_created_on_first_use(tmp_path: Path) -> None:
    """No install step: the daemon makes its own state directory."""
    path = tmp_path / "nested" / "deeper" / "state.db"
    repository = SqliteRunnerRepository(path)

    await repository.save(make_runner())

    assert path.exists()


async def test_a_wiped_database_costs_history_not_correctness(tmp_path: Path) -> None:
    """The claim the architecture rests on, made concrete."""
    path = tmp_path / "state.db"
    repository = SqliteRunnerRepository(path)
    await repository.save(make_runner())

    for leftover in tmp_path.glob("state.db*"):
        leftover.unlink()
    fresh = SqliteRunnerRepository(path)

    assert list(await fresh.list_active()) == []
    await fresh.save(make_runner("adopted"))
    assert len(await fresh.list_active()) == 1


# ---------------------------------------------------------------- events


async def test_events_round_trip_with_their_fields(events: SqliteEventLog) -> None:
    await events.append(
        [
            RunnerRegistered(
                occurred_at=T0,
                runner_id="r1",
                runner_name="ghspot-default-r1",
                github_runner_id=42,
                target=REPO,
            ),
            RunnerRetired(occurred_at=T0, runner_id="r1", reason="job finished"),
        ]
    )

    recent = list(await events.recent())

    assert [type(event).__name__ for event in recent] == ["RunnerRetired", "RunnerRegistered"]
    registered = recent[1]
    assert isinstance(registered, RunnerRegistered)
    assert registered.github_runner_id == 42
    assert registered.target == REPO
    assert registered.occurred_at == T0


async def test_appending_nothing_is_a_no_op(events: SqliteEventLog) -> None:
    await events.append([])
    assert list(await events.recent()) == []


async def test_the_event_log_doubles_as_the_publisher(events: SqliteEventLog) -> None:
    """The reconciler publishes; the store is one thing that can receive."""
    await events.publish([RunnerRetired(occurred_at=T0, runner_id="r1", reason="done")])

    assert len(list(await events.recent())) == 1


async def test_recent_is_capped(events: SqliteEventLog) -> None:
    await events.append(
        [RunnerRetired(occurred_at=T0, runner_id=f"r{n}", reason="done") for n in range(20)]
    )

    assert len(list(await events.recent(limit=5))) == 5


@pytest.mark.anyio
async def test_a_pruned_runner_takes_its_log_with_it(tmp_path: Path) -> None:
    """The cascade is the retention policy. Without it the logs table outlives the records it
    describes and grows forever, with nothing pointing at the rows to delete."""
    path = tmp_path / "state.db"
    runners = SqliteRunnerRepository(path)
    logs = SqliteRunnerLogs(path)

    runner = make_runner(state=RunnerState.RETIRED)
    await runners.save(runner)
    await logs.store(runner.id, "the last thing it said")
    assert await logs.fetch(runner.id) == "the last thing it said"

    await runners.delete(runner.id)

    assert await logs.fetch(runner.id) is None


@pytest.mark.anyio
async def test_a_log_too_large_to_keep_is_kept_from_the_end(tmp_path: Path) -> None:
    """A job printing a megabyte a minute must not grow the projection without bound, and the
    interesting part of a failure is the end."""
    path = tmp_path / "state.db"
    runners = SqliteRunnerRepository(path)
    logs = SqliteRunnerLogs(path)
    runner = make_runner()
    await runners.save(runner)

    await logs.store(runner.id, "x" * (SqliteRunnerLogs.MAX_BYTES * 2) + "THE END")

    kept = await logs.fetch(runner.id)
    assert kept is not None
    assert kept.endswith("THE END")
    assert len(kept.encode("utf-8")) <= SqliteRunnerLogs.MAX_BYTES


# ---------------------------------------------------------------- the queue snapshot


def make_snapshot() -> QueueSnapshot:
    return QueueSnapshot(
        taken_at=T0,
        entries=(
            QueueEntry(
                job_id=991,
                run_id=55,
                repository=str(REPO),
                workflow="ci",
                job_name="test (3.13)",
                labels=("self-hosted", "linux"),
                queued_at=T0,
                url="https://github.com/tguisep/gh-spot-docker-runners/actions/runs/55/job/991",
                work_class=WorkClass.DEFAULT_BRANCH,
                urgency=10,
                pool="default",
                priority=7,
                position=2,
                reason=WaitReason.POOL_AT_CAPACITY,
                detail="pool is at max_runners=4 with 4 up",
            ),
        ),
        pools=(
            PoolPressure(
                pool="default",
                target=str(REPO),
                priority=7,
                queued=1,
                available=0,
                active=4,
                max_runners=4,
                launching=0,
                wanted=1,
                blocked_by="pool is at max_runners=4 with 4 up",
            ),
        ),
        host=HostPressure(
            cpu_percent=42.5,
            cpu_high_water=85.0,
            io_percent=96.0,
            io_high_water=90.0,
            containers_running=4,
        ),
        notes=("[default] 1 queued job(s) with no runner available",),
        unreadable=("tguisep/private",),
    )


@pytest.mark.anyio
async def test_a_queue_snapshot_survives_the_round_trip(tmp_path: Path) -> None:
    store = SqliteQueueSnapshots(tmp_path / "state.db")

    await store.record(make_snapshot())

    read = await store.latest()
    assert read == make_snapshot()


@pytest.mark.anyio
async def test_only_the_latest_reading_is_kept(tmp_path: Path) -> None:
    """One slot, on purpose: the question asked of a queue is what is waiting *now*."""
    store = SqliteQueueSnapshots(tmp_path / "state.db")
    await store.record(make_snapshot())

    newer = QueueSnapshot(taken_at=datetime(2026, 8, 26, 13, 0, tzinfo=UTC))
    await store.record(newer)

    read = await store.latest()
    assert read is not None
    assert read.taken_at == newer.taken_at
    assert read.entries == ()


@pytest.mark.anyio
async def test_no_reading_yet_is_none_rather_than_an_empty_queue(tmp_path: Path) -> None:
    """The two mean opposite things, and the readers render them differently."""
    store = SqliteQueueSnapshots(tmp_path / "state.db")

    assert await store.latest() is None


@pytest.mark.anyio
async def test_a_document_from_another_schema_reads_as_no_snapshot(tmp_path: Path) -> None:
    """Losing one reading costs a few seconds of visibility. Raising would cost the page."""
    path = tmp_path / "state.db"
    store = SqliteQueueSnapshots(path)
    await store.record(make_snapshot())

    with store.session() as connection:
        connection.execute("UPDATE queue_snapshot SET document = '{\"nope\": 1}' WHERE id = 1")

    assert await store.latest() is None


@pytest.mark.anyio
async def test_a_work_class_this_version_does_not_know_reads_as_a_branch_push(
    tmp_path: Path,
) -> None:
    """Written by a newer daemon against the same file. Degrading to `branch` claims nothing
    about who is waiting, so it cannot mislead the reader either way."""
    path = tmp_path / "state.db"
    store = SqliteQueueSnapshots(path)
    await store.record(make_snapshot())

    with store.session() as connection:
        connection.execute(
            "UPDATE queue_snapshot SET document = replace(document, "
            '\'"work_class": "default-branch"\', \'"work_class": "hotfix"\')'
        )

    read = await store.latest()
    assert read is not None
    assert read.entries[0].work_class is WorkClass.BRANCH


class _Tracked(sqlite3.Connection):
    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


@pytest.mark.anyio
async def test_every_operation_closes_its_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open connection holds file descriptors until the garbage collector runs."""
    opened: list[_Tracked] = []
    connect = sqlite3.connect

    def recording(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, factory=_Tracked, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", recording)
    repository = SqliteRunnerRepository(tmp_path / "state.db")

    await repository.save(make_runner())
    await repository.get(RunnerId("r1"))
    with pytest.raises(sqlite3.IntegrityError):
        await repository._run(
            lambda connection: connection.execute("INSERT INTO runners (id) VALUES (NULL)")
        )

    assert len(opened) == 4  # schema, save, get, the failed insert
    assert all(connection.closed for connection in opened)
