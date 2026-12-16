from __future__ import annotations

import hashlib
import hmac
import re


class Pseudonymizer:
    """Per-account stable pseudonyms using an account-scoped secret."""

    def __init__(self, account_secret: bytes):
        if not isinstance(account_secret, bytes) or len(account_secret) < 32:
            raise ValueError("A 32-byte per-account pseudonym secret is required.")
        self._secret = account_secret

    def label(self, entity_type: str, source_value: str) -> str:
        if not entity_type or not source_value:
            raise ValueError("Pseudonyms require a non-empty entity type and source value.")
        message = f"ekbi-standalone-bi:v1:{entity_type}:{source_value}".encode("utf-8")
        digest = hmac.new(self._secret, message, hashlib.sha256).hexdigest()[:10].upper()
        prefix = {
            "customer": "Customer",
            "supplier": "Supplier",
            "product": "Product",
            "location": "Location",
            "order": "Order",
            "sales-line": "Sales line",
            "purchase-order": "Purchase order",
            "budget-row": "Budget row",
            "inventory-row": "Inventory row",
        }.get(entity_type, "Record")
        return f"{prefix} {digest}"

    @staticmethod
    def safe_label(value: str) -> bool:
        return bool(re.fullmatch(r"(?:Customer|Supplier|Product|Location|Order|Sales line|Purchase order|Budget row|Inventory row|Record) [0-9A-F]{10}", value))
