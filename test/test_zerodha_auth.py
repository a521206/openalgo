from types import SimpleNamespace

import pytest

from broker.zerodha.api import auth_api


@pytest.mark.parametrize("user_id", ["AB1234", None])
def test_authenticate_broker_returns_token_and_user_id(monkeypatch, user_id):
    monkeypatch.setenv("BROKER_API_KEY", "api-key")
    monkeypatch.setenv("BROKER_API_SECRET", "api-secret")
    monkeypatch.setattr(
        auth_api,
        "get_httpx_client",
        lambda: SimpleNamespace(
            post=lambda *args, **kwargs: SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"data": {"access_token": "access", "user_id": user_id}},
            )
        ),
    )

    assert auth_api.authenticate_broker("request-token") == ("access", user_id, None)


def test_authenticate_broker_returns_exchange_error(monkeypatch):
    monkeypatch.setenv("BROKER_API_KEY", "api-key")
    monkeypatch.setenv("BROKER_API_SECRET", "api-secret")

    def fail_request(*args, **kwargs):
        raise RuntimeError("exchange failed")

    monkeypatch.setattr(auth_api, "get_httpx_client", lambda: SimpleNamespace(post=fail_request))

    assert auth_api.authenticate_broker("request-token") == (
        None,
        None,
        "API error: exchange failed",
    )
