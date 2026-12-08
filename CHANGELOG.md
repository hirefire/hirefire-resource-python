# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Job metrics are pushed to HireFire instead of being read from a poll of the app.
- A worker library that is set up in the HireFire UI is sampled without a `config.dyno` block in the app.
- CPU activity is sampled automatically on supported platforms when the process is identified, and HTTP request counts (Requests Per Minute) are collected alongside Request Queue Time.
- A `with HireFire.configure()` block and `HireFire.boot()` start metric collection when a token is set, except in a `heroku run` dyno and in the release phase of Heroku. `HireFire.reset()` stops the dispatcher and clears configuration.
- `config.token` can set the HireFire token in code. 1.x read only `HIREFIRE_TOKEN`.
- `HIREFIRE_SERVICE_NAME` sets the process name and overrides the name that the platform provides. On Heroku the name comes from `DYNO`, so the variable is not needed there. A Heroku config var applies to every dyno of the app, and a warning is logged when the variable and `DYNO` disagree.
- `HIREFIRE_CELERY_BROKER_URL`, `HIREFIRE_RQ_URL`, and `HIREFIRE_DRAMATIQ_URL` (optional `HIREFIRE_DRAMATIQ_NAMESPACE`) set the broker URL for the samples of a worker library that is set up in the HireFire UI. A macro call in the app reads `HIREFIRE_DRAMATIQ_NAMESPACE` and none of the three URLs.
- Public error classes in `hirefire_resource.errors`: `MissingQueueError`, `MissingSamplerError`, `DuplicateDynoError`, `RequestError`, `SampleIncompleteError`, and `SampleNotReadyError` (`MissingSamplerError` and `DuplicateDynoError` are also exported from `hirefire_resource.configuration`).
- `job_queue_working` / `async_job_queue_working` report how many jobs are currently in progress for RQ, and how many tasks the workers hold for Celery, which includes the tasks a worker has taken ahead of running them.
- A Celery job queue that is set up in the HireFire UI is read through the Celery app of the process, with every broker setting of that app (a key prefix, Sentinel, TLS options). That holds for a Celery worker and for a process with one Celery app. A process with several apps reads the broker of the environment, as does one with `HIREFIRE_CELERY_BROKER_URL` set.
- Celery `job_queue_latency` and `async_job_queue_latency` accept `celery_app`, as the size does, and read a queue under the key prefix of that app.
- Dramatiq adapter: job queue size and job queue latency (Redis queued plus delayed jobs that are due, RabbitMQ on the main queue only).
- Support Python 3.13 and 3.14.
- Support Django 5 and 6, Starlette 1, and RQ 2 and 3.
- With RQ 3 or later, the RQ samples read the keys under `RQ_KEY_PREFIX`, as RQ does.
- The package now ships PEP 561 type hints (`py.typed`).

### Changed

- Request queue time and request counts are sampled automatically from HTTP traffic. `config.dyno("web")` is not required.
- Breaking: Metrics go to `data.hirefire.io` over HTTPS, from every process that collects them, web and worker alike. 1.x sent request queue time to `logdrain.hirefire.io` and answered a poll for job metrics. An app that limits outbound traffic has to allow the new host.
- A `config.dyno` sampler runs on a thread of the library, in one process of the app at a time, which can be a worker. 1.x called it in the web process while it answered the poll.
- Breaking: A `config.dyno` sampler has to return a non-negative number, or a string that holds one in plain decimal digits, such as `"5"` or `"1.5"`, which is sent as that number. Any other result, such as `None`, `"-1"`, or `"5 jobs"`, is logged and no sample is sent. 1.x put the result into its response without a check, and HireFire read a string as the number at its start.
- Celery `job_queue_size` counts the tasks its workers hold, as on 1.x, and now asks the workers on a background thread every 5 seconds, so a sample never waits for them. Pass `skip_working=True` to count waiting tasks only.
- Breaking: Celery `job_queue_size` skips a sample when it has no count of the tasks its workers hold from the last 30 seconds, for example in the first seconds after a start. 1.x waited for the workers during the sample. The macro raises `SampleNotReadyError` or `SampleIncompleteError` in that case, which code that calls it outside a `config.dyno` sampler has to handle.
- Breaking: RQ `job_queue_size` now includes running jobs. Pass `skip_working=True` to count waiting jobs only.
- Official Python support is 3.11+. Official Django support is 4+.
- Breaking: Under uWSGI, metric collection starts on the first request of each worker when uWSGI loads the app in its parent process, which is its default, and at boot with `--lazy-apps`. A uWSGI release that has Python threads off sends metrics only while a request runs, unless it runs with `--enable-threads`. A warning is logged once in either case. uWSGI is not a tested server.
- Log lines follow the logging of the app. The `hirefire_resource` logger is left as the app configures it, so the lines take its handlers, its format, and its level, and they are printed to stdout only when the app has configured no handler. 1.x set the logger to `INFO` and printed every line to stdout as well as passing it to the handlers of the app.
- A Celery connection reset is retried once immediately. The sample no longer sleeps up to 9 seconds.
- Breaking: A `config.dyno` sampler that returns a coroutine is awaited on the metrics thread, in an event loop of its own. 1.x awaited it in the app's event loop while answering the poll, so a sampler that needs a client bound to that loop no longer works.
- Process names may be any non-empty string up to 128 bytes. The 1.x letter-start charset and 30-character cap are gone. An invalid name raises `ValueError` (1.x raised `InvalidDynoNameError`).
- `config.dyno` without a sampler raises `MissingSamplerError` except when the name is `"web"` (1.x raised `MissingDynoProcError`). A sampler that is not callable raises `TypeError`. A `"web"` that has a sampler is sampled like any other name, where 1.x ignored the sampler.
- Breaking: A second `config.dyno` with a sampler for the same name raises `DuplicateDynoError`, and names are compared without case. 1.x kept both. A `with HireFire.configure()` block that runs twice in a process declares its names twice.
- Breaking: The second parameter of `config.dyno` is named `sampler` (1.x named it `proc`). A call that passes the sampler by position is not affected.
- Breaking: The Flask and Quart middleware wrap the inner app, as the Flask and Quart docs show: `app.wsgi_app = HireFireMiddleware(app.wsgi_app)` and `app.asgi_app = HireFireMiddleware(app.asgi_app)`. 1.x took the app itself.
- Queue macros ignore blank queue names, count duplicate queue names once, and flatten list and tuple queue arguments. Passing only blank names measures all registered queues in RQ and raises `MissingQueueError` in Celery and Dramatiq.

