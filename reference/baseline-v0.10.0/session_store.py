"""Ephemeral per-tab preview sessions, inspections, and conversation history."""
from __future__ import annotations

import copy
import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from ekbi_core.question_answering import QuestionSession

SESSION_TOKEN_PATTERN = re.compile(r"\A[A-Za-z0-9_-]{40,64}\Z")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ConversationState:
    """One report-bound conversation retained only in this process."""

    conversation_id: str
    question_session: QuestionSession
    title: str = "New conversation"
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    last_active_monotonic: float = field(default_factory=time.monotonic)
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CustomerReportConversation:
    """One isolated, in-memory Q&A thread bound to one confirmed customer report."""

    report_id: str
    question_session: QuestionSession
    conversation_id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class PreviewSession:
    """One tab's ephemeral session; customer reports and chat remain separate."""

    token: str
    report: dict[str, Any]
    conversations: list[ConversationState]
    active_conversation_id: str
    dataset: dict[str, Any] = field(default_factory=dict)
    preflight: dict[str, Any] | None = None
    customer_analysis: dict[str, Any] | None = None
    customer_conversation: CustomerReportConversation | None = None
    # Authenticated ciphertext only; plaintext is never stored on the session.
    customer_openai_key_ciphertext: bytes | None = field(default=None, repr=False)
    customer_openai_model: str = "gpt-6.2-sol"
    last_activity: float = field(default_factory=time.monotonic)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    analysis_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    upload_fingerprint_key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    upload_fingerprint: str | None = field(default=None, repr=False)

    def active_conversation(self) -> ConversationState:
        for conversation in self.conversations:
            if conversation.conversation_id == self.active_conversation_id:
                return conversation
        raise RuntimeError("Active conversation is missing from this preview session.")


