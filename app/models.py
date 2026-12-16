from __future__ import annotations

from datetime import datetime, timezone
import uuid

from .extensions import db


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email = db.Column(db.String(254), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(512), nullable=False)
    pseudonym_secret_ciphertext = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    last_active_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    disabled_at = db.Column(db.DateTime(timezone=True), nullable=True)

    uploads = db.relationship("Upload", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True)
    reports = db.relationship("AnalysisRun", back_populates="owner", cascade="all, delete-orphan", passive_deletes=True)


class ServerSession(db.Model):
    __tablename__ = "server_sessions"

    sid_hash = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    data_ciphertext = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    last_seen_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    absolute_expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)


class Upload(db.Model):
    __tablename__ = "uploads"
    __table_args__ = (
        db.Index("ix_upload_owner_accessed", "owner_id", "last_accessed_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_id = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    original_filename = db.Column(db.String(255), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    file_extension = db.Column(db.String(8), nullable=False)
    file_size_bytes = db.Column(db.Integer, nullable=False)
    encrypted_file = db.Column(db.LargeBinary, nullable=False)
    encrypted_tables = db.Column(db.LargeBinary, nullable=False)
    table_configs = db.Column(db.JSON, nullable=False, default=list)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    last_accessed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    owner = db.relationship("User", back_populates="uploads")


class AnalysisRun(db.Model):
    __tablename__ = "analysis_runs"
    __table_args__ = (
        db.Index("ix_report_owner_accessed", "owner_id", "last_accessed_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_id = db.Column(db.String(36), db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    spec_version = db.Column(db.String(16), nullable=False, default="1.0.0")
    source_upload_ids = db.Column(db.JSON, nullable=False, default=list)
    results_json = db.Column(db.Text, nullable=False)
    config_snapshot_json = db.Column(db.Text, nullable=False)
    overall_status = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    last_accessed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    owner = db.relationship("User", back_populates="reports")


class RateEvent(db.Model):
    __tablename__ = "rate_events"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    bucket_hash = db.Column(db.String(64), nullable=False, index=True)
    occurred_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
