from __future__ import annotations

from datetime import timedelta
from io import BytesIO
import json
import re
from pathlib import Path

from app.models import AnalysisRun, ServerSession, Upload, utcnow
from app.storage import decrypt_bytes
from conftest import csrf_token, register_user

FIXTURES = Path(__file__).resolve().parents[1] / "specification" / "v1.0.0" / "fixtures" / "sales_lines_positive.csv"


def _upload_sales(client, title="Orders"):
    token = csrf_token(client, "/uploads")
    response = client.post("/uploads", data={
        "csrf_token": token,
        "title": title,
        "file": (BytesIO(FIXTURES.read_bytes()), f"{title.lower().replace(' ', '_')}.csv"),
    }, content_type="multipart/form-data", follow_redirects=False)
    assert response.status_code == 302
    upload_id = response.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
    with client.application.app_context():
        upload = Upload.query.filter_by(id=upload_id).one()
        config = upload.table_configs[0]
        table_key = config["table_key"]
        from app.storage import load_upload_tables
        columns = load_upload_tables(upload)[0].columns
    mapping = {name: name for name in (
        "sales_line_id", "order_id", "sales_date", "sku", "customer_id", "category", "quantity", "unit_price",
        "line_sales", "discount_amount", "line_sales_includes_discount", "line_sales_includes_returns", "return_amount",
        "return_convention", "vat_basis", "vat_amount", "vat_after_adjustments_confirmed", "line_cogs", "unit_cogs", "status", "currency",
    ) if name in columns}
    payload = [{
        "table_key": table_key,
        "role": "sales",
        "mapping": mapping,
        "grain_confirmed": "one_sales_line",
        "included_statuses": ["posted"],
        "all_rows_eligible_confirmed": False,
    }]
    token = csrf_token(client, f"/uploads/{upload_id}")
    mapped = client.post(f"/uploads/{upload_id}/mapping", data={"csrf_token": token, "table_config_json": json.dumps(payload)}, follow_redirects=False)
    assert mapped.status_code == 302
    return upload_id


def _submit_analysis(client, upload_id, period="2026-11"):
    form = client.get("/analysis")
    assert form.status_code == 200
    token = re.search(rb'name="csrf_token" value="([^"]+)"', form.data).group(1).decode()
    with client.application.app_context():
        upload = Upload.query.filter_by(id=upload_id).one()
        table_key = upload.table_configs[0]["table_key"]
    return client.post("/analysis/run", data={
        "csrf_token": token,
        "source_sales": f"{upload_id}|{table_key}",
        "sales_amount_source": "line_sales",
        "sales_currency": "ZAR",
        "sales_discount_mode": "line",
        "sales_return_convention": "positive_subtract",
        "sales_cogs_source": "line_cogs",
        "sales_discount_absence_zero": "on",
        "sales_return_absence_zero": "on",
        "sales_line_id_unique_confirmed": "on",
        "sales_cogs_alignment_confirmed": "on",
        "sales_periods": period,
    }, follow_redirects=False)


def test_end_to_end_upload_mapping_analysis_report_and_download(app, client):
    register_user(client, "analyst@example.com")
    upload_id = _upload_sales(client)
    response = _submit_analysis(client, upload_id)
    assert response.status_code == 302
    report_url = response.headers["Location"]
    report_page = client.get(report_url)
    assert report_page.status_code == 200
    assert b"Evidence, with context" in report_page.data
    assert b"Find a metric" in report_page.data
    with app.app_context():
        report = AnalysisRun.query.one()
        assert report.spec_version == "1.0.0"
        assert report.results_json
        assert report.overall_status in {"complete", "partial"}
        assert report.source_upload_ids == [upload_id]
    csv_export = client.get(f"{report_url}/export.csv")
    assert csv_export.status_code == 200
    assert b'"metric_id"' in csv_export.data
    assert b'"sales.net_sales_ex_vat"' in csv_export.data
    xlsx_export = client.get(f"{report_url}/export.xlsx")
    assert xlsx_export.status_code == 200
    assert xlsx_export.mimetype == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    html_response = client.get(f"{report_url}/export.html")
    assert html_response.status_code == 200
    assert b"METRIC SPECIFICATION" in html_response.data
    assert client.get("/").status_code == 200


def test_report_owner_scope_analysis_input_and_bad_period_validation(app, client):
    register_user(client, "a@example.com")
    upload_id = _upload_sales(client, "Owned data")
    assert _submit_analysis(client, upload_id, "2026-11").status_code == 302
    invalid = _submit_analysis(client, upload_id, "2026-13")
    assert invalid.status_code == 400
    with app.app_context():
        assert AnalysisRun.query.count() == 1
        report_id = AnalysisRun.query.one().id
    other = app.test_client()
    register_user(other, "b@example.com")
    assert other.get(f"/reports/{report_id}").status_code == 404
    assert other.get(f"/reports/{report_id}/export.csv").status_code == 404


