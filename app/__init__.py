from __future__ import annotations

import os
import secrets

from flask import Flask, jsonify, request
from sqlalchemy import text
from werkzeug.middleware.proxy_fix import ProxyFix

from .extensions import csrf, db, migrate
from .security import DatabaseSessionInterface, derive_fernet


def _database_uri() -> str:
    value = os.getenv("DATABASE_URL", "sqlite:///ekbi-standalone-bi.db")
    if value.startswith("postgres://"):
        return value.replace("postgres://", "postgresql+psycopg://", 1)
    if value.startswith("postgresql://"):
        return value.replace("postgresql://", "postgresql+psycopg://", 1)
    return value


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    production = os.getenv("RENDER", "").casefold() == "true" or os.getenv("APP_ENV", "").casefold() == "production"
    secret = os.getenv("SECRET_KEY")
    data_key = os.getenv("DATA_ENCRYPTION_KEY")
    if production and (
        not secret or len(secret) < 32
        or not data_key or len(data_key.strip()) < 32
    ):
        raise RuntimeError("Production requires strong SECRET_KEY and DATA_ENCRYPTION_KEY environment values (at least 32 characters each).")

    app.config.update(
        SECRET_KEY=secret or "local-development-only-change-before-deploy-please",
        SQLALCHEMY_DATABASE_URI=_database_uri(),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        MAX_CONTENT_LENGTH=int(os.getenv("UPLOAD_MAX_BYTES", str(20 * 1024 * 1024))) + 1024 * 1024,
        SESSION_COOKIE_NAME="ekbi_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=production,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_TTL_MINUTES=int(os.getenv("SESSION_TTL_MINUTES", "30")),
        SESSION_ABSOLUTE_HOURS=int(os.getenv("SESSION_ABSOLUTE_HOURS", "12")),
        AUTO_CREATE_SCHEMA=(not production and os.getenv("AUTO_CREATE_SCHEMA", "false").casefold() == "true"),
        WTF_CSRF_ENABLED=True,
        WTF_CSRF_TIME_LIMIT=3600,
        WTF_CSRF_SSL_STRICT=production,
        PREFERRED_URL_SCHEME="https" if production else "http",
        OPENAI_MODEL=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
        UPLOAD_MAX_BYTES=int(os.getenv("UPLOAD_MAX_BYTES", str(20 * 1024 * 1024))),
        ASSET_RETENTION_DAYS=int(os.getenv("ASSET_RETENTION_DAYS", "90")),
        RETENTION_WARNING_DAYS=int(os.getenv("RETENTION_WARNING_DAYS", "14")),
        DEBUG=False,
        TESTING=False,
    )
    if test_config:
        app.config.update(test_config)
    if app.config["TESTING"] and not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = secrets.token_hex(32)
    os.makedirs(app.instance_path, exist_ok=True)

    db.init_app(app)
    migrate.init_app(app, db, compare_type=True)
    csrf.init_app(app)
    app.extensions["ekbi_fernet"] = derive_fernet(app.config["SECRET_KEY"], data_key or app.config.get("DATA_ENCRYPTION_KEY"))
    app.session_interface = DatabaseSessionInterface(
        ttl_minutes=app.config["SESSION_TTL_MINUTES"],
        absolute_hours=app.config["SESSION_ABSOLUTE_HOURS"],
    )

    # Render terminates TLS at its proxy. Trust only the standard one-hop proxy
    # headers for scheme/client address; tenant authorization never uses them.
    if production:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    from . import models  # noqa: F401 - register metadata before create_all
    from .cli import register_cli
    from .routes import register_routes
    register_routes(app)
    register_cli(app)

    if app.config["AUTO_CREATE_SCHEMA"]:
        with app.app_context():
            db.create_all()

    @app.before_request
    def load_authenticated_user():
        from flask import g, session
        from .models import User, utcnow

        g.user = None
        user_id = session.get("uid")
        if user_id:
            user = db.session.get(User, user_id)
            if user is None or user.disabled_at is not None:
                session.clear()
            else:
                user.last_active_at = utcnow()
                db.session.commit()
                g.user = user

    @app.after_request
    def set_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
        response.headers.setdefault("Cache-Control", "no-store")
        if app.config.get("SESSION_COOKIE_SECURE"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.errorhandler(413)
    def too_large(_error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Upload exceeds the configured size limit."}), 413
        return "Upload exceeds the configured size limit (20 MiB).", 413

    @app.errorhandler(404)
    def not_found(_error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Not found."}), 404
        from flask import render_template
        return render_template("error.html", code=404, message="The requested page was not found."), 404

    @app.errorhandler(500)
    def internal_error(_error):
        db.session.rollback()
        if request.path.startswith("/api/"):
            return jsonify({"error": "An unexpected server error occurred."}), 500
        from flask import render_template
        return render_template("error.html", code=500, message="An unexpected server error occurred. No sensitive details were shown."), 500

    @app.get("/health")
    def health():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify({"status": "ok"}), 200
        except Exception:
            db.session.rollback()
            return jsonify({"status": "unavailable"}), 503

    return app
