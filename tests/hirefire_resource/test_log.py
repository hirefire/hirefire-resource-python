import io
import logging
import threading
import time

import pytest

from hirefire_resource import HireFire
from hirefire_resource.log import Once, address, format_error, quote, safe_log, verbose
from tests.helpers import STARTING, boot_in_a_new_process, log_messages

HOST_FORMAT = "host %(levelname)s %(name)s %(message)s"


@pytest.fixture
def logger(caplog):
    caplog.set_level(logging.NOTSET, logger="hirefire_resource")
    return logging.getLogger("hirefire_resource")


def cut_off_from_every_handler(logger, monkeypatch):
    monkeypatch.setattr(logger, "propagate", False)


@pytest.fixture
def host_stream():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(HOST_FORMAT))
    logging.getLogger().addHandler(handler)
    yield stream
    logging.getLogger().removeHandler(handler)


def test_a_line_reaches_a_handler_of_the_host_in_its_format_and_is_not_printed(
    logger, host_stream, capsys
):
    logger.setLevel(logging.INFO)

    safe_log(logger, "info", "ready")

    assert host_stream.getvalue() == "host INFO hirefire_resource ready\n"
    assert capsys.readouterr().out == ""


def test_a_line_below_the_level_of_the_host_is_not_logged(logger, host_stream, capsys):
    logger.setLevel(logging.WARNING)

    safe_log(logger, "info", "ready")
    safe_log(logger, "warning", "careful")

    assert host_stream.getvalue() == "host WARNING hirefire_resource careful\n"
    assert capsys.readouterr().out == ""


def test_a_line_is_printed_to_stdout_when_the_host_has_no_handler(
    logger, monkeypatch, capsys
):
    cut_off_from_every_handler(logger, monkeypatch)

    safe_log(logger, "info", "ready")
    safe_log(logger, "error", "broken")

    captured = capsys.readouterr()
    assert captured.out == "ready\nbroken\n"
    assert captured.err == ""


def test_a_printed_line_goes_to_the_stdout_of_that_moment(logger, monkeypatch):
    cut_off_from_every_handler(logger, monkeypatch)
    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)

    safe_log(logger, "info", "ready")

    assert stream.getvalue() == "ready\n"


def test_a_level_on_the_logger_holds_a_printed_line_back(logger, monkeypatch, capsys):
    cut_off_from_every_handler(logger, monkeypatch)
    logger.setLevel(logging.WARNING)

    safe_log(logger, "info", "ready")
    safe_log(logger, "warning", "careful")

    assert capsys.readouterr().out == "careful\n"


def test_a_disabled_logger_prints_nothing(logger, monkeypatch, capsys):
    cut_off_from_every_handler(logger, monkeypatch)
    monkeypatch.setattr(logger, "disabled", True)

    safe_log(logger, "error", "broken")

    assert capsys.readouterr().out == ""


def test_a_bare_script_prints_the_lines_of_the_client_to_stdout():
    result = boot_in_a_new_process()

    assert STARTING in result.stdout.splitlines()
    assert "HireFire" not in result.stderr


def test_a_script_that_configures_logging_after_the_import_gets_the_lines_in_its_format():
    result = boot_in_a_new_process(
        "import logging\n"
        f"logging.basicConfig(level=logging.INFO, format={HOST_FORMAT!r})"
    )

    assert f"host INFO hirefire_resource {STARTING}" in result.stderr.splitlines()
    assert "HireFire" not in result.stdout


def test_a_script_that_logs_from_warning_up_gets_no_info_line():
    result = boot_in_a_new_process("import logging\nlogging.basicConfig()")

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_a_logging_configuration_that_disables_existing_loggers_keeps_the_lines():
    config = {
        "version": 1,
        "formatters": {"host": {"format": HOST_FORMAT}},
        "handlers": {
            "console": {"class": "logging.StreamHandler", "formatter": "host"}
        },
        "root": {"level": "INFO", "handlers": ["console"]},
    }

    result = boot_in_a_new_process(
        f"import logging.config\nlogging.config.dictConfig({config!r})"
    )

    assert f"host INFO hirefire_resource {STARTING}" in result.stderr.splitlines()


def test_delegates_to_the_logger(caplog):
    logger = logging.getLogger("hirefire_resource.test_log")
    with caplog.at_level(logging.ERROR, logger=logger.name):
        safe_log(logger, "error", "boom")
    assert "boom" in caplog.text


def test_swallows_a_raising_logger():
    class RaisingLogger:
        def error(self, message):
            raise OSError("closed stream")

    safe_log(RaisingLogger(), "error", "boom")


def test_skips_a_logger_that_does_not_respond_to_the_level():
    safe_log(object(), "error", "boom")


def test_safe_with_none_logger():
    safe_log(None, "error", "boom")


def test_format_error_strips_url_userinfo():
    error = RuntimeError("redis://user:secret@127.0.0.1:6379/0 failed")
    text = format_error(error)
    assert "secret" not in text
    assert "redis://***@127.0.0.1:6379/0" in text


