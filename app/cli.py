from __future__ import annotations

import click
from flask import Flask

from .extensions import db
from .retention import cleanup_expired


def register_cli(app: Flask) -> None:
    @app.cli.command("init-db")
    def init_db_command():
        """Create the relational schema (idempotent)."""
        db.create_all()
        click.echo("Database schema is ready.")

    @app.cli.command("cleanup-expired")
    def cleanup_expired_command():
        """Delete expired uploads, reports, rate events, and server sessions."""
        summary = cleanup_expired()
        click.echo("Expired data cleanup: " + ", ".join(f"{key}={value}" for key, value in summary.items()))
