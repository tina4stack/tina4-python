# Copyright (c) 2026 Code Infinity
# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# Tests for tina4_python.core.middleware
import os
import time
import pytest
from tina4_python.core.middleware import CorsMiddleware, RateLimiter, RequestLoggerMiddleware


class MockRequest:
    """Minimal request stub for middleware tests."""

    def __init__(self, method="GET", headers=None, ip="127.0.0.1"):
        self.method = method
        self.headers = headers or {}
        self.ip = ip


class MockResponse:
    """Minimal response stub for middleware tests."""

    def __init__(self):
        self._headers = {}
        self.status_code = 200

    def header(self, name, value):
        self._headers[name] = value
        return self

    def status(self, code):
        self.status_code = code
        return self


# ── CORS Tests ──────────────────────────────────────────────────


class TestCorsMiddleware:
    """Positive tests for CORS middleware."""

    def test_default_allows_no_origins(self, monkeypatch):
        # BREAKING (ADR-0018): the default was "*"; it is now deny.
        monkeypatch.delenv("TINA4_CORS_ORIGINS", raising=False)
        cors = CorsMiddleware()
        assert cors.allowed_origin("https://example.com") == ""

    def test_explicit_wildcard_allows_all_origins(self):
        os.environ["TINA4_CORS_ORIGINS"] = "*"
        try:
            cors = CorsMiddleware()
            assert cors.allowed_origin("https://example.com") == "*"
        finally:
            del os.environ["TINA4_CORS_ORIGINS"]

    def test_apply_sets_cors_headers(self):
        os.environ["TINA4_CORS_ORIGINS"] = "*"   # was the old default
        try:
            cors = CorsMiddleware()
            req = MockRequest(headers={"origin": "https://example.com"})
            resp = MockResponse()
            cors.apply(req, resp)
            assert resp._headers["access-control-allow-origin"] == "*"
            assert "GET" in resp._headers["access-control-allow-methods"]
            assert "Content-Type" in resp._headers["access-control-allow-headers"]
        finally:
            del os.environ["TINA4_CORS_ORIGINS"]

    def test_specific_origin_allowed(self):
        os.environ["TINA4_CORS_ORIGINS"] = "https://app.com,https://admin.com"
        try:
            cors = CorsMiddleware()
            assert cors.allowed_origin("https://app.com") == "https://app.com"
            assert cors.allowed_origin("https://admin.com") == "https://admin.com"
        finally:
            del os.environ["TINA4_CORS_ORIGINS"]

    def test_credentials_header_for_specific_origin(self):
        # Credentials are opt-IN (default false), so must be enabled explicitly.
        os.environ["TINA4_CORS_ORIGINS"] = "https://app.com"
        os.environ["TINA4_CORS_CREDENTIALS"] = "true"
        try:
            cors = CorsMiddleware()
            req = MockRequest(headers={"origin": "https://app.com"})
            resp = MockResponse()
            cors.apply(req, resp)
            assert resp._headers.get("access-control-allow-credentials") == "true"
        finally:
            del os.environ["TINA4_CORS_ORIGINS"]
            del os.environ["TINA4_CORS_CREDENTIALS"]

    def test_preflight_detection(self):
        cors = CorsMiddleware()
        req = MockRequest(
            method="OPTIONS",
            headers={
                "origin": "https://app.com",
                "access-control-request-method": "POST",
            },
        )
        assert cors.is_preflight(req) is True

    def test_custom_max_age(self):
        os.environ["TINA4_CORS_MAX_AGE"] = "3600"
        os.environ["TINA4_CORS_ORIGINS"] = "*"   # was the old default
        try:
            cors = CorsMiddleware()
            req = MockRequest(headers={"origin": "https://app.com"})
            resp = MockResponse()
            cors.apply(req, resp)
            assert resp._headers["access-control-max-age"] == "3600"
        finally:
            del os.environ["TINA4_CORS_MAX_AGE"]
            del os.environ["TINA4_CORS_ORIGINS"]


