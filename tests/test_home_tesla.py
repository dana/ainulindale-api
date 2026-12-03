from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from ainulindale_api.apps.home import models
from ainulindale_api.main import app


@pytest.fixture
def client():
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def admin_session():
    return models.HomeSession(
        id="session-dana-tesla",
        user_id="user-dana",
        email="diederich@gmail.com",
        name="Dana M. Diederich",
        is_authenticated=True,
    )


@pytest.fixture
def readonly_session():
    return models.HomeSession(
        id="session-michelle-tesla",
        user_id="user-michelle",
        email="msdiederich@gmail.com",
        name="Michelle Diederich",
        is_authenticated=True,
    )


@pytest.fixture
def non_allowlisted_session():
    return models.HomeSession(
        id="session-stranger-tesla",
        user_id="user-stranger",
        email="stranger@example.com",
        name="Unauthorized User",
        is_authenticated=True,
    )


@pytest.fixture
def mock_tesla_db():
    with (
        patch(
            "ainulindale_api.apps.home.models.get_session",
            new_callable=AsyncMock,
        ) as mock_get_session,
        patch(
            "ainulindale_api.apps.home.models.get_user",
            new_callable=AsyncMock,
        ) as mock_get_user,
    ):
        mock_get_session.return_value = None
        mock_get_user.return_value = None
        yield {"get_session": mock_get_session, "get_user": mock_get_user}


def test_home_tesla_unauthenticated_blocked(client, mock_tesla_db):
    client.cookies.clear()
    mock_tesla_db["get_session"].return_value = None

    res_root = client.get("/home/tesla", follow_redirects=False)
    assert res_root.status_code == 303
    assert res_root.headers["location"] == "/home/tesla/"

    res_slash = client.get("/home/tesla/", follow_redirects=False)
    assert res_slash.status_code == 303
    assert res_slash.headers["location"] == "/home/auth/google/login"

    res_api = client.get("/home/tesla/api/status")
    assert res_api.status_code == 401
    assert res_api.json()["detail"] == "Authentication required"


def test_home_tesla_non_allowlisted_forbidden(
    client, mock_tesla_db, non_allowlisted_session
):
    client.cookies.set("ainulindale_home_session", "session-stranger-tesla")
    mock_tesla_db["get_session"].return_value = non_allowlisted_session

    res = client.get("/home/tesla/", follow_redirects=False)
    assert res.status_code == 403
    assert "stranger@example.com" in res.text


def test_home_tesla_admin_proxy_succeeds(client, mock_tesla_db, admin_session):
    client.cookies.set("ainulindale_home_session", "session-dana-tesla")
    mock_tesla_db["get_session"].return_value = admin_session

    mock_res = MagicMock()
    mock_res.status_code = 200
    mock_res.headers = {"content-type": "application/json"}
    mock_res.content = b'{"telemetry":{"car_state":"Charging"}}'

    with patch(
        "httpx.AsyncClient.request", new_callable=AsyncMock, return_value=mock_res
    ) as mock_req:
        res = client.get("/home/tesla/api/status")
        assert res.status_code == 200
        assert res.json()["telemetry"]["car_state"] == "Charging"
        sent_headers = mock_req.call_args.kwargs["headers"]
        assert sent_headers["x-forwarded-role"] == "admin"


def test_home_tesla_readonly_blocks_mutations(client, mock_tesla_db, readonly_session):
    client.cookies.set("ainulindale_home_session", "session-michelle-tesla")
    mock_tesla_db["get_session"].return_value = readonly_session

    res = client.post("/home/tesla/api/wake")
    assert res.status_code == 403
    assert "Read-only access" in res.json()["detail"]

    mock_res = MagicMock()
    mock_res.status_code = 200
    mock_res.headers = {"content-type": "application/json"}
    mock_res.content = b'{"ok":true}'

    with patch(
        "httpx.AsyncClient.request", new_callable=AsyncMock, return_value=mock_res
    ):
        for action in ("lock", "unlock", "trunk", "frunk", "sentry"):
            res_cmd = client.post(f"/home/tesla/api/{action}")
            assert res_cmd.status_code == 200
            assert res_cmd.json()["ok"] is True


def test_home_tesla_upstream_unavailable_502(client, mock_tesla_db, admin_session):
    client.cookies.set("ainulindale_home_session", "session-dana-tesla")
    mock_tesla_db["get_session"].return_value = admin_session

    with patch(
        "httpx.AsyncClient.request",
        new_callable=AsyncMock,
        side_effect=httpx.ConnectError("Connection refused"),
    ):
        res_api = client.get("/home/tesla/api/status")
        assert res_api.status_code == 502
        assert "unavailable" in res_api.json()["detail"]

        res_html = client.get("/home/tesla/")
        assert res_html.status_code == 502
        assert "Tesla Tracker Unavailable" in res_html.text
