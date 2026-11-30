"""Which HTTP status a failed credential check returns.

This looks like a detail and is not. The client treats **any** 401 as "your
token is dead": `api.js` clears localStorage and dispatches SESSION_EXPIRED, and
`App.jsx` re-renders the login screen with "your session expired".

So returning 401 for a wrong 2FA code logged the user out for a typo. They were
bounced back to email and password, and the real message — "That code isn't
right" — never rendered, because the 2FA view had already unmounted. Users
reported it as "it keeps saying my session expired and I have to log in several
times before it works".

A wrong code is a statement about the code. The session is fine. These tests
pin that distinction down so it cannot regress by someone "tidying up" the
status codes later.

They read the source rather than exercising the endpoints: every one of these
handlers needs a database row, and nothing else in this suite opens a
connection. The parsing is exact — it walks the AST for `raise HTTPException(N,
...)` inside a named function — so it cannot be fooled by a comment or a string.
"""

import ast
import pathlib

import pytest

AUTH_PY = pathlib.Path(__file__).resolve().parent.parent / "app" / "routers" / "auth.py"
_TREE = ast.parse(AUTH_PY.read_text(encoding="utf-8"))


def _raises(func_name: str) -> list[tuple[int, str]]:
    """Every (status, message) raised via HTTPException inside `func_name`."""
    for node in ast.walk(_TREE):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            out = []
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and getattr(sub.func, "id", None) == "HTTPException"
                    and sub.args
                    and isinstance(sub.args[0], ast.Constant)
                ):
                    msg = ""
                    if len(sub.args) > 1 and isinstance(sub.args[1], ast.Constant):
                        msg = str(sub.args[1].value)
                    out.append((sub.args[0].value, msg))
            return out
    raise AssertionError(f"{func_name} not found in auth.py")


def _raised_statuses(func_name: str) -> list[int]:
    return [status for status, _ in _raises(func_name)]


def _status_for(func_name: str, message_fragment: str) -> int:
    """The status raised alongside a particular message.

    Asserting only "a 400 appears somewhere in this function" is too loose —
    these handlers raise several, so such a test passes even after the one you
    care about regresses. This pins the status to its specific condition.
    """
    for status, msg in _raises(func_name):
        if message_fragment.lower() in msg.lower():
            return status
    raise AssertionError(
        f"No HTTPException in {func_name} with a message containing "
        f"{message_fragment!r}. Messages present: "
        f"{[m for _, m in _raises(func_name)]}"
    )


# ── the endpoints a user hits while signing in ────────────────────────
# None of these may return 401 for a bad credential. A 401 here is reserved for
# "the bearer token itself is no longer valid", which is the only thing that
# should end a session.

@pytest.mark.parametrize("handler", [
    "twofa_verify",         # wrong TOTP code, and a replayed one
    "twofa_verify_backup",  # wrong backup code
])
def test_a_bad_second_factor_does_not_return_401(handler):
    assert 401 not in _raised_statuses(handler), (
        f"{handler} raises 401. The client reads that as an expired session and "
        f"signs the user out — for a mistyped code. Use 400 (or 409 for a "
        f"replay), which is what /2fa/enroll/confirm has always used."
    )


def test_a_wrong_totp_code_is_a_400():
    # Pinned to its own message. Asserting merely "a 400 exists in this
    # function" passed even with the bug present, because the "set up two-step
    # verification first" branch is also a 400.
    assert _status_for("twofa_verify", "isn't right") == 400


def test_a_replayed_code_is_a_409():
    # Distinguishable from "wrong code": the code was right, it has already been
    # spent. 409 lets the client say "wait for the next one" rather than
    # "that's wrong", which is the more useful instruction.
    assert _status_for("twofa_verify", "already used") == 409


def test_a_wrong_backup_code_is_a_400():
    assert _status_for("twofa_verify_backup", "isn't valid") == 400


def test_a_wrong_password_otp_is_a_400():
    assert _status_for("password_change", "isn't right") == 400


def test_an_expired_password_otp_is_a_400():
    assert _status_for("password_change", "has expired") == 400


def test_the_lockout_is_still_a_429():
    # Throttling is a real, separate condition and must survive this change.
    assert 429 in _raised_statuses("twofa_verify")
    assert 429 in _raised_statuses("twofa_verify_backup")


def test_enrolment_and_verification_agree():
    # The asymmetry between these two was the original tell: enrolling with a
    # wrong code returned 400 and worked fine, while *using* 2FA with a wrong
    # code returned 401 and logged you out. Same condition, same status.
    assert 401 not in _raised_statuses("twofa_enroll_confirm")
    assert 401 not in _raised_statuses("twofa_verify")


# ── password flows ────────────────────────────────────────────────────
# Same failure mode: being signed out part-way through changing your password,
# with no way to tell that the code was simply wrong.

def test_changing_a_password_with_a_bad_code_does_not_401():
    assert 401 not in _raised_statuses("password_change")


def test_forgot_password_reset_does_not_401():
    # Unauthenticated — there is no session to expire — but a 401 still made the
    # client show "your session expired" to someone who was never signed in.
    assert 401 not in _raised_statuses("forgot_password_reset")


# ── what must still 401 ───────────────────────────────────────────────

def test_login_still_401s_on_wrong_credentials():
    # This one is correct and must not be "fixed" by the same sweep: the caller
    # is unauthenticated and 401 is the honest answer. The client is protected
    # from it by CREDENTIAL_CHECK in api.js, which exempts /auth/login.
    assert 401 in _raised_statuses("login")
