<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
    <img alt="Turngreen" src="docs/assets/banner-light.svg" width="420">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/jleeh/turngreen/actions/workflows/test.yml"><img alt="tests" src="https://github.com/jleeh/turngreen/actions/workflows/test.yml/badge.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3f8a5e">
  <img alt="Linux and macOS" src="https://img.shields.io/badge/platform-linux%20%7C%20macos-767a75">
  <img alt="No required Python packages" src="https://img.shields.io/badge/Python_dependencies-none-3f8a5e">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-767a75"></a>
</p>

**Delegate coding work to local models.** Your lead agent, or you, hands over a task. A model on your own hardware does it in a separate Git worktree, with its commands in a sandbox, and you get back a branch to review. Turngreen queues the jobs, runs several at once, and checks each result before it reports a pass. You decide what to merge.

It works with any OpenAI-compatible endpoint that supports tool calls, so a hosted model works too.

Use the CLI, an MCP client, or the HTTP API. The watch page shows each worker’s edits and test results as they happen.

**Alpha** · [Quick start](#quick-start) · [Configuration](docs/CONFIG.md) · [Security model](docs/ARCHITECTURE.md#security-model) · [Contributing](CONTRIBUTING.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/watch-dark.png">
  <img alt="The Turngreen watch page: four jobs run side by side, with the queue and the lead's board on the left" src="docs/assets/watch-light.png">
</picture>

## Try the dashboard

From a source checkout, run the demo with Python 3.11 or later.

```sh
python3 scripts/demo.py
```

Open the printed URL. The demo uses synthetic jobs in a temporary directory. It needs no model, API key, or project repository. Press Ctrl+C to stop it.

## Quick start

For real jobs you need Python 3.11+, Git, and an OpenAI-compatible model endpoint that supports tool calls. Turngreen runs commands through [bubblewrap](https://github.com/containers/bubblewrap) on Linux or `sandbox-exec` on macOS. Linux needs working unprivileged user namespaces, which Ubuntu 24.04 blocks by default. Test with `bwrap --ro-bind / / true`. If it fails, see [Troubleshooting](docs/CONFIG.md#troubleshooting).

### Install from source

```sh
git clone https://github.com/jleeh/turngreen.git
cd turngreen
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
turngreen --version
```

### Connect a model

Create `~/.turngreen/config.toml` with your endpoint and the model name it serves. The [example configuration](examples/config.toml) also shows how to use an environment variable for a hosted API key.

```toml
url = "http://127.0.0.1:8000/v1"
model = "your-model-name"
max_runs = 1
```

Start the scheduler in this terminal. In another terminal, activate the same environment and run `turngreen watch` if you want the dashboard.

```sh
turngreen dispatch
```

The scheduler waits for 12 GB of available memory by default. If a job stays queued, check `~/.turngreen/queue/dispatch.log` and the [memory and concurrency settings](docs/CONFIG.md#core-keys).

### Submit a first job

In another terminal with the environment active, create a disposable Git repository. The example uses only Python’s standard library.

```sh
repo=$(mktemp -d)
git -C "$repo" init -q
printf 'def add(a, b): return a - b\n' > "$repo/calc.py"
printf 'from calc import add\nassert add(2, 3) == 5\nassert add(-1, 4) == 3\n' > "$repo/check.py"
git -C "$repo" add calc.py check.py
git -C "$repo" -c user.name=Example -c user.email=example@example.invalid commit -qm "Add failing check"

turngreen jobs delegate --name fix-add --repo "$repo" --owned calc.py \
    --check "python3 check.py" --brief "Fix add() to return the sum of its arguments."
turngreen jobs wait fix-add --timeout 600
turngreen jobs diff fix-add
```

Look for `pass` and review the diff on `turngreen/fix-add`. The original checkout still contains the failing version. If the job fails, use `turngreen jobs retry fix-add --feedback "Check both sums in check.py."`. Each new job needs a unique name.

## How a job runs

A job combines a brief, a repository, an edit scope, and a check command.

1. Turngreen makes a git worktree for the job on a new branch, `turngreen/<name>`. Your working tree and your other branches do not change.
2. Turngreen runs the check once. The check must fail. If it passes, there is nothing to do, and the job ends as `already_passes`.
3. Turngreen runs each guard command (a test that must not break) at the base commit. It records which tests already fail there.
4. The worker model reads code, edits its owned files, and runs the check. It can edit only the owned files. Commands use the configured sandbox by default.
5. When the worker calls `finish`, Turngreen runs the check again itself. The job passes only if the check passes, no guard has a new failing test, and every required export exists.
6. Turngreen commits the result on the job branch. You read the diff and merge it yourself.

When a check fails, Turngreen commits the last usable state as work in progress. If the last edit broke the code, Turngreen first restores the owned files to the last state that ran without a crash. If Git cannot save the edits, the job fails with a `commit_error` and Turngreen keeps the checkout for recovery.

For large repositories, set `cleanup_worktrees = true` at the top of the deployment’s `config.toml`. Turngreen can then release each finished checkout while keeping its branch, logs, and review diff. Use `--keep-worktree` for a job you want to inspect in place. See [worktree cleanup](docs/CONFIG.md#worktree-cleanup) for scratch files and recovery.

During a run, Turngreen also pushes the model toward edits. If the model reads for too long without an edit, it gets a reminder. Later, the read-only tools are locked until it edits. You can send a hint to a running job at any time.

Turngreen also flags a stalled job. Progress is a check that shows numbers that the job did not show before. If a job makes no progress for 6 check calls, 120 turns, or 20 minutes, Turngreen writes `stalled/<name>` in its home folder and asks the model to write a diagnosis. A hint clears the flag and stops new flags for 30 turns. You can change these limits in the configuration.

## Use it from Claude Code (MCP)

Register the server with Claude Code. Other MCP clients can start `turngreen mcp` over stdio.

```sh
claude mcp add turngreen -- turngreen mcp
```

If your configuration is not in `~/.turngreen`, add `-e TURNGREEN_HOME=/path/to/home` before `--`.

| Tool | What it does |
|---|---|
| `delegate` | Queue a job: name, repo, owned files, check, brief, and optional guards and env. |
| `status` | Get the state of one job. |
| `list` | List every job and its state. |
| `wait` | Wait until the first of several jobs ends, and return its status. |
| `diff` | Get the changes of a job. |
| `hint` | Send a note to a running worker. The model gets it on its next turn. |
| `cancel` | Stop a queued or running job. The worktree stays for `diff`. |
| `retry` | Queue a new attempt of a finished job, with your feedback added to the brief. |

A job ends as `pass`, `fail`, `setup_error`, `already_passes`, `cancelled`, or `lost`.

## HTTP API

`turngreen watch` serves the watch page and a JSON API on 127.0.0.1. When it starts, it prints a link that ends in `#key=...`. Open that link once to use the hint, cancel, and retry buttons. The page keeps the key in your browser. Without the key, the page is read-only.

| Method and path | What it does |
|---|---|
| `GET /v1/jobs` | List jobs. |
| `POST /v1/jobs` | Delegate a job. The body has the same fields as the MCP `delegate` tool. |
| `GET /v1/jobs/<name>` | Get the status of a job. |
| `GET /v1/jobs/<name>/diff` | Get the diff of a job. |
| `POST /v1/jobs/<name>/hint` | Send a hint: `{"text": "..."}`. |
| `POST /v1/jobs/<name>/cancel` | Cancel a job. |
| `POST /v1/jobs/<name>/retry` | Retry a job: `{"feedback": "..."}`. |
| `GET /v1/wait?names=a,b&timeout=600` | Wait for the first of the jobs to end. |

A write request (POST) must come from the local machine and send a JSON object. Use `{}` to cancel a job. Include the token from `~/.turngreen/api_token` in the `X-Turngreen-Token` header.

```sh
curl -H "X-Turngreen-Token: $(cat ~/.turngreen/api_token)" -H "Content-Type: application/json" \
    -d '{"text": "Read check.py first."}' http://127.0.0.1:8777/v1/jobs/fix-add/hint
```

## The watch page

Open the link that `turngreen watch` printed to watch the jobs. Each running job has a pane that shows the turns of the model, its tool calls, its edits, and its check results as they happen. A pane has buttons for hint and cancel while the job runs, and for diff and retry when it ends. The page also shows health flags, for example a job that reads for many turns without an edit.

The server pushes job and queue updates over Server-Sent Events.

## Configuration

All configuration is in `~/.turngreen/config.toml`. To use a different folder, set `TURNGREEN_HOME`. To use a different file, set `TURNGREEN_CONFIG`. Environment variables override the file. See [docs/CONFIG.md](docs/CONFIG.md) for each key. The file also holds:

- Model profiles: the server URL, API key variable, and tuning for each model.
- Custom tools that a job enables with `--tool NAME`, for example a headless renderer.
- Sandbox profiles for each repository.
- Health flag patterns, and optional GPU and engine statistics for the watch page.

## Security

Workers run model-generated code. The default sandbox limits writes, hides most of your home directory, and blocks network access for worker commands. The worker can still read the project and send file contents and check output to the configured model. This includes files that Git ignores, such as `.env`, and `.git/config`, which can hold a token in a remote URL. Keep secrets outside the repository and treat job logs, watch links, and API tokens as sensitive. On a shared machine, other local users can read jobs through the watch page while it runs.

Review the [security model](docs/ARCHITECTURE.md#security-model) before enabling web tools, additional mounts, or custom tools that run outside the sandbox. Report security issues privately using [SECURITY.md](SECURITY.md).

## Development

Run `python3 tests/parallel.py -j 4` from the checkout. The tests use a local mock model. See [CONTRIBUTING.md](CONTRIBUTING.md) for system prerequisites and [the architecture guide](docs/ARCHITECTURE.md) for the code layout.

## License

MIT. See [LICENSE](LICENSE).
