# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Push-based job queue metrics: apps send them to HireFire (`data.hirefire.io`) instead of answering inbound HTTP polls (1.x pushed only request queue time).
- Automatic sampling for worker libraries configured in the HireFire UI without requiring a `config.dyno` sampler.
- Automatic Request Queue Time and CPU Activity collection without `config.dyno("web")` (CPU Activity is a new metric), plus `HIREFIRE_SERVICE_NAME` to set or override the process name.
- `HireFire.boot()` and `HireFire.reset()`, plus `config.token` to set the token in code (1.x read only `HIREFIRE_TOKEN`).
- Dramatiq adapter (`job_queue_size`, `job_queue_latency`, and async variants for Redis and RabbitMQ) with `HIREFIRE_DRAMATIQ_NAMESPACE`. On Heroku, it connects to `rediss://` URLs without TLS certificate verification unless `ssl_cert_reqs` is set in the URL.
- `job_queue_working`, `async_job_queue_working`, and `skip_working=True` on `job_queue_size` and `async_job_queue_size` for RQ and Celery, plus `celery_app` support on Celery `job_queue_latency` and `async_job_queue_latency`.
- `HIREFIRE_CELERY_BROKER_URL`, `HIREFIRE_RQ_URL`, and `HIREFIRE_DRAMATIQ_URL` for UI-configured worker sampling.
- Official support for Python 3.13 to 3.15, Django 5 and 6, Starlette 1, and RQ 2 and 3 (including `RQ_KEY_PREFIX` on RQ 3+).
- Inline PEP 484 type hints with a `py.typed` marker (PEP 561).
- Flask and Quart middleware accept the inner app (`app.wsgi_app = HireFireMiddleware(app.wsgi_app)` and `app.asgi_app = HireFireMiddleware(app.asgi_app)`) as well as the app object (1.x accepted only the app object).

### Changed

