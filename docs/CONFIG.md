# Configuration

Start with the [example TOML file](../examples/config.toml). Keep the working copy and credentials outside the repositories that workers can read.

Turngreen has neutral defaults. Each deployment, model, or project puts its own values in `<home>/config.toml`. The home folder is `$TURNGREEN_HOME`, or `~/.turngreen` by default. To use a file in a different place, set `TURNGREEN_CONFIG`. An environment variable overrides the file, and the file overrides the default.

## Core keys

| Key | Environment variable | Default | Meaning |
|---|---|---|---|
| `url` | `TURNGREEN_URL` | (required) | Base URL of an OpenAI-compatible server with tool calls (SGLang, vLLM, llama.cpp `--jinja`, a hosted API). It can end in `/v1` or not. |
| `api_key_env` | | (none) | Name of the environment variable that holds a bearer key, for hosted APIs. If configured, the variable must be set. Turngreen reserves every profile’s credential names so jobs cannot set them and sandboxed commands cannot inherit them. The key goes only to the initial request, so configure the final endpoint directly. |
| `model` | `TURNGREEN_MODEL` | `default` | Model name that Turngreen sends to the server. |
| `agent` | `TURNGREEN_AGENT` | `turngreen` | Commit author and message prefix (`<agent>: <job>`). Also used in the web user agent. |
| `branch_prefix` | `TURNGREEN_BRANCH_PREFIX` | `turngreen/` | Each job commits on `<prefix><job>`. |
| `default_branch` | | the current branch of the live repo | Where `lead_paths` come from. The tool help of the model names it. |
| `queue_dir` | `TURNGREEN_QUEUE` | `<home>/queue` | Job specs. The dispatcher launches the oldest first. |
| `max_runs`, `max_runs_file` | `TURNGREEN_MAX_RUNS` | `8`, `<home>/MAXRUNS` | Number of parallel runs. If the file exists, its value wins. |
| `stagger_s`, `min_free_gb` | `TURNGREEN_STAGGER_S`, `TURNGREEN_MIN_FREE_GB` | `12`, `12` | Seconds between launches and the minimum available memory in GB. The dispatcher records delays in `<queue_dir>/dispatch.log`. |
| `quiet_file` | `TURNGREEN_QUIET` | (off) | While this file exists, model calls wait. Use it, for example, to free a shared GPU. |
| `board_file` | `TURNGREEN_BOARD` | `<home>/board.json` | The board of the lead on the watch page. |
| `search_url` | `TURNGREEN_SEARCH_URL` | (off) | SearXNG base URL. It turns on the `web_search` and `web_fetch` tools. |
| `job_env_allow` | | `TURNGREEN_MODEL` | Environment keys that a job spec can set. These keys reach the worker, which runs outside the sandbox. Some keys are always refused, also when you list them: `LD_*`, `DYLD_*`, `PYTHON*`, `GIT_*`, `NODE_*`, `PATH`, `HOME`, `BASH_ENV`, and `TURNGREEN_*` except `TURNGREEN_MODEL` and `TURNGREEN_URL`. If a job sets `TURNGREEN_URL` and `api_key_env` is set, the job stops: the key goes only to the configured URL. |
| `writable_globs` | | `[]` | Existing regular report files in the live repo that checks can write. Use repository-relative globs. Turngreen skips directories, symlinks and Git metadata. |
| `bwrap` | | `bwrap` on PATH | Path to bubblewrap (Linux). You can set it only in the file. |

## Worktree cleanup

Add these top-level settings before any TOML section. Cleanup defaults to off for compatibility with deployments that read completed checkouts.

```toml
cleanup_worktrees = true
cleanup_archive = ["reports/check.json"]  # optional additional output paths to keep
cleanup_discard_ignored = ["build-cache"] # optional disposable Git-ignored paths
```

With cleanup enabled, the worker checks its own checkout under the worktree lock before publishing the end event. It handles passes, committed work in progress and jobs that already passed at baseline. It never sweeps old jobs. Cancellation, setup errors, commit errors, a Git lock, an unexpected branch or worktree, and changes outside the configured outputs leave the checkout available. A duplicate job name cannot replace the previous branch. Use `turngreen jobs retry` to create a new attempt.