class EphemeralSessionStore:
    """Thread-safe session store with TTL and bounded history; nothing is written to disk."""

    def __init__(
        self,
        report_factory: Callable[[], dict[str, Any]],
        *,
        ttl_seconds: int = 30 * 60,
        max_sessions: int = 64,
        max_conversations_per_session: int = 8,
        max_turns_per_conversation: int = 40,
    ) -> None:
        self._report_factory = report_factory
        self._ttl_seconds = ttl_seconds
        self._max_sessions = max_sessions
        self._max_conversations = max_conversations_per_session
        self.max_turns_per_conversation = max_turns_per_conversation
        self._sessions: dict[str, PreviewSession] = {}
        self._lock = threading.RLock()

    def _new_conversation(self, report: dict[str, Any]) -> ConversationState:
        return ConversationState(
            conversation_id=uuid4().hex,
            question_session=QuestionSession(report),
        )

    @staticmethod
    def _dataset_info(report: dict[str, Any], name: str | None = None) -> dict[str, Any]:
        manifest = report.get("source_manifest", [])
        sources = [
            {
                "table_id": str(item.get("table_id", "Table")),
                "display_name": str(item.get("display_name", item.get("table_id", "Table"))),
                "role": item.get("selected_role"),
                "format": item.get("format"),
            }
            for item in manifest
            if isinstance(item, dict) and item.get("selected") is True
        ] if isinstance(manifest, list) else []
        synthetic = report.get("demo_mode") is True
        return {
            "name": name or ("Bundled wholesale sample" if synthetic else "Uploaded dataset"),
            "synthetic": synthetic,
            "status": str(report.get("status", "unknown")),
            "source_count": len(sources),
            "sources": sources,
            "clarification_count": len(report.get("clarification_questions", [])),
        }

    def _prune_expired(self, now: float) -> None:
        expired = [
            token for token, session in self._sessions.items()
            if now - session.last_activity > self._ttl_seconds
        ]
        for token in expired:
            self._sessions.pop(token, None)

    def get_or_create(self, token: str | None = None) -> tuple[PreviewSession, bool]:
        """Return a valid session or create a new isolated one; bool marks creation."""
        now = time.monotonic()
        with self._lock:
            self._prune_expired(now)
            if isinstance(token, str) and SESSION_TOKEN_PATTERN.fullmatch(token):
                session = self._sessions.get(token)
                if session is not None:
                    session.last_activity = now
                    return session, False

            report = self._report_factory()
            now = time.monotonic()
            conversation = self._new_conversation(report)
            new_token = secrets.token_urlsafe(32)
            session = PreviewSession(
                token=new_token,
                report=report,
                conversations=[conversation],
                active_conversation_id=conversation.conversation_id,
                dataset=self._dataset_info(report),
                last_activity=now,
            )
            if len(self._sessions) >= self._max_sessions:
                oldest_token = min(self._sessions, key=lambda key: self._sessions[key].last_activity)
                self._sessions.pop(oldest_token, None)
            self._sessions[new_token] = session
            return session, True

    def get(self, token: str | None) -> PreviewSession | None:
        """Return an existing unexpired session; never create one implicitly."""
        if not isinstance(token, str) or not SESSION_TOKEN_PATTERN.fullmatch(token):
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_expired(now)
            session = self._sessions.get(token)
            if session is not None:
                session.last_activity = now
            return session

    @staticmethod
    def _upload_fingerprint(files: list[dict[str, Any]], key: bytes) -> str:
        """Return a keyed, non-reversible identity check without retaining file bytes."""
        per_file: list[bytes] = []
        for item in files:
            name = str(item.get("display_name", "")).encode("utf-8", errors="replace")
            content = item.get("content", b"")
            if not isinstance(content, bytes):
                content = bytes(content) if isinstance(content, (bytearray, memoryview)) else b""
            digest = hmac.new(key, digestmod=hashlib.sha256)
            digest.update(b"ekbi-preview-file-v1\\0")
            digest.update(len(name).to_bytes(8, "big"))
            digest.update(name)
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
            per_file.append(digest.digest())
        combined = hmac.new(key, digestmod=hashlib.sha256)
        combined.update(b"ekbi-preview-file-set-v1\\0")
        combined.update(len(per_file).to_bytes(8, "big"))
        # Preserve request order: duplicate display names are disambiguated with
        # order-based stored filenames, so their mapping is order-sensitive.
        for digest in per_file:
            combined.update(digest)
        return combined.hexdigest()

    def store_inspection(
        self, token: str, inspection: dict[str, Any], *, uploaded_files: list[dict[str, Any]] | None = None,
    ) -> PreviewSession | None:
        """Retain aggregate inspection metadata and a keyed file check, never source bytes."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            session.preflight = {
                "inspection": copy.deepcopy(inspection),
                "clarification_answers": {},
                "inspection_id": uuid4().hex,
                "inspected_at": _utc_now(),
            }
            session.upload_fingerprint = self._upload_fingerprint(uploaded_files, session.upload_fingerprint_key) if uploaded_files is not None else None
            session.customer_analysis = None
            session.customer_conversation = None
            session.last_activity = time.monotonic()
        return session

    def upload_matches_current_inspection(self, token: str, files: list[dict[str, Any]]) -> bool:
        """Compare reselected request bytes to the current inspection without retaining them."""
        session = self.get(token)
        if session is None:
            return False
        with session.lock:
            if session.preflight is None or session.upload_fingerprint is None:
                return False
            candidate = self._upload_fingerprint(files, session.upload_fingerprint_key)
            return hmac.compare_digest(candidate, session.upload_fingerprint)

    def save_clarification_answers(
        self, token: str, answers: dict[str, str],
    ) -> PreviewSession | None:
        """Save user clarification notes against this session's current inspection."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            if session.preflight is None:
                return None
            session.preflight["clarification_answers"] = dict(answers)
            session.last_activity = time.monotonic()
        return session

    def clear_inspection(self, token: str) -> PreviewSession | None:
        """Forget inspection metadata and answers; uploaded bytes were already discarded."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            session.preflight = None
            session.upload_fingerprint = None
            session.customer_analysis = None
            session.customer_conversation = None
            session.last_activity = time.monotonic()
        return session

    def store_customer_openai_settings(
        self, token: str, *, model: str, encrypted_key: bytes | None = None,
    ) -> PreviewSession | None:
        """Store a supported model and optional authenticated ciphertext, never plaintext."""
        session = self.get(token)
        if session is None or (encrypted_key is not None and not isinstance(encrypted_key, bytes)):
            return None
        with session.lock:
            if encrypted_key is not None:
                session.customer_openai_key_ciphertext = encrypted_key
            session.customer_openai_model = model
            session.last_activity = time.monotonic()
        return session

    def customer_openai_settings(self, token: str) -> tuple[bool, str] | None:
        """Return only key-presence and selected-model metadata for a live session."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            return session.customer_openai_key_ciphertext is not None, session.customer_openai_model

    def customer_openai_ciphertext(self, token: str) -> tuple[bytes | None, str] | None:
        """Return ciphertext for internal provider use; callers must decrypt server-side."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            ciphertext = session.customer_openai_key_ciphertext
            return (bytes(ciphertext) if ciphertext is not None else None, session.customer_openai_model)

    def remove_customer_openai_key(self, token: str) -> PreviewSession | None:
        """Forget this tab's encrypted customer key without changing its model choice."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            session.customer_openai_key_ciphertext = None
            session.last_activity = time.monotonic()
        return session

    def store_customer_analysis(
        self, token: str, analysis: dict[str, Any], inspection_id: str,
    ) -> PreviewSession | None:
        """Retain one aggregate report and reset Q&A to that exact confirmed report."""
        session = self.get(token)
        if session is None or not isinstance(analysis, dict):
            return None
        stored_analysis = copy.deepcopy(analysis)
        report = stored_analysis.get("report")
        if not isinstance(report, dict) or not isinstance(report.get("modules"), dict):
            return None
        question_session = QuestionSession(report)
        with session.lock:
            current_id = session.preflight.get("inspection_id") if session.preflight else None
            if current_id != inspection_id:
                return None
            session.customer_analysis = stored_analysis
            session.customer_conversation = CustomerReportConversation(
                report_id=inspection_id,
                question_session=question_session,
            )
            session.last_activity = time.monotonic()
        return session

    def new_customer_conversation(self, token: str) -> PreviewSession | None:
        """Clear follow-up context and transcript without changing the active report."""
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            analysis = session.customer_analysis
            if not isinstance(analysis, dict):
                return None
            report = analysis.get("report")
            report_id = session.preflight.get("inspection_id") if session.preflight else None
            if not isinstance(report, dict) or not isinstance(report.get("modules"), dict) or not isinstance(report_id, str):
                return None
            session.customer_conversation = CustomerReportConversation(
                report_id=report_id,
                question_session=QuestionSession(report),
            )
            session.last_activity = time.monotonic()
        return session

    def new_conversation(self, token: str) -> PreviewSession | None:
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            if len(session.conversations) >= self._max_conversations:
                inactive = [
                    item for item in session.conversations
                    if item.conversation_id != session.active_conversation_id
                ]
                oldest = min(inactive, key=lambda item: item.last_active_monotonic)
                session.conversations.remove(oldest)
            conversation = self._new_conversation(session.report)
            session.conversations.append(conversation)
            session.active_conversation_id = conversation.conversation_id
        return session

    def select_conversation(self, token: str, conversation_id: str) -> PreviewSession | None:
        session = self.get(token)
        if session is None:
            return None
        with session.lock:
            selected = next(
                (item for item in session.conversations if item.conversation_id == conversation_id),
                None,
            )
            if selected is None:
                return None
            session.active_conversation_id = selected.conversation_id
            selected.last_active_monotonic = time.monotonic()
        return session

    def snapshot(self, session: PreviewSession) -> dict[str, Any]:
        with session.lock:
            active = session.active_conversation()
            conversations = sorted(
                session.conversations,
                key=lambda item: item.last_active_monotonic,
                reverse=True,
            )
            return {
                "session_token": session.token,
                "active_conversation_id": active.conversation_id,
                "messages": [dict(message) for message in active.messages],
                "conversations": [
                    {
                        "conversation_id": item.conversation_id,
                        "title": item.title,
                        "updated_at": item.updated_at,
                        "message_count": len(item.messages),
                        "active": item.conversation_id == active.conversation_id,
                    }
                    for item in conversations
                ],
                "dataset": copy.deepcopy(session.dataset),
                "preflight": copy.deepcopy(session.preflight),
                "customer_analysis": copy.deepcopy(session.customer_analysis),
                "customer_chat": (
                    {
                        "report_id": session.customer_conversation.report_id,
                        "conversation_id": session.customer_conversation.conversation_id,
                        "created_at": session.customer_conversation.created_at,
                        "updated_at": session.customer_conversation.updated_at,
                        "messages": copy.deepcopy(session.customer_conversation.messages),
                    }
                    if session.customer_conversation is not None
                    else None
                ),
            }

    def clear(self) -> None:
        """Test helper; clears ephemeral in-memory state only."""
        with self._lock:
            self._sessions.clear()