class TestCorsMiddlewareNegative:
    """Negative tests for CORS middleware."""

    def test_disallowed_origin(self):
        os.environ["TINA4_CORS_ORIGINS"] = "https://app.com"
        try:
            cors = CorsMiddleware()
            assert cors.allowed_origin("https://evil.com") == ""
        finally:
            del os.environ["TINA4_CORS_ORIGINS"]

    def test_no_origin_header(self):
        # BREAKING (ADR-0018): this used to assert "*" because the default was
        # allow-all. Unconfigured now emits nothing at all.
        cors = CorsMiddleware()
        req = MockRequest(headers={})
        resp = MockResponse()
        cors.apply(req, resp)
        assert "access-control-allow-origin" not in resp._headers

    def test_not_preflight_without_request_method(self):
        cors = CorsMiddleware()
        req = MockRequest(method="OPTIONS", headers={"origin": "https://app.com"})
        assert cors.is_preflight(req) is False

    def test_not_preflight_for_get(self):
        cors = CorsMiddleware()
        req = MockRequest(
            method="GET",
            headers={
                "origin": "https://app.com",
                "access-control-request-method": "GET",
            },
        )
        assert cors.is_preflight(req) is False


# ── Rate Limiter Tests ──────────────────────────────────────────


class TestRateLimiter:
    """Positive tests for a route's own rate limiter: RateLimiter(limit, window)."""

    def test_allows_under_limit(self):
        limiter = RateLimiter(10, 60)
        allowed, info = limiter.check("10.0.0.1")
        assert allowed is True
        assert info["remaining"] == 9

    def test_tracks_remaining(self):
        limiter = RateLimiter(5, 60)
        for i in range(3):
            limiter.check("10.0.0.2")
        allowed, info = limiter.check("10.0.0.2")
        assert allowed is True
        assert info["remaining"] == 1

    def test_separate_ips(self):
        limiter = RateLimiter(2, 60)
        limiter.check("10.0.0.3")
        limiter.check("10.0.0.3")
        # IP .3 is at limit, but .4 should be fine
        allowed, _ = limiter.check("10.0.0.4")
        assert allowed is True

    def test_headers_applied(self):
        from tina4_python.core.response import Response
        limiter = RateLimiter(100, 60)
        resp = Response()
        info = {"limit": 100, "remaining": 99, "reset": 1786363060}
        limiter.apply_headers(resp, info)
        headers = {name.lower(): value for name, value in resp._headers}
        assert headers["x-ratelimit-limit"] == "100"
        assert headers["x-ratelimit-remaining"] == "99"
        assert headers["x-ratelimit-reset"] == "1786363060"

    def test_env_config(self):
        os.environ["TINA4_RATE_LIMIT"] = "50"
        os.environ["TINA4_RATE_WINDOW"] = "30"
        try:
            limiter = RateLimiter()
            assert limiter.limit == 50
            assert limiter.window == 30
        finally:
            del os.environ["TINA4_RATE_LIMIT"]
            del os.environ["TINA4_RATE_WINDOW"]


class TestRateLimiterNegative:
    """Negative tests for rate limiter."""

    def test_blocks_over_limit(self):
        limiter = RateLimiter(3, 60)
        for _ in range(3):
            limiter.check("10.0.0.5")
        allowed, info = limiter.check("10.0.0.5")
        assert allowed is False
        assert info["remaining"] == 0

    def test_blocked_response_has_reset(self):
        limiter = RateLimiter(1, 60)
        limiter.check("10.0.0.6")
        allowed, info = limiter.check("10.0.0.6")
        assert allowed is False
        # absolute Unix seconds: the bucket is full again about a window from now
        assert time.time() + 55 <= info["reset"] <= time.time() + 61
        assert 1 <= info["retry_after"] <= 60

    def test_window_expiry(self):
        limiter = RateLimiter(1, 1)  # one token a second
        limiter.check("10.0.0.7")
        # Should be blocked
        allowed, _ = limiter.check("10.0.0.7")
        assert allowed is False
        # Wait for the token to come back
        time.sleep(1.1)
        allowed, _ = limiter.check("10.0.0.7")
        assert allowed is True

    def test_numbers_that_cannot_work_are_refused(self):
        from tina4_python.core.rate_limiter import RateLimitConfigError
        for limit, window in ((0, 60), (-1, 60), (5, 0), (5, float("nan")), (True, 60)):
            with pytest.raises(RateLimitConfigError):
                RateLimiter(limit, window)


