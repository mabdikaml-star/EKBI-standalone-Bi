#!/usr/bin/env python3
"""Build and verify the app-only v0.10.0 source ZIP; never bundle sibling products."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT.parent / "release-v0.10.0-customer-keys-2026-12-12"
ARCHIVE_NAME = "ekbi-standalone-bi-v0.10.0-customer-keys-2026-12-12.zip"
CHECKSUM_NAME = "SHA256SUMS.txt"
MANIFEST_NAME = "release-manifest.json"
FILE_LIST_NAME = "ARCHIVE-FILE-LIST.txt"
RELEASE_NOTES = "docs/RELEASE-NOTES-v0.10.0-2026-12-12.md"
VERIFICATION_NAME = "VERIFICATION-REPORT.md"
ARCHIVE_ROOT = "ekbi-standalone-bi"
ARCHIVE_DATE = (2026, 12, 12, 0, 0, 0)

# Explicit app-only allowlist. The external engine, other products, workspace
# verification logs, runtime data, caches, actual credentials and artifacts are excluded.
SOURCE_FILES = (
    "README.md",
    "CHANGELOG.md",
    ".env.example",
    "requirements.txt",
    "server.py",
    "index.html",
    "customer_analysis.py",
    "credential_vault.py",
    "generative_ai.py",
    "report_exports.py",
    "session_store.py",
    "tests/test_release_regressions.py",
    "tests/test_customer_report_chat.py",
    "tests/test_customer_key_vault.py",
    "tests/browser_acceptance.py",
    "docs/DEPLOYMENT.md",
    "docs/FEATURES-AND-LIMITATIONS-2026-12-12.md",
    "docs/SECURITY-AUDIT-2026-12-12.md",
    "docs/TEST-REPORT-2026-12-12.md",
    "docs/RELEASE-READINESS-2026-12-12.md",
    RELEASE_NOTES,
    "tools/build_source_zip.py",
)
_SECRET_PATTERNS = (
    re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\b(?:xox[baprs]-[A-Za-z0-9-]{12,}|gh[pousr]_[A-Za-z0-9]{20,})\b"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"(?im)\bOPENAI_API_KEY[ \t]*=[ \t]*(?![A-Za-z_][A-Za-z0-9_]*[ \t]*=)[\"']?[^\s#\"']{8,}"),
    re.compile(rb"(?im)\bEKBI_CREDENTIAL_ENCRYPTION_KEY[ \t]*=[ \t]*(?![A-Za-z_][A-Za-z0-9_]*[ \t]*=)[\"']?[A-Za-z0-9_-]{42,}"),
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _archive_entries() -> list[tuple[str, bytes]]:
    entries: list[tuple[str, bytes]] = []
    for relative in SOURCE_FILES:
        source = ROOT / relative
        if not source.is_file() or source.is_symlink():
            raise SystemExit(f"Required regular source file is missing or unsafe: {relative}")
        resolved = source.resolve()
        if not resolved.is_relative_to(ROOT.resolve()):
            raise SystemExit(f"Source path escapes the app root: {relative}")
        if source.name == ".env" or source.suffix.casefold() in {".pem", ".key", ".p12", ".pfx"}:
            raise SystemExit(f"Credential-bearing file is not allowed in the source ZIP: {relative}")
        content = source.read_bytes()
        if any(pattern.search(content) for pattern in _SECRET_PATTERNS):
            raise SystemExit(f"Possible credential material found in {relative}; refusing to package.")
        archive_path = str(PurePosixPath(ARCHIVE_ROOT) / PurePosixPath(relative))
        entries.append((archive_path, content))
    return entries


def _write_zip(destination: Path, entries: list[tuple[str, bytes]]) -> None:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for member, content in entries:
            info = zipfile.ZipInfo(member, date_time=ARCHIVE_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def _validate_zip(archive_path: Path, entries: list[tuple[str, bytes]]) -> None:
    expected = {name: content for name, content in entries}
    with zipfile.ZipFile(archive_path, "r") as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or set(names) != set(expected):
            raise SystemExit("Archive member list does not match the app-only allowlist.")
        bad_member = archive.testzip()
        if bad_member:
            raise SystemExit(f"Archive CRC failure in {bad_member}")
        for name, content in expected.items():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or not name.startswith(f"{ARCHIVE_ROOT}/"):
                raise SystemExit(f"Unsafe archive member path: {name}")
            if archive.read(name) != content:
                raise SystemExit(f"Archive member differs from current source: {name}")
            if path.name == ".env" or path.suffix.casefold() in {".pem", ".key", ".p12", ".pfx"}:
                raise SystemExit(f"Archive includes a disallowed credential file: {name}")
        if any("ekbi-intelligence-agent/" in name or "Enterprise-Platform" in name for name in names):
            raise SystemExit("Archive unexpectedly includes a separate EKBI product.")
        if any("__pycache__" in name or name.endswith(".pyc") for name in names):
            raise SystemExit("Archive unexpectedly includes a Python cache file.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=DEFAULT_OUTPUT,
        help="release directory (use a path separate from this source tree)",
    )
    parser.add_argument("--overwrite", action="store_true", help="explicitly replace this version's release artifacts")
    args = parser.parse_args()

    output_dir = args.output_dir.expanduser().resolve()
    if output_dir == ROOT.resolve() or ROOT.resolve() in output_dir.parents:
        raise SystemExit("Release output must be in a separate directory outside the app source root.")
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir / ARCHIVE_NAME
    checksum_path = output_dir / CHECKSUM_NAME
    manifest_path = output_dir / MANIFEST_NAME
    file_list_path = output_dir / FILE_LIST_NAME
    release_notes_path = output_dir / "RELEASE-NOTES.md"
    verification_path = output_dir / VERIFICATION_NAME
    existing = [path for path in (archive_path, checksum_path, manifest_path, file_list_path, release_notes_path, verification_path) if path.exists()]
    if existing and not args.overwrite:
        raise SystemExit("Release artifacts already exist; pass --overwrite only after reviewing their scope.")

    entries = _archive_entries()
    # A rebuilt source archive invalidates any prior independent verification.
    if args.overwrite:
        verification_path.unlink(missing_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".ekbi-source-", suffix=".zip", dir=output_dir)
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        _write_zip(temporary_path, entries)
        _validate_zip(temporary_path, entries)
        os.replace(temporary_path, archive_path)
        os.chmod(archive_path, 0o644)
    finally:
        temporary_path.unlink(missing_ok=True)

    archive_bytes = archive_path.read_bytes()
    manifest = {
        "assessment_date": "2026-12-12",
        "app_version": "0.10.0-development-candidate",
        "artifact": archive_path.name,
        "artifact_bytes": len(archive_bytes),
        "artifact_sha256": _sha256(archive_bytes),
        "archive_root": ARCHIVE_ROOT,
        "member_count": len(entries),
        "members": [
            {"path": name, "bytes": len(content), "sha256": _sha256(content)}
            for name, content in entries
        ],
        "external_analysis_engine": {
            "version_required": "0.4.1",
            "bundled": False,
            "reason": "kept separate under the standalone-project boundary",
        },
        "validation": {
            "allowlist_match": True,
            "crc_test": "passed",
            "member_content_match": True,
            "secret_pattern_scan": "passed; heuristic only",
            "real_credentials_or_customer_uploads_included": False,
            "test_credentials": "clearly labeled nonfunctional mock strings only",
        },
        "distribution": "not performed or authorized",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    file_list_path.write_text("\n".join(name for name, _ in entries) + "\n", encoding="utf-8")
    release_notes = (ROOT / RELEASE_NOTES).read_text(encoding="utf-8")
    release_notes_path.write_text(release_notes, encoding="utf-8")
    checksum_lines = [
        f"{manifest['artifact_sha256']}  {archive_path.name}",
        f"{_sha256(manifest_path.read_bytes())}  {manifest_path.name}",
        f"{_sha256(file_list_path.read_bytes())}  {file_list_path.name}",
        f"{_sha256(release_notes_path.read_bytes())}  {release_notes_path.name}",
    ]
    checksum_path.write_text("\n".join(checksum_lines) + "\n", encoding="ascii")
    print(json.dumps({
        "release_directory": str(output_dir),
        "archive": str(archive_path),
        "bytes": len(archive_bytes),
        "sha256": manifest["artifact_sha256"],
        "members": len(entries),
        "crc": "passed",
        "engine_bundled": False,
        "manifest": str(manifest_path),
        "file_list": str(file_list_path),
        "release_notes": str(release_notes_path),
        "checksum": str(checksum_path),
        "distribution": "not performed",
        "verification_report": str(verification_path),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
