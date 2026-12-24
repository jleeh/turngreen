# Contributing

Turngreen uses Python 3.11 or later and the standard library. Start with the [architecture guide](docs/ARCHITECTURE.md) and use a local checkout for development. To install the CLI in a virtual environment, run `python -m pip install -e .`.

## Run the tests

```sh
python3 tests/parallel.py          # about 40 s with 4 processes
python3 -m unittest discover -s tests -t .   # the same tests, one at a time
```

The tests need these tools:

- On Linux, sandbox tests need [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`) and unprivileged user namespaces. Check with `bwrap --ro-bind / / true`. If it fails, check the distribution’s user namespace and AppArmor policies.
- On macOS, sandbox tests use `sandbox-exec`. Some tests run only on one of the two systems. CI runs both.
- Watch page tests drive the real page in a hidden headless Chromium over the DevTools pipe (`tests/harness/cdp.py`). If no Chromium is found, they are skipped. To choose a browser, set `TURNGREEN_CHROME` to a full Chromium or Chrome binary. `chrome-headless-shell` does not work.
- No model is needed. `tests/harness/mockllm.py` is a scripted OpenAI-compatible streaming server.

## Demo and images

`python3 scripts/demo.py` starts the watch page on made-up jobs, with no model. `python3 scripts/demo.py --screenshots docs/assets` writes the screenshots in the README again. It needs the same Chromium as the page tests.

The logo is `docs/assets/logo.svg`, and the watch page repeats it inline in its header and icon. See the [brand notes](docs/BRAND.md) before you change either.

## Rules that the tests enforce

Keep the framework free of names from one project, machine, or model. Paths, ports, model names, tools, and health patterns go in the configuration file of a deployment (see `docs/CONFIG.md`). Code for one engine or platform goes in `turngreen/adapters.py` as an opt-in adapter. `tests/test_config.py` has a lint for this. To keep the names of your own deployment out of your patches, add them to `tests/.project_words` (one regex per line). Git ignores this file.

Add a test for each change of behavior. Make sure that the test fails without the change.

Keep the gates strict. We do not merge a change that lets a worker pass when the check does not pass, or when it edited files that it does not own.

## Pull requests

Send small pull requests with one topic each. Describe the problem and how you tested the change. For a large change, open an issue first. Examples are a new adapter or a new worker type.

Use synthetic data in examples and tests. Before sharing a screenshot or a log, remove credentials, private paths, prompts, and session links. The watch URL can contain a write token. Use the [private reporting process](SECURITY.md) for security concerns.
