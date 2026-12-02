import json

import pytest

from copilot.services.audit_service import (
    LOG_FILENAME, STATUS_FAILURE, STATUS_REJECTED, STATUS_SUCCESS, AuditService,
)

EXPECTED_FIELDS = {"operation_id", "module", "timestamp", "operation_type",
                   "status", "duration_ms", "error_category"}


@pytest.fixture
def audit(tmp_path):
    return AuditService(tmp_path / "audit")


def test_record_writes_required_fields(audit):
    rec = audit.record("sql_developer", "prompt_generation", STATUS_SUCCESS, 12.34)
    lines = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert set(data) == EXPECTED_FIELDS
    assert data["operation_id"] == rec.operation_id
    assert data["module"] == "sql_developer"
    assert data["status"] == "SUCCESS"
    assert data["duration_ms"] == 12.3
    assert data["error_category"] == "none"
    assert data["timestamp"].endswith("+00:00")


def test_operation_ids_unique(audit):
    ids = {audit.record("m", "op", STATUS_SUCCESS).operation_id for _ in range(20)}
    assert len(ids) == 20


def test_failure_keeps_category_success_clears_it(audit):
    f = audit.record("m", "op", STATUS_FAILURE, 5, "timeout")
    s = audit.record("m", "op", STATUS_SUCCESS, 5, "timeout")
    assert f.error_category == "timeout"
    assert s.error_category == "none"


def test_unknown_category_collapsed_to_other(audit):
    rec = audit.record("m", "op", STATUS_FAILURE, 1, "password=hunter2")
    assert rec.error_category == "other"
    assert "hunter2" not in (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8")


def test_invalid_status_rejected(audit):
    with pytest.raises(ValueError):
        audit.record("m", "op", "MAYBE")


def test_no_free_text_or_secret_fields_persisted(audit):
    audit.record("m", "op", STATUS_REJECTED, 0, "validation")
    raw = (audit.audit_dir / LOG_FILENAME).read_text(encoding="utf-8").lower()
    for forbidden in ("password", "token", "sql", "secret"):
        assert forbidden not in raw


def test_read_all_and_recent_order(audit):
    for i in range(5):
        audit.record("m", f"op{i}", STATUS_SUCCESS)
    assert [r.operation_type for r in audit.read_all()] == [f"op{i}" for i in range(5)]
    assert [r.operation_type for r in audit.recent(2)] == ["op4", "op3"]


def test_read_all_empty_when_no_file(audit):
    assert audit.read_all() == []
    assert audit.recent() == []


def test_corrupt_lines_skipped(audit):
    audit.record("m", "good", STATUS_SUCCESS)
    with open(audit.path, "a", encoding="utf-8") as fh:
        fh.write("{not json\n\n{\"unexpected\": 1}\n")
    audit.record("m", "good2", STATUS_SUCCESS)
    assert [r.operation_type for r in audit.read_all()] == ["good", "good2"]


def test_track_success_records_duration(audit):
    with audit.track("m", "work") as ctx:
        assert ctx["operation_id"]
    rec = audit.read_all()[0]
    assert rec.status == STATUS_SUCCESS and rec.duration_ms >= 0
    assert rec.operation_id == ctx["operation_id"]


def test_track_exception_records_failure_and_reraises(audit):
    class Boom(Exception):
        error_category = "connection"

    with pytest.raises(Boom):
        with audit.track("m", "work"):
            raise Boom("password=abc leaked in message")
    rec = audit.read_all()[0]
    assert rec.status == STATUS_FAILURE
    assert rec.error_category == "connection"
    assert "abc" not in audit.path.read_text(encoding="utf-8")


def test_track_handled_failure_via_ctx(audit):
    with audit.track("m", "work") as ctx:
        ctx["status"] = STATUS_REJECTED
        ctx["error_category"] = "validation"
    rec = audit.read_all()[0]
    assert (rec.status, rec.error_category) == (STATUS_REJECTED, "validation")