def test_demo_loads_only_clearly_marked_synthetic_uploads_and_uses_csrf(app, client):
    register_user(client, "demo@example.com")
    demo = client.get("/demo")
    assert demo.status_code == 200
    assert b"synthetic" in demo.data.lower()
    token = re.search(rb'name="csrf_token" value="([^"]+)"', demo.data).group(1).decode()
    response = client.post("/demo/load", data={"csrf_token": token}, follow_redirects=True)
    assert response.status_code == 200
    assert b"Synthetic demo mode" in response.data
    with app.app_context():
        assert Upload.query.filter(Upload.title.like("Synthetic demo · %")).count() == 7
        assert AnalysisRun.query.count() == 0


def test_openai_settings_never_echo_secret_and_requires_customer_consent(app, client):
    register_user(client, "ai@example.com")
    page = client.get("/settings/openai")
    assert page.status_code == 200
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
    saved = client.post("/settings/openai", data={"csrf_token": token, "api_key": secret})
    assert saved.status_code == 302
    page = client.get("/settings/openai")
    assert page.status_code == 200
    assert secret.encode() not in page.data
    assert b"stored" in page.data.lower()
    with app.app_context():
        session_record = ServerSession.query.order_by(ServerSession.last_seen_at.desc()).first()
        assert session_record is not None
        assert secret.encode() not in session_record.data_ciphertext
        assert secret.encode() in decrypt_bytes(session_record.data_ciphertext)
    report_id = _create_report_for_ai(app, client)
    report_url = f"/reports/{report_id}"
    consent_token = re.search(rb'name="csrf_token" value="([^"]+)"', client.get(report_url).data).group(1).decode()
    no_consent = client.post(f"{report_url}/ask", data={"csrf_token": consent_token, "question": "What stands out?"})
    assert no_consent.status_code == 302
    assert no_consent.headers["Location"].endswith(report_url)


def _create_report_for_ai(app, client):
    upload_id = _upload_sales(client, "AI source")
    _submit_analysis(client, upload_id)
    with app.app_context():
        return AnalysisRun.query.one().id


def test_retention_controls_and_delete_are_owner_scoped(app, client):
    register_user(client, "retention@example.com")
    upload_id = _upload_sales(client, "Delete this")
    page = client.get("/retention")
    assert page.status_code == 200
    assert b"Delete this" in page.data
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    response = client.post("/retention/delete", data={"csrf_token": token, "kind": "upload", "asset_id": upload_id}, follow_redirects=True)
    assert response.status_code == 200
    with app.app_context():
        assert Upload.query.count() == 0
    other = app.test_client()
    register_user(other, "not-owner@example.com")
    token = re.search(rb'name="csrf_token" value="([^"]+)"', other.get("/retention").data).group(1).decode()
    denied = other.post("/retention/delete", data={"csrf_token": token, "kind": "upload", "asset_id": upload_id})
    assert denied.status_code == 404


def test_expired_assets_are_blocked_until_deleted_or_explicitly_kept(app, client):
    register_user(client, "expiry@example.com")
    upload_id = _upload_sales(client, "Expired source")
    with app.app_context():
        upload = Upload.query.filter_by(id=upload_id).one()
        upload.last_accessed_at = utcnow() - timedelta(days=91)
        app.extensions["sqlalchemy"].session.commit()
    assert client.get(f"/uploads/{upload_id}").status_code == 404
    retention_page = client.get("/retention")
    assert b"expired; queued for deletion" in retention_page.data
    token = re.search(rb'name="csrf_token" value="([^"]+)"', retention_page.data).group(1).decode()
    kept = client.post("/retention/keep", data={"csrf_token": token, "kind": "upload", "asset_id": upload_id})
    assert kept.status_code == 302
    assert client.get(f"/uploads/{upload_id}").status_code == 200


def test_retention_cron_command_deletes_expired_uploads(app, client):
    register_user(client, "cron@example.com")
    upload_id = _upload_sales(client, "Cron cleanup")
    with app.app_context():
        upload = Upload.query.filter_by(id=upload_id).one()
        upload.last_accessed_at = utcnow() - timedelta(days=91)
        app.extensions["sqlalchemy"].session.commit()
    result = app.test_cli_runner().invoke(args=["cleanup-expired"])
    assert result.exit_code == 0
    assert "uploads_deleted=1" in result.output
    with app.app_context():
        assert Upload.query.filter_by(id=upload_id).first() is None
