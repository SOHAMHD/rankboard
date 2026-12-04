"""One safe outbound HTTP(S) fetch for the SEO Monitor.

This is the only place the Monitor is allowed to reach the network, and it is
built to be hostile to SSRF. Nothing here parses a response body — it returns a
structured result and the raw status — so the XML external-entity and gzip-bomb
concerns (SEC-05) do NOT live here; they belong with the sitemap/blog parser
that actually parses XML, and will be added in that step.

Stdlib only: urllib.parse / http.client / ssl / socket / ipaddress. No requests,
no httpx, no new dependencies. http.client is used directly rather than
urllib.request precisely because urllib honours HTTP(S)_PROXY environment
variables and auto-follows redirects; http.client does neither, so proxy env
vars are ignored and every redirect is validated by this module before it is
followed.

Two mandatory, layered controls, applied to the initial URL AND every redirect
hop before any socket is opened:

  A. Approved-host allowlist. The caller passes the set of hosts it approves; a
     request to any other host is refused before DNS resolution.
  B. An IP guard that cannot be bypassed. The host is resolved to all A/AAAA
     addresses; if ANY of them is loopback / private / link-local / unique-local
     / reserved / multicast / an IPv4-mapped IPv6 address / the cloud metadata
     address, the whole request is refused. The connection is then pinned to a
     validated public IP (we connect to that IP, while TLS SNI and certificate
     validation still run against the hostname), so a DNS record that changes
     between the check and the connect — a rebinding attack — cannot steer the
     socket to an internal address.

Everything is bounded: connect and read timeouts, a redirect cap, and a decoded
response-size cap that is streamed and aborted past the limit. TLS certificates
are always verified (never bypassed); the certificate's notAfter is captured so
website.py can later check expiry. Network failures are classified into the
`outcome` field, never raised to the caller.

Testability seams: `_resolve(host)` (DNS) and `_exchange(...)` (the socket/TLS
exchange) are module-level functions tests monkeypatch; `_ip_blocked(ip)` and
`_read_capped(reader, max_bytes)` are pure and tested directly.
"""

import http.client
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

#: A realistic, browser-like User-Agent. Many sites (e.g. Wix / Cloudflare bot
#: protection) return 403/429 to an obviously-automated agent, so a Mozilla UA
#: cuts down needless blocks (WEB-06). It is a generic, widely-shared browser
#: string on purpose: no user, project, or email detail ever leaves this process
#: in a header. The WEB-06 classification fix is the real correctness guarantee —
#: some sites block by more than UA — this just reduces how often we hit it.
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

_CHUNK = 65536

#: IPv4 ranges that must never be reachable. is_private/is_reserved cover most of
#: these already; they are listed explicitly so the policy is auditable and does
#: not depend on a stdlib classification quietly changing between versions.
_BLOCKED_V4_NETS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
))
_BLOCKED_V6_NETS = tuple(ipaddress.ip_network(n) for n in (
    "::1/128", "::/128", "fc00::/7", "fe80::/10", "ff00::/8",
    "2001:db8::/32", "64:ff9b::/96", "100::/64",
    # 6to4: the whole /16 is refused so an internal IPv4 cannot be smuggled in
    # via a 2002:<v4>:: address (e.g. 2002:0a00:0001:: -> 10.0.0.1).
    "2002::/16",
))


class _Blocked(Exception):
    """An internal signal that a target or hop was refused by policy.

    Never propagates to the caller: `fetch` converts it into a `blocked` result.
    """


@dataclass
class FetchResult:
    outcome: str                       # ok | blocked | unreachable | timeout | too_large | tls_error
    reason: str = ""
    final_url: str | None = None
    http_status: int | None = None
    latency_ms: int | None = None
    tls_expires_at: str | None = None  # 'YYYY-MM-DD HH:MM:SS' UTC, or None for http
    redirect_chain: list[str] = field(default_factory=list)
    # The (size-capped) response body of the final hop, and its Content-Type.
    # Surfaced for consumers that must parse it (e.g. WordPress posts JSON). The
    # body is whatever _read_capped returned, so the size cap still governs it —
    # a `too_large` result carries the truncated prefix, not the whole body.
    body: bytes = b""
    content_type: str | None = None


@dataclass
class _RawResponse:
    status: int
    location: str | None = None
    truncated: bool = False
    tls_expires_at: str | None = None
    body: bytes = b""
    content_type: str | None = None


# ── Pure helpers (tested directly) ───────────────────────────────────────────

