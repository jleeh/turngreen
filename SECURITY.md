# Security

Gatehouse runs code that a language model wrote on your machine. Before you use it on a machine with data that you care about, read the [security model](docs/ARCHITECTURE.md#security-model).

Treat repository text, web pages, tool output and model responses as untrusted. The default sandbox runs worker commands through bubblewrap on Linux or Seatbelt on macOS. Looser profiles, web access, live reports, and unsandboxed custom tools can grant additional access. Only enable them for trusted use cases.

The [December 2026 security review](docs/SECURITY_REVIEW.md) records the controls checked, test coverage and remaining limits.

## Report a vulnerability

Use [GitHub’s private vulnerability reporting form](https://github.com/jleeh/gatehouse/security/advisories/new) when available. If the form is unavailable, open an issue that asks for a private contact and says nothing else about the problem. Keep the details out of public issues and pull requests.

Include the affected revision, operating system, sandbox profile, and a minimal example with synthetic data. Describe the expected behavior and the observed result. Remove secrets, real repository contents, session URLs, and watch tokens.

These problems are in scope:

- An escape from the `strict` sandbox profile, on Linux or on macOS.
- A write request that the HTTP API accepts but must refuse. Examples are a client that is not on the local machine, a foreign origin, a missing token, and DNS rebinding.
- A job spec that gets an environment key outside `job_env_allow` to the worker.
- A cancel that sends a signal to a process that is not the worker of the job.
- Script injection in the watch page.