- Breaking: Metrics are sent over HTTPS to `data.hirefire.io` from every web and worker process that collects them (1.x sent request queue time to `logdrain.hirefire.io` and answered inbound polls). Apps with restricted outbound traffic must allow `data.hirefire.io`.
- Breaking: Every app needs its own `HIREFIRE_TOKEN`. Apps now send their job queue metrics themselves, so a staging app or local environment with the token of production can report its queues as those of production (1.x polled only the app's own domain).
- Breaking: Request Queue Time requires a resolved process name (such as from `DYNO` or `HIREFIRE_SERVICE_NAME`, at most 128 bytes) and drops samples without one, and Heroku `run` and `release` dynos no longer collect or send metrics (1.x reported Request Queue Time with only `HIREFIRE_TOKEN` and `config.dyno("web")`).
- Breaking: `HireFire.configure()` starts background dispatch on exit when a token is set (1.x started on the first HTTP request), and `config.dyno("web", sampler)` registers a job-queue sampler named `web` instead of enabling Request Queue Time.
- Breaking: `config.dyno` samplers run on a background thread in one process at a time (including workers), take keyword parameter `sampler` instead of `proc` (positional calls are unaffected), must return a non-negative number or plain numeric string, and allow only one sampler per case-insensitive dyno name (duplicates raise `DuplicateDynoError`).
- Breaking: `config.dyno` raises `MissingSamplerError` without a sampler for any dyno other than bare `"web"` (1.x raised `MissingDynoProcError`), `TypeError` for a sampler that is not callable, and `ValueError` for a blank name or one over 128 bytes (1.x raised `InvalidDynoNameError` and allowed 30 characters).
- Breaking: Request queue times above 60 seconds are clamped to 60 seconds instead of passing through uncapped.
- Breaking: Request Queue Time is an average instead of a 95th percentile. Each process sends the average and count of its requests per second (1.x sent the queue time of every request), and HireFire scales on the average of the last 10 seconds. Most apps read lower values, so thresholds may need to be lowered.
- Breaking: Blank queue names (such as `""` or `None`) are ignored. When only blank names are given, Celery macros raise `MissingQueueError` (1.x returned `0` for blank strings and raised on `None`) and RQ macros sample every queue (1.x returned `0`).
- Breaking: RQ `job_queue_size` and `async_job_queue_size` include running jobs by default (pass `skip_working=True` for waiting jobs only).
- Breaking: Celery `job_queue_size` and `async_job_queue_size` poll worker-held tasks on a background thread every 5 seconds and raise `SampleNotReadyError` or `SampleIncompleteError` when no recent count is available (pass `skip_working=True` for waiting tasks only).
- Breaking: Flask `config.dyno` samplers no longer run inside a Flask `request_context` (1.x ran them inside `app.request_context`), so samplers that access `current_app`, `g`, or Flask extensions must push `app.app_context()`.
- Breaking: Async `config.dyno` samplers are awaited on a background thread in a new event loop per sample rather than the app's event loop, so they cannot reuse clients bound to the app's loop or across samples.
- Breaking: Under uWSGI (not officially supported), job queue metrics need Python threads (`--enable-threads` where uWSGI has them off), since a background thread sends them. Each worker starts collecting on its first request, or at boot with `--lazy-apps`.
- The `hirefire_resource` logger follows the application's logging configuration and falls back to stdout only when no handler is configured (1.x forced `INFO` to stdout).

### Deprecated

- Bare `config.dyno("web")` without a sampler is deprecated and does nothing, since Request Queue Time is sampled automatically from HTTP traffic.

### Removed

- Polling endpoints `GET /hirefire/:token/info` and `GET /hirefire`.
- Support for Python 3.9 and 3.10 (`requires-python` is now `>=3.11`).
- Official support for Django 3.

### Fixed

- Duplicate middleware instances measure each request once.
- Web processes exit cleanly on shutdown without hanging on the dispatcher thread.
- `config.dyno` samplers can return `Decimal` or `Fraction` values (1.x failed to serialize them).
- Malformed request-start headers no longer raise during requests.
- Celery sampling caps `ConnectionResetError` retries to one immediate retry (1.x made up to 10 attempts, 1 second apart), honors explicit `broker_url` over `CELERY_BROKER_URL`, sets 5-second broker timeouts when `celery_app` is not passed, and stops swallowing `OperationalError` to `0` when the broker is unreachable.
- Celery sampling stops fetching workers' scheduled-task lists during held-task polls, reconnects closed pooled `celery_app` connections, and no longer overwrites Celery's thread-local current app.
- Celery Redis and RabbitMQ sampling handles Redis priority queues and `global_keyprefix`, `decode_responses=True`, `task_protocol = 1`, native delayed delivery, future ETAs and unparseable tasks during latency checks, and quorum-queue latency peeks without hitting delivery limits.
- Celery on RabbitMQ logs a one-time warning for missing queues (counted as `0` without breaking remaining queues in the same call) while failing on other channel errors.
- RQ sampling sets a 5-second Redis timeout, closes Redis connections after each sample, reads RQ's registered queue set instead of scanning with `KEYS`, and connects to `rediss://` on Heroku without certificate verification unless `ssl_cert_reqs` is set in the URL.
- RQ sampling handles `decode_responses=True`, preserves queue names containing colons, and skips unreadable job timestamps.

## [1.0.4] - 2026-01-09

### Added

- Add `celery_app` parameter to `job_queue_size` and `async_job_queue_size` for priority queue support. On RabbitMQ, queues are looked up with the queue arguments (such as `x-max-priority`) from the app's `task_queues` configuration.

## [1.0.3] - 2024-10-18

### Fixed

- Mitigate issue where measuring the Celery job queue size and job queue latency results in connection reset errors. If a connection is reset, the macro will attempt to reconnect and retry the operation, with up to 10 attempts one second apart, before giving up. The ConnectionResetError typically resolves after the initial reconnection attempt, so this should help alleviate the issue.

## [1.0.2] - 2024-07-26

### Fixed

- Fix issue where Django's HttpResponse object doesn't accept the headers keyword argument. Headers are now applied to the response object directly.

## [1.0.1] - 2024-03-12

### Added

- Add support for dashes in `Worker` names to match the Procfile process naming format. `Worker` is implicitly used when configuring HireFire using the `Configuration#dyno` method.

## [1.0.0] - 2024-01-23

### Added

- Initial release.
