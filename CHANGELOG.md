# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Job metrics are pushed to HireFire instead of being read from an HTTP poll of the app.
- Worker libraries configured in the HireFire UI are sampled automatically without a `config.dyno` block in the app.
- CPU activity is sampled automatically on supported platforms when the process is identified, and HTTP request counts (Requests Per Minute) are collected alongside Request Queue Time.
- A `with HireFire.configure()` block and `HireFire.boot()` start metric collection when a token is set, except in `heroku run` dynos and the Heroku release phase. `HireFire.reset()` stops the dispatcher and clears configuration.
- `config.token` sets the HireFire token in code. 1.x read only `HIREFIRE_TOKEN`.
- `HIREFIRE_SERVICE_NAME` overrides the platform-provided process name. On Heroku the name comes from `DYNO`, and a warning is logged when `HIREFIRE_SERVICE_NAME` disagrees with `DYNO`.
- `HIREFIRE_CELERY_BROKER_URL`, `HIREFIRE_RQ_URL`, and `HIREFIRE_DRAMATIQ_URL` configure the broker URL for UI-configured worker samples (direct macro calls do not read them). `HIREFIRE_DRAMATIQ_NAMESPACE` configures the Dramatiq Redis namespace for both UI-configured and direct samples.
- Public error classes in `hirefire_resource.errors`: `MissingQueueError`, `MissingSamplerError`, `DuplicateDynoError`, `RequestError`, `SampleIncompleteError`, and `SampleNotReadyError` (`MissingSamplerError` and `DuplicateDynoError` are also exported from `hirefire_resource.configuration`).
- `job_queue_working` and `async_job_queue_working` report in-progress job counts for RQ and worker-held task counts (active and reserved) for Celery.
- UI-configured Celery samples read through the process's Celery app (including its key prefix, Sentinel, and TLS settings) when running in a Celery worker or a process with one Celery app. Processes with multiple Celery apps or `HIREFIRE_CELERY_BROKER_URL` set read the broker from the environment.
- Celery `job_queue_latency` and `async_job_queue_latency` accept `celery_app` and read queues under that app's key prefix.
- Dramatiq adapter: `job_queue_size` and `job_queue_latency` (Redis queued plus due delayed jobs; RabbitMQ main queue only).
- Support Python 3.13 and 3.14, Django 5 and 6, Starlette 1, and RQ 2 and 3.
- With RQ 3+, RQ samples read keys under `RQ_KEY_PREFIX`.
- Ship PEP 561 inline type hints (`py.typed`).

### Changed

- Request queue time and request counts are sampled automatically from HTTP traffic. `config.dyno("web")` is not required.
- Breaking: Metrics are sent to `data.hirefire.io` over HTTPS from every web and worker process that collects them. 1.x sent request queue time to `logdrain.hirefire.io` and answered polls for job metrics. Apps that restrict outbound traffic must allow `data.hirefire.io`.
- A `config.dyno` sampler runs on a background thread in one process of the app at a time, which can be a worker. 1.x called it in the web process while answering the poll.
- Breaking: A `config.dyno` sampler must return a non-negative number, or a plain decimal numeric string such as `"5"` or `"1.5"`. Any other return value, such as `None`, `"-1"`, or `"5 jobs"`, is logged and no sample is sent.
- Breaking: Celery `job_queue_size` now polls workers for held tasks on a background thread every 5 seconds instead of waiting during each sample, and raises `SampleNotReadyError` or `SampleIncompleteError` (dropping the sample in the dispatcher) when no held-task count is available from the last 30 seconds. Pass `skip_working=True` to count waiting tasks only.
- Breaking: RQ `job_queue_size` now includes running jobs. Pass `skip_working=True` to count waiting jobs only.
- Official Python support starts at 3.11 and official Django support starts at 4.
- Breaking: Under uWSGI (not officially supported), metric collection starts on the first request of each worker in default prefork mode and at boot with `--lazy-apps`. Run with `--enable-threads` when Python threads are disabled so metrics report between requests.
- The `hirefire_resource` logger follows the app's logging configuration (handlers, format, and level) and falls back to stdout only when no handler is configured. 1.x forced `INFO` and wrote to stdout even when app handlers existed.
- A Celery connection reset is retried once immediately instead of sleeping up to 9 seconds.
- Breaking: A `config.dyno` sampler that returns a coroutine is awaited on the metrics thread in its own event loop rather than the app's event loop, so samplers cannot reuse clients bound to the app's event loop.
- Process names accept any non-empty string up to 128 bytes, removing the 1.x letter-start charset and 30-character limit. Invalid names raise `ValueError` instead of `InvalidDynoNameError`.
- `config.dyno` without a sampler raises `MissingSamplerError` except for `"web"` (1.x raised `MissingDynoProcError`). Non-callable samplers raise `TypeError`. A `"web"` declaration with a sampler is sampled like any other name instead of being ignored.
- Breaking: A second `config.dyno` sampler for the same name (case-insensitive) raises `DuplicateDynoError` (1.x kept both). A `with HireFire.configure()` block that declares dyno names cannot run twice in the same process.
- Breaking: The second parameter of `config.dyno` is named `sampler` (1.x named it `proc`). Positional calls are unaffected.
- Breaking: Flask and Quart middleware wrap the inner app (`app.wsgi_app = HireFireMiddleware(app.wsgi_app)` and `app.asgi_app = HireFireMiddleware(app.asgi_app)`). 1.x wrapped the app object directly.
- Queue macros ignore blank queue names, count duplicate queue names once, and flatten list and tuple queue arguments. Passing only blank names measures all registered queues in RQ and raises `MissingQueueError` in Celery and Dramatiq.