@pytest.mark.parametrize(
    "text, expected",
    [
        ("redis://:p/ss@host:6379/0", "redis://***@host:6379/0"),
        ("rediss://:pa@ss@host:6379", "rediss://***@host:6379"),
        ("amqp://guest:gu%40est@host//", "amqp://***@host//"),
        ("redis://:pa?ss@host:6379/0", "redis://***"),
        ("redis://:pa#ss@host:6379/0", "redis://***"),
        ("redis://host:6379/0?password=secret", "redis://host:6379/0?***"),
        ("redis://host:6379/0#secret", "redis://host:6379/0#***"),
        (
            "rediss://user:secret@host:6380/0?password=other&ssl_cert_reqs=none",
            "rediss://***@host:6380/0?***",
        ),
        (
            "postgres://host/app?password=secret failed",
            "postgres://host/app?*** failed",
        ),
        ("redis://host:6379/0?password=p@ss", "redis://***"),
        ("redis://?password=secret", "redis://?***"),
        ("what? who@host", "what? who@host"),
        ("no reply from redis://host:6379/0", "no reply from redis://host:6379/0"),
        ("http://host/path failed for a@b", "http://host/path failed for a@b"),
        ("://user:secret@host", "://***@host"),
        ("redis://@host:6379/0", "redis://***@host:6379/0"),
        ("user@://host", "user@://host"),
    ],
)
def test_format_error_hides_the_credentials_of_a_url_and_nothing_else(text, expected):
    assert format_error(RuntimeError(text)) == f"RuntimeError: {expected}"


def test_format_error_hides_all_of_a_url_with_an_at_sign_after_its_query():
    error = RuntimeError("redis://host:6379/0?name=a@b failed")

    assert format_error(error) == "RuntimeError: redis://*** failed"


def test_format_error_names_the_class_of_an_error_whose_text_cannot_be_built():
    class Unreadable(Exception):
        def __str__(self):
            raise RuntimeError("no text")

    assert format_error(Unreadable()) == "an error that cannot be shown (Unreadable)"


@pytest.mark.parametrize("space", ["\xa0", chr(0x2028), "\x85", chr(0x3000)])
def test_format_error_hides_a_password_that_holds_white_space_outside_ascii(space):
    error = RuntimeError(f"redis://user:first{space}second@host:6379/0 failed")

    line = format_error(error)

    assert "first" not in line
    assert "second" not in line
    assert line == "RuntimeError: redis://***@host:6379/0 failed"


@pytest.mark.parametrize("space", [" ", "\t", "\n", "\v", "\f", "\r"])
def test_format_error_ends_a_url_at_ascii_white_space(space):
    line = format_error(RuntimeError(f"redis://host:6379/0{space}user@example.com"))

    assert line.startswith("RuntimeError: redis://host:6379/0")
    assert line.endswith("user@example.com")


def test_format_error_takes_linear_time_for_a_text_of_many_urls_without_credentials():
    error = RuntimeError("http://a," * 16_000)

    started = time.monotonic()
    line = format_error(error)

    assert time.monotonic() - started < 2
    assert line == "RuntimeError: " + "http://a," * 16_000


def test_format_error_keeps_an_error_text_on_one_line():
    error = RuntimeError("bad\x00reply\r\n[HireFire] forged \u2028line")

    assert format_error(error) == (
        "RuntimeError: bad\\x00reply\\r\\n[HireFire] forged \\u2028line"
    )


def test_a_printed_line_is_flushed_at_once(logger, monkeypatch):
    class Stream(io.StringIO):
        flushes = 0

        def flush(self):
            self.flushes += 1

    cut_off_from_every_handler(logger, monkeypatch)
    stream = Stream()
    monkeypatch.setattr("sys.stdout", stream)

    safe_log(logger, "info", "ready")

    assert stream.getvalue() == "ready\n"
    assert stream.flushes == 1


@pytest.mark.parametrize(
    "value, expected",
    [
        ("worker", '"worker"'),
        ("Wörker 2", '"Wörker 2"'),
        ('a "b" \\ c', '"a \\"b\\" \\\\ c"'),
        ("a\nb\u2028c\x7f", '"a\\nb\\u2028c\\x7f"'),
        (None, "None"),
        (5, "5"),
    ],
)
def test_quote_puts_a_text_in_double_quotes_on_one_line_and_leaves_another_value(
    value, expected
):
    assert quote(value) == expected


def test_quote_keeps_non_string_repr_on_one_line():
    class Multiline:
        def __repr__(self):
            return "bad\r\n[HireFire] forged\u2028line"

    assert quote(Multiline()) == "bad\\r\\n[HireFire] forged\\u2028line"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        (" 1 ", True),
        ("true", True),
        ("\tyes\n", True),
        ("0", False),
        ("false", False),
        ("No", False),
        (" false\n", False),
        ("\tFALSE ", False),
        (" 0 ", False),
        (" no\r\n", False),
        (" ", False),
        ("\n", False),
        ("", False),
    ],
)
def test_the_verbose_lines_follow_the_value_of_the_variable_without_the_space_around_it(
    monkeypatch, value, expected
):
    monkeypatch.setenv("HIREFIRE_VERBOSE", value)

    assert verbose() is expected


