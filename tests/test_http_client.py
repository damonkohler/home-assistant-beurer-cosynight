"""Tests for HttpClient protocol compliance and FakeHttpClient behavior."""

from __future__ import annotations

import pytest

from custom_components.beurer_cosynight.beurer_cosynight import (
    AiohttpClient,
    ApiError,
    CannotConnectError,
    HttpStatusError,
)
from tests.conftest import FakeHttpClient
from tests.fake_beurer_cloud import (
    API_HOST,
    DEVICE_LIST_URL,
    FakeBeurerCloud,
    Reply,
    connection_refused,
    oauth_error,
    redirect,
    server_error,
    timed_out,
)


class TestFakeHttpClientProtocol:
    """Verify FakeHttpClient conforms to the HttpClient protocol."""

    def test_conforms_to_http_client_protocol(self, fake_http_client):
        """FakeHttpClient should be recognized as an HttpClient."""
        from custom_components.beurer_cosynight.beurer_cosynight import HttpClient

        assert isinstance(fake_http_client, HttpClient)

    def test_has_get_method(self, fake_http_client):
        """FakeHttpClient must have an async get() method."""

        assert hasattr(fake_http_client, "get")

    def test_has_post_method(self, fake_http_client):
        """FakeHttpClient must have an async post() method."""

        assert hasattr(fake_http_client, "post")

    def test_has_close_method(self, fake_http_client):
        """FakeHttpClient must have an async close() method."""

        assert hasattr(fake_http_client, "close")


class TestFakeHttpClientBehavior:
    """Test FakeHttpClient response queuing and request recording."""

    async def test_get_returns_queued_response(self):
        client = FakeHttpClient([{"key": "value"}])
        result = await client.get("http://example.com")
        assert result == {"key": "value"}

    async def test_post_returns_queued_response(self):
        client = FakeHttpClient([{"key": "value"}])
        result = await client.post("http://example.com", json={"x": 1})
        assert result == {"key": "value"}

    async def test_records_get_requests(self):
        client = FakeHttpClient([{"ok": True}])
        await client.get("http://example.com/api", headers={"Auth": "Bearer tok"})
        assert len(client.requests) == 1
        method, url, kwargs = client.requests[0]
        assert method == "GET"
        assert url == "http://example.com/api"
        assert kwargs["headers"] == {"Auth": "Bearer tok"}

    async def test_records_post_requests_with_data(self):
        client = FakeHttpClient([{"ok": True}])
        await client.post("http://example.com/api", data={"grant_type": "password"})
        method, url, kwargs = client.requests[0]
        assert method == "POST"
        assert kwargs["data"] == {"grant_type": "password"}

    async def test_records_post_requests_with_json(self):
        client = FakeHttpClient([{"ok": True}])
        await client.post("http://example.com/api", json={"id": "device-1"})
        kwargs = client.requests[0][2]
        assert kwargs["json"] == {"id": "device-1"}

    async def test_raises_queued_auth_error(self):
        """FakeHttpClient should raise AuthError when queued."""
        from custom_components.beurer_cosynight.beurer_cosynight import AuthError

        client = FakeHttpClient()
        client.add_error(AuthError("unauthorized"))
        with pytest.raises(AuthError):
            await client.get("http://example.com")

    async def test_raises_queued_api_error(self):
        """FakeHttpClient should raise ApiError when queued."""
        from custom_components.beurer_cosynight.beurer_cosynight import ApiError

        client = FakeHttpClient()
        client.add_error(ApiError("server error"))
        with pytest.raises(ApiError):
            await client.post("http://example.com")

    async def test_no_responses_left_raises_runtime_error(self):
        client = FakeHttpClient()
        with pytest.raises(RuntimeError, match="no more queued responses"):
            await client.get("http://example.com")

    async def test_close_sets_closed_flag(self):
        client = FakeHttpClient()
        assert not client.closed
        await client.close()
        assert client.closed

    async def test_multiple_responses_consumed_in_order(self):
        client = FakeHttpClient([{"first": True}, {"second": True}])
        r1 = await client.get("http://a")
        r2 = await client.post("http://b")
        assert r1 == {"first": True}
        assert r2 == {"second": True}

    async def test_add_response_appends_to_queue(self):
        client = FakeHttpClient()
        client.add_response({"added": True})
        result = await client.get("http://x")
        assert result == {"added": True}

    async def test_mixed_responses_and_errors(self):
        """Interleaved successes and errors should work."""
        from custom_components.beurer_cosynight.beurer_cosynight import ApiError

        client = FakeHttpClient([{"ok": True}])
        client.add_error(ApiError("fail"))
        client.add_response({"recovered": True})

        r1 = await client.get("http://a")
        assert r1 == {"ok": True}

        with pytest.raises(ApiError):
            await client.get("http://b")

        r3 = await client.get("http://c")
        assert r3 == {"recovered": True}


