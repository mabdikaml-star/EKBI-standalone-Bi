from __future__ import annotations

from datetime import timedelta
from functools import wraps
import csv
import io
import json
import re
import secrets
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHash, VerificationError, VerifyMismatchError
from email_validator import EmailNotValidError, validate_email
from flask import (
    abort,
    current_app,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from openpyxl import Workbook
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename

from .analysis_service import run_analysis
from .extensions import db
from .models import AnalysisRun, RateEvent, ServerSession, Upload, User, utcnow
from .openai_client import ask_openai
from .retention import asset_expired, asset_warning, cleanup_expired, retention_cutoff, retention_days_remaining
from .roles import ROLE_FIELDS, ROLE_GRAINS, ROLE_LABELS, STATUS_CANONICAL_FIELD
from .security import check_rate_limit, rotate_session
from .storage import create_upload, load_upload_tables, preview_metadata, encrypt_bytes, decrypt_bytes

PASSWORD_HASHER = PasswordHasher()
DUMMY_PASSWORD_HASH = PASSWORD_HASHER.hash("not-a-real-user-password-value")
FIXTURE_DIR = Path(__file__).resolve().parent.parent / "specification" / "v1.0.0" / "fixtures"


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if getattr(g, "user", None) is None:
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def _safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return url_for("dashboard")


def _owned_upload(upload_id: str) -> Upload:
    upload = Upload.query.filter_by(id=upload_id, owner_id=g.user.id).first()
    if upload is None or asset_expired(upload.last_accessed_at):
        abort(404)
    return upload


def _owned_report(report_id: str) -> AnalysisRun:
    report = AnalysisRun.query.filter_by(id=report_id, owner_id=g.user.id).first()
    if report is None or asset_expired(report.last_accessed_at):
        abort(404)
    return report


def _parse_json_object(value: str | None, *, max_bytes: int = 50_000) -> dict[str, Any]:
    if not value or len(value.encode("utf-8")) > max_bytes:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _exact_lines(value: str | None, *, maximum: int = 100) -> list[str]:
    if value is None:
        return []
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return [line for line in lines if line != ""][:maximum]


def _csv_values(value: str | None, *, maximum: int = 100) -> list[str]:
    if not value:
        return []
    return [piece.strip() for piece in value.split(",") if piece.strip()][:maximum]


def _valid_year_month(value: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", value))


def _safe_resolution_json(value: str | None) -> dict[str, bool]:
    parsed = _parse_json_object(value, max_bytes=20_000)
    result: dict[str, bool] = {}
    for key, include in list(parsed.items())[:1000]:
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if number > 0 and isinstance(include, bool):
            result[str(number)] = include
    return result


def _selected_sources(user_id: str) -> list[dict[str, Any]]:
    uploads = Upload.query.filter_by(owner_id=user_id).filter(Upload.last_accessed_at > retention_cutoff()).order_by(Upload.created_at.desc()).limit(100).all()
    output: list[dict[str, Any]] = []
    for upload in uploads:
        try:
            for table in load_upload_tables(upload):
                if table.role == "unassigned" or not table.mapping:
                    continue
                output.append({
                    "role": table.role,
                    "source_value": f"{upload.id}|{table.table_id}",
                    "label": f"{upload.title} · {table.display_name}",
                    "upload_id": upload.id,
                    "table_key": table.table_id,
                    "row_count": len(table.rows),
                    "grain": next((config.get("grain_confirmed") for config in upload.table_configs if config.get("table_key") == table.table_id), None),
                })
        except ValueError:
            continue
    return output


def _read_report(report: AnalysisRun) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(report.results_json)
    except json.JSONDecodeError:
        abort(500)
    if not isinstance(data, dict):
        abort(500)
    return data


def _escape_spreadsheet(value: Any) -> str:
    if isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    elif value is None:
        text = ""
    else:
        text = str(value)
    # Spreadsheet apps can ignore leading whitespace/control characters before
    # formula operators. Prefix every such cell so CSV/XLSX exports stay inert.
    probe = text.lstrip(" \t\r\n\v\f\x00\ufeff")
    if text.startswith(("\t", "\r", "\n")) or probe.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _export_rows(metrics: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for metric_id, metric in sorted(metrics.items()):
        rows.append({
            "metric_id": _escape_spreadsheet(metric_id),
            "definition_version": _escape_spreadsheet(metric.get("definition_version", "1.0.0")),
            "status": _escape_spreadsheet(metric.get("status", "unavailable")),
            "value": _escape_spreadsheet(metric.get("value")),
            "display_value": _escape_spreadsheet(metric.get("display_value") or ""),
            "unit": _escape_spreadsheet(metric.get("unit") or ""),
            "formula": _escape_spreadsheet(metric.get("formula") or ""),
            "source_tables": _escape_spreadsheet(metric.get("source_tables", [])),
            "source_fields": _escape_spreadsheet(metric.get("source_fields", [])),
            "grain": _escape_spreadsheet(metric.get("grain") or ""),
            "filters": _escape_spreadsheet(metric.get("filters", [])),
            "assumptions": _escape_spreadsheet(metric.get("assumptions", [])),
            "caveats": _escape_spreadsheet(metric.get("caveats", [])),
            "exceptions": _escape_spreadsheet(metric.get("exceptions", {})),
            "group_or_breakdown": "",
            "group_value": "",
        })
        details = metric.get("details") if isinstance(metric.get("details"), dict) else {}
        groups = details.get("groups") if isinstance(details, dict) else None
        if isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                label = group.get("label") or group.get("product") or group.get("supplier") or ""
                value = group.get("value")
                if value is None:
                    value = {k: v for k, v in group.items() if k not in {"label", "product", "supplier"}}
                rows.append({
                    "metric_id": _escape_spreadsheet(metric_id),
                    "definition_version": _escape_spreadsheet(metric.get("definition_version", "1.0.0")),
                    "status": _escape_spreadsheet(metric.get("status", "unavailable")),
                    "value": "",
                    "display_value": "",
                    "unit": _escape_spreadsheet(metric.get("unit") or ""),
                    "formula": _escape_spreadsheet(metric.get("formula") or ""),
                    "source_tables": _escape_spreadsheet(metric.get("source_tables", [])),
                    "source_fields": _escape_spreadsheet(metric.get("source_fields", [])),
                    "grain": _escape_spreadsheet(metric.get("grain") or ""),
                    "filters": _escape_spreadsheet(metric.get("filters", [])),
                    "assumptions": "",
                    "caveats": _escape_spreadsheet(metric.get("caveats", [])),
                    "exceptions": _escape_spreadsheet(metric.get("exceptions", {})),
                    "group_or_breakdown": _escape_spreadsheet(label),
                    "group_value": _escape_spreadsheet(value),
                })
    return rows


def _status_values_for_table(table, canonical_field: str) -> list[str]:
    source_column = table.mapping.get(canonical_field)
    if not source_column:
        return []
    values = []
    seen = set()
    for row in table.rows:
        value = row.get(source_column)
        if value is None or not str(value).strip() or value in seen:
            continue
        seen.add(value)
        values.append(str(value))
        if len(values) >= 100:
            break
    return values


def _validate_table_configs(upload: Upload, posted: Any) -> list[dict[str, Any]]:
    if not isinstance(posted, list) or len(posted) != len(upload.table_configs or []):
        raise ValueError("Submit configuration for each table in the upload.")
    raw_tables = {table.table_id: table for table in load_upload_tables(upload)}
    current_configs = {item["table_key"]: item for item in upload.table_configs or []}
    normalized: list[dict[str, Any]] = []
    seen_keys = set()
    for item in posted:
        if not isinstance(item, dict):
            raise ValueError("Table configuration is malformed.")
        table_key = item.get("table_key")
        if table_key not in raw_tables or table_key in seen_keys:
            raise ValueError("Unknown or repeated table key.")
        seen_keys.add(table_key)
        role = item.get("role")
        if role not in ROLE_FIELDS and role != "unassigned":
            raise ValueError("Select a supported table role.")
        mapping = item.get("mapping")
        if not isinstance(mapping, dict) or len(mapping) > 50:
            raise ValueError("Field mapping is malformed.")
        table = raw_tables[table_key]
        columns = set(table.columns)
        allowed_fields = set(ROLE_FIELDS.get(role, ()))
        clean_mapping: dict[str, str] = {}
        for field_name, source_column in mapping.items():
            if field_name not in allowed_fields:
                raise ValueError("A field is not permitted for the selected table role.")
            if source_column in (None, ""):
                continue
            if not isinstance(source_column, str) or source_column not in columns:
                raise ValueError("Mapped columns must match a source header exactly.")
            clean_mapping[field_name] = source_column
        if role == "unassigned":
            clean_mapping = {}
        grain = item.get("grain_confirmed") or None
        if role != "unassigned" and grain not in ROLE_GRAINS.get(role, ()):
            raise ValueError("Confirm a valid row grain for each assigned table.")
        status_field = STATUS_CANONICAL_FIELD.get(role)
        statuses = item.get("included_statuses", [])
        if not isinstance(statuses, list) or len(statuses) > 100 or any(not isinstance(value, str) or len(value) > 120 for value in statuses):
            raise ValueError("Status selection is malformed.")
        statuses = [value for value in statuses if value != ""]
        all_rows = item.get("all_rows_eligible_confirmed") is True
        if status_field and status_field in clean_mapping:
            source_column = clean_mapping[status_field]
            observed = set(_status_values_for_table(table, status_field) if table.mapping.get(status_field) == source_column else [str(row[source_column]) for row in table.rows if row.get(source_column) not in (None, "")])
            if not statuses:
                raise ValueError("Select exact eligible status values or change the status-field mapping.")
            if any(value not in observed for value in statuses):
                raise ValueError("Selected status values must exactly match the mapped source column.")
            all_rows = False
        elif role != "unassigned" and not all_rows:
            raise ValueError("When no status field is mapped, explicitly confirm that all rows are eligible.")
        current = current_configs.get(table_key, {})
        normalized.append({
            "table_key": table_key,
            "label": current.get("label", "Uploaded table"),
            "role": role,
            "mapping": clean_mapping,
            "grain_confirmed": grain,
            "included_statuses": statuses,
            "all_rows_eligible_confirmed": all_rows,
            "confirmations": current.get("confirmations", {}),
        })
    return normalized


def _create_demo_uploads(user_id: str) -> int:
    existing = {upload.title for upload in Upload.query.filter_by(owner_id=user_id).all() if upload.title.startswith("Synthetic demo · ")}
    demos = [
        ("Sales", "sales_lines_positive.csv", "sales", "one_sales_line", ["posted"]),
        ("Inventory", "inventory_quantity_positive.csv", "inventory", "sku_location", []),
        ("Purchase orders", "purchase_orders_states.csv", "supplier", "one_row_per_po", ["fully_received", "partially_received", "cancelled", "incomplete"]),
        ("Expense actuals", "expense_actuals_positive.csv", "expense_actuals", "one_row_per_expense", ["posted"]),
        ("Budget", "budget_lines_positive.csv", "budget", "one_row_per_budget_line", ["approved"]),
        ("Comparison sales", "comparison_sales.csv", "comparison_sales", "one_sales_line", []),
        ("Comparison inventory", "comparison_inventory.csv", "comparison_inventory", "sku", []),
    ]
    created = 0
    for label, filename, role, grain, statuses in demos:
        title = f"Synthetic demo · {label}"
        if title in existing:
            continue
        path = FIXTURE_DIR / filename
        content = path.read_bytes()
        upload = create_upload(user_id, filename, content, title)
        table = load_upload_tables(upload)[0]
        mapping = {field: field for field in ROLE_FIELDS[role] if field in table.columns}
        status_field = STATUS_CANONICAL_FIELD.get(role)
        if status_field and status_field in mapping:
            source_column = mapping[status_field]
            observed_statuses = {str(row[source_column]) for row in table.rows if row.get(source_column) not in (None, "")}
            selected_statuses = [value for value in statuses if value in observed_statuses]
            all_rows = False
        else:
            selected_statuses = []
            all_rows = True
        upload.table_configs = [{
            **upload.table_configs[0],
            "role": role,
            "mapping": mapping,
            "grain_confirmed": grain,
            "included_statuses": selected_statuses,
            "all_rows_eligible_confirmed": all_rows,
            "confirmations": {"synthetic_fixture": True},
        }]
        db.session.add(upload)
        created += 1
    db.session.commit()
    return created


def _demo_defaults(source_choices: list[dict[str, Any]]) -> dict[str, Any]:
    defaults: dict[str, Any] = {}
    for source in source_choices:
        if source["label"].startswith("Synthetic demo · ") and source["role"] not in defaults:
            defaults[source["role"]] = source["source_value"]
    return defaults


def register_routes(app):
    @app.get("/")
    def dashboard():
        if g.user is None:
            return render_template("landing.html")
        cutoff = retention_cutoff()
        uploads = Upload.query.filter_by(owner_id=g.user.id).filter(Upload.last_accessed_at > cutoff).order_by(Upload.created_at.desc()).limit(8).all()
        reports = AnalysisRun.query.filter_by(owner_id=g.user.id).filter(AnalysisRun.last_accessed_at > cutoff).order_by(AnalysisRun.created_at.desc()).limit(6).all()
        warnings = [
            {"kind": "upload", "id": item.id, "title": item.title, "days": retention_days_remaining(item.last_accessed_at)}
            for item in uploads if asset_warning(item.last_accessed_at)
        ] + [
            {"kind": "report", "id": item.id, "title": f"Report · {item.created_at:%Y-%m-%d}", "days": retention_days_remaining(item.last_accessed_at)}
            for item in reports if asset_warning(item.last_accessed_at)
        ]
        return render_template("dashboard.html", uploads=uploads, reports=reports, warnings=warnings)

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if g.user is not None:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            if not check_rate_limit("register", "", limit=6, window_seconds=3600):
                flash("Too many account-creation attempts. Try again later.", "error")
                return render_template("auth.html", mode="register"), 429
            email = request.form.get("email", "").strip().casefold()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            try:
                email = validate_email(email, check_deliverability=False).normalized.casefold()
            except EmailNotValidError:
                flash("Enter a valid email address.", "error")
                return render_template("auth.html", mode="register"), 400
            if len(password) < 12 or len(password) > 128:
                flash("Use a password between 12 and 128 characters.", "error")
                return render_template("auth.html", mode="register"), 400
            if password != confirm:
                flash("The passwords do not match.", "error")
                return render_template("auth.html", mode="register"), 400
            if User.query.filter_by(email=email).first() is not None:
                flash("An account could not be created with that address. Sign in or use another address.", "error")
                return render_template("auth.html", mode="register"), 409
            user = User(
                email=email,
                password_hash=PASSWORD_HASHER.hash(password),
                pseudonym_secret_ciphertext=encrypt_bytes(secrets.token_bytes(32)),
            )
            try:
                db.session.add(user)
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash("An account could not be created with that address.", "error")
                return render_template("auth.html", mode="register"), 409
            rotate_session()
            session["uid"] = user.id
            flash("Your secure account is ready.", "success")
            return redirect(url_for("dashboard"))
        return render_template("auth.html", mode="register")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user is not None:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            email = request.form.get("email", "").strip().casefold()
            if not check_rate_limit("login", email, limit=10, window_seconds=900):
                flash("Too many sign-in attempts. Try again later.", "error")
                return render_template("auth.html", mode="login"), 429
            user = User.query.filter_by(email=email).first()
            valid = False
            if user is not None and user.disabled_at is None:
                try:
                    valid = PASSWORD_HASHER.verify(user.password_hash, request.form.get("password", ""))
                except (VerifyMismatchError, VerificationError, InvalidHash):
                    valid = False
            else:
                try:
                    PASSWORD_HASHER.verify(DUMMY_PASSWORD_HASH, request.form.get("password", ""))
                except (VerifyMismatchError, VerificationError, InvalidHash):
                    pass
            if not valid:
                flash("Email or password is incorrect.", "error")
                return render_template("auth.html", mode="login"), 401
            rotate_session()
            session["uid"] = user.id
            target = _safe_next(request.form.get("next") or request.args.get("next"))
            return redirect(target)
        return render_template("auth.html", mode="login", next=_safe_next(request.args.get("next")))

    @app.post("/logout")
    @login_required
    def logout():
        rotate_session()
        flash("You have been signed out. Session-only AI keys were discarded.", "success")
        return redirect(url_for("login"))

    @app.route("/uploads", methods=["GET", "POST"])
    @login_required
    def uploads_page():
        if request.method == "POST":
            if not check_rate_limit("upload", "", limit=30, window_seconds=86400):
                flash("Upload rate limit reached. Try again later.", "error")
                return redirect(url_for("uploads_page")), 429
            file = request.files.get("file")
            if file is None or not file.filename:
                flash("Choose a CSV, TSV, or XLSX file.", "error")
                return redirect(url_for("uploads_page"))
            filename = secure_filename(file.filename)
            if not filename or Path(filename).suffix.lower() not in {".csv", ".tsv", ".xlsx"}:
                flash("Only CSV, TSV, and XLSX uploads are accepted.", "error")
                return redirect(url_for("uploads_page"))
            content = file.stream.read(current_app.config["UPLOAD_MAX_BYTES"] + 1)
            if len(content) > current_app.config["UPLOAD_MAX_BYTES"]:
                flash("The upload exceeds the 20 MiB limit.", "error")
                return redirect(url_for("uploads_page")), 413
            try:
                upload = create_upload(g.user.id, filename, content, request.form.get("title"))
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("uploads_page"))
            db.session.add(upload)
            db.session.commit()
            flash("Encrypted upload saved. Assign each table role and confirm its field mappings before analysis.", "success")
            return redirect(url_for("upload_detail", upload_id=upload.id))
        own_uploads = Upload.query.filter_by(owner_id=g.user.id).filter(Upload.last_accessed_at > retention_cutoff()).order_by(Upload.created_at.desc()).all()
        return render_template("uploads.html", uploads=own_uploads)

    @app.get("/uploads/<upload_id>")
    @login_required
    def upload_detail(upload_id: str):
        upload = _owned_upload(upload_id)
        upload.last_accessed_at = utcnow()
        db.session.commit()
        table_metadata = preview_metadata(upload)
        return render_template(
            "upload_detail.html",
            upload=upload,
            tables=table_metadata,
            role_fields=ROLE_FIELDS,
            role_grains=ROLE_GRAINS,
            role_labels=ROLE_LABELS,
            status_fields=STATUS_CANONICAL_FIELD,
        )

    @app.post("/uploads/<upload_id>/mapping")
    @login_required
    def save_mapping(upload_id: str):
        upload = _owned_upload(upload_id)
        try:
            posted = json.loads(request.form.get("table_config_json", ""))
        except json.JSONDecodeError:
            flash("Mapping data is malformed.", "error")
            return redirect(url_for("upload_detail", upload_id=upload.id)), 400
        try:
            upload.table_configs = _validate_table_configs(upload, posted)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("upload_detail", upload_id=upload.id)), 400
        upload.last_accessed_at = utcnow()
        db.session.commit()
        flash("Table roles, field mappings, and inclusion rules were saved.", "success")
        return redirect(url_for("upload_detail", upload_id=upload.id))

    @app.post("/uploads/<upload_id>/delete")
    @login_required
    def delete_upload(upload_id: str):
        upload = _owned_upload(upload_id)
        db.session.delete(upload)
        db.session.commit()
        flash("Encrypted upload and its table data were deleted.", "success")
        return redirect(url_for("uploads_page"))

    @app.get("/analysis")
    @login_required
    def analysis_page():
        choices = _selected_sources(g.user.id)
        choices_by_role = {role: [item for item in choices if item["role"] == role] for role in ROLE_FIELDS}
        demo_defaults = _demo_defaults(choices) if request.args.get("demo") == "1" else {}
        demo_state_mapping = {
            "fully_received": "fully_received",
            "partially_received": "partially_received",
            "cancelled": "cancelled",
            "incomplete": "incomplete",
        }
        return render_template(
            "analysis.html",
            choices=choices,
            choices_by_role=choices_by_role,
            role_labels=ROLE_LABELS,
            demo_defaults=demo_defaults,
            demo_mode=request.args.get("demo") == "1",
            demo_state_mapping=json.dumps(demo_state_mapping, separators=(",", ":")),
        )

    @app.post("/analysis/run")
    @login_required
    def run_analysis_route():
        if not check_rate_limit("analysis", "", limit=60, window_seconds=3600):
            flash("Analysis rate limit reached. Try again later.", "error")
            return redirect(url_for("analysis_page")), 429
        role_names = ("sales", "inventory", "supplier", "expense_actuals", "budget", "comparison_sales", "comparison_inventory")
        source_values = {role: request.form.get(f"source_{role}", "") for role in role_names}
        selected: dict[str, dict[str, Any]] = {}
        for role, value in source_values.items():
            if not value:
                continue
            if "|" not in value:
                flash("A selected source is invalid.", "error")
                return redirect(url_for("analysis_page")), 400
            upload_id, table_key = value.split("|", 1)
            upload = Upload.query.filter_by(id=upload_id, owner_id=g.user.id).first()
            if upload is None or asset_expired(upload.last_accessed_at):
                abort(404)
            config = next((item for item in upload.table_configs or [] if item.get("table_key") == table_key), None)
            if config is None or config.get("role") != role:
                abort(404)
            selected[role] = {"upload": upload, "table_key": table_key}
        if not selected:
            flash("Select at least one mapped table.", "error")
            return redirect(url_for("analysis_page"))
        options: dict[str, Any] = {
            "sales_amount_source": request.form.get("sales_amount_source"),
            "sales_currency": request.form.get("sales_currency", "").strip(),
            "sales_discount_mode": request.form.get("sales_discount_mode"),
            "sales_discount_absence_zero": request.form.get("sales_discount_absence_zero") == "on",
            "sales_return_absence_zero": request.form.get("sales_return_absence_zero") == "on",
            "sales_return_convention": request.form.get("sales_return_convention"),
            "sales_line_id_unique_confirmed": request.form.get("sales_line_id_unique_confirmed") == "on",
            "sales_row_resolutions": _safe_resolution_json(request.form.get("sales_row_resolutions")),
            "sales_cogs_source": request.form.get("sales_cogs_source"),
            "sales_cogs_alignment_confirmed": request.form.get("sales_cogs_alignment_confirmed") == "on",
            "sales_periods": _csv_values(request.form.get("sales_periods")),
            "inventory_snapshot_date": request.form.get("inventory_snapshot_date", "").strip(),
            "inventory_quantity_field": request.form.get("inventory_quantity_field"),
            "inventory_quantity_unit": request.form.get("inventory_quantity_unit", "").strip(),
            "inventory_currency": request.form.get("inventory_currency", "").strip(),
            "inventory_cost_meaning_confirmed": request.form.get("inventory_cost_meaning_confirmed") == "on",
            "inventory_partial_cost_requested": request.form.get("inventory_partial_cost_requested") == "on",
            "inventory_duplicate_aggregation_confirmed": request.form.get("inventory_duplicate_aggregation_confirmed") == "on",
            "inventory_duplicate_aggregation_rule": request.form.get("inventory_duplicate_aggregation_rule"),
            "supplier_currency": request.form.get("supplier_currency", "").strip(),
            "supplier_tax_basis": request.form.get("supplier_tax_basis", "").strip(),
            "supplier_value_states": _csv_values(request.form.get("supplier_value_states")),
            "supplier_state_mapping": _parse_json_object(request.form.get("supplier_state_mapping_json")),
            "supplier_adjustment_class_field": request.form.get("supplier_adjustment_class_field", "adjustment_class"),
            "supplier_adjustment_approval_field": request.form.get("supplier_adjustment_approval_field", "adjustment_approval_confirmed"),
            "supplier_adjustment_metric": request.form.get("supplier_adjustment_metric"),
            "supplier_adjustment_classes": _csv_values(request.form.get("supplier_adjustment_classes")),
            "supplier_row_resolutions": _safe_resolution_json(request.form.get("supplier_row_resolutions")),
            "finance_periods": _csv_values(request.form.get("finance_periods")),
            "finance_all_periods_confirmed": request.form.get("finance_all_periods_confirmed") == "on",
            "finance_currencies": _csv_values(request.form.get("finance_currencies")),
            "finance_tax_bases": _csv_values(request.form.get("finance_tax_bases")),
            "finance_expense_adjustment_class_field": request.form.get("finance_expense_adjustment_class_field", "adjustment_class"),
            "finance_expense_adjustment_approval_field": request.form.get("finance_expense_adjustment_approval_field", "adjustment_approval_confirmed"),
            "finance_expense_adjustment_classes": _csv_values(request.form.get("finance_expense_adjustment_classes")),
            "finance_approved_negative_statuses": _csv_values(request.form.get("finance_approved_negative_statuses")),
            "finance_budget_adjustment_class_field": request.form.get("finance_budget_adjustment_class_field", "adjustment_class"),
            "finance_budget_adjustment_approval_field": request.form.get("finance_budget_adjustment_approval_field", "adjustment_approval_confirmed"),
            "finance_budget_adjustment_classes": _csv_values(request.form.get("finance_budget_adjustment_classes")),
            "budget_row_resolutions": _safe_resolution_json(request.form.get("budget_row_resolutions")),
            "budget_duplicate_aggregation_confirmed": request.form.get("budget_duplicate_aggregation_confirmed") == "on",
            "budget_duplicate_aggregation_rule": request.form.get("budget_duplicate_aggregation_rule"),
            "comparison_sales_period": request.form.get("comparison_sales_period", "").strip(),
            "comparison_snapshot_date": request.form.get("comparison_snapshot_date", "").strip(),
            "comparison_quantity_unit": request.form.get("comparison_quantity_unit", "").strip(),
            "comparison_key_correspondence_confirmed": request.form.get("comparison_key_correspondence_confirmed") == "on",
            "comparison_return_units_confirmed": request.form.get("comparison_return_units_confirmed") == "on",
            "comparison_duplicate_aggregation_confirmed": request.form.get("comparison_duplicate_aggregation_confirmed") == "on",
            "comparison_duplicate_aggregation_rule": request.form.get("comparison_duplicate_aggregation_rule"),
            "comparison_location_rollup_confirmed": request.form.get("comparison_location_rollup_confirmed") == "on",
            "operating_alignment_confirmed": request.form.get("operating_alignment_confirmed") == "on",
        }
        invalid_periods = [
            value
            for key in ("sales_periods", "finance_periods")
            for value in options.get(key, [])
            if not _valid_year_month(value)
        ]
        comparison_period = options.get("comparison_sales_period", "")
        if comparison_period and not _valid_year_month(comparison_period):
            invalid_periods.append(comparison_period)
        if invalid_periods:
            flash("Periods must be exact YYYY-MM values with a month from 01 to 12.", "error")
            return redirect(url_for("analysis_page")), 400
        try:
            report = run_analysis(g.user, selected, options)
        except (ValueError, LookupError) as exc:
            db.session.rollback()
            flash(str(exc), "error")
            return redirect(url_for("analysis_page")), 400
        flash("Analysis completed using deterministic metric specification v1.0.0. Unavailable metrics remain explicitly unavailable.", "success")
        return redirect(url_for("report_page", report_id=report.id))

    @app.get("/reports/<report_id>")
    @login_required
    def report_page(report_id: str):
        report = _owned_report(report_id)
        report.last_accessed_at = utcnow()
        db.session.commit()
        metrics = _read_report(report)
        return render_template("report.html", report=report, metrics=metrics, ai_key_set=bool(session.get("openai_key")))

    @app.get("/reports/<report_id>/export.csv")
    @login_required
    def export_report_csv(report_id: str):
        report = _owned_report(report_id)
        report.last_accessed_at = utcnow()
        db.session.commit()
        rows = _export_rows(_read_report(report))
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=list(rows[0]) if rows else ["metric_id", "status"], quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
        response = make_response(output.getvalue())
        response.headers["Content-Type"] = "text/csv; charset=utf-8"
        response.headers["Content-Disposition"] = f'attachment; filename="ekbi-report-{report.id[:8]}.csv"'
        return response

    @app.get("/reports/<report_id>/export.xlsx")
    @login_required
    def export_report_xlsx(report_id: str):
        report = _owned_report(report_id)
        report.last_accessed_at = utcnow()
        db.session.commit()
        rows = _export_rows(_read_report(report))
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Metric results"
        headers = list(rows[0]) if rows else ["metric_id", "status"]
        sheet.append(headers)
        for row in rows:
            sheet.append([_escape_spreadsheet(row.get(header, "")) for header in headers])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        stream = io.BytesIO()
        workbook.save(stream)
        response = make_response(stream.getvalue())
        response.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        response.headers["Content-Disposition"] = f'attachment; filename="ekbi-report-{report.id[:8]}.xlsx"'
        return response

    @app.get("/reports/<report_id>/export.html")
    @login_required
    def export_report_html(report_id: str):
        report = _owned_report(report_id)
        report.last_accessed_at = utcnow()
        db.session.commit()
        metrics = _read_report(report)
        html = render_template("report_export.html", report=report, metrics=metrics)
        response = make_response(html)
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        response.headers["Content-Disposition"] = f'attachment; filename="ekbi-report-{report.id[:8]}.html"'
        return response

    @app.get("/demo")
    @login_required
    def demo_info():
        return render_template("demo.html")

    @app.post("/demo/load")
    @login_required
    def demo_load():
        if not check_rate_limit("demo", "", limit=3, window_seconds=3600):
            flash("Synthetic demo load limit reached. Try again later.", "error")
            return redirect(url_for("demo_info")), 429
        try:
            count = _create_demo_uploads(g.user.id)
        except (OSError, ValueError) as exc:
            flash(f"Synthetic demo could not be loaded: {exc}", "error")
            return redirect(url_for("demo_info")), 500
        flash(f"Synthetic demo ready ({count} new fixture tables). Select the preconfigured sources and review the assumptions before running.", "success")
        return redirect(url_for("analysis_page", demo="1"))

    @app.route("/settings/openai", methods=["GET", "POST"])
    @login_required
    def openai_settings():
        if request.method == "POST":
            key = request.form.get("api_key", "").strip()
            if not key.startswith("sk-") or len(key) < 30 or len(key) > 512:
                flash("Enter a valid-looking customer-managed OpenAI API key. It is stored only in this encrypted server-side session.", "error")
                return redirect(url_for("openai_settings")), 400
            session["openai_key"] = key
            flash("OpenAI key saved to this encrypted server-side session only. Re-enter it after logout or session expiry.", "success")
            return redirect(url_for("openai_settings"))
        return render_template("openai_settings.html", key_set=bool(session.get("openai_key")))

    @app.post("/settings/openai/remove")
    @login_required
    def remove_openai_key():
        session.pop("openai_key", None)
        flash("The session-only OpenAI key was removed.", "success")
        return redirect(url_for("openai_settings"))

    @app.post("/reports/<report_id>/ask")
    @login_required
    def ask_report(report_id: str):
        report = _owned_report(report_id)
        if request.form.get("consent") != "yes":
            flash("AI is optional. Confirm consent for this individual question before sending aggregate metric context.", "error")
            return redirect(url_for("report_page", report_id=report.id))
        if not session.get("openai_key"):
            flash("Add your own OpenAI API key in Settings. No shared operator key is used.", "error")
            return redirect(url_for("openai_settings"))
        if not check_rate_limit("ai-question", g.user.id, limit=5, window_seconds=300):
            flash("AI question rate limit reached. The deterministic report is unchanged.", "error")
            return redirect(url_for("report_page", report_id=report.id))
        question = request.form.get("question", "")
        try:
            answer = ask_openai(session["openai_key"], question, _read_report(report), current_app.config["OPENAI_MODEL"])
        except (RuntimeError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("report_page", report_id=report.id))
        flash(answer, "ai")
        return redirect(url_for("report_page", report_id=report.id))

    @app.get("/retention")
    @login_required
    def retention_page():
        uploads = Upload.query.filter_by(owner_id=g.user.id).order_by(Upload.last_accessed_at.asc()).all()
        reports = AnalysisRun.query.filter_by(owner_id=g.user.id).order_by(AnalysisRun.last_accessed_at.asc()).all()
        return render_template("retention.html", uploads=uploads, reports=reports, days_remaining=retention_days_remaining, warning=asset_warning, expired=asset_expired)

    @app.post("/retention/keep")
    @login_required
    def retention_keep():
        kind = request.form.get("kind")
        asset_id = request.form.get("asset_id", "")
        if kind == "upload":
            asset = Upload.query.filter_by(id=asset_id, owner_id=g.user.id).first()
        elif kind == "report":
            asset = AnalysisRun.query.filter_by(id=asset_id, owner_id=g.user.id).first()
        else:
            asset = None
        if asset is None:
            abort(404)
        asset.last_accessed_at = utcnow()
        db.session.commit()
        flash("Retention date extended by 90 days from today.", "success")
        return redirect(url_for("retention_page"))

    @app.post("/retention/delete")
    @login_required
    def retention_delete():
        kind = request.form.get("kind")
        asset_id = request.form.get("asset_id", "")
        if kind == "upload":
            asset = Upload.query.filter_by(id=asset_id, owner_id=g.user.id).first()
        elif kind == "report":
            asset = AnalysisRun.query.filter_by(id=asset_id, owner_id=g.user.id).first()
        else:
            asset = None
        if asset is None:
            abort(404)
        db.session.delete(asset)
        db.session.commit()
        flash("The selected file or report was deleted.", "success")
        return redirect(url_for("retention_page"))
