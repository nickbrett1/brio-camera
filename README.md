# brio-camera

The camera half of the window viewer: `ustreamer` plus a small stdlib status
server, in one container, on the box with the Brio on it.

## What this is

Two processes in one image, because the 4K view test needs the device
*exclusively* - splitting them across containers would mean handing one of them
the Docker socket or `systemctl` over dbus.

| Port | Owner | Serves |
|---|---|---|
| 8080 | `ustreamer` | `/stream` (MJPEG), `/snapshot` (one frame), `/state` (its own state) |
| 8081 | `brio-health` | `/` (health JSON), `/healthz` (HEALTHCHECK), `POST /viewtest`, `/viewtest/latest.jpg`, `GET`/`POST /resolution` |

`brio-health` is also the supervisor: it starts `ustreamer` as a child, restarts
it 3 s after an unexpected exit, and for a view test it stops the child, runs the
one-shot `v4l2-ctl` 3840x2160 capture, restores 1080p and starts it again. One
`POST /viewtest` is the whole contract - the consumer never models the box's
process state.

The health JSON is what `ustreamer`'s `/state` cannot know:

```json
{"cpu_temp_c": 39.1, "load1": 0.07, "disk_free_gb": 213, "nic": "enxec1ac315bb98",
 "nic_mbps": 1000, "camera_present": true, "brio_usb_speed": "5000M"}
```

`GET /` answers 200 even with no camera, because it is the diagnostics surface;
`/healthz` answers 503 without one, so `docker ps` shows `unhealthy` instead of a
container that looks fine and serves nothing.

### The `ustreamer` block

`GET /` (and `GET /resolution`, and the switch response) also carries the
supervisor's view of the child process:

```json
"ustreamer": {"running": true, "pid": 2754, "uptime_s": 26.5, "restarts": 0, "switches": 6}
```

| Field | Meaning |
|---|---|
| `running` | the child is alive right now |
| `pid` | its pid while running, else `null` |
| `uptime_s` | seconds since the current child started, else `null` |
| `restarts` | **unexpected recoveries only**: ustreamer died on its own and was brought back. This is the alarm-shaped number. |
| `switches` | deliberate resolution switches: a `POST /resolution` that stopped/started the child on request. Normal work; never a health signal. |

Both counters are always present and are integers (never `null`). They are
separate because the previous single counter merged "you asked for this" with
"this broke": every hd↔4k flip cost two increments, so the health strip lit
amber during perfectly healthy use and the number could not be alarmed on. A
view test's stop/start (`exclusive()`) counts as neither. Consumers should
treat a missing `switches` as 0 so an older brio still renders.

### Resolution switch

`GET /resolution` reports what ustreamer's own `/state` says (and `mode:
"custom"` when it matches neither mode). `POST /resolution` with
`{"mode": "hd"}` or `{"mode": "4k"}` writes the choice to
`/state/resolution.json`, restarts ustreamer with `--resolution`, and polls
`/state` until the new size is reported before answering 200. A switch that
does not come back is a 503 that says what ustreamer is doing; a state file
that cannot be written is reported as `"persisted": false`. The file lives on
a host mount (below), so the choice survives a container recreate and a reboot.

## Deploy

At `/srv/docker/brio-camera/compose.yaml` on the host with the camera:

```bash
docker compose up -d
```

The compose file passes `/dev` through with a cgroup rule for the V4L2 major
(`c 81:* rmw`) rather than pinning `/dev/video0`, so the container starts with
the camera unplugged and survives a replug. `group_add: [video]` is required:
the nodes are `root:video 0660`, and without it the camera is visible and
unopenable. Watchtower picks the image up under `scope=nick`.

**Almost nothing on this host persists.** `/data` is a 64 MB tmpfs. The only
image the container writes is the 4K view-test JPEG, and its job is to be
fetched: `camera-viewer` pulls it over HTTP and stores it on `ryzen`, which is
the one place images live. The newest three captures are kept so
`/viewtest/latest.jpg` answers between tests; a restart clears the mount, and
the viewer's gallery is unaffected because its copy was already made.

The exception is the resolution choice: `/srv/docker/brio-camera/state` on the
host is mounted at `/state`, and `resolution.json` there is read at startup.
That is what makes a 4K switch survive a reboot.

Full design, measurements and the state of the view test:
`projects/highway-traffic/camera-viewer-app.md` in the notes vault.

## Capabilities

This project includes the following capabilities:

- **Doppler Secrets Management**: Integrates Doppler for secure secrets management. Enables the various MCP servers that rely on privileged tokens to access their services (e.g. Buildkite, GitHub, SonarQube).
- **AI Coding Agents**: Sets up the AI coding agents in the devcontainer: goose (config, MCP servers and spec-first recipes) plus the Antigravity CLI.
- **Container Agent**: Every generated devcontainer brings up and registers its own a2a-goose agent (`<repo>-dev`), reached over the tailnet by the LiteLLM proxy; reuses the a2a-goose GitHub release channel, so the container has the same self-update path as a host.
- **Secret Scanning (gitleaks)**: Required on every project: gitleaks scans staged changes in a pre-commit hook and the full history in CI. Free, offline, no account and no quota.
- **Docker**: Adds Docker support for containerised builds and tooling.
- **Python DevContainer**: Sets up a VS Code DevContainer with Python environment.
- **Ruff (Python code quality)**: Adds fast, zero-configuration Python linting with Ruff (rules live in pyproject.toml [tool.ruff]). Lint locally with `ruff check`. Requires a Python devcontainer. The generated CI pipeline also runs `ruff check`.
- **Docker Container**: Containerize the project and publish to the GitHub Container Registry (GHCR) for deployment to a NAS or self-hosted host via Docker Compose. Mutually exclusive with other deployment systems. Set `workload: batch` for a scheduled job image (runs and exits; no port, no healthcheck, no Watchtower) instead of a long-running service.
- **Buildkite Integration**: Runs CI on a self-hosted Buildkite agent instead of a metered cloud fleet. The pipeline and its GitHub webhook are created during generation, so there is no manual "set up project" step. It can coexist with an existing CI provider, so a repository can migrate without a flag day.
- **Dependabot**: Configures Dependabot for automated dependency updates.

## Setup

1. Clone the repository
2. Create a virtualenv and install the package with dev extras:

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -e ".[dev]"
   ```