### Deprecated

- Bare `config.dyno("web")` without a sampler is deprecated and does nothing, since request queue time is sampled automatically from HTTP traffic.

### Removed

- Polling endpoints `GET /hirefire/:token/info` and `GET /hirefire`.
- Official support for Python 3.9 and 3.10, and Django 3.
- Internal modules, attributes, and helpers that 1.x left public (`hirefire_resource.web`, `hirefire_resource.worker`, `config.web`, `config.workers`, and internal middleware helpers).

### Fixed

- Request queue time caps waits over 60 seconds at 60 seconds so a forged or stale request-start header cannot report an unbounded queue time.
- A request that passes through a HireFire middleware twice is measured once.
- Middleware accepts `X-Request-Start` and `X-Queue-Start` timestamps in seconds, milliseconds, microseconds, or nanoseconds (with an optional `t=` prefix) and ignores malformed values instead of raising during the request.
- Web processes exit cleanly when stopped instead of hanging on a non-stopping dispatcher thread.
- A `config.dyno` sampler may return a `Decimal` or `Fraction` (1.x failed to serialize them).
- Celery counts worker-held tasks sent with a countdown or ETA via native delayed delivery (RabbitMQ quorum queues with a topic exchange, Celery 5.5+) under their queue.
- Celery queue samples time out after 5 seconds when the broker does not respond (or follow `celery_app` timeouts when a caller passes `celery_app` directly).
- A down Celery broker fails the sample instead of reporting job queue size or latency as `0`.
- Celery RabbitMQ samples treat only missing queues as `0` and fail on other channel errors (such as 403 permission refused, 405 locked queue, or 404 node down) instead of reporting `0`.
- Celery and Dramatiq on RabbitMQ log a warning once per missing queue (counted as `0`) instead of silently treating mistyped queue names as empty.
- A `broker_url` argument passed to a Celery macro takes precedence over `CELERY_BROKER_URL`.
- Celery `job_queue_size` with `celery_app` recovers cleanly instead of raising `AttributeError` after an error closes a pooled broker connection.
- Celery `job_queue_latency` measures tasks published with `task_protocol = 1` (1.x returned `0`).
- Celery macro calls no longer overwrite the current Celery app on the calling thread.
- Celery `job_queue_size` no longer fetches workers' scheduled-task lists on every sample; scheduled tasks count once due and reserved by a worker.
- Celery `job_queue_latency` looks past future ETA/countdown tasks (up to 1,000 on Redis and 10 on RabbitMQ) to measure the oldest due task instead of reporting `0`.
- Celery `job_queue_size` and `job_queue_working` with `celery_app` no longer accumulate late worker-inspect replies in the app's mailbox.
- Celery `job_queue_latency` on RabbitMQ no longer triggers quorum queue delivery limits by rejecting the oldest message on every sample.
- Celery `job_queue_size` and `job_queue_latency` on Redis include tasks published to priority queues (1.x read only the unprioritized list).
- Celery Redis latency skips corrupt JSON instead of raising, and Celery RabbitMQ latency treats an unparseable `run_at` header as `0` instead of failing the sample.
- On Heroku, RQ samples over `rediss://` connect without certificate verification unless `ssl_cert_reqs` is set in the URL.
- RQ `job_queue_latency` skips unreadable job timestamps instead of failing the sample.
- RQ Redis samples time out after 5 seconds when the broker does not respond.
- RQ samples without queue names read RQ's registered queue set instead of scanning Redis with `KEYS`, and preserve queue names containing colons.
- Whitespace-only broker URL environment variables are treated as unset, and surrounding whitespace is trimmed.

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
