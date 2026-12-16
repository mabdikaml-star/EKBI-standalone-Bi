from __future__ import annotations

import csv
from pathlib import Path
import re

import pytest
from cryptography.fernet import Fernet

from app import create_app
from app.analysis import Pseudonymizer, TableInput

PROJECT = Path(__file__).resolve().parents[1]
FIXTURES = PROJECT / "specification" / "v1.0.0" / "fixtures"


def load_csv(name: str, *, role: str = "fixture", table_id: str | None = None) -> TableInput:
    path = FIXTURES / name
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        headers = list(reader.fieldnames or [])
        rows = list(reader)
    return TableInput(
        table_id=table_id or path.stem,
        role=role,
        rows=rows,
        mapping={header: header for header in headers},
        display_name=path.name,
        row_numbers=list(range(2, 2 + len(rows))),
    )


def make_table(table_id: str, rows: list[dict[str, str]], *, role: str = "fixture", row_numbers: list[int] | None = None) -> TableInput:
    headers = list(dict.fromkeys(key for row in rows for key in row))
    return TableInput(
        table_id=table_id,
        role=role,
        rows=rows,
        mapping={header: header for header in headers},
        display_name=table_id,
        row_numbers=row_numbers or list(range(2, 2 + len(rows))),
    )


@pytest.fixture

def fixture_loader():
    return load_csv


@pytest.fixture

def pseudonymizer() -> Pseudonymizer:
    return Pseudonymizer(b"\x31" * 32)


@pytest.fixture

def app():
    test_app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret-key-do-not-deploy-32-bytes",
        "DATA_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SESSION_COOKIE_SECURE": False,
        "WTF_CSRF_ENABLED": True,
        "AUTO_CREATE_SCHEMA": True,
    })
    yield test_app
    with test_app.app_context():
        from app.extensions import db
        db.session.remove()
        db.drop_all()


@pytest.fixture

def client(app):
    return app.test_client()


def csrf_token(client, path: str) -> str:
    response = client.get(path)
    match = re.search(rb'name="csrf_token" value="([^"]+)"', response.data)
    assert match, f"CSRF token field missing on {path}"
    return match.group(1).decode("utf-8")


def register_user(client, email: str, password: str = "correct horse battery staple"):
    token = csrf_token(client, "/register")
    response = client.post("/register", data={
        "csrf_token": token,
        "email": email,
        "password": password,
        "confirm_password": password,
    }, follow_redirects=True)
    return response