The worker archives new files under `scratch` (by default `[".scratch"]`) and `cleanup_archive` in a unique `artifacts/<job>-…/` folder in the Turngreen home. Use repository-relative file or directory names without trailing slashes or wildcards. Reserve these paths for generated output. Turngreen excludes them from worker commits even inside an owned directory.

Only list rebuildable, Git-ignored output in `cleanup_discard_ignored`. Other ignored files protect the checkout. Keep reports outside disposable directories. If Git reports a disposable directory as a single entry that could contain a requested report, Turngreen retains the checkout. The worker removes its own unchanged dependency links without deleting their targets. Git performs the final removal without force.

The job summary reports `cleanup` as `removed` or a reason for keeping the checkout. It records the original `worktree` path and, when available, the `commit` and `artifacts` directory. The command `turngreen jobs diff NAME` uses the recorded commit even if the branch has moved, as long as Git still has that commit. To reopen the result, run `git worktree add ../inspect <branch>` from the repository using the branch in the summary.

For an individual job, pass `--keep-worktree` to the worker, append `-- --keep-worktree` to `turngreen jobs delegate`, or set `extra_args` to `["--keep-worktree"]` through MCP or HTTP. Use this when another job requires a path inside the checkout.

## Project behavior

```toml
lead_paths = ["checks/"]          # check folders that the lead owns. When a run starts from an older base, these
                                  # always come from default_branch. They are also part of the check cache key.

[[shell_warnings]]                # project rules for the run_shell tool of the model
pattern = 'tools/live_check\.py'  # regex on the command
unless = 'sandbox'                # optional regex that cancels the rule
refuse = true                     # true: refuse the command. false: run it and add the message as a NOTE.
message = "a checker run by hand measures the live data, not your build: use run_check"

[health]                          # flags in turngreen.health and on the watch page
idle_turns = 120                  # idle: this many turns with fewer than idle_edits edits
idle_edits = 5
flat_min = 45                     # flat: check numbers did not change for this many minutes (at least flat_checks checks)
flat_checks = 3
long_min = 180
progress = ': \d+(?:\.\d+)?|\b\d+\.\d+\b'      # numbers that are compared between check outputs
bad = 'timed out|TIMED OUT|KILLED|regress:\w+'  # kinds of failure. Two in a row give the "bad" flag.

[tuning]                          # the worker loop. The defaults are safe for an unknown model.
context = 32768                   # context size of the model in tokens
compact_at = 24576                # prompt tokens at which the history is compacted (default 0.75 x context)
history_chars = 49152             # history size in characters before old tool output is cut (default 1.5 x context)
compact_keep = 8                  # recent messages to retain, extended to whole tool exchanges. Use 0 to summarize all exchanges.
vision = false                    # enable view_image for a model that accepts images
max_tokens = 4096
# temperature = 1.0               # not sent unless you set it
reasoning_effort = false          # true: send reasoning_effort and chat_template_kwargs from the --effort of the job
nudge_at = [8, 14, 20, 26, 32, 38, 44, 50]   # turns without an edit that cause a reminder
lock_explore_at = 14              # from this turn, the explore tools are hidden until the model edits
lock_probe_at = 20                # from this turn, the probe tools are hidden too
stall_checks = 6                  # stall: this many check calls in a row without new numbers (0 = off)
stall_turns = 120                 # stall: this many turns without new numbers (0 = off)
stall_min = 20                    # stall: this many minutes without new numbers (0 = off)
stall_quiet_turns = 30            # after a lead note, no stall flag for this many turns

[models."qwen3-coder"]            # a profile for one model, chosen by model or TURNGREEN_MODEL (a job can set it in its env)
url = "http://127.0.0.1:8000/v1"
api_key_env = ""
[models."qwen3-coder".tuning]
context = 65536
temperature = 0.7
```

## Custom tools

A project can give the model more tools, for example a headless renderer, an asset optimizer, or a data generator. A job turns on a tool with `--tool NAME`. Without it, the model does not see the tool.

