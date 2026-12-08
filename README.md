## HireFire Integration Library for Python Applications

This package integrates Python applications running on [Heroku] with [HireFire]'s autoscalers. It collects HTTP, CPU, and job metrics so HireFire can scale web and worker processes based on Request Queue Time, Requests Per Minute, CPU Activity, Job Queue Latency, and Job Queue Size.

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
- Dramatiq 2+ (Redis queued plus delayed jobs that are due, RabbitMQ on the main queue only)

Celery, RQ, and Dramatiq sampling use the application's broker driver (Redis or AMQP).

With RQ 3 or later, the RQ samples read the keys under `RQ_KEY_PREFIX`, as RQ does.

On RabbitMQ 4.3 or later, use Celery 5.7 or later. Older Celery declares queues for its remote control that RabbitMQ refuses by default, so its workers do not start. With the remote control of the workers turned off, the client cannot count the tasks the workers hold: pass `skip_working=True` so that the job queue size counts the tasks in the broker alone.

Django 6 requires Python 3.12+. Django 4, Flask 2, and RQ 1 are tested on Python 3.11 and 3.12 only.

The test suite runs against the newest release of each supported major version of each runtime and library. Older versions may still work, but are not officially supported.

**Connections on Heroku:**

On a Heroku dyno, RQ samples and Dramatiq samples that connect by URL over `rediss://` do so without certificate verification, because Heroku Key-Value Store uses certificates that no trust store knows. This holds for every Redis that such a sample reaches from a dyno. An explicit setting always wins: an `ssl_cert_reqs` parameter in the URL, for example `?ssl_cert_reqs=required` to verify the certificate. Celery samples, and Dramatiq samples through the broker of the application, use the TLS settings of that broker.

**Types:**

The package ships inline PEP 484 type hints and a `py.typed` marker (PEP 561).

**Documentation:**

Changelog lives in [CHANGELOG.md](https://github.com/hirefire/hirefire-resource-python/blob/master/CHANGELOG.md). Setup instructions for supported web frameworks and worker libraries are provided in the HireFire UI during installation.

## Upgrading from 1.x

Version 2.0 pushes every metric to HireFire, where 1.x answered a poll for job metrics. Each process that collects metrics sends them to `data.hirefire.io` over HTTPS, so a network policy that limits outbound traffic has to allow that host. 1.x sent request queue time to `logdrain.hirefire.io`.

- **Requirements:** Python 3.11 or later, and Django 4 or later.
- **Required changes:** The Flask and Quart middleware wrap the inner app: `app.wsgi_app = HireFireMiddleware(app.wsgi_app)` and `app.asgi_app = HireFireMiddleware(app.asgi_app)`. A `config.dyno` call that passes the sampler by keyword names it `sampler`, where 1.x named it `proc`. A sampler that returns a coroutine runs on the metrics thread in an event loop of its own, so it cannot use a client that is bound to the event loop of the app. A sampler has to return a non-negative number, or a string that holds one in plain decimal digits, such as `"5"` or `"1.5"`. One that returns `None` or another string needs a change. A dyno name takes one sampler, and names are compared without case, so a `with HireFire.configure()` block that declares one may run once in a process. A uWSGI that has Python threads off has to run with `--enable-threads`. Code that calls the Celery `job_queue_size` outside a `config.dyno` sampler has to handle `SampleNotReadyError` and `SampleIncompleteError`.
- **Where a sampler runs:** A `config.dyno` sampler runs on a thread of the library, in one process of the app at a time, which can be a worker. 1.x called it in the web process.
- **Lines that can go:** `config.dyno("web")` without a sampler, which does nothing now.
- **Metrics that read differently:** Request queue time counts a wait of more than 60 seconds as 60 seconds. RQ `job_queue_size` includes running jobs, and `skip_working=True` leaves them out. Duplicate queue names passed to a queue macro are counted once, and blank queue names are ignored.

Every change is listed in [CHANGELOG.md](https://github.com/hirefire/hirefire-resource-python/blob/master/CHANGELOG.md).

## Development

Requires [Docker](https://www.docker.com/) and [mise](https://mise.jdx.dev/). Redis and RabbitMQ for the macro tests run in containers, and mise installs the pinned Python versions from `.tool-versions`. `bin/services up` starts them on Docker-assigned free host ports recorded in a git-ignored `.env` (read by the test suite). `bin/services down` stops them and removes `.env`. Because the ports are assigned fresh at startup, multiple worktrees can run side by side without conflicting with each other or with any system-wide databases.

- Run `bin/setup` to prepare the environment.
- Run `bin/services up` / `bin/services down` to start / stop Redis and RabbitMQ.
- See `poetry run paver -h` for common tasks (`paver check`, `paver format`, `paver test`, `paver coverage`), or `poetry run tox` for the full version matrix.
- Run `poetry run paver coverage` to run each integration with line and branch coverage. It prints the merged totals and fails below the floor in `bin/coverage`.

## Release

A release is a tag on `master`, and Continuous Integration builds, checks, and publishes the package. A release candidate takes the same steps with a prerelease version.

1. Update the `version` property in `pyproject.toml` (release candidate: PEP 440, e.g. `2.0.0rc1`).
2. If `pyproject.toml` dependencies changed, refresh `poetry.lock` with `poetry lock`. The version alone does not change the lockfile (run `poetry install` if running `pytest` outside `tox` so local package metadata matches `pyproject.toml`).
3. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` (the exact version and today's date, e.g. `## [2.0.0rc1] - 2026-12-10`) and add a fresh empty `## [Unreleased]` above it. After a release candidate, move what `## [Unreleased]` gained into the section of the candidate and rename that heading, so that one section holds every change of the release.
4. Commit the changes on a branch, push it, and merge a pull request into `master`.
5. On `master`, create a `git tag` matching the new version (e.g. `v2.0.0` or `v2.0.0rc1`). The publish job requires the tag to point at the tip of `origin/master`, so land nothing on `master` until the job has finished.
6. Push the new git tag. Continuous Integration will handle the distribution process. Prereleases are not installed by default (`pip` needs `--pre` or a pin).

## License

This package is licensed under the terms of the MIT license.

[HireFire]: https://hirefire.io/
[Heroku]: https://heroku.com/
