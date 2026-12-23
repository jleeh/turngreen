# Gatehouse security review

Reviewed in December 2026, before the first public release. The review checked the [security model](ARCHITECTURE.md#security-model) against the worker, sandbox profiles, job dispatch and cancellation, HTTP API and watch page. Tests used temporary repositories, local model fixtures and a headless browser.

## Controls and evidence

| Boundary | Control | Regression coverage |
| --- | --- | --- |
| Worker files | Previews and tools share read limits. Only declared links extend access into the live repository. Edits and cleanup check parent directories. | `test_hardening.py`, `test_worktree_cleanup.py` |
| Git and tools | Checkout disables hooks and fsmonitor. Cleanup preserves exact filenames and covers sandboxed custom tools. Probes use unique files. | `test_hardening.py`, `test_generic.py`, `test_worker_e2e.py` |
| Nested repositories | A repository that a command creates in the worktree can name filter commands in its config. The worker removes it before Git compares the worktree. Status and diff never look inside a submodule. | `test_hardening.py` |
| Sandbox start | The worker starts the sandbox once before the job. A blocked or missing sandbox is a `setup_error`, not a failing check. | `test_hardening.py` |
| Model credentials | All configured model key names are reserved. The worker limits bearer authorization to the original request. | `test_hardening.py`, `test_setup_neutral.py` |
| Watch API | Writes require one matching local authority and an unambiguous JSON request. Startup requires a regular token file with one link and sets private permissions. | `test_security.py`, `test_api.py` |
| Cancellation | Each group signal requires a matching job name and group leader. Linux also checks the run ID when dispatch recorded one. | `test_cancel_children.py`, `test_dispatch.py`, `test_jobs.py` |

The file checks use [Python directory descriptors](https://docs.python.org/3/library/os.html#files-and-directories). Cleanup reads [Git status in NUL-delimited porcelain format](https://git-scm.com/docs/git-status#_porcelain_format_version_1). Model authorization uses [unredirected request headers](https://docs.python.org/3/library/urllib.request.html#urllib.request.Request.add_unredirected_header).

## Validation and limits

The full test suite passed on Ubuntu 24.04 with Python 3.12, Git 2.43 and bubblewrap 0.9, apart from one test that runs only on macOS. It exercised bubblewrap and Chromium. The suite checks the generated Seatbelt policy, but this review did not run it on macOS.

This review covered source and isolated fixtures. It did not test a deployed service or an external provider. macOS lacks the Linux run ID check. Local configuration, the lead and explicitly unsandboxed custom tools remain trusted. Keep credentials outside checkouts and avoid exposing the read views to untrusted clients.