```toml
[tools.render]
description = "Run the headless renderer on a script of THIS worktree. Outputs go to $OUT_DIR. Takes 1-5 minutes."
command = ["bash", "/opt/tools/render.sh", "{worktree}", "{script}", "{args...}"]   # {worktree} {repo} {name} {<param>}.
                                                                                      # "{<param>...}" inserts each word.
timeout = 1200
sandbox = true                    # the default. false: the tool runs with the full rights of the user. Use it only for trusted jobs.
stall_marker = "render"           # on a stall exit code, Turngreen writes <home>/stalled/<job>-<marker> (default: the tool name)
[tools.render.params.script]
description = "a .py path relative to the repo"
kind = "path"                     # must stay inside the worktree
suffix = ".py"
required = true
[tools.render.params.args]
description = "arguments after --"
options = true                    # values can start with "-". Without it, a tool with sandbox = false refuses such values
[tools.render.stall_exit_codes]  # exit code -> reason. The run gets a flag for the lead.
9 = "the run wrote live project files"
```

## Statistics on the watch page

These adapters are in `turngreen/adapters.py`. They are off unless you name them.

```toml
gpu = "nvidia_smi"                # GPU use, memory, power, and temperature
[engine]
kind = "sglang_docker_logs"       # SGLang in docker: decode tokens per second, running and queued requests, served model
container = "my-sglang"
# containers = ["primary", "secondary"]  # use the first running container in this list when set
label = "sglang"
```

Without them, the page shows the model name and the run data only. To add an adapter, write a function in `turngreen/adapters.py` and register it there.

## Sandbox

The only built-in profile is `strict`. A new profile starts from `strict` and changes only the keys that you set. You assign a profile to each repository. For the full security model, see `docs/ARCHITECTURE.md`.

Linux uses bubblewrap. macOS uses Seatbelt (`sandbox-exec`). Turngreen builds both from the same profile keys. To choose the program yourself, set `backend` to `bwrap` or `seatbelt` in the file. The default is `auto`.

```toml
[sandbox]
backend = "auto"

[sandbox.repos]
"/path/to/repo" = "bridged"

[sandbox.profiles.bridged]
network = true                    # strict: false
pid = false                       # strict: own PID namespace
hide = ["/run", "/media"]         # host paths replaced by an empty tmpfs (strict: /mnt /media /run)
expose = ["/run/bridge"]          # bound back read-write from under a hidden path, for example a socket of a host-program bridge
env = ["BRIDGE_SOCKET"]           # more environment variable names to keep
home_rw = [".cache/my-assets"]    # relative to $HOME, writable
rw = ["/srv/smoke"]               # absolute, writable
ro = ["/data/reference"]          # absolute, read-only
devices = ["/dev/dri"]            # Linux: globs of device nodes that are bound in when they exist (strict: none, so no GPU)
seatbelt = ["(allow iokit-open)"] # macOS: extra Seatbelt rules, added last. strict: none, so no GPU access
```

On macOS, three keys work differently:

- `pid`: macOS has no PID namespace. With `pid = true`, the command can send signals to and read details of its own processes only.
- `hide`: the path is not readable. On Linux, an empty folder replaces it.
- `devices`: not used. To give a command more access, for example to the GPU, add Seatbelt rules with `seatbelt`.

macOS cannot give a command a private `/tmp`. The command gets its own writable folder, and `TMPDIR` points there. A command that writes to `/tmp` directly fails in the `strict` profile. To allow it, add `rw = ["/private/tmp"]` to the profile.

Do not use such a profile if you need containment for the code of that repository. A profile that lets code reach a bridge to host programs gives no containment for that code. An example is WSL interop: keep `/mnt` visible, expose `/run/WSL`, and keep `WSL_INTEROP`, `WSL_DISTRO_NAME`, and `WSLENV`.

## Troubleshooting

### "the sandbox did not start" or "bwrap missing"

The job ends as `setup_error` before the model starts. On Linux, install the `bubblewrap` package, then run:

```sh
bwrap --ro-bind / / true
```

If this prints `setting up uid map: Permission denied`, the system blocks unprivileged user namespaces. Ubuntu 24.04 does this with AppArmor. To allow them for bubblewrap only, create `/etc/apparmor.d/bwrap`:

```
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
}
```

Then load it with `sudo apparmor_parser -r /etc/apparmor.d/bwrap`. Every user of the machine can then create user namespaces through `bwrap`, so check this with the administrator of a shared machine. If your `bwrap` is at a different path, change the path in the profile.
