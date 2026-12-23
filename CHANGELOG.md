# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Push-based metric collection: web, CPU, and job metrics are pushed to HireFire (`data.hirefire.io`) instead of answering inbound HTTP polls.
- Automatic sampling for worker libraries configured in the HireFire UI without requiring a `config.dyno` sampler.
- Automatic Request Queue Time and CPU Activity collection without `config.dyno("web")`, plus `HIREFIRE_SERVICE_NAME` to override the detected process name.
- `HireFire.boot()` and `HireFire.reset()`, plus `config.token` to set the token in code (1.x read only `HIREFIRE_TOKEN`).
- Dramatiq adapter (`job_queue_size`, `job_queue_latency`, and async variants for Redis and RabbitMQ) with `HIREFIRE_DRAMATIQ_NAMESPACE`.
- `HIREFIRE_CELERY_BROKER_URL`, `HIREFIRE_RQ_URL`, and `HIREFIRE_DRAMATIQ_URL` for UI-configured worker sampling.
- `job_queue_working` and `async_job_queue_working` for RQ and Celery, `skip_working=True` on `job_queue_size`, and `celery_app` support on Celery `job_queue_latency` and `async_job_queue_latency`.
- Support for Python 3.13 and 3.14, Django 5 and 6, Starlette 1, and RQ 2 and 3 (including `RQ_KEY_PREFIX` on RQ 3+).
- Flask and Quart middleware accept the inner app (`app.wsgi_app = HireFireMiddleware(app.wsgi_app)` and `app.asgi_app = HireFireMiddleware(app.asgi_app)`) as well as the app object (1.x accepted only the app object).
- Inline PEP 484 type hints with a `py.typed` marker (PEP 561), plus public error classes in `hirefire_resource.errors` (`MissingSamplerError`, `DuplicateDynoError`, `SampleIncompleteError`, and `SampleNotReadyError`).

### Changed

- Breaking: Metrics are sent over HTTPS to `data.hirefire.io` from every web and worker process that collects them (1.x sent request queue time to `logdrain.hirefire.io` and answered inbound polls). Apps with restricted outbound traffic must allow `data.hirefire.io`.
- Breaking: `config.dyno` samplers run on a background thread in one process at a time (including workers), take keyword parameter `sampler` instead of `proc` (positional calls are unaffected), must return a non-negative number or plain numeric string, and allow only one sampler per case-insensitive dyno name (duplicates raise `DuplicateDynoError`).
- Breaking: Request queue times above 60 seconds are clamped to 60 seconds instead of passing through uncapped.
- Breaking: Async `config.dyno` samplers are awaited on the metrics thread in a dedicated event loop rather than the app's event loop, so they cannot reuse clients bound to the app's loop.
- Breaking: Celery `job_queue_size` polls worker-held tasks on a background thread every 5 seconds and raises `SampleNotReadyError` or `SampleIncompleteError` when no recent count is available (pass `skip_working=True` for waiting tasks only).
- Breaking: RQ `job_queue_size` now includes running jobs by default (pass `skip_working=True` for waiting jobs only).
- Breaking: Under uWSGI (not officially supported), metric collection starts on the first request in default prefork mode or at boot with `--lazy-apps`, and requires `--enable-threads` when Python threads are disabled.
- The `hirefire_resource` logger follows the application's logging configuration and falls back to stdout only when no handler is configured (1.x forced `INFO` to stdout).
- Validation errors use `MissingSamplerError`, `DuplicateDynoError`, and `ValueError` for invalid process names (replacing 1.x `MissingDynoProcError` and `InvalidDynoNameError`).

### Deprecated

- Bare `config.dyno("web")` without a sampler is deprecated and does nothing, since Request Queue Time is sampled automatically from HTTP traffic.

### Removed

- Polling endpoints `GET /hirefire/:token/info` and `GET /hirefire`.
- Support for Python 3.9 and 3.10 (`requires-python` is now `>=3.11`) and Django 3.

### Fixed

- Web processes exit cleanly on shutdown without hanging on the dispatcher thread.
- Duplicate middleware instances measure each request once, and malformed request-start headers no longer raise during requests.
- `config.dyno` samplers can return `Decimal` or `Fraction` values (1.x failed to serialize them).
- Celery sampling retries `ConnectionResetError` once without sleeping, honors explicit `broker_url` over `CELERY_BROKER_URL`, and, when `celery_app` is not passed, sets 5-second broker timeouts and raises `OperationalError` when the broker is unreachable.
- Celery Redis and RabbitMQ sampling handles priority queues, `task_protocol = 1`, native delayed delivery, future ETAs, and quorum-queue latency peeks without hitting delivery limits.
- Celery on RabbitMQ logs a one-time warning for missing queues (counted as `0`) while failing on other channel errors.
- RQ sampling sets a 5-second Redis timeout, reads RQ's registered queue set instead of scanning with `KEYS`, preserves queue names containing colons, skips unreadable job timestamps, and connects to `rediss://` on Heroku without certificate verification unless `ssl_cert_reqs` is set.

## [1.0.4] - 2026-01-09

### Added

- Add `celery_app` parameter to `job_queue_size` and `async_job_queue_size` for priority queue support. This fixes RabbitMQ `PRECONDITION_FAILED` errors when querying queues configured with custom arguments like `x-max-priority`. The `celery_app` parameter allows extracting queue arguments from the app's `task_queues` configuration.

## [1.0.3] - 2024-10-18

### Fixed

- Mitigate issue where measuring the Celery job queue size and job queue latency results in connection reset errors. If a connection is reset, the macro will attempt to reconnect and retry the operation up to 10 times over a span of 10 seconds before giving up. The ConnectionResetError typically resolves after the initial reconnection attempt, so this should help alleviate the issue.

## [1.0.2] - 2024-07-26

### Fixed

- Fix issue where Django's HttpResponse object doesn't accept the headers keyword argument. Headers are now applied to the response object directly.

## [1.0.1] - 2024-03-12

### Added

- Add support for dashes in `Worker` names to match the Procfile process naming format. `Worker` is implicitly used when configuring HireFire using the `Configuration#dyno` method.

## [1.0.0] - 2024-01-23

### Added

- Initial release.
