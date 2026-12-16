from __future__ import annotations

from io import BytesIO
import re

from app.extensions import db
from app.models import ServerSession, Upload, User
from app.storage import decrypt_bytes
from conftest import csrf_token, register_user


def test_register_login_uses_opaque_server_side_session_and_argon2(app, client):
    response = register_user(client, "alice@example.com")
    assert response.status_code == 200
    assert b"Good work starts with good evidence" in response.data
    cookie = client.get_cookie("ekbi_session")
    assert cookie is not None
    assert cookie.http_only is True
    assert cookie.same_site == "Lax"
    assert "uid" not in cookie.value and "alice" not in cookie.value
    with app.app_context():
        user = User.query.filter_by(email="alice@example.com").one()
        assert user.password_hash.startswith("$argon2id$")
        record = ServerSession.query.filter_by(user_id=user.id).one()
        stored = decrypt_bytes(record.data_ciphertext)
        assert b"alice@example.com" not in stored
        assert b"correct horse battery staple" not in stored

    logout_token = csrf_token(client, "/uploads")
    client.post("/logout", data={"csrf_token": logout_token})
    assert client.get("/").status_code == 200
    assert b"Create account" in client.get("/").data
    with app.app_context():
        assert ServerSession.query.filter(ServerSession.user_id.is_not(None)).count() == 0


def test_csrf_is_required_for_state_changing_requests(client):
    response = client.post("/register", data={"email": "x@example.com", "password": "correct horse battery staple"})
    assert response.status_code == 400


def test_login_rejects_wrong_password_and_prevents_open_redirect(client):
    register_user(client, "bob@example.com")
    token = csrf_token(client, "/uploads")
    client.post("/logout", data={"csrf_token": token})
    login_token = csrf_token(client, "/login")
    bad = client.post("/login", data={"csrf_token": login_token, "email": "bob@example.com", "password": "wrong password"})
    assert bad.status_code == 401
    login_token = csrf_token(client, "/login")
    good = client.post("/login", data={
        "csrf_token": login_token,
        "email": "bob@example.com",
        "password": "correct horse battery staple",
        "next": "//evil.example/path",
    })
    assert good.status_code == 302
    assert good.headers["Location"].startswith("/")
    assert not good.headers["Location"].startswith("//")


def test_upload_is_encrypted_and_owner_scoped(app, client):
    register_user(client, "owner@example.com")
    token = csrf_token(client, "/uploads")
    content = b"sales_line_id,order_id,line_sales,status,currency\nL1,O1,100.00,posted,ZAR\n"
    response = client.post("/uploads", data={
        "csrf_token": token,
        "title": "November sales",
        "file": (BytesIO(content), "sales.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200
    assert b"Roles & field mapping" in response.data
    with app.app_context():
        upload = Upload.query.filter_by(title="November sales").one()
        assert content not in upload.encrypted_file
        assert b"L1" not in upload.encrypted_tables
        assert decrypt_bytes(upload.encrypted_file) == content

    stranger = app.test_client()
    register_user(stranger, "stranger@example.com")
    with app.app_context():
        upload_id = upload.id
    denied = stranger.get(f"/uploads/{upload_id}")
    assert denied.status_code == 404
    assert b"November sales" not in denied.data


def test_mapping_requires_explicit_role_grain_status_and_exact_headers(client):
    register_user(client, "mapper@example.com")
    token = csrf_token(client, "/uploads")
    content = b"order_id,sales_date,sku,line_sales,status,currency\nO1,2026-11-01,SKU-X,10.00,posted,ZAR\n"
    response = client.post("/uploads", data={
        "csrf_token": token,
        "title": "Sales source",
        "file": (BytesIO(content), "sales.csv"),
    }, content_type="multipart/form-data", follow_redirects=False)
    assert response.status_code == 302
    upload_id = response.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
    from app.models import Upload
    with client.application.app_context():
        upload = Upload.query.filter_by(id=upload_id).one()
        table_key = upload.table_configs[0]["table_key"]
    mapping = {
        "table_key": table_key,
        "role": "sales",
        "mapping": {"order_id": "order_id", "sales_date": "sales_date", "sku": "sku", "line_sales": "line_sales", "status": "status", "currency": "currency"},
        "grain_confirmed": "one_sales_line",
        "included_statuses": [],
        "all_rows_eligible_confirmed": False,
    }
    bad = client.post(f"/uploads/{upload_id}/mapping", data={"csrf_token": csrf_token(client, f"/uploads/{upload_id}"), "table_config_json": __import__("json").dumps([mapping])})
    assert bad.status_code == 400
    mapping["included_statuses"] = ["posted"]
    ok = client.post(f"/uploads/{upload_id}/mapping", data={"csrf_token": csrf_token(client, f"/uploads/{upload_id}"), "table_config_json": __import__("json").dumps([mapping])})
    assert ok.status_code == 302
    detail = client.get(f"/uploads/{upload_id}")
    assert b"Save roles and mappings" in detail.data