class TestAiohttpClientErrors:
    """AiohttpClient maps transport failures and HTTP errors to client errors.

    The session is a real ``aiohttp.ClientSession`` answered by
    ``FakeBeurerCloud``; each test scripts the device-list reply.
    """

    @pytest.fixture
    async def cloud(self):
        fake = FakeBeurerCloud()
        yield fake
        await fake.close()

    async def _get(self, cloud: FakeBeurerCloud, reply: Reply):
        cloud.device_outage["List"] = reply
        return await AiohttpClient(cloud.session()).get(DEVICE_LIST_URL, timeout=10)

    async def test_json_body_is_returned(self, cloud):
        assert await self._get(cloud, Reply(json={"devices": []})) == {"devices": []}

    @pytest.mark.parametrize("status", [500, 502, 503])
    async def test_server_error_is_cannot_connect(self, cloud, status):
        with pytest.raises(CannotConnectError) as caught:
            await self._get(cloud, server_error(status))
        assert str(status) in str(caught.value)
        assert API_HOST in str(caught.value)

    @pytest.mark.parametrize("kind", ["refused", "timeout"])
    async def test_transport_failure_is_cannot_connect_naming_only_its_type(
        self, cloud, kind
    ):
        reply = connection_refused() if kind == "refused" else timed_out()
        with pytest.raises(CannotConnectError) as caught:
            await self._get(cloud, reply)
        assert type(reply.exc).__name__ in str(caught.value)
        assert "synthetic connection refused" not in str(caught.value)

    async def test_client_error_carries_status_and_json_body(self, cloud):
        with pytest.raises(HttpStatusError) as caught:
            await self._get(cloud, oauth_error(400, "invalid_grant", "locked"))
        assert caught.value.status == 400
        assert caught.value.body == {
            "error": "invalid_grant",
            "error_description": "locked",
        }

    @pytest.mark.parametrize(
        "text", ["", "<html>no</html>", "[1, 2]"], ids=["empty", "html", "json-list"]
    )
    async def test_client_error_without_a_json_object_has_no_body(self, cloud, text):
        with pytest.raises(HttpStatusError) as caught:
            await self._get(cloud, Reply(status=401, text=text))
        assert caught.value.status == 401
        assert caught.value.body is None

    @pytest.mark.parametrize("status", [300, 301, 302, 303, 304, 307, 308])
    async def test_redirect_is_an_api_error_and_is_not_followed(self, cloud, status):
        with pytest.raises(ApiError) as caught:
            await self._get(cloud, redirect(status, f"https://{API_HOST}/elsewhere"))
        assert not isinstance(caught.value, (CannotConnectError, HttpStatusError))
        assert str(status) in str(caught.value)
        assert [r.url for r in cloud.requests] == [DEVICE_LIST_URL]

    @pytest.mark.parametrize(
        ("reply", "error"),
        [
            pytest.param(
                Reply(status=429, text="", headers={"Retry-After": "120"}),
                HttpStatusError,
                id="429",
            ),
            pytest.param(
                Reply(status=503, text="", headers={"Retry-After": "120"}),
                CannotConnectError,
                id="503",
            ),
        ],
    )
    async def test_error_carries_the_retry_after_header(self, cloud, reply, error):
        with pytest.raises(error) as caught:
            await self._get(cloud, reply)
        assert caught.value.retry_after == "120"

    async def test_non_json_success_is_an_api_error(self, cloud):
        reply = Reply(
            text="<html>synthetic</html>",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        with pytest.raises(ApiError) as caught:
            await self._get(cloud, reply)
        assert not isinstance(caught.value, (CannotConnectError, HttpStatusError))
