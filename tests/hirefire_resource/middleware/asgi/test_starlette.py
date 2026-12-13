import time
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from freezegun import freeze_time
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from hirefire_resource import HireFire
from hirefire_resource.dispatcher import Dispatcher
from hirefire_resource.middleware.asgi.starlette import HireFireMiddleware


async def catch_all(request):
    return PlainTextResponse("DEFAULT")


app = Starlette(routes=[Route("/{path:path}", catch_all)])
app = HireFireMiddleware(app)


@pytest_asyncio.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.asyncio
async def test_pass_through_without_token(client):
    with patch.object(Dispatcher, "start") as mock_start:
        with HireFire.configure() as config:
            config.dyno("worker", lambda: 1.23)
        response = await client.get(
            "/any", headers={"x-request-start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.text == "DEFAULT"
        mock_start.assert_not_called()


@pytest.mark.asyncio
@freeze_time("2000-01-01 00:00:00")
async def test_samples_without_web_dyno_via_identity(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start") as mock_start:
        response = await client.get(
            "/any", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.text == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }
        mock_start.assert_called()


@pytest.mark.asyncio
@freeze_time("2000-01-01 00:00:00")
async def test_falls_back_to_x_queue_start(client, set_HIREFIRE_TOKEN, monkeypatch):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        response = await client.get(
            "/any", headers={"x-queue-start": str(int(time.time() * 1000 - 5))}
        )
        assert response.status_code == 200
        assert response.text == "DEFAULT"
        _ts = int(time.time())
        assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
            _ts: {"sum": float(5), "count": 1}
        }


@pytest.mark.asyncio
async def test_a_request_starts_the_clock_of_its_event_loop_once_the_client_samples(
    client, set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    with patch.object(Dispatcher, "start"):
        before = int(time.time())
        await client.get("/any")
        after = int(time.time())
        heard = HireFire.configuration.requests.open_until()
        assert heard is not None
        assert before <= heard <= after


@pytest.mark.asyncio
async def test_a_request_starts_no_clock_while_the_client_does_not_sample(client):
    await client.get("/any")

    assert HireFire.configuration.requests.open_until() is None


@pytest.mark.asyncio
@freeze_time("2000-01-01 00:00:00")
async def test_double_mounted_asgi_middleware_measures_once(
    set_HIREFIRE_TOKEN, monkeypatch
):
    monkeypatch.setenv("DYNO", "web.1")
    double_wrapped = HireFireMiddleware(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=double_wrapped), base_url="http://test"
    ) as double_client:
        with patch.object(Dispatcher, "start"):
            response = await double_client.get(
                "/any", headers={"X-Request-Start": str(int(time.time() * 1000 - 5))}
            )

    assert response.status_code == 200
    assert HireFire.configuration.buffer.flush()["web"]["rqt"] == {
        int(time.time()): {"sum": 5.0, "count": 1}
    }
