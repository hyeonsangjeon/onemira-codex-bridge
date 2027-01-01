"""Register a second, text-only C1 session with the OneMira transcript importer."""

import json
import re
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import summary as S
from settings import MIRA

DB = Path.home() / ".onemira/state/mira.db"
SOURCE = "onemira-codex-bridge-azure"


def _request(action, args):
    """Never include the CLI's transcript, output or errors in a log/exception."""
    try:
        p = subprocess.run(
            [str(MIRA), "session", "import", "transcript", action, *args, "--json"],
            env=S.BASE_ENV,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
        )
        reply = json.loads(p.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise S.Delay("mira_" + action + "_unavailable") from None
    if not isinstance(reply, dict):
        raise S.Review("mira_reply_invalid")
    outcome = reply.get("outcome")
    if outcome in (
        "invalid_document",
        "needs_mapping",
        "unsupported_format",
        "conflict",
        "digest_mismatch",
    ):
        raise S.Review("mira_" + outcome)
    if p.returncode:
        raise S.Delay("mira_" + action + "_failed")
    return reply


def _segments(parts):
    # Timestamps represent audio windows, not speaker turns or individual words.
    rows = []
    for p in parts:
        if not isinstance(p.get("text"), str):
            raise S.Review("mira_missing_text")
        text = " ".join(line.strip() for line in p["text"].splitlines() if line.strip())
        if not text:
            continue
        start, end = p["start_ms"], p["end_ms"]
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end
            or (rows and start < rows[-1]["start_ms"])
        ):
            raise S.Review("mira_invalid_timing")
        rows.append(dict(start_ms=start, end_ms=end, text=text))
    if not rows:
        raise S.Review("mira_empty_transcript")
    return rows


def _check(session_id, original, count):
    # The CLI owns the transaction. Never edit its store or replace the C1 session.
    if (
        not isinstance(session_id, str)
        or not re.fullmatch("[A-Za-z0-9_-]{8,128}", session_id)
        or session_id == original
    ):
        raise S.Review("mira_invalid_session_id")
    try:
        with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
            row = db.execute(
                "SELECT state,source,segment_count FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
    except sqlite3.Error:
        raise S.Delay("mira_verify_unavailable") from None
    if not row or row[0] != "finalized":
        raise S.Delay("mira_not_finalized")
    if row[1] in ("ble", "ble_system", "backfill") or row[2] != count:
        raise S.Review("mira_import_mismatch")
    return session_id


def register(job: Path, r: dict, parts: list, title: str) -> str:
    """Idempotent across worker restarts. Use a fixed, non-sensitive date-based title."""
    rows = _segments(parts)
    payload = json.dumps({"segments": rows}, ensure_ascii=False, separators=(",", ":"))
    identity = S.digest(r["rid"].encode())
    options = [
        "--format",
        "canonical_json",
        "--title",
        title,
        "--created-at",
        r["created"],
        "--external-source",
        SOURCE,
        "--external-session-id",
        identity,
    ]
    fingerprint = S.digest((json.dumps(options) + "\n" + payload).encode())
    intent = job / "mira-intent.json"
    receipt = job / "mira-receipt.json"
    if job.resolve() != job or receipt.is_symlink() or intent.is_symlink():
        raise S.Review("mira_unsafe_target")
    if receipt.exists():
        try:
            prior = json.loads(receipt.read_text())
            if prior["fingerprint"] != fingerprint:
                raise S.Review("mira_input_changed")
            return _check(prior["session_id"], r["sid"], len(rows))
        except (KeyError, TypeError, ValueError):
            raise S.Review("mira_receipt_invalid") from None
    job.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Same private file and external identity for both calls. Exact replay after
    # a crash returns the prior session. Conflicting content must stop for review.
    with tempfile.NamedTemporaryFile(
        dir=job, suffix=".json", prefix=".mira-import-", mode="w", encoding="utf-8"
    ) as f:
        f.write(payload)
        f.flush()
        args = ["--from", f.name] + options
        preview = _request("inspect", args)
        digest = preview.get("digest")
        if (
            not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or preview.get("outcome") not in ("ready", "unchanged")
            or any(
                item.get("fatal", True) or item.get("code") != "normalized_text_whitespace"
                for item in preview.get("issues", [])
            )
        ):
            raise S.Review("mira_preview_invalid")
        if preview["outcome"] == "ready":
            rendered = preview.get("segments") or []
            if (
                preview.get("segment_count") != len(rows)
                or len(rendered) != len(rows)
                or any(
                    any(got.get(k) != v for k, v in want.items())
                    for got, want in zip(rendered, rows)
                )
            ):
                raise S.Review("mira_preview_changed")
        meta = dict(fingerprint=fingerprint, digest=digest, count=len(rows))
        S.persist(intent, json.dumps(meta) + "\n", exclusive=True)
        if preview["outcome"] == "unchanged" and preview.get("session_id"):
            result = preview
        else:
            result = _request("apply", args + ["--expected-digest", digest])
        if result.get("outcome") not in ("imported", "unchanged") or result.get("digest") != digest:
            raise S.Review("mira_apply_invalid")
        sid = result.get("session_id")
    _check(sid, r["sid"], len(rows))
    S.persist(receipt, json.dumps(dict(meta, session_id=sid)) + "\n", exclusive=True)
    return sid