def test_the_verbose_lines_are_off_without_the_variable():
    assert verbose() is False


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "rediss://user:secret@redis.example:6380/1",
            "rediss://***@redis.example:6380/1",
        ),
        ("redis://:secret@host/0?password=other#x", "redis://***@host/0"),
        ("redis://:pa?ss#wo@host/0", "redis://***"),
        ("redis://host/0?password=secret", "redis://host/0"),
        ("redis://host\n:6379", "redis://host\\n:6379"),
        ("redis://user:my secret@host:6379/0", "redis://***@host:6379/0"),
        ("redis://user:p\nSECRET@host:6379/0", "redis://***@host:6379/0"),
        ("redis://user:p\tsecret@host:6379/0", "redis://***@host:6379/0"),
        ("redis://user:p?a secret@host:6379/0", "redis://***"),
        ("redis://user:pass@host:6379/0", "redis://***@host:6379/0"),
        ("default:s3cret@redis.example:6379", "***@redis.example:6379"),
        ("//user:pass@redis.example:6379/0", "//***@redis.example:6379/0"),
        ("//user:pass@host/0?secret=1", "//***@host/0"),
        ("user:p@ss@host:6379?password=1", "***@host:6379"),
        ("default:pa?ss@redis.example:6379", "***"),
        ("//default:pa?ss@redis.example:6379", "//***"),
        ("default:s3cret@host:6379?next=https://other", "***@host:6379"),
        ("//user:pass@host:6379/0?next=http://other", "//***@host:6379/0"),
        ("host:6379", "host:6379"),
        ("//host:6379/0", "//host:6379/0"),
    ],
)
def test_address_hides_credentials_and_drops_the_query_and_fragment(url, expected):
    assert address(url) == expected


@pytest.fixture
def once():
    return Once(HireFire.configuration)


def test_a_line_is_logged_the_first_time_and_not_again(once, caplog):
    for _ in range(3):
        once.log("warning", "cpu_unresolved", lambda: "no identity")

    assert log_messages(caplog) == ["no identity"]
    assert caplog.records[0].levelno == logging.WARNING


def test_the_message_is_not_built_for_a_line_that_was_logged_before(once):
    built = []
    for _ in range(2):
        once.log("error", "problem", lambda: str(built.append(1)), key="worker")

    assert built == [1]


def test_each_key_of_a_kind_and_each_kind_gets_its_own_line(once, caplog):
    once.log("error", "unknown_adapter", lambda: "first", key="worker")
    once.log("error", "unknown_adapter", lambda: "second", key="mailer")
    once.log("error", "unloaded_adapter", lambda: "third", key="worker")
    once.log("error", "unknown_adapter", lambda: "fourth", key=("worker", "rq"))
    once.log("error", "unknown_adapter", lambda: "fifth", key="worker")

    assert log_messages(caplog) == ["first", "second", "third", "fourth"]


def test_the_line_is_logged_at_the_level_given(once, caplog):
    once.log("info", "a", lambda: "informed")
    once.log("error", "b", lambda: "failed")

    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.INFO, "informed"),
        (logging.ERROR, "failed"),
    ]


def test_a_kind_remembers_its_last_256_keys(once, caplog):
    assert Once.LIMIT == 256
    for index in range(1, Once.LIMIT + 1):
        once.log("warning", "queue", lambda: "line", key=index)
    once.log("warning", "queue", lambda: "line", key=1)
    assert len(log_messages(caplog)) == Once.LIMIT

    once.log("warning", "queue", lambda: "line", key=Once.LIMIT + 1)
    once.log("warning", "queue", lambda: "line", key=2)
    once.log("warning", "queue", lambda: "line", key=1)
    assert len(log_messages(caplog)) == Once.LIMIT + 2


def test_threads_that_arrive_together_log_one_line(once, caplog):
    gate = threading.Event()

    def arrive():
        gate.wait()
        once.log("warning", "together", lambda: "together")

    threads = [threading.Thread(target=arrive) for _ in range(8)]
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join()

    assert log_messages(caplog) == ["together"]


def test_the_logger_in_use_when_the_line_is_due_receives_it(once, caplog):
    received = []

    class Later:
        def warning(self, message):
            received.append(message)

    HireFire.configuration.logger = Later()

    once.log("warning", "swapped", lambda: "to the new logger")

    assert log_messages(caplog) == []
    assert received == ["to the new logger"]


def test_a_logger_that_raises_does_not_raise_into_the_caller(once):
    class Broken:
        def warning(self, message):
            raise OSError("closed stream")

    HireFire.configuration.logger = Broken()

    once.log("warning", "broken", lambda: "lost")


def test_a_lock_that_was_held_at_a_fork_is_replaced_in_the_child(once, caplog):
    once.log("warning", "before", lambda: "before")
    once._mutex.acquire()

    once.unlock_after_fork()
    once.log("warning", "before", lambda: "before")
    once.log("warning", "after", lambda: "after")

    assert log_messages(caplog) == ["before", "after"]
