# Architecture

Turngreen sits between a lead agent and one or more worker models. The lead agent decides what to build and reviews the result. A worker model does one small task at a time in its own git worktree. Turngreen runs the gates, keeps the state of each job, and shows the runs on a watch page.

## Parts

```
lead ──MCP / HTTP / CLI──▶ turngreen
                            ├─ jobs        queue, status, wait, diff, hint, cancel, retry   (turngreen/jobs.py)
                            ├─ dispatch    launches queued jobs when a slot is free         (turngreen/dispatch.py)
                            ├─ worker      one job: worktree, gates, tool loop, verdict     (turngreen/worker.py)
                            ├─ sandbox     bubblewrap or Seatbelt profile for each command  (turngreen/sandbox.py)
                            ├─ health      flags for runs that look stuck                   (turngreen/health.py)
                            ├─ watch       watch page, HTTP API, Server-Sent Events          (turngreen/watch/)
                            └─ mcp         MCP server over stdio                            (turngreen/mcp.py)
```

All configuration comes from `turngreen/config.py`. The order is: environment variable, then the configuration file, then the default.

## State

Turngreen has no database. Files hold the state of each job:

| Path under the home folder | What it holds |
|---|---|
| `queue/<name>.json` | A job spec that waits for a slot. |
| `queue/launched/<name>.json` | The spec of a job that the dispatcher started. |
| `live/<name>.jsonl` | The event log of a run: turns, tool calls, checks, the end. |
| `logs/<name>.result.json` | The summary of a finished run. |
| `logs/<name>.worker.json` | The worker PID and a unique run ID recorded at launch. |
| `locks/<name>` | The dispatcher and cancellation code lock this file during the handoff. |
| `hints/<name>` | Hints that wait for the next turn of the model. |
| `cancelled/<name>` | A marker for a cancelled job. |
| `stalled/<name>` | A marker for a job that makes no progress. Its text gives the time, the reason, and the turn of the last progress. A hint clears it. |
| `wt/<name>` | The job checkout, which [optional cleanup](CONFIG.md#worktree-cleanup) can release at completion. |
| `artifacts/<name>-…/` | Scratch and report files retained when releasing the checkout. |

A spec that you write into the queue folder by hand and a job from the API use the same dispatcher.

## The gates

The worker starts from a check that fails. It can only edit its owned files. It passes only when Turngreen confirms the result itself. These are the gates:

1. Fail first. The check must fail before the model starts. If it passes, the job ends as `already_passes`.
2. Owned files. The edit tools refuse a path outside `--owned`. A directory entry such as `src/` owns every file under it.
3. Guards. Each `--guard` command runs at the base commit before any edit. Turngreen records the names of the tests that fail there. At the end, a guard passes only if no new test fails and its exit code is no worse.
4. Required exports. `--require-exports` names functions or constants that must exist. This stops a pass that skips the feature.
5. Verified finish. When the model calls `finish`, Turngreen runs the check again. Once it passes all gates, the worker skips any remaining calls in that response. A failure to save the edits in Git prevents a pass.
6. Restore last good. If the run ends without a pass and the code crashes, Turngreen restores the owned files to the last state that ran without a crash.

Two more mechanisms keep a run moving:

- Edit pressure. After a number of turns without an edit, the model gets a reminder. Later, the read-only tools are locked until the model edits. The thresholds are in `[tuning]`.
- Hints. The lead can send a note to a running job. The model gets it on its next turn.

## Security model

Who is trusted: the lead (anyone who can delegate a job) and the user. Who is not trusted: the worker model and all text that it reads, such as web pages, search results, and repository text. Web pages in the browser of the user are also not trusted.

### Worker sandbox

Every command that the model can influence runs in a sandbox with an allowlist: bubblewrap on Linux, Seatbelt on macOS. This includes `run_shell`, probes, the check, and the guards. The check imports code that the model wrote, so it is in scope. The built-in `strict` profile has:

- A read-only file system.
- A hidden `$HOME`. Toolchains are readable again.
- A hidden Turngreen home folder and queue folder, also when they are outside `$HOME`. The worktree is readable again.
- A writable worktree. The live repository is read-only. Commands can read all of it, including `.git/config` and files that Git ignores.
- Hidden host mount folders and runtime folders.
- A clean environment and no network.
- No signals to processes outside the sandbox.

On Linux, bubblewrap gives the command an empty `$HOME`, a private `/tmp`, and its own PID namespace.

On macOS, Seatbelt denies everything by default and then allows what the profile names. It also hides the shared `/tmp` and the per-user temp folder of the user. The last rule that matches a path wins, so each allowed path inside a hidden folder comes after the rule that hides the folder. macOS has no PID namespace. Instead, the command can send signals to and read details of its own processes only. macOS also has no private `/tmp`. The command gets its own writable folder, and `TMPDIR` points there. The profile does not allow LaunchServices, because it opens apps outside the sandbox. This is the macOS form of a bridge to host programs. Without a PID namespace, a process that the command starts in the background can live on after the command ends. Turngreen undoes file changes after each command, but such a process can still change files between two commands. Use Linux when this matters.

A deployment can define looser profiles for each repository in its configuration file. A profile can allow the network, the host PID namespace, more paths, and more environment variables.

Do not give a profile access to a bridge to host programs if you need containment. Examples are WSL interop, which can start Windows programs, and LaunchServices on macOS, which can start apps. Code that can reach such a bridge is not contained. Custom tools with `sandbox = false` run with the full rights of the user. Use them only for trusted tasks.

### The worker process

The worker itself runs outside the sandbox, with the rights of the user. It must never run, read, or write something that the model controls without a check:

- Git. The sandbox makes the worktree's `.git` file read-only. The worker disables hooks and fsmonitor during checkout and subsequent Git operations. It pins later commands to the worktree's original Git directory. It removes a repository that a command creates inside the worktree, and never lets Git look for changes inside a submodule, because the config of such a repository can name commands that Git runs. The diff API also verifies the directory and caps the output size.
- Paths. The worker checks ownership after normalizing a model path. File tools and prompt previews read regular files in the worktree or through explicit `--link` entries into the live repository. They reject Git metadata and files over 20 MB. The worker opens parent directories without following links when writing or removing files. It replaces the destination entry atomically.
- Commands. No model value reaches a shell. `search` passes its pattern as an argument. The export probe and the `--guard-base` guards run in the sandbox.
- Side effects. The worker undoes changes outside the owned files after probes, `run_shell`, sandboxed custom tools and checks. It keeps new files under configured scratch paths and, with cleanup enabled, configured archive paths. These outputs stay out of worker commits.
- Custom tools. A path parameter must resolve inside the worktree. For a tool with `sandbox = false`, a value cannot start with `-` unless the parameter has `options = true`.
- The web tools. `web_search` and `web_fetch` exist only if `search_url` is set. They run in the worker, so they are a way out to the internet also in the `strict` profile. `web_fetch` connects only to public addresses. It resolves each name once and connects to that address, so DNS rebinding cannot reach local services.

### Job environment

A job spec can set only the environment keys in `job_env_allow`. The job environment reaches the worker process, which runs outside the sandbox. `delegate` refuses other keys, and the dispatcher removes them. Keys that change how programs run (`LD_*`, `DYLD_*`, `PYTHON*`, `GIT_*`, `NODE_*`, `PATH`, and others) are refused also when the configuration lists them. If a job sets `TURNGREEN_URL`, the worker does not send the configured API key. Turngreen reserves all model credential variables across profiles. Jobs cannot set them and sandboxed commands do not inherit them. Model requests omit the bearer token on redirects. The `bwrap` path and the sandbox backend can come only from the configuration file.

`extra_args` of a job can hold only known worker flags, each with a checked value. A job cannot replace the repository, the check, or the brief, and cannot point the worker at files outside the repository. The dispatcher sets aside a queue spec that it cannot launch, in `queue/rejected/`.

### HTTP API

- The server listens on 127.0.0.1. Use `--host` to expose the read-only views.
- Each request must have one allowed `Host` header. Extra host names supplied with `--allow-host` are read-only.
- Writes require a loopback client and loopback host on the listening port. If present, `Origin` must match the HTTP scheme, host and port. Send JSON with a single `Content-Length` and the token in `X-Turngreen-Token`.
- The token is in `<home>/api_token` with mode 0600. The home folder has mode 0700.
- The page never contains the token. `turngreen watch` prints a link with the token in the URL fragment, which a browser does not send to a server. The page keeps it in its own storage. So a program that loads the page, for example a sandboxed command with network access, does not get the token.
- A request that a page of another site makes the browser send (`Sec-Fetch-Site: cross-site`) is refused. This stops a web page from starting waits, event streams, or diffs.
- Read routes need no token. Any user or process on the same machine that can connect to the port can read briefs, logs and diffs.
- The page cannot be framed (`X-Frame-Options`, `frame-ancestors`).
- At most 8 `/v1/wait` requests run at the same time, each with a finite timeout of 600 seconds at most. A request body can be 1 MB at most. A client that stops sending is dropped after 60 seconds.
- A sandbox profile with `network = true` can reach the read routes of this server. It cannot write without the token.

### Watch page

The page escapes every value, also in attributes, because the tool arguments of the model are not trusted. The page lists only valid job names.

### Cancel

The dispatcher and cancellation code take the same per-job lock. Cancellation can remove the queued spec before launch or use the recorded worker PID during startup. Turngreen checks the job name in the command line and verifies the process group leader before each signal. On Linux, when the launch record includes a `TURNGREEN_RUN_ID`, the worker and any remaining processes in the checkout must also match that ID. An unrelated terminal in that directory stays open.

### MCP

The MCP server uses stdio and has the trust of its client. Keep the approval for each call of `delegate` in your MCP client.

## Watch page transport

The server pushes updates. The page does not poll. One watcher thread follows the run logs and the queue. It sends `tasks`, `events`, `reset`, and `queue` messages over `GET /api/stream` (Server-Sent Events) to each open page. At most 16 pages can connect.

A pane loads its history once over `/api/events`. It loads the last part first, and "Load all" loads the rest. Each `events` message carries the byte offsets in the log. A pane applies a message only if it starts where the pane stopped. If not, the pane loads the gap over HTTP.

## Configuration

The framework names no project, pipeline, or model. A lint in `tests/test_config.py` enforces this. A deployment puts its specifics in its configuration file: the model server, custom tools, folders of checks that the lead owns, shell rules, health patterns, statistics adapters, and sandbox profiles. See [CONFIG.md](CONFIG.md).

Code that depends on a platform or an engine goes in `turngreen/adapters.py` as an opt-in adapter. An example is `nvidia_smi` for GPU statistics.

## Tests

The tests use only the Python standard library:

- `tests/harness/mockllm.py` is a scripted OpenAI streaming server, so no model is needed.
- `tests/harness/fixture.py` builds a temporary home folder and git repository.
- `tests/harness/cdp.py` drives the watch page in a hidden headless Chromium over the DevTools pipe. Without Chromium, these tests are skipped.

Run the suite from the repository root. See [the contributor guide](../CONTRIBUTING.md) for platform prerequisites and test options.

```sh
python3 tests/parallel.py -j 4
```
