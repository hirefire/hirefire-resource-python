# HireFire Integration Library for Python

Python integration library for [HireFire] autoscaling. Collects HTTP request queue time, CPU activity, and job queue metrics (queue size, queue latency, and running jobs) and reports them to HireFire.

**Metrics collected:**

- **Request Queue Time:** time incoming HTTP requests spend queued before reaching the application.
- **CPU Activity:** process CPU utilization on supported platforms.
- **Job Queue Size:** waiting background jobs per queue, plus in-progress jobs where supported.
- **Job Queue Latency:** age of the oldest waiting background job per queue.

**Supported runtimes:**

- Python 3.11+

**Supported web frameworks:**

- Django 4+
- Flask 2+
- Quart 0+
- FastAPI 0+
- Starlette 0+

**Supported worker libraries:**

- Celery 5+
- RQ 1+
- Dramatiq 2+

Django 6 requires Python 3.12+. Django 4, Flask 2, and RQ 1 are tested on Python 3.11 and 3.12 only. The test suite runs against the newest release of each supported major version. Older versions may still work, but are not officially supported.

Ships inline PEP 484 type hints and a `py.typed` marker (PEP 561).

**Documentation:**

Setup instructions for supported web frameworks and worker libraries are provided in the HireFire UI. Release notes and breaking changes live in [CHANGELOG.md](https://github.com/hirefire/hirefire-resource-python/blob/master/CHANGELOG.md).

## Development

Requires [Docker](https://www.docker.com/) and [mise](https://mise.jdx.dev/). Test brokers run in containers, and mise installs the pinned Python versions from `.tool-versions`.

- Run `bin/setup` to prepare the environment.
- Run `bin/services up` / `bin/services down` to start / stop Redis and RabbitMQ.
- See `poetry run paver -h` for common tasks (`paver check`, `paver format`, `paver test`, `paver coverage`), or `poetry run tox` for the full version matrix.

## Release

A release is a tag on `master`, and Continuous Integration builds, checks, and publishes the package. A release candidate takes the same steps with a prerelease version.

1. Update the `version` property in `pyproject.toml` (release candidate: PEP 440, e.g. `2.0.0rc1`).
2. If `pyproject.toml` dependencies changed, refresh `poetry.lock` with `poetry lock`. The version alone does not change the lockfile (run `poetry install` if running `pytest` outside `tox` so local package metadata matches `pyproject.toml`).
3. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` (the exact version and today's date, e.g. `## [2.0.0rc1] - 2026-12-10`) and add a fresh empty `## [Unreleased]` above it. After a release candidate, move what `## [Unreleased]` gained into the section of the candidate and rename that heading, so that one section holds every change of the release.
4. Commit the changes on a branch, push it, and merge a pull request into `master`.
5. On `master`, create a `git tag` matching the new version (e.g. `v2.0.0` or `v2.0.0rc1`). The publish job requires the tag to point at the tip of `origin/master`, so land nothing on `master` until the job has finished.
6. Push the new git tag. Continuous Integration builds, verifies, and publishes the package. Prereleases are not installed by default (`pip` needs `--pre` or a pin).

## License

This package is licensed under the terms of the MIT license.

[HireFire]: https://hirefire.io/
