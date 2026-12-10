"""Thread pools for the blocking SDKs.

The Docker SDK and ``sqlite3`` are synchronous, so their calls run on threads.
``asyncio.to_thread`` would put all of them on the loop's default pool, ``min(32, cores + 4)``
threads, where a burst of one kind queues every other kind behind it. A ``docker stats``
sample takes one to two seconds, and an open dashboard asks for one per running container:
on a four-core host, a few dashboards were enough to hold up the reconciler's own Docker and
SQLite calls. Each kind of call gets its own pool instead, so it can only queue behind its own.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

T = TypeVar("T")


class Workers:
    """A named, bounded thread pool that async code can hand blocking calls to."""

    def __init__(self, name: str, threads: int) -> None:
        self.name = name
        self.threads = threads
        self._executor = ThreadPoolExecutor(
            max_workers=threads, thread_name_prefix=f"ghspot-{name}"
        )

    async def run(self, function: Callable[..., T], /, *args: Any) -> T:
        """Run ``function(*args)`` on this pool, like ``asyncio.to_thread`` does on the default.

        The caller's context variables go with it, as they do with ``to_thread``, so log lines
        written on the thread keep the fields bound around the call.
        """
        loop = asyncio.get_running_loop()
        context = contextvars.copy_context()
        call = functools.partial(context.run, function, *args)
        return await loop.run_in_executor(self._executor, call)


#: The reconciler's Docker calls: create, stop, inspect, list, logs, prune.
DOCKER = Workers("docker", threads=8)

#: `docker stats` samples for the API and the CLI. Slow, and asked for in bursts.
DOCKER_USAGE = Workers("docker-usage", threads=4)

#: Every SQLite operation. Writes to one file serialize anyway; reads from the CLI and the API
#: run beside them thanks to WAL.
SQLITE = Workers("sqlite", threads=4)
