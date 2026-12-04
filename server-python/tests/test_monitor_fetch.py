"""SSRF gate for app/monitor/fetch_core.

Pure unit tests, no live network: DNS is behind _resolve and the socket/TLS
exchange behind _exchange, both monkeypatched here. This mirrors the repo's
"mock at the boundary" model (see tests/conftest.py, which opens no connection).

SEC-05 (sitemap XML external-entity / gzip-bomb safety) is deliberately NOT here:
fetch_core does not parse response bodies, so that test lands with the
sitemap/blog parser in a later step.
"""

from io import BytesIO

import pytest

from app.monitor import fetch_core as fc

PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"


def _fixed_resolve(ips):
    def resolve(host):
        return list(ips)
    return resolve


class _Recorder:
    """Stands in for _exchange: records every call and returns a fixed response."""

    def __init__(self, response):
        self.calls = []
        self._response = response

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self._response


def _raw(status=200, location=None, truncated=False, tls="2027-11-10 12:00:00"):
    return fc._RawResponse(status=status, location=location, truncated=truncated,
                           tls_expires_at=tls)


# ── SEC-01: loopback refused before any connect ──────────────────────────────

@pytest.mark.parametrize("host,ips", [
    ("localhost", ["127.0.0.1"]),
    ("localhost", ["::1"]),
    ("127.0.0.1", ["127.0.0.1"]),
])
def test_sec01_loopback_refused(monkeypatch, host, ips):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve(ips))
    rec = _Recorder(_raw())
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch(f"http://{host}/", approved_hosts={host})

    assert res.outcome == "blocked"
    assert rec.calls == []  # refused before any socket was opened


# ── SEC-02: private / link-local / ULA / mapped / metadata refused ───────────

_INTERNAL_IPS = [
    "10.0.0.5", "192.168.1.1", "172.16.0.9", "169.254.169.254",
    "::ffff:10.0.0.1", "fd00::1", "fe80::1", "100.64.0.1",
    "0.0.0.0", "224.0.0.1",
]


@pytest.mark.parametrize("ip", _INTERNAL_IPS)
def test_sec02_internal_resolution_refused(monkeypatch, ip):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([ip]))
    rec = _Recorder(_raw())
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("http://evil.example/", approved_hosts={"evil.example"})

    assert res.outcome == "blocked", ip
    assert rec.calls == []


@pytest.mark.parametrize("ip", _INTERNAL_IPS + ["127.0.0.1", "::1", "not-an-ip"])
def test_sec02_ip_blocked_pure(ip):
    assert fc._ip_blocked(ip) is True


@pytest.mark.parametrize("ip", [PUBLIC_V4, PUBLIC_V6, "1.1.1.1", "8.8.8.8"])
def test_sec02_public_ip_allowed(ip):
    assert fc._ip_blocked(ip) is False


@pytest.mark.parametrize("ip", ["2002:a00:1::1", "2002:c0a8:1::1", "2002:ffff::1"])
def test_6to4_blocked(ip):
    # 2002::/16 (6to4) is refused outright so an internal IPv4 cannot be smuggled
    # in via a 2002:<v4>:: address.
    assert fc._ip_blocked(ip) is True


# ── SEC-03: redirect to an internal address refused, no internal connect ─────

def test_sec03_redirect_to_internal_refused(monkeypatch):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    rec = _Recorder(_raw(status=302, location="http://169.254.169.254/latest/meta-data/"))
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("http://good.example/", approved_hosts={"good.example"})

    assert res.outcome == "blocked"
    assert len(rec.calls) == 1              # only the public first hop connected
    assert rec.calls[0]["ip"] == PUBLIC_V4  # never the internal target


def test_sec03_ip_guard_catches_allowlisted_internal(monkeypatch):
    # Even if the metadata address is (mis)placed on the allowlist, layer B still
    # refuses it — the two controls are independent.
    def resolve(host):
        return [PUBLIC_V4] if host == "good.example" else ["169.254.169.254"]

    monkeypatch.setattr(fc, "_resolve", resolve)
    rec = _Recorder(_raw(status=302, location="http://169.254.169.254/"))
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("http://good.example/",
                   approved_hosts={"good.example", "169.254.169.254"})

    assert res.outcome == "blocked"
    assert len(rec.calls) == 1


# ── SEC-04: DNS rebinding defeated by pinning to the validated IP ─────────────

