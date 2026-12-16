from __future__ import annotations

from datetime import timedelta, timezone

from flask import current_app

from .extensions import db
from .models import AnalysisRun, RateEvent, ServerSession, Upload, utcnow


def _aware_utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def retention_deadline(last_accessed_at):
    return _aware_utc(last_accessed_at) + timedelta(days=current_app.config["ASSET_RETENTION_DAYS"])


def retention_days_remaining(last_accessed_at) -> int:
    return max(0, (retention_deadline(last_accessed_at) - utcnow()).days)


def asset_warning(last_accessed_at) -> bool:
    return not asset_expired(last_accessed_at) and retention_days_remaining(last_accessed_at) <= current_app.config["RETENTION_WARNING_DAYS"]


def asset_expired(last_accessed_at) -> bool:
    return retention_deadline(last_accessed_at) <= utcnow()


def retention_cutoff():
    return utcnow() - timedelta(days=current_app.config["ASSET_RETENTION_DAYS"])


def cleanup_expired() -> dict[str, int]:
    now = utcnow()
    cutoff = retention_cutoff()
    expired_uploads = Upload.query.filter(Upload.last_accessed_at <= cutoff).all()
    expired_reports = AnalysisRun.query.filter(AnalysisRun.last_accessed_at <= cutoff).all()
    upload_count, report_count = len(expired_uploads), len(expired_reports)
    for upload in expired_uploads:
        db.session.delete(upload)
    for report in expired_reports:
        db.session.delete(report)
    old_events = RateEvent.query.filter(RateEvent.occurred_at < now - timedelta(days=2)).delete(synchronize_session=False)
    expired_sessions = ServerSession.query.filter(
        (ServerSession.absolute_expires_at < now)
        | (ServerSession.last_seen_at < now - timedelta(minutes=current_app.config["SESSION_TTL_MINUTES"]))
    ).delete(synchronize_session=False)
    db.session.commit()
    return {"uploads_deleted": upload_count, "reports_deleted": report_count, "rate_events_deleted": old_events, "sessions_deleted": expired_sessions}