def _ip_blocked(ip: str) -> bool:
    """True if `ip` is any address the Monitor must never connect to.

    Unparseable input is treated as blocked — failing closed is the only safe
    default for a guard.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True

    # IPv4-mapped IPv6 (::ffff:10.0.0.1) is refused outright: it is a common way
    # to smuggle an internal IPv4 target past an IPv6-only check.
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return True

    if (addr.is_loopback or addr.is_link_local or addr.is_multicast
            or addr.is_reserved or addr.is_unspecified or addr.is_private):
        return True

    nets = _BLOCKED_V4_NETS if addr.version == 4 else _BLOCKED_V6_NETS
    return any(addr in net for net in nets)


def _read_capped(reader, max_bytes: int) -> tuple[bytes, bool]:
    """Read from `reader` up to `max_bytes`, aborting (streaming) once exceeded.

    Returns (body, truncated). `reader` only needs a .read(n) method, so a test
    can pass a BytesIO. The read stops at the first chunk that pushes the total
    past the cap rather than buffering the whole response first — a response
    larger than the cap is never fully materialised.
    """
    out = bytearray()
    while True:
        chunk = reader.read(_CHUNK)
        if not chunk:
            return bytes(out), False
        out += chunk
        if len(out) > max_bytes:
            return bytes(out[:max_bytes]), True


def _cert_not_after(cert: dict | None) -> str | None:
    """The certificate's notAfter as 'YYYY-MM-DD HH:MM:SS' UTC, or None."""
    if not cert:
        return None
    raw = cert.get("notAfter")
    if not raw:
        return None
    try:
        ts = ssl.cert_time_to_seconds(raw)
    except (ValueError, TypeError):
        return raw
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


# ── Seams (monkeypatched in tests) ───────────────────────────────────────────