3. Run the checks:

   ```bash
   ruff check src tests
   pytest -v
   ```

## Secret scanning

Every commit is scanned for credentials by `gitleaks`, and CI scans the
**full history**. The local hook is convenience; CI is the gate you cannot skip
with `git commit --no-verify`.

```bash
scripts/setup-git-hooks.sh   # installs gitleaks and sets core.hooksPath
```

If a commit is blocked, **rotate the credential first** — a finding means it may
already be exposed. Then remove it from the staged changes and commit again.

Only for a verified false positive, add its fingerprint to `.gitleaksignore`,
which is a committed and reviewable diff. Never bypass the hook with
`--no-verify`: it leaves no record and the next commit is unscanned too.

This is detection, not storage (Doppler holds secrets) and not rotation (that is
a human step). Allowlist edits in `.gitleaks.toml` are reviewable changes on
purpose.

## Doppler

This project uses Doppler for secrets from the shared `common` project
(config `dev`) — no per-repo Doppler project is created. First use (links
the shared project and `dev` config):

```bash
doppler setup --project common --config dev
```

If your repo needs app-specific secrets that shouldn't live in the shared
`common` project, regenerate it with the doppler capability set to
`projectStrategy: "new"` to get a dedicated project.

The Doppler CLI is installed in the devcontainer — it must be on PATH for the
VS Code extension and `doppler run` to work. Auth is persisted via the host
`~/.doppler` bind-mount.

### Env-var precedence (read this if `doppler run` hits the wrong project)

Doppler resolves its target as **environment variables > `doppler.yaml` >
`~/.doppler` scoped config**. If your shell — or the session that launched
the devcontainer (e.g. an agent runtime) — exports `DOPPLER_PROJECT` /
`DOPPLER_CONFIG` / `DOPPLER_ENVIRONMENT`, those silently override this
repo's `doppler.yaml` and every `doppler` command targets the wrong
project. The devcontainer's post-create setup pins this repo's context
(`common`/`dev`) in `~/.bashrc` and `~/.zshrc` and warns at
setup if resolution still mismatches. To force the correct context manually:

```bash
unset DOPPLER_PROJECT DOPPLER_CONFIG DOPPLER_ENVIRONMENT
doppler setup --no-interactive --project common --config dev
```

## Deployment

See `deploy/README.md` for the deployment runbook (Buildkite -> GHCR ->
Watchtower -> Docker host). Deploy with:

```bash
docker compose up -d
```

## The container's agent

This devcontainer brings up its own `a2a-goose` agent, registered in the hub as
`brio-camera-dev` - one agent per repo, so a restart reclaims the same entry
instead of adding a second one. Turns are billed through the LiteLLM proxy
configured in Doppler (`LITELLM_BASE_URL`).

```bash
scripts/agent-dev.sh start    # write secrets + config, fetch the launcher, run it
scripts/agent-dev.sh status   # running or not, the card URL, the log tail
scripts/agent-dev.sh stop     # SIGTERM, wait for a clean deregister, confirm gone
```

`start` runs from the devcontainer's post-start hook, so the agent is normally
already up when you arrive. It fails open: with no network on a first start it
prints why it did not start and leaves the project usable. Secrets come from
Doppler into `~/.config/a2a-goose/env` (mode 0600) and never into the image or
`containerEnv`.

## Generated by genproj

This project was generated using the genproj tool.
