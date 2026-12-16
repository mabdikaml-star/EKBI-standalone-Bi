from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from app import create_app


def test_production_requires_explicit_long_secret_and_encryption_key(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
    with pytest.raises(RuntimeError, match="requires strong SECRET_KEY and DATA_ENCRYPTION_KEY"):
        create_app()

    monkeypatch.setenv("SECRET_KEY", "too-short")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(RuntimeError, match="requires strong SECRET_KEY and DATA_ENCRYPTION_KEY"):
        create_app()

    monkeypatch.setenv("SECRET_KEY", "deployment-test-secret-which-is-more-than-32-characters")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "short-passphrase")
    with pytest.raises(RuntimeError, match="at least 32 characters each"):
        create_app()


def test_production_disables_create_all_and_enables_secure_defaults(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("SECRET_KEY", "deployment-test-secret-which-is-more-than-32-characters")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    app = create_app({"SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    assert app.config["AUTO_CREATE_SCHEMA"] is False
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["WTF_CSRF_SSL_STRICT"] is True
    assert app.config["PREFERRED_URL_SCHEME"] == "https"


def test_health_check_includes_security_headers(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json == {"status": "ok"}
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