def test_sec04_rebinding_pins_validated_ip(monkeypatch):
    calls = {"n": 0}

    def resolve(host):
        calls["n"] += 1
        # A rebind would hand back an internal address on a second lookup.
        return [PUBLIC_V4] if calls["n"] == 1 else ["10.0.0.1"]

    monkeypatch.setattr(fc, "_resolve", resolve)
    rec = _Recorder(_raw(status=200))
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("https://good.example/", approved_hosts={"good.example"})

    assert res.outcome == "ok"
    assert calls["n"] == 1                   # resolved once; not re-resolved at connect
    assert rec.calls[0]["ip"] == PUBLIC_V4   # connection pinned to the validated IP


def test_sec04_exchange_refuses_internal_ip_at_connect():
    # Defence in depth: the connect boundary itself rejects a disallowed IP
    # before opening a socket, so nothing can hand _exchange an internal target.
    with pytest.raises(fc._Blocked):
        fc._exchange(host="good.example", ip="10.0.0.1", port=80, use_tls=False,
                     path="/", connect_timeout=1, read_timeout=1,
                     max_bytes=1000, method="GET")


# ── SEC-06: userinfo, non-standard port, unsupported scheme refused ──────────

@pytest.mark.parametrize("url,needle", [
    ("http://user:pass@good.example/", "userinfo"),
    ("http://good.example:8080/", "port"),
    ("ftp://good.example/", "scheme"),
    ("file:///etc/passwd", "scheme"),
])
def test_sec06_malformed_targets_refused(monkeypatch, url, needle):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    rec = _Recorder(_raw())
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch(url, approved_hosts={"good.example"})

    assert res.outcome == "blocked"
    assert needle in res.reason.lower()
    assert rec.calls == []


# ── WEB-13: size cap and redirect cap are bounded and classified ─────────────

def test_web13_read_capped_aborts_over_limit():
    body, truncated = fc._read_capped(BytesIO(b"x" * 1000), max_bytes=100)
    assert truncated is True
    assert len(body) == 100


def test_web13_read_capped_under_limit():
    body, truncated = fc._read_capped(BytesIO(b"abc"), max_bytes=1000)
    assert truncated is False
    assert body == b"abc"


def test_web13_oversize_response_classified(monkeypatch):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    rec = _Recorder(_raw(status=200, truncated=True))
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("https://good.example/big", approved_hosts={"good.example"})

    assert res.outcome == "too_large"
    assert res.http_status == 200


def test_web13_redirect_cap_bounded(monkeypatch):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    rec = _Recorder(_raw(status=302, location="http://good.example/next"))
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("http://good.example/start", approved_hosts={"good.example"},
                   max_redirects=2)

    assert res.outcome == "blocked"
    assert "redirect" in res.reason.lower()
    assert len(rec.calls) == 3  # max_redirects + 1; bounded, not infinite


# ── Happy path ───────────────────────────────────────────────────────────────

def test_body_returned_on_ok(monkeypatch):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    resp = fc._RawResponse(status=200, body=b"<html>ok</html>",
                           content_type="text/html; charset=utf-8")
    monkeypatch.setattr(fc, "_exchange", _Recorder(resp))

    res = fc.fetch("https://good.example/", approved_hosts={"good.example"})

    assert res.outcome == "ok"
    assert res.body == b"<html>ok</html>"
    assert res.content_type == "text/html; charset=utf-8"


def test_oversize_body_still_too_large(monkeypatch):
    # Even with a body surfaced, a truncated (over-cap) read still wins.
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    resp = fc._RawResponse(status=200, truncated=True, body=b"x" * 100)
    monkeypatch.setattr(fc, "_exchange", _Recorder(resp))

    res = fc.fetch("https://good.example/big", approved_hosts={"good.example"})

    assert res.outcome == "too_large"
    assert res.body == b"x" * 100


def test_happy_path_ok(monkeypatch):
    monkeypatch.setattr(fc, "_resolve", _fixed_resolve([PUBLIC_V4]))
    rec = _Recorder(_raw(status=200, location=None, tls="2027-11-10 12:00:00"))
    monkeypatch.setattr(fc, "_exchange", rec)

    res = fc.fetch("https://good.example/health", approved_hosts={"good.example"})

    assert res.outcome == "ok"
    assert res.http_status == 200
    assert res.latency_ms is not None and res.latency_ms >= 0
    assert res.tls_expires_at == "2027-11-10 12:00:00"
    assert res.redirect_chain == []
    assert res.final_url == "https://good.example/health"
    assert rec.calls[0]["ip"] == PUBLIC_V4
