# HireFire Integration Library for Python

Collects HTTP request queue time, CPU activity, and job queue metrics (size, latency, and running jobs) from Python applications and reports them to [HireFire] for autoscaling.

**Metrics collected:**

- **Request Queue Time:** time incoming HTTP requests spend queued before reaching the application.
- **CPU Activity:** CPU use of the application's container, as a percentage of the CPU available to it.
- **Job Queue Size:** waiting background jobs, plus running jobs where supported.
- **Job Queue Latency:** how long the oldest waiting background job has been waiting.

**Supported runtimes:**

- Python 3.11+

**Supported web frameworks:**

- Django 4+
- Flask 2+
- Quart 0+
- FastAPI 0+
- Starlette 0+

**Supported worker libraries:**

- Celery 5+ on Redis or RabbitMQ
- RQ 1+
- Dramatiq 2+ on Redis or RabbitMQ

Django 6 requires Python 3.12+. Django 4, Flask 2, and RQ 1 are tested on Python 3.11 and 3.12 only. The test suite runs against each supported major version, at or near its newest release. Older versions may still work, but are not officially supported.

Ships inline PEP 484 type hints and a `py.typed` marker (PEP 561).

**Documentation:**

Setup instructions for each supported web framework and worker library are in the HireFire UI. Release notes and breaking changes are in [CHANGELOG.md](https://github.com/hirefire/hirefire-resource-python/blob/master/CHANGELOG.md).

## Development

Requires [Docker](https://www.docker.com/) and [mise](https://mise.jdx.dev/). Test brokers run in containers, and mise installs the pinned Python versions from `.tool-versions`.

- Run `bin/setup` to prepare the environment.
- Run `bin/services up` / `bin/services down` to start / stop Redis and RabbitMQ.
- See `poetry run paver -h` for common tasks (`paver check`, `paver format`, `paver test`, `paver coverage`).

## Release

Releases are published by pushing a git tag on `master`. A release candidate follows the same steps with a prerelease version.

1. Update the `version` property in `pyproject.toml` (release candidate: PEP 440, e.g. `2.0.0rc1`).
2. If `pyproject.toml` dependencies changed, refresh `poetry.lock` with `poetry lock`. The version alone does not change the lockfile (run `poetry install` if running `pytest` outside `tox` so local package metadata matches `pyproject.toml`).
3. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` (the exact version and today's date, e.g. `## [2.0.0rc1] - 2026-12-10`) and add a new empty `## [Unreleased]` above it. For a later candidate or the final release, merge any new `[Unreleased]` entries into the candidate section and rename its heading so the release stays in one section.
4. Commit the changes on a branch, push it, and merge a pull request into `master`.
5. On `master`, create a `git tag` matching the new version (e.g. `v2.0.0` or `v2.0.0rc1`). The publish job checks that the tag points to the tip of `origin/master`, so do not merge anything else to `master` until the job finishes.
6. Push the tag. CI builds, checks, and publishes the package. Prereleases are not installed by default (`pip` needs `--pre` or a pin).

## License

This package is licensed under the terms of the MIT license.

[HireFire]: https://hirefire.io/
