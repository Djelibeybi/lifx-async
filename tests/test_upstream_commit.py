"""Tests for the upstream commit lookup used by the code generators."""

from __future__ import annotations

import json
from email.message import Message
from http.client import IncompleteRead
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request

import pytest

from lifx._upstream import UpstreamCommit, fetch_upstream_commit

COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"
PAYLOAD = [
    {"sha": COMMIT_SHA, "commit": {"committer": {"date": "2026-01-02T03:04:05Z"}}}
]


@pytest.fixture(autouse=True)
def _no_ambient_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a token in the developer's or runner's environment out of the tests."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


def _response(payload: object) -> Mock:
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=None)
    response.read = Mock(return_value=json.dumps(payload).encode())
    return response


class TestFetchUpstreamCommit:
    def test_success_returns_hash_and_commit_date(self) -> None:
        with patch("lifx._upstream.urlopen", return_value=_response(PAYLOAD)) as op:
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        assert commit == UpstreamCommit(COMMIT_SHA, "2026-01-02T03:04:05Z")
        url = op.call_args.args[0].full_url
        assert url.startswith("https://api.github.com/repos/LIFX/products/commits?")
        assert "path=products.json" in url
        assert "sha=master" in url

    def test_network_failure_yields_unknown(self) -> None:
        with patch("lifx._upstream.urlopen", side_effect=OSError("offline")):
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        assert commit == UpstreamCommit("unknown", "unknown")

    def test_malformed_payload_yields_unknown(self) -> None:
        with patch("lifx._upstream.urlopen", return_value=_response([])):
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        assert commit == UpstreamCommit("unknown", "unknown")

    def test_invalid_json_yields_unknown(self) -> None:
        response = _response([])
        response.read = Mock(return_value=b"{ nope")
        with patch("lifx._upstream.urlopen", return_value=response):
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        assert commit == UpstreamCommit("unknown", "unknown")


def _sent_request() -> Request:
    """Run a successful lookup and return the request it sent."""
    with patch("lifx._upstream.urlopen", return_value=_response(PAYLOAD)) as op:
        fetch_upstream_commit("LIFX/products", "master", "products.json")
    return op.call_args.args[0]


class TestToken:
    def test_no_token_is_sent_when_none_is_set(self) -> None:
        assert not _sent_request().has_header("Authorization")

    @pytest.mark.parametrize("value", ["", "  \n"])
    def test_blank_token_counts_as_unset(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("GH_TOKEN", value)

        assert not _sent_request().has_header("Authorization")

    @pytest.mark.parametrize("name", ["GH_TOKEN", "GITHUB_TOKEN"])
    def test_token_from_environment_is_sent(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setenv(name, "example-token\n")
        request = _sent_request()

        assert request.host == "api.github.com"
        assert request.get_header("Authorization") == "Bearer example-token"

    def test_gh_token_wins_over_github_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH_TOKEN", "first")
        monkeypatch.setenv("GITHUB_TOKEN", "second")

        assert _sent_request().get_header("Authorization") == "Bearer first"

    def test_blank_gh_token_falls_back_to_github_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH_TOKEN", " ")
        monkeypatch.setenv("GITHUB_TOKEN", "second")

        assert _sent_request().get_header("Authorization") == "Bearer second"

    def test_token_does_not_follow_a_redirect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GH_TOKEN", "example-token")
        redirected = HTTPRedirectHandler().redirect_request(
            _sent_request(), Mock(), 302, "Found", Message(), "https://example.com/"
        )

        assert redirected is not None
        assert not redirected.has_header("Authorization")

    def test_malformed_token_is_not_printed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # http.client quotes the whole header in the ValueError it raises for a
        # value with an embedded line break.
        monkeypatch.setenv("GH_TOKEN", "example\ntoken")
        error = ValueError("Invalid header value b'Bearer example\\ntoken'")
        with patch("lifx._upstream.urlopen", side_effect=error):
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        output = capsys.readouterr()
        assert commit == UpstreamCommit()
        assert "ValueError" in output.err
        assert "example" not in output.out + output.err


class TestFailureIsReported:
    def test_rate_limit_reason_reaches_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        headers = Message()
        headers["X-RateLimit-Remaining"] = "0"
        error = HTTPError(
            "https://api.github.com/", 403, "rate limit exceeded", headers, None
        )
        with patch("lifx._upstream.urlopen", side_effect=error):
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        message = capsys.readouterr().err
        assert commit == UpstreamCommit()
        assert "LIFX/products" in message
        assert "products.json" in message
        assert "HTTP Error 403: rate limit exceeded" in message
        assert "requests remaining: 0" in message

    def test_network_reason_reaches_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("lifx._upstream.urlopen", side_effect=OSError("offline")):
            fetch_upstream_commit("LIFX/products", "master", "products.json")

        assert "offline" in capsys.readouterr().err

    def test_truncated_response_yields_unknown(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        response = _response(PAYLOAD)
        response.read = Mock(side_effect=IncompleteRead(b""))
        with patch("lifx._upstream.urlopen", return_value=response):
            commit = fetch_upstream_commit("LIFX/products", "master", "products.json")

        assert commit == UpstreamCommit()
        assert "IncompleteRead" in capsys.readouterr().err

    def test_success_prints_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        _sent_request()

        output = capsys.readouterr()
        assert output.out + output.err == ""


class TestHeaderLines:
    def test_header_names_hash_and_timestamp(self) -> None:
        text = UpstreamCommit(COMMIT_SHA, "2026-01-02T03:04:05Z").header_lines()

        assert COMMIT_SHA in text
        assert "2026-01-02T03:04:05Z" in text
