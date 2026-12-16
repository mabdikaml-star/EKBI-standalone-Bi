"""Session-scoped, authenticated encryption for customer-supplied API keys.

Ciphertext is kept only in the in-memory PreviewSession. The master key must be
provided by the server operator through EKBI_CREDENTIAL_ENCRYPTION_KEY; it is
never generated, persisted, logged, or returned by this module.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
from typing import Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENVIRONMENT_KEY: Final = "EKBI_CREDENTIAL_ENCRYPTION_KEY"
_FORMAT: Final = b"EKBI-AESGCM-v1:"
_NONCE_BYTES: Final = 12
_MASTER_KEY_BYTES: Final = 32
_SESSION_TOKEN = re.compile(r"\A[A-Za-z0-9_-]{40,64}\Z")
_AAD_PREFIX: Final = b"ekbi-openai-session-key-v1\x00"


class CredentialStoreError(Exception):
    """A safe, non-secret credential-storage failure code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _master_key() -> bytes:
    configured = os.environ.get(ENVIRONMENT_KEY, "").strip()
    if not configured:
        raise CredentialStoreError("encryption_not_configured")
    try:
        encoded = configured.encode("ascii")
        decoded = base64.b64decode(encoded, altchars=b"-_", validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise CredentialStoreError("encryption_configuration_invalid") from None
    if len(decoded) != _MASTER_KEY_BYTES or base64.urlsafe_b64encode(decoded).decode("ascii") != configured:
        raise CredentialStoreError("encryption_configuration_invalid")
    return decoded


def configuration_status() -> str:
    """Return readiness only; never include the configured master key."""
    try:
        _master_key()
    except CredentialStoreError as error:
        return error.code
    return "ready"


def _associated_data(session_token: str) -> bytes:
    if not isinstance(session_token, str) or not _SESSION_TOKEN.fullmatch(session_token):
        raise CredentialStoreError("invalid_session")
    return _AAD_PREFIX + session_token.encode("ascii")


def encrypt_api_key(session_token: str, api_key: str) -> bytes:
    """Encrypt one key and bind its ciphertext to exactly one session token."""
    if not isinstance(api_key, str) or not api_key:
        raise CredentialStoreError("invalid_api_key")
    try:
        plaintext = api_key.encode("ascii")
    except UnicodeEncodeError:
        raise CredentialStoreError("invalid_api_key") from None
    nonce = secrets.token_bytes(_NONCE_BYTES)
    ciphertext = AESGCM(_master_key()).encrypt(nonce, plaintext, _associated_data(session_token))
    return _FORMAT + nonce + ciphertext


def decrypt_api_key(session_token: str, encrypted: bytes) -> str:
    """Decrypt a key only for the session to which its ciphertext was bound."""
    if not isinstance(encrypted, bytes) or not encrypted.startswith(_FORMAT):
        raise CredentialStoreError("encrypted_key_invalid")
    start = len(_FORMAT)
    if len(encrypted) < start + _NONCE_BYTES + 16:
        raise CredentialStoreError("encrypted_key_invalid")
    nonce = encrypted[start:start + _NONCE_BYTES]
    ciphertext = encrypted[start + _NONCE_BYTES:]
    try:
        plaintext = AESGCM(_master_key()).decrypt(nonce, ciphertext, _associated_data(session_token))
        return plaintext.decode("ascii")
    except CredentialStoreError:
        raise
    except (InvalidTag, UnicodeDecodeError):
        raise CredentialStoreError("encrypted_key_unavailable") from None
