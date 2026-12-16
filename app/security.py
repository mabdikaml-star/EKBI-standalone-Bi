from __future__ import annotations

from collections.abc import MutableMapping
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import hmac
import json
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, request
from flask.sessions import SessionInterface, SessionMixin
from werkzeug.datastructures import CallbackDict

from .models import RateEvent, ServerSession, utcnow


def derive_fernet(secret: str, data_key: str | None = None) -> Fernet:
    candidate = (data_key or "").strip().encode("utf-8")
    if candidate:
        try:
            return Fernet(candidate)
        except (ValueError, TypeError):
            derived = base64.urlsafe_b64encode(hashlib.sha256(candidate).digest())
            return Fernet(derived)
    material = hashlib.sha256(("ekbi-standalone-bi:data:" + secret).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(material))


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class ServerSideSession(CallbackDict, SessionMixin):
    def __init__(self, initial: dict[str, Any] | None = None, sid: str | None = None, new: bool = False):
        def on_update(_self: MutableMapping[str, Any]) -> None:
            self.modified = True
        super().__init__(initial or {}, on_update)
        self.sid = sid
        self.new = new
        self.modified = False


class DatabaseSessionInterface(SessionInterface):
    session_class = ServerSideSession

    def __init__(self, ttl_minutes: int = 30, absolute_hours: int = 12):
        self.ttl = timedelta(minutes=ttl_minutes)
        self.absolute_lifetime = timedelta(hours=absolute_hours)

    @staticmethod
    def _sid_hash(sid: str) -> str:
        return hashlib.sha256(sid.encode("ascii")).hexdigest()

    @staticmethod
    def _fernet() -> Fernet:
        return current_app.extensions["ekbi_fernet"]

    def open_session(self, app, req):
        cookie_name = app.config.get("SESSION_COOKIE_NAME", "ekbi_session")
        sid = req.cookies.get(cookie_name)
        if not sid or len(sid) > 128 or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in sid):
            return self.session_class()
        record = ServerSession.query.filter_by(sid_hash=self._sid_hash(sid)).first()
        if record is None:
            return self.session_class()
        now = utcnow()
        last_seen = _aware(record.last_seen_at)
        absolute_expiry = _aware(record.absolute_expires_at)
        if now >= absolute_expiry or now - last_seen > self.ttl:
            try:
                from .extensions import db
                db.session.delete(record)
                db.session.commit()
            except Exception:
                db.session.rollback()
            return self.session_class()
        try:
            payload = json.loads(self._fernet().decrypt(record.data_ciphertext).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Session payload is invalid")
        except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            from .extensions import db
            db.session.delete(record)
            db.session.commit()
            return self.session_class()
        record.last_seen_at = now
        from .extensions import db
        db.session.commit()
        return self.session_class(payload, sid=sid, new=False)

    def save_session(self, app, session, response) -> None:
        from .extensions import db

        cookie_name = app.config.get("SESSION_COOKIE_NAME", "ekbi_session")
        if not session:
            if session.sid:
                record = ServerSession.query.filter_by(sid_hash=self._sid_hash(session.sid)).first()
                if record is not None:
                    db.session.delete(record)
                    db.session.commit()
                response.delete_cookie(cookie_name, path="/", secure=app.config.get("SESSION_COOKIE_SECURE", True), httponly=True, samesite="Lax")
            return
        now = utcnow()
        sid = session.sid or secrets.token_urlsafe(32)
        sid_hash = self._sid_hash(sid)
        record = ServerSession.query.filter_by(sid_hash=sid_hash).first()
        if record is None:
            record = ServerSession(sid_hash=sid_hash, created_at=now, absolute_expires_at=now + self.absolute_lifetime)
            db.session.add(record)
        expiry = min(now + self.ttl, _aware(record.absolute_expires_at))
        record.user_id = session.get("uid")
        record.data_ciphertext = self._fernet().encrypt(json.dumps(dict(session), separators=(",", ":")).encode("utf-8"))
        record.last_seen_at = now
        db.session.commit()
        session.sid = sid
        session.new = False
        max_age = max(1, int((expiry - now).total_seconds()))
        response.set_cookie(
            cookie_name,
            sid,
            max_age=max_age,
            expires=expiry,
            httponly=True,
            secure=app.config.get("SESSION_COOKIE_SECURE", True),
            samesite="Lax",
            path="/",
        )


def rotate_session() -> None:
    from flask import session
    from .extensions import db

    sid = getattr(session, "sid", None)
    if sid:
        record = ServerSession.query.filter_by(sid_hash=DatabaseSessionInterface._sid_hash(sid)).first()
        if record is not None:
            db.session.delete(record)
            db.session.commit()
    session.clear()
    session.sid = None
    session.new = True
    session.modified = True


def rate_bucket_hash(action: str, identity: str = "") -> str:
    from flask import current_app
    secret = current_app.config["SECRET_KEY"].encode("utf-8")
    remote = request.remote_addr or "unknown"
    material = f"{action}|{identity.casefold()}|{remote}".encode("utf-8")
    return hmac.new(secret, material, hashlib.sha256).hexdigest()


def check_rate_limit(action: str, identity: str, *, limit: int, window_seconds: int) -> bool:
    from .extensions import db
    from flask import current_app

    bucket = rate_bucket_hash(action, identity)
    since = utcnow() - timedelta(seconds=window_seconds)
    count = RateEvent.query.filter(RateEvent.bucket_hash == bucket, RateEvent.occurred_at >= since).count()
    if count >= limit:
        return False
    db.session.add(RateEvent(bucket_hash=bucket, occurred_at=utcnow()))
    db.session.commit()
    return True
