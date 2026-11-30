import base64
import hashlib
import hmac
import logging
import secrets
import struct
import time
from urllib.parse import quote

logger = logging.getLogger(__name__)

DIGITS = 6
PERIOD = 30
ALGORITHM = "SHA1"


def generate_secret(num_bytes: int = 20) -> str:
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def _b32decode(secret_b32: str) -> bytes:
    s = secret_b32.strip().replace(" ", "").upper()
    pad = "=" * ((8 - len(s) % 8) % 8)
    return base64.b32decode(s + pad)


def _hotp(secret_b32: str, counter: int, digits: int = DIGITS) -> str:
    key = _b32decode(secret_b32)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = (
        (digest[offset] & 0x7F) << 24
        | (digest[offset + 1] & 0xFF) << 16
        | (digest[offset + 2] & 0xFF) << 8
        | (digest[offset + 3] & 0xFF)
    )
    return str(binary % (10 ** digits)).zfill(digits)


def code_at(secret_b32: str, at: float | None = None, digits: int = DIGITS,
            period: int = PERIOD) -> str:
    now = int(at if at is not None else time.time())
    return _hotp(secret_b32, now // period, digits)


#: How far beyond the accepted window to keep looking, purely to diagnose a
#: wrong server clock. Nothing here widens what is accepted.
_SKEW_PROBE_STEPS = 20  # ±10 minutes


def verify(secret_b32: str, code: str, at: float | None = None,
           window: int = 1, digits: int = DIGITS, period: int = PERIOD) -> bool:
    """Check a TOTP code against the server clock, ±`window` steps (±30s).

    The window is deliberately NOT widened to paper over a wrong clock. TOTP is
    a shared-time protocol: if this host's clock is off by more than ~30 seconds
    every code a user types is rejected, and no amount of widening makes that
    correct — it only makes the second factor weaker while hiding the fault.

    So on failure we keep probing outwards, and if the code WOULD have matched
    at a larger drift we log it with the implied skew. That turns "2FA randomly
    doesn't work" — which previously surfaced to users as a mysterious logout —
    into one line in the log naming the real problem and the remedy.
    """
    if not secret_b32 or not code:
        return False
    cleaned = str(code).strip().replace(" ", "")
    if not cleaned.isdigit():
        return False
    cleaned = cleaned.zfill(digits)
    now = int(at if at is not None else time.time())
    counter = now // period
    for drift in range(-window, window + 1):
        candidate = _hotp(secret_b32, counter + drift, digits)
        if hmac.compare_digest(candidate, cleaned):
            return True

    _warn_if_clock_skewed(secret_b32, cleaned, counter, window, digits, period)
    return False


def _warn_if_clock_skewed(secret_b32: str, cleaned: str, counter: int,
                          window: int, digits: int, period: int) -> None:
    """Log if a rejected code would have matched at a larger drift.

    A genuine wrong code matches at no drift at all, so this stays silent for
    ordinary typos. Matching 3 steps out is not a typo — it is this machine's
    clock disagreeing with the user's phone, and the fix is NTP, not this file.
    """
    for drift in range(-_SKEW_PROBE_STEPS, _SKEW_PROBE_STEPS + 1):
        if abs(drift) <= window:
            continue
        if hmac.compare_digest(_hotp(secret_b32, counter + drift, digits), cleaned):
            logger.warning(
                "TOTP code rejected but matched %+d steps away (~%+d seconds). "
                "This server's clock looks wrong — check `timedatectl` and enable "
                "NTP. Until it is fixed, two-step verification will fail for "
                "everyone whose device has the correct time.",
                drift, drift * period,
            )
            return


def provisioning_uri(secret_b32: str, account_name: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account_name}")
    params = (
        f"secret={secret_b32}"
        f"&issuer={quote(issuer)}"
        f"&algorithm={ALGORITHM}"
        f"&digits={DIGITS}"
        f"&period={PERIOD}"
    )
    return f"otpauth://totp/{label}?{params}"
