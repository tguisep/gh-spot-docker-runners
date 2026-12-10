---
title: "Troubleshooting"
description: "Symptoms, what causes them, and what to do."
---

| Symptom | Cause | Fix |
|---|---|---|
| Jobs stay queued, no container | Several causes, and they need different fixes | `ghspot queue` names the one — see [the queue](../../guides/operate/queue/) |
| `ghspot queue` shows nothing at all | The daemon has not written a reading | It is not running, or has not finished its first tick. The heading says which |
| Nothing starts, every pool has room | The host is at a high-water mark | `ghspot queue` names which: cpu, memory, disk full, or disk busy |
| Runner shows `Offline` on github.com | Normal between ticks | Leave it. Persisting past a few ticks → check `tick.error` |
| `tick.error` with `launch failed` | GitHub refused the registration | The message says why: often the runner group, or a permission the credential lacks |
| `tick.error` with `not online after 300s of booting` | The runner process never connected | `ghspot runner logs <ref>` shows its last lines |
| Daemon exits immediately, `status=78/CONFIG` | Configuration or credential | `ghspot config validate` names the field, `ghspot doctor` the credential |
| `tick.error` with `could not reach the Docker daemon` | Docker is down or still starting | Start Docker. The daemon keeps running and carries on once Docker answers |
| `ImageNotFoundError` for an image built on this host | It was never built here, or was removed | `ghspot image build <variant>`, as the message says. The pull it starts fails, as expected |
| `ImageNotFoundError` for a registry image | It is not on this host yet, and is being pulled | Wait for the pull. `the last pull failed` → check the name, and `docker login` as the daemon's user |
| `[pool] gave up after Ns` | One pool's share of a tick overran its deadline: a hung Docker or GitHub call | Usually clears on the next tick. Persisting → check `docker info` and GitHub's status |
| Jobs cannot run `docker` | Socket off, or wrong `DOCKER_GID` in the image | `docker_socket = true`; rebuild the image on this host |
| `ghspot: command not found` | `uv sync` installs to `.venv/`, not `PATH` | `uv run ghspot`, or `uv tool install .` |

Anything with a message of its own, by area:

| Page | Covers |
|---|---|
| [Credentials](credentials/) | `token is readable by other users`, `could not read the token ... Permission denied`, `GitHub rejected the app assertion`, `ForgeRateLimitedError` |
| [Configuration and the service](service/) | A change that does nothing, a unit that failed and does not restart, `/ui` 404, `the runner image sources are not installed`, `pip: command not found` |
| [Logs](logs/) | An empty log pane, "no job found", a job whose runner vanished |

