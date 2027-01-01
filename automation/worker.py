"""OneMira C1 -> macOS STT -> one Codex conversation. Never overwrite the source session."""

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import wave
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import local_stt
import settings
import summary as S

ROOT = S.BASE
DATA = Path.home() / ".onemira"
STATE = settings.STATE
OUTPUT = ROOT / "Summaries"
TRANSCRIPTS = ROOT / "Transcripts"
SETTLE = 12
os.umask(0o077)


def instant(v):
    value = dt.datetime.fromisoformat(v.strip("\"'").replace("Z", "+00:00"))
    if not value.tzinfo:
        raise ValueError("missing timezone")
    return value.timestamp()


def stamp():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def write(p, data):
    S.persist(p, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load(p, default=None):
    return json.loads(p.read_text()) if p.exists() else default


def storage():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in (STATE, STATE / "jobs", STATE / "local-tmp", OUTPUT, TRANSCRIPTS):
        if path.is_symlink() or path.resolve() != path:
            raise S.Review("directory_mismatch")
        path.mkdir(mode=0o700, exist_ok=True)


def rows():
    # SQLite in mode=ro sees committed WAL changes. Query only session/commit metadata.
    fn = DATA / "state/mira.db"
    with closing(sqlite3.connect(fn.as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        result = []
        for row in db.execute("""
          SELECT s.session_id AS sid,s.created_at AS created,s.source,s.state,s.duration_ms AS duration,
           s.segment_count AS segments,lower(hex(s.recording_id)) AS rid,s.rendered_path AS path,
           a.lifecycle_state AS phase,json_extract(cast(a.payload as text),'$.committedSessionID') AS commit_id,
           json_extract(cast(a.payload as text),'$.resultKind') AS kind,
           json_extract(cast(a.payload as text),'$.deviceSN') AS serial,
           json_extract(cast(a.payload as text),'$.origin') AS origin
          FROM sessions s LEFT JOIN runtime_state_artifacts a
          ON a.namespace='recording-asr-v1' AND a.artifact_key=lower(hex(s.recording_id))
          WHERE s.source IN ('ble_system','ble','backfill') AND length(s.recording_id)=16
          ORDER BY julianday(s.created_at),s.session_id"""):
            r = dict(row)
            sn = r.pop("serial")
            r["device"] = S.digest(sn.encode()) if sn else None
            result.append(r)
        return result


def ready(r):
    return (
        r["state"] == "finalized"
        and r["phase"] == "completed"
        and r["kind"] == "text"
        and r["commit_id"] == r["sid"]
        and r["origin"] in ("liveTimeline", "deviceOnly")
        and (r["segments"] or 0) > 0
        and (r["duration"] or 0) > 0
    )


def initialize():
    settings.validate()
    storage()
    if (STATE / "config.json").exists():
        check_installation(load(STATE / "config.json"))
        return
    when = time.time()
    old = rows()
    known = {r["device"] for r in old if ready(r) and r["device"]}
    if len(known) != 1:
        raise S.Review("device_not_unique")
    S.lookup()
    config = {
        "since": when,
        "installed": stamp(),
        "device": known.pop(),
        "ignore": [r["rid"] for r in old],
        "thread": S.THREAD,
        "scope": "c1-recordings-only",
    }
    config["routing"] = settings.routing()
    if settings.MODE == "azure":
        config["azure"] = dict(
            mode="azure-gpt-transcribe",
            subscription=settings.AZURE["subscription"],
            tenant=settings.AZURE["tenant"],
            since=when,
            exclude=config["ignore"],
        )
    S.persist(STATE / "config.json", json.dumps(config, indent=2) + "\n", exclusive=True)


def check_installation(config):
    settings.validate()
    if config.get("routing") != settings.routing() or config.get("thread") != S.THREAD:
        raise S.Review("routing_changed")
    cloud = config.get("azure")
    if settings.MODE == "azure":
        expected = dict(
            mode="azure-gpt-transcribe",
            subscription=settings.AZURE["subscription"],
            tenant=settings.AZURE["tenant"],
            since=config["since"],
            exclude=config["ignore"],
        )
        if cloud != expected:
            raise S.Review("azure_scope_changed")
    elif cloud is not None:
        raise S.Review("azure_scope_changed")


def candidates(config):
    if config["thread"] != S.THREAD:
        raise S.Review("thread_changed")
    for r in rows():
        if r["rid"] in config["ignore"] or not r["device"] or r["device"] != config["device"]:
            continue
        if instant(r["created"]) < config["since"]:
            continue
        if (
            not re.fullmatch("s_[A-Za-z0-9_-]{8,120}", r["sid"])
            or r["path"] != "context/" + r["sid"] + "/session.md"
        ):
            continue
        if not ready(r):
            continue
        yield r


def signature(path):
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise S.Delay("file_not_ready")
    st = path.stat()
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def snapshot(r):
    md = DATA / r["path"]
    audio = md.parent / "audio/ble.wav"
    sig = [r["sid"], signature(md), r["segments"], r["duration"]]
    if audio.exists():
        sig.append(signature(audio))
    else:
        sig.append(None)
    if r["source"] == "ble_system":
        system = md.parent / "audio/system.wav"
        sig.append(signature(system) if system.exists() else None)
    return sig


def contains_system_audio(system):
    # Inspect only a system track the same finalized C1 session already recorded.
    # When it contains audible sound, preserve the native transcript for both channels.
    try:
        with wave.open(str(system), "rb") as f:
            if f.getsampwidth() != 2 or f.getcomptype() != "NONE":
                return True
            count = 0
            while True:
                frame = f.readframes(max(1, f.getframerate() // 10))
                if not frame:
                    return False
                if local_stt.rms(frame, 2) >= 60:
                    count += 1
                    if count >= 2:
                        return True
    except (OSError, EOFError, wave.Error):
        return True


def read_session(r):
    md = DATA / r["path"]
    if md.stat().st_size > 32 * 1024 * 1024:
        raise S.Review("oversize_session")
    raw = md.read_text()
    if not raw.startswith("---\n") or "\n---\n" not in raw:
        raise S.Delay("frontmatter_pending")
    head, body = raw[4:].split("\n---\n", 1)
    fields = dict(re.findall(r"^([a-z_]+):[ \t]*([^\r\n]*)$", head, re.M))
    required = {
        "kind": "session",
        "state": "finalized",
        "session_id": r["sid"],
        "source": r["source"],
        "recording_id": r["rid"],
    }
    if any(fields.get(k, "").strip("\"'").lower() != v.lower() for k, v in required.items()):
        raise S.Delay("metadata_pending")
    if (
        not fields.get("finalized_at")
        or instant(fields["finalized_at"]) > time.time() + 5
        or int(fields.get("duration_ms", 0)) <= 0
    ):
        raise S.Delay("commit_pending")
    body = body.strip()
    if not body or len(re.findall(r"^\[\d+:\d\d:\d\d", body, re.M)) < r["segments"]:
        raise S.Delay("transcript_pending")
    return head, body


def transcribe(r):
    head, native = read_session(r)
    audio = (DATA / r["path"]).parent / "audio/ble.wav"
    system = audio.parent / "system.wav"
    if r["source"] == "ble_system" and "audio/system.wav" in head:
        if not system.is_file() or contains_system_audio(system):
            return native, {"engine": "OneMira", "fallback": "combined_tracks"}
    if audio.is_file() and "audio/ble.wav" in head:
        try:
            text, metrics = local_stt.transcribe(audio, STATE / "local-tmp")
            if (r["duration"] - metrics["duration_ms"]) > max(3500, r["duration"] * 0.03):
                raise local_stt.TranscriptionError("short_audio")
            return text, {"engine": "Whisper Large v3 Turbo Q8", "metrics": metrics}
        except local_stt.TranscriptionError as e:
            reason = str(e)
    else:
        reason = "no_ble_wav"
    # Local-only route. Only the verified OneMira session can be a fallback.
    return native, {"engine": "OneMira", "fallback": reason}


def key(r):
    return S.digest(("c1-" + r["rid"]).encode())[:16]


def basename(r):
    date = dt.datetime.fromtimestamp(instant(r["created"])).astimezone()
    return date.strftime("%Y-%m-%d_%H%M%S") + "_" + key(r)[:8]


def use_azure(r, config):
    c = config.get("azure")
    if not c:
        return False
    if c.get("mode") != "azure-gpt-transcribe":
        raise S.Review("invalid_azure_mode")
    if not (
        ready(r)
        and r.get("device")
        and r["device"] == config["device"]
        and r["source"] in ("ble", "ble_system", "backfill")
        and r["rid"] not in config["ignore"]
    ):
        return False
    return r["rid"] not in c["exclude"] and instant(r["created"]) >= c["since"]


def azure_job(job, r, config, frozen, update, state, trans):
    import azure_stt as A
    import mira_import as M

    def guard():
        if (STATE / "paused").exists():
            raise S.Delay("paused")
        if frozen != snapshot(r):
            raise S.Review("source_changed_during_processing")
        fresh = load(STATE / "config.json")
        if fresh != config or not any(
            x["sid"] == r["sid"] and x["rid"] == r["rid"] and use_azure(x, fresh)
            for x in candidates(fresh)
        ):
            raise S.Delay("source_or_scope_changed")

    def progress(n, end, phase):
        write(job / "progress.json", dict(parts=n, ms=end, phase=phase, updated=stamp()))

    guard()
    head, native = read_session(r)
    update("transcribing", engine=A.ENGINE)
    with (job / "process.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise S.Delay("transcription_in_progress")
        parts = A.process(
            job,
            (DATA / r["path"]).parent / "audio",
            r,
            head,
            config["azure"],
            guard,
            progress,
            native,
        )
        guard()
        text = A.render(parts) + "\n"
        S.persist(trans, text, exclusive=True)
        title = (
            A.ENGINE
            + " · "
            + dt.datetime.fromtimestamp(instant(r["created"]))
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
        )
        update(
            "importing",
            sha256=S.digest(text.encode()),
            parts=len(parts),
            title=title,
            audio_offsets_ms=A.track_offsets(head, r["source"]),
            duration_ms=r["duration"],
        )
        guard()
        sid = M.register(job, r, parts, title)
        update("transcribed", mira_session_id=sid)
        write(
            job / "progress.json",
            dict(parts=len(parts), ms=r["duration"], phase="imported", updated=stamp()),
        )
        # Remove private intermediate text only after both permanent copies have receipts.
        for p in (job / "chunks").glob("*.json"):
            if re.fullmatch(r"\d{5}\.json", p.name) and not p.is_symlink():
                p.unlink(missing_ok=True)


def dispatch(r, config, now):
    cloud = use_azure(r, config)
    name = basename(r) + ("_Azure-GPT-Transcribe" if cloud else "")
    job = STATE / "jobs" / (key(r) + ("-azure" if cloud else ""))
    if job.is_symlink() or job.resolve() != job:
        raise S.Review("unsafe_job")
    job.mkdir(mode=0o700, exist_ok=True)
    status = job / "status.json"
    state = load(status, {"name": name, "status": "new"})
    if state["status"] in ("complete", "review"):
        return state["status"]
    if name != state["name"]:
        return "review"
    if state.get("retry", 0) > now:
        return "retry"
    trans = TRANSCRIPTS / (name + ".txt")
    out = OUTPUT / (name + ".md")

    def update(phase, **extra):
        if phase not in ("retry", "review"):
            state.pop("reason", None)
            state.pop("retry", None)
        state.update(status=phase, updated=stamp(), **extra)
        write(status, state)

    try:
        frozen = snapshot(r)
        if state.get("snapshot") != frozen:
            if (
                state.get("sha256")
                or trans.exists()
                or (cloud and state.get("snapshot") and (job / "chunks").exists())
            ):
                raise S.Review("source_changed_after_stt")
            update("settling", snapshot=frozen, first=now)
            return "settling"
        if now - state["first"] < SETTLE:
            return "settling"
        if (STATE / "paused").exists():
            return "paused"
        if cloud and state.get("mira_session_id") and not state.get("sha256"):
            raise S.Review("missing_transcript_receipt")
        if cloud and not state.get("mira_session_id"):
            azure_job(job, r, config, frozen, update, state, trans)
        elif not state.get("sha256"):
            update("transcribing")
            text, meta = transcribe(r)
            if frozen != snapshot(r):
                raise S.Delay("source_changed")
            S.persist(trans, text.strip() + "\n", exclusive=True)
            update("transcribed", sha256=S.digest(trans.read_bytes()), **meta)
        if (
            trans.is_symlink()
            or not trans.is_file()
            or S.digest(trans.read_bytes()) != state["sha256"]
        ):
            raise S.Review("transcript_changed")
        text = trans.read_text().strip()
        if not text:
            raise S.Delay("no_text")
        if cloud and load(STATE / "config.json") != config:
            raise S.Delay("scope_changed")
        if not any(x["sid"] == r["sid"] and x["rid"] == r["rid"] for x in candidates(config)):
            raise S.Delay("no_longer_final")
        if frozen != snapshot(r):
            raise S.Review("source_changed_before_send")
        if (STATE / "paused").exists():
            return "paused"
        if out.exists() and not (job / "final.answer").exists():
            raise S.Review("summary_exists")
        update("summarizing")
        result = S.summarize(job, text, state.get("title", name), str(out.relative_to(ROOT)))
        footer = (
            "\n\n---\n"
            + name[:10]
            + " · "
            + state["engine"]
            + " · [Transcript](../Transcripts/"
            + trans.name
            + ")\n"
        )
        if cloud:
            footer += (
                "\nOneMira title · "
                + state["title"]
                + "  \nTimestamps identify audio windows, not individual speakers.\n"
            )
        S.persist(out, result.rstrip() + footer, exclusive=True)
        update("complete", completed=stamp(), retry=0, reason="", summary=out.name)
        for p in job.glob("*.answer"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return "complete"
    except S.Review as exc:
        update("review", reason=str(exc))
        return "review"
    except Exception as exc:
        tries = state.get("attempts", 0) + 1
        reason = str(exc) if isinstance(exc, S.Delay) else type(exc).__name__
        update(
            "retry",
            reason=reason,
            attempts=tries,
            retry=time.time() + min(1800, 20 * 2 ** min(tries, 7)),
        )
        return "retry"


def run():
    cfg = load(STATE / "config.json")
    if not cfg:
        raise S.Review("not_configured")
    if (STATE / "paused").exists():
        return
    check_installation(cfg)
    # Under the singleton lock, only clean stale, private clip directories after a crash.
    for tmp in (STATE / "local-tmp").glob("whisper-*"):
        if not tmp.is_symlink() and tmp.is_dir() and tmp.stat().st_mtime < time.time() - 3600:
            shutil.rmtree(tmp)
    results = {}
    for r in candidates(cfg):
        phase = dispatch(r, cfg, time.time())
        results[phase] = results.get(phase, 0) + 1
    health = {"poll": "ok", "checked": stamp(), "new_recordings": results}
    write(STATE / "health.json", health)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["run", "status", "pause", "resume"], nargs="?", default="run"
    )
    action = parser.parse_args().action
    if not (STATE / "config.json").is_file():
        raise SystemExit("not_configured")
    if action == "status":
        cfg = load(STATE / "config.json")
        print(
            json.dumps(
                dict(
                    start=cfg["installed"],
                    excluded=len(cfg["ignore"]),
                    paused=(STATE / "paused").exists(),
                    thread=cfg["thread"],
                    stt=cfg.get("azure", {}).get("mode", "local"),
                    health=load(STATE / "health.json"),
                ),
                ensure_ascii=False,
            )
        )
        for f in sorted((STATE / "jobs").glob("*/status.json")):
            r = load(f)
            print(
                f.parent.name,
                r["name"],
                r["status"],
                r.get("reason", ""),
                r.get("engine", ""),
                r.get("updated", ""),
            )
        return
    if action == "pause":
        (STATE / "paused").touch(mode=0o600)
        return
    if action == "resume":
        (STATE / "paused").unlink(missing_ok=True)
    with (STATE / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            run()
        except Exception as e:
            write(
                STATE / "health.json",
                dict(
                    poll="unavailable",
                    checked=stamp(),
                    reason=str(e) if isinstance(e, S.Review) else type(e).__name__,
                ),
            )
            raise SystemExit(1)


if __name__ == "__main__":
    main()