# ── Request logging (v3.13.14) ───────────────────────────────────
# The dev server printed the startup banner then went silent because
# requests were never logged to stdout: the global dev-server path had
# no per-request log line, and RequestLoggerMiddleware used an
# unconfigured stdlib logger whose info() is dropped. Both now route
# through the Tina4 Log → stdout.

class MockReqLog:
    def __init__(self, method="GET", path="/api/x"):
        self.method = method
        self.url = path
        self.path = path


class TestRequestLoggerMiddleware:
    def test_after_log_emits_via_tina4_log(self, capsys):
        from tina4_python.debug import Log
        Log.configure(level="info")
        req = MockReqLog("GET", "/api/widgets")
        resp = MockResponse()
        resp.status_code = 200
        RequestLoggerMiddleware.before_log(req, resp)
        RequestLoggerMiddleware.after_log(req, resp)
        out = capsys.readouterr().out
        assert "GET /api/widgets -> 200" in out, (
            "request log must reach stdout via Tina4 Log (was a silent stdlib logger)"
        )

    def test_after_log_includes_elapsed_ms(self, capsys):
        from tina4_python.debug import Log
        Log.configure(level="info")
        req = MockReqLog("POST", "/api/orders")
        resp = MockResponse()
        resp.status_code = 201
        RequestLoggerMiddleware.before_log(req, resp)
        RequestLoggerMiddleware.after_log(req, resp)
        out = capsys.readouterr().out
        assert "POST /api/orders -> 201" in out
        assert "ms)" in out

    def test_after_log_omits_the_query_string(self, capsys):
        # A real Request built from an ASGI scope: request.url carries the query
        # string (secrets and all), request.path does not. The log line must use
        # the path, so OAuth codes / reset tokens / API keys never reach the log.
        from tina4_python.core.request import Request
        from tina4_python.debug import Log
        Log.configure(level="info")
        req = Request.from_scope({
            "method": "GET",
            "path": "/auth/callback",
            "query_string": b"code=s3cret&token=s3cret2",
            "headers": [(b"host", b"app.example")],
            "client": ("127.0.0.1", 5555),
        })
        assert "s3cret" in req.url, "precondition: request.url must carry the query string"
        resp = MockResponse()
        resp.status_code = 200
        RequestLoggerMiddleware.before_log(req, resp)
        RequestLoggerMiddleware.after_log(req, resp)
        out = capsys.readouterr().out
        assert "GET /auth/callback -> 200" in out
        assert "s3cret" not in out, "the query string (and its secrets) must not reach the log"


class TestRequestLoggingEnabled:
    """The TINA4_LOG_REQUESTS gate: explicit true/false wins; unset
    follows dev mode."""

    def setup_method(self):
        os.environ.pop("TINA4_LOG_REQUESTS", None)

    def teardown_method(self):
        os.environ.pop("TINA4_LOG_REQUESTS", None)

    def test_unset_follows_dev_true(self):
        from tina4_python.core.server import _request_logging_enabled
        assert _request_logging_enabled(is_dev=True) is True

    def test_unset_follows_dev_false(self):
        from tina4_python.core.server import _request_logging_enabled
        assert _request_logging_enabled(is_dev=False) is False

    def test_explicit_true_overrides_prod(self):
        from tina4_python.core.server import _request_logging_enabled
        os.environ["TINA4_LOG_REQUESTS"] = "true"
        assert _request_logging_enabled(is_dev=False) is True

    def test_explicit_false_overrides_dev(self):
        from tina4_python.core.server import _request_logging_enabled
        os.environ["TINA4_LOG_REQUESTS"] = "false"
        assert _request_logging_enabled(is_dev=True) is False