def _resolve(host: str) -> list[str]:
    """Every A/AAAA address for `host`, de-duplicated. The DNS seam."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for *_rest, sockaddr in infos:
        ip = sockaddr[0]
        if ip not in ips:
            ips.append(ip)
    return ips


def _exchange(*, host: str, ip: str, port: int, use_tls: bool, path: str,
              connect_timeout: float, read_timeout: float, max_bytes: int,
              method: str) -> _RawResponse:
    """Perform one request against a *pinned* IP. The socket/TLS seam.

    Connects to `ip` (already validated by the caller), not to `host`, so DNS
    cannot be re-consulted between validation and connect. As defence in depth
    the IP is re-checked here too: this function will not open a socket to a
    disallowed address even if one is somehow passed in.
    """
    if _ip_blocked(ip):
        raise _Blocked(f"refusing to connect to disallowed address {ip}")

    sock = socket.create_connection((ip, port), timeout=connect_timeout)
    tls_expires_at = None
    try:
        sock.settimeout(read_timeout)
        if use_tls:
            # Default context: certificate verification and hostname checking are
            # ON and are never disabled. server_hostname drives both SNI and the
            # certificate match, against the real hostname even though the socket
            # is pinned to a specific IP.
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
            tls_expires_at = _cert_not_after(sock.getpeercert())

        # http.client builds the Host header from (host, port) and writes to the
        # socket we hand it, so no reconnect and no DNS happen here.
        conn = http.client.HTTPConnection(host, port, timeout=read_timeout)
        conn.sock = sock
        conn.request(method, path or "/", headers={
            "User-Agent": _USER_AGENT,
            "Accept": "*/*",
            # Force identity so decoded size equals bytes read — no gzip bomb can
            # expand past the cap unseen.
            "Accept-Encoding": "identity",
            "Connection": "close",
        })
        resp = conn.getresponse()
        body, truncated = _read_capped(resp, max_bytes)
        return _RawResponse(
            status=resp.status,
            location=resp.getheader("Location"),
            truncated=truncated,
            tls_expires_at=tls_expires_at,
            body=body,
            content_type=resp.getheader("Content-Type"),
        )
    finally:
        try:
            sock.close()
        except OSError:
            pass


# ── Validation ───────────────────────────────────────────────────────────────

def _validate_target(url: str, approved_hosts: set[str],
                     allow_ports: frozenset[int]) -> tuple[str, int, bool, str]:
    """Scheme / userinfo / host-allowlist / port checks. Raises _Blocked."""
    parts = urlsplit(url)

    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise _Blocked(f"unsupported scheme {scheme!r} (only http/https allowed)")

    if parts.username or parts.password:
        raise _Blocked("URL carries userinfo (user:pass@…), which is not allowed")

    host = parts.hostname
    if not host:
        raise _Blocked("URL has no host")
    host = host.lower()
    if host not in approved_hosts:
        raise _Blocked(f"host {host!r} is not in the approved allowlist")

    try:
        port = parts.port
    except ValueError:
        raise _Blocked("URL has an invalid port")
    if port is not None and port not in allow_ports:
        raise _Blocked(
            f"port {port} is not an allowed port (only {sorted(allow_ports)})"
        )
    effective_port = port if port is not None else _DEFAULT_PORTS[scheme]

    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return host, effective_port, scheme == "https", path


# ── Public entry point ───────────────────────────────────────────────────────

def fetch(url: str, *, approved_hosts, allow_ports=frozenset({80, 443}),
          max_redirects: int = 5, max_bytes: int = 5_000_000,
          connect_timeout: float = 5.0, read_timeout: float = 10.0,
          method: str = "GET") -> FetchResult:
    """Fetch `url` safely, following redirects manually with full re-validation.

    `approved_hosts` is the allowlist (any iterable of hostnames). Every outcome
    is reported through FetchResult.outcome; this function does not raise on a
    network or policy failure.
    """
    approved = {h.lower() for h in approved_hosts}
    start = time.monotonic()
    chain: list[str] = []
    current = url
    redirects = 0

    while True:
        try:
            host, port, use_tls, path = _validate_target(current, approved, allow_ports)
        except _Blocked as exc:
            return FetchResult(outcome="blocked", reason=str(exc), final_url=current,
                               redirect_chain=list(chain), latency_ms=_ms(start))

        try:
            ips = _resolve(host)
        except (socket.gaierror, OSError) as exc:
            return FetchResult(outcome="unreachable", reason=f"DNS resolution failed: {exc}",
                               final_url=current, redirect_chain=list(chain), latency_ms=_ms(start))
        if not ips:
            return FetchResult(outcome="unreachable", reason="host has no DNS records",
                               final_url=current, redirect_chain=list(chain), latency_ms=_ms(start))

        bad = next((ip for ip in ips if _ip_blocked(ip)), None)
        if bad is not None:
            return FetchResult(outcome="blocked",
                               reason=f"host {host!r} resolves to a disallowed address ({bad})",
                               final_url=current, redirect_chain=list(chain), latency_ms=_ms(start))

        # Pin to a validated address. Every resolved IP passed the guard, so the
        # first is safe; the connection uses it rather than re-resolving `host`.
        pinned = ips[0]

        try:
            resp = _exchange(host=host, ip=pinned, port=port, use_tls=use_tls, path=path,
                             connect_timeout=connect_timeout, read_timeout=read_timeout,
                             max_bytes=max_bytes, method=method)
        except _Blocked as exc:
            return FetchResult(outcome="blocked", reason=str(exc), final_url=current,
                               redirect_chain=list(chain), latency_ms=_ms(start))
        except (socket.timeout, TimeoutError) as exc:
            return FetchResult(outcome="timeout", reason=f"timed out: {exc}", final_url=current,
                               redirect_chain=list(chain), latency_ms=_ms(start))
        except (ssl.SSLError, ssl.CertificateError) as exc:
            return FetchResult(outcome="tls_error", reason=f"TLS failure: {exc}", final_url=current,
                               redirect_chain=list(chain), latency_ms=_ms(start))
        except (ConnectionError, OSError) as exc:
            return FetchResult(outcome="unreachable", reason=f"connection failed: {exc}",
                               final_url=current, redirect_chain=list(chain), latency_ms=_ms(start))
        except Exception as exc:  # noqa: BLE001 — the contract is "never raise to the caller"
            return FetchResult(outcome="unreachable", reason=f"unexpected error: {exc}",
                               final_url=current, redirect_chain=list(chain), latency_ms=_ms(start))

        if resp.truncated:
            return FetchResult(outcome="too_large", reason=f"response exceeded {max_bytes} bytes",
                               final_url=current, http_status=resp.status,
                               tls_expires_at=resp.tls_expires_at,
                               body=resp.body, content_type=resp.content_type,
                               redirect_chain=list(chain), latency_ms=_ms(start))

        if resp.status in _REDIRECT_CODES and resp.location:
            if redirects >= max_redirects:
                return FetchResult(outcome="blocked",
                                   reason=f"exceeded redirect limit ({max_redirects})",
                                   final_url=current, http_status=resp.status,
                                   redirect_chain=list(chain), latency_ms=_ms(start))
            redirects += 1
            chain.append(current)
            current = urljoin(current, resp.location)
            continue

        return FetchResult(outcome="ok", final_url=current, http_status=resp.status,
                           tls_expires_at=resp.tls_expires_at,
                           body=resp.body, content_type=resp.content_type,
                           redirect_chain=list(chain), latency_ms=_ms(start))
