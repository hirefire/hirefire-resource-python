import time
from unittest.mock import patch

import pytest
from freezegun import freeze_time
from quart import Quart

from hirefire_resource import HireFire
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.middleware.asgi.quart import HireFireMiddleware

app = Quart(__name__)
app.asgi_app = HireFireMiddleware(app.asgi_app)
app.config["TESTING"] = True


async def catch_all(path):
    return "DEFAULT", 200


app.add_url_rule("/<path:path>", "catch_all", catch_all)


@pytest.fixture
def client():
    return app.test_client()


@pytest.mark.asyncio
async def test_pass_through_without_token(client):
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure() as config:
            config.dyno("worker", lambda: 1.23)
        response = await client.get(
            "/any", headers={"x-request-start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert (await response.get_data(as_text=True)) == "DEFAULT"
        mock_start.assert_not_called()


@pytest.mark.asyncio
@freeze_time("2000-01-01 00:00:00")
async def test_samples_without_web_dyno_via_identity(
    set_HIREFIRE_TOKEN, client, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start") as mock_start:
        response = await client.get(
            "/any", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert (await response.get_data(as_text=True)) == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }
        mock_start.assert_called()


@pytest.mark.asyncio
@freeze_time("2000-01-01 00:00:00")
async def test_falls_back_to_x_queue_start(set_HIREFIRE_TOKEN, client, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        response = await client.get(
            "/any", headers={"x-queue-start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert (await response.get_data(as_text=True)) == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrapped",
    [lambda app: app, lambda app: app.asgi_app],
    ids=["app", "app.asgi_app"],
)
async def test_the_app_object_and_its_asgi_app_are_started_served_and_measured_alike(
    wrapped, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    started = []

    async def index():
        return "index"

    host = Quart(__name__)
    host.add_url_rule("/", "index", index)
    host.before_serving(lambda: started.append(True))
    host.asgi_app = HireFireMiddleware(wrapped(host))

    async with host.test_app() as running:
        with freeze_time("2000-01-01 00:00:00"), patch.object(Dispatcher, "start"):
            now = int(time.time())
            response = await running.test_client().get(
                "/", headers={"X-Request-Start": str(now * 1000 - 5)}
            )

    assert started == [True]
    assert response.status_code == 200
    assert (await response.get_data(as_text=True)) == "index"
    assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
        now: {"sum": 5.0, "count": 1}
    }