### Deprecated

- Bare `config.dyno("web")` (no sampler) is deprecated. It does nothing. Request queue time is sampled automatically from HTTP traffic. The line can be removed. Leaving it does not break anything.

### Removed

- Serving `GET /hirefire/:token/info` and `GET /hirefire` when the token matched.
- Official support for Python 3.9 and 3.10.
- Official support for Django 3.
- Internal modules, attributes, and helpers that 1.x left public (`hirefire_resource.web`, `hirefire_resource.worker`, `config.web`, `config.workers`, and internal middleware helpers).

### Fixed

- Request queue time counts a wait of more than 60 seconds as 60 seconds, so a request start far in the past, such as one in a forged header, cannot report an unbounded queue time. 1.x reported every wait as measured.
- A request that passes through a HireFire middleware twice is measured once.
- Middleware accepts `X-Request-Start` and `X-Queue-Start` timestamps in seconds, milliseconds, microseconds, or nanoseconds (with an optional `t=` prefix) and ignores malformed values instead of raising during the request.
- A web process exits when it is told to. The 1.x dispatcher ran on a thread that never ended, so a process that had measured a request could not finish a normal exit and had to be killed.
- A `config.dyno` sampler may return a `Decimal` or a `Fraction`. 1.x answered the poll with an error for either.
- Celery counts a task that a worker holds under its queue also when the task was sent with a countdown or an ETA through native delayed delivery (quorum queues on RabbitMQ with a topic exchange, Celery 5.5 and later). Such a task carries the delay in front of its routing key and counted under no sampled queue, so a worker could scale down while it ran.
- Celery queue samples time out after 5 seconds when the broker does not respond. With a `celery_app` that the caller passes, the timeouts of that app apply, unless a worker library that is set up in the HireFire UI reads the same app.
- A Celery broker that is down no longer reports job queue size or latency as 0.
- Celery job queue size and latency on RabbitMQ no longer read every channel error as an empty queue. Only a queue that does not exist counts as 0. Another error, such as a refused permission (403), a locked queue (405), or a queue whose node is down (also 404), fails the sample, where 1.x reported 0 while jobs waited.
- Celery and Dramatiq on RabbitMQ log a warning once per queue that does not exist, which counts as 0 messages, as the Ruby client does for Bunny. A mistyped queue name no longer reads as an empty queue without a line.
- A `broker_url` passed to a Celery macro is used. `CELERY_BROKER_URL` overruled it before, without an error.
- Celery `job_queue_size` with `celery_app` no longer raises `AttributeError` on every sample after an error closed a broker connection in the app's pool.
- Celery job queue latency reads the age of a task published with `task_protocol = 1`. It read 0 for such a task.
- A Celery macro call no longer replaces the current Celery app of the thread it runs on.
- Celery `job_queue_size` no longer reads the scheduled tasks of every worker for each count, a reply of 52 MB for 100,000 scheduled tasks. A scheduled task counts from its time on, when its worker holds it as reserved.
- Celery job queue latency reads past tasks whose ETA or countdown lies ahead, to the oldest task that is due: up to 1,000 tasks on Redis and 10 on RabbitMQ. It read 0 while due tasks waited behind such a task and no worker ran, so a manager on latency did not start one.
- A `celery_app` passed to `job_queue_size` or `job_queue_working` no longer keeps in its mailbox the late replies of the workers to the count of the tasks they hold, which grew for the life of the process with workers that answered late.
- Celery job queue latency on RabbitMQ no longer removes the oldest message of a quorum queue. Each sample returned that message with a reject, which RabbitMQ 4 counts toward the delivery limit of 20.
- Celery job queue size and latency on Redis count the tasks sent with a priority. The Redis transport keeps such a task in a list of its own for each priority step, and 1.x read only the list named after the queue, so a backlog of them read as an empty queue.
- Celery Redis latency skips corrupt JSON instead of raising, and Celery RabbitMQ latency reads 0 for a message whose `run_at` header cannot be parsed, where 1.x failed the sample.
- On Heroku, RQ samples read a `rediss://` URL without verifying the certificate, which Heroku Key-Value Store signs itself. 1.x failed with a certificate error unless the URL carried `ssl_cert_reqs=none`. A URL that sets `ssl_cert_reqs` is followed.
- RQ job queue latency skips an unreadable job timestamp instead of failing the whole sample.
- RQ Redis samples time out after 5 seconds when the broker does not respond.
- RQ samples with no queue names read RQ's registered queue set instead of scanning Redis with `KEYS`, and keep queue names that contain colons intact.
- A broker URL variable that holds only white space, such as `REDIS_URL=" "`, counts as unset, and white space around a URL is removed. 1.x passed either to the broker library.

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
