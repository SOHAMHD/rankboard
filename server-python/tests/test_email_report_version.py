"""The send-path change for Step 6: emails.report_version_id is written on report
sends and left NULL otherwise. No network (no provider configured in tests, so
_deliver takes the outbox path)."""

from app.services import email_service


class _Cur:
    def __init__(self, lastrowid=None, row=None):
        self.lastrowid = lastrowid
        self._row = row

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        upper = sql.strip().upper()
        if upper.startswith("INSERT INTO EMAILS"):
            return _Cur(lastrowid=42)
        if upper.startswith("SELECT * FROM EMAILS"):
            return _Cur(row={"id": 42})
        return _Cur()


def _emails_insert_params(db):
    for sql, params in db.calls:
        if sql.strip().upper().startswith("INSERT INTO EMAILS"):
            return params
    raise AssertionError("no INSERT INTO emails was issued")


def test_deliver_writes_report_version_id_when_given():
    db = _FakeDB()
    email_service._deliver(db, email="client@example.com", subject="s", body="hi",
                           category="report", report_version_id=7)
    assert _emails_insert_params(db)[-1] == 7


def test_deliver_leaves_report_version_id_null_by_default():
    db = _FakeDB()
    email_service._deliver(db, email="user@example.com", subject="s", body="hi")
    assert _emails_insert_params(db)[-1] is None


def test_send_report_email_threads_report_version_id():
    db = _FakeDB()
    email_service.send_report_email(db, email="client@example.com", subject="s",
                                    body="hi", attachments=[], project_id=1,
                                    sent_by=2, report_version_id=9)
    assert _emails_insert_params(db)[-1] == 9


def test_invite_email_has_no_report_version_id():
    db = _FakeDB()
    email_service.send_invite_email(db, name="Dana Lee", email="dana@example.com",
                                    role="Team", temp_password="Temp-1234")
    assert _emails_insert_params(db)[-1] is None
