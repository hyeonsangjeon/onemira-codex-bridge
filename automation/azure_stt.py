"""Post-process C1 audio in memory. Never store cloud credentials in job state."""

import audioop
import contextlib
import http.client
import io
import json
import re
import subprocess
import time
import uuid
import wave

import summary as S
from settings import AZ, AZURE_DEPLOYMENT, AZURE_HOST

HOST = AZURE_HOST
MODEL = AZURE_DEPLOYMENT
ENDPOINT = f"/openai/deployments/{MODEL}/audio/transcriptions?api-version=2025-04-01-preview"
RATE = 16000
STEP = 32  # 16 kHz signed PCM16 mono bytes per ms
ENGINE = "Azure GPT Transcribe"


def login(cfg):
    cmd = [
        str(AZ),
        "account",
        "get-access-token",
        "--resource",
        "https://cognitiveservices.azure.com/",
        "--subscription",
        cfg["subscription"],
        "--query",
        "{token:accessToken,tenant:tenant,sub:subscription}",
        "-o",
        "json",
        "--only-show-errors",
    ]
    try:
        obj = json.loads(subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=45))
    except (OSError, subprocess.SubprocessError, ValueError):
        raise S.Delay("azure_login_required") from None
    if (
        obj.get("tenant") != cfg["tenant"]
        or obj.get("sub") != cfg["subscription"]
        or not obj.get("token")
    ):
        raise S.Review("azure_identity_mismatch")
    return obj["token"]


def track_offsets(head, source):
    expected = ["ble", "system"] if source == "ble_system" else ["ble"]
    meta = head.partition("\ntracks:\n")[2]
    lines = re.split(r"\n(?=[a-zA-Z_][\w-]*:)", meta, 1)[0]
    entries = re.findall(
        r'(?m)^\s*- audio_path: [\'"]?audio/([\w.-]+)[\'"]?[ \t]*\n\s+started_at_ms: (\d+)', lines
    )
    if sorted(k for k, n in entries) != sorted(k + ".wav" for k in expected):
        raise S.Review("unsupported_track_layout")
    return {k[:-4]: int(n) for k, n in entries}


def declared_lengths(head):
    meta = head.partition("\ntracks:\n")[2]
    lines = re.split(r"\n(?=[a-zA-Z_][\w-]*:)", meta, 1)[0]
    return {
        k: int(n)
        for k, n in re.findall(
            r"(?m)^[ \t]*- audio_path: ['\"]?audio/(ble|system)\.wav['\"]?[ \t]*\n[ \t]+started_at_ms: \d+[ \t]*\n[ \t]+duration_ms: (\d+)",
            lines,
        )
    }


def open_tracks(stack, folder, offsets, duration, lengths=None):
    tracks = []
    for kind, delay in offsets.items():
        path = folder / (kind + ".wav")
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise S.Review("unsafe_or_missing_audio")
        f = stack.enter_context(wave.open(str(path), "rb"))
        if (f.getframerate(), f.getsampwidth(), f.getnchannels(), f.getcomptype()) != (
            RATE,
            2,
            1,
            "NONE",
        ):
            raise S.Review("unsupported_audio_format")
        length = round(f.getnframes() / 16)
        if length <= 0 or (lengths and kind in lengths and abs(lengths[kind] - length) > 100):
            raise S.Review("track_metadata_mismatch")
        end = delay + length
        if (
            delay >= duration
            or end > duration + 3000
            or (kind == "ble" and abs(end - duration) > 3500)
        ):
            raise S.Review("unexpected_track_duration")
        tracks.append((f, delay))
    return tracks


def mix(tracks, start, end):
    length = STEP * (end - start)
    result = None
    for f, delay in tracks:
        offset = max(0, start - delay) * 16
        pad = min(length, max(0, delay - start) * STEP)
        raw = b""
        if offset < f.getnframes() and pad < length:
            f.setpos(offset)
            expected = min((length - pad) // 2, f.getnframes() - offset)
            raw = f.readframes(expected)
            if len(raw) != expected * 2:
                raise S.Review("incomplete_audio")
        raw = (bytes(pad) + raw).ljust(length, b"\x00")
        if result is None:
            result = raw
        else:
            # Equal headroom for both speakers. Keep single-track portions at full level.
            if audioop.max(raw, 2) > 0:
                if audioop.max(result, 2) > 0:
                    result = audioop.add(audioop.mul(result, 2, 0.5), audioop.mul(raw, 2, 0.5), 2)
                else:
                    result = raw
    return result


def slices(tracks, total):
    start = 0
    while start < total:
        end = min(total, start + 220000)
        data = mix(tracks, start, end)
        if end < total:
            # Cut at a quiet interval, without ever dropping or duplicating time.
            hi = min(end - start - 250, total - start - 12000)

            def score(ms):
                x = ms * STEP
                return (
                    audioop.rms(data[x - 200 * STEP : x + 200 * STEP], 2)
                    + audioop.rms(data[x - 50 * STEP : x + 50 * STEP], 2),
                    -ms,
                )

            cut = min(range(hi - 18000, hi + 1, 50), key=score)
            end = start + cut
            data = data[: cut * STEP]
        yield start, end, data
        start = end


def wav(pcm):
    b = io.BytesIO()
    with wave.open(b, "wb") as f:
        f.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        f.writeframes(pcm)
    return b.getvalue()


def validate_endpoint(host, deployment):
    """Allow one Azure OpenAI resource label and a single deployment path component."""
    if not isinstance(host, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]{0,61}[a-z0-9]\.openai\.azure\.com", host
    ):
        raise S.Review("invalid_azure_host")
    if not isinstance(deployment, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", deployment
    ):
        raise S.Review("invalid_azure_deployment")


def request(token, data, hint=None):
    validate_endpoint(HOST, MODEL)
    boundary = "----" + uuid.uuid4().hex
    body = (
        (
            "--"
            + boundary
            + '\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
            + MODEL
            + "\r\n--"
            + boundary
            + '\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
        + data
        + ("\r\n--" + boundary + "--\r\n").encode()
    )
    if hint in ("ko", "en"):
        body = (
            "--"
            + boundary
            + '\r\nContent-Disposition: form-data; name="language"\r\n\r\n'
            + hint
            + "\r\n"
        ).encode() + body
    conn = http.client.HTTPSConnection(HOST, timeout=180)
    try:
        conn.request(
            "POST",
            ENDPOINT,
            body,
            {
                "Content-Type": "multipart/form-data; boundary=" + boundary,
                "Authorization": "Bearer " + token,
            },
        )
        resp = conn.getresponse()
        code = resp.status
        # http.client never follows redirects. Do not forward audio or bearer tokens.
        if 300 <= code < 400:
            raise S.Review("azure_redirect_refused")
        delay = resp.getheader("Retry-After", "")
        blob = resp.read(4 * 1024 * 1024)
    except (OSError, http.client.HTTPException):
        raise S.Delay("azure_network") from None
    finally:
        conn.close()
    if code == 429:
        return None, min(180, max(12, int(delay) if delay.isdecimal() else 45))
    if code in (401, 403):
        raise S.Delay("azure_auth_" + str(code))
    if code in (408, 409) or code >= 500:
        raise S.Delay("azure_http_" + str(code))
    if code != 200:
        raise S.Review("azure_http_" + str(code))
    try:
        o = json.loads(blob)
        if not isinstance(o.get("text"), str):
            raise ValueError()
        return o["text"].strip(), 0
    except (AttributeError, ValueError):
        raise S.Review("azure_bad_response") from None


def languages(native, start, end):
    # Only a language code is derived from the local text for the audio request. Keep mixed-language passages on automatic detection.
    rows = []
    for h, m, s, body in re.findall(
        r"(?m)^\[(\d+):(\d\d):(\d\d)[^\]]*\]\s*(?:<[^>\n]*>[ \t]*)?([^\n]+)", native
    ):
        if start <= (3600 * int(h) + 60 * int(m) + int(s)) * 1000 < end:
            rows.append(body)
    text = " ".join(rows)
    ko = len(re.findall(r"[\uac00-\ud7a3]", text))
    en = len(re.findall("[A-Za-z]", text))
    n = sum(c.isalpha() for c in text)
    hint = None
    if ko >= 40 and ko >= 0.9 * n and not re.search("[a-zA-Z ,.-]{32,}", text):
        hint = "ko"
    if en >= 80 and en >= 0.96 * n and not re.search(r"[\uac00-\ud7a3 ]{14,}", text):
        hint = "en"
    return hint, n


def process(job, folder, r, head, cfg, guard, progress, native=""):
    offsets = track_offsets(head, r["source"])
    chunks = job / "chunks"
    if chunks.is_symlink() or chunks.resolve() != chunks:
        raise S.Review("bad_cache_path")
    chunks.mkdir(mode=0o700, exist_ok=True)
    parts = []
    token = None
    last_login = 0
    last_call = -1000
    with contextlib.ExitStack() as stack:
        tracks = open_tracks(stack, folder, offsets, r["duration"], declared_lengths(head))
        for i, (start, end, pcm) in enumerate(slices(tracks, r["duration"])):
            guard()
            dest = chunks / ("%05d.json" % i)
            expect = dict(
                start_ms=start, end_ms=end, sha256=S.digest(pcm), engine=MODEL, sid=r["sid"]
            )
            hint, native_letters = languages(native, start, end)
            if dest.is_symlink():
                raise S.Review("cache_symlink")
            part = None
            if dest.exists():
                part = json.loads(dest.read_text())
                if any(part.get(k) != v for k, v in expect.items()) or part.get(
                    "text_sha"
                ) != S.digest(part["text"].encode()):
                    raise S.Review("cached_audio_mismatch")
            if part is None:
                silent = audioop.max(pcm, 2) < 8
                text = ""
                if not silent:
                    for attempt in range(5):
                        wait = max(0, 13 - (time.monotonic() - last_call))
                        if wait:
                            time.sleep(wait)
                        if token is None or time.monotonic() - last_login > 1200:
                            token = login(cfg)
                            last_login = time.monotonic()
                        guard()
                        last_call = time.monotonic()
                        # Persist uncertainty before POST. Never replay a timed-out upload indefinitely.
                        mark = chunks / ("%05d.attempts" % i)
                        attempts = int(mark.read_text()) if mark.exists() else 0
                        if attempts >= 3:
                            raise S.Review("azure_repeated_uncertain_upload")
                        S.persist(mark, str(attempts + 1))
                        try:
                            text, wait = request(token, wav(pcm), hint)
                        except S.Delay as e:
                            if str(e).startswith("azure_auth_"):
                                S.persist(mark, str(attempts))
                            raise
                        if text is None:
                            S.persist(mark, str(attempts))
                        if text is not None:
                            break
                        progress(i, start, "throttled")
                        time.sleep(wait)
                    else:
                        raise S.Delay("azure_429")
                part = dict(
                    expect, text=text, text_sha=S.digest(text.encode()), silent=silent, hint=hint
                )
                S.persist(dest, json.dumps(part, ensure_ascii=False), exclusive=True)
                (chunks / ("%05d.attempts" % i)).unlink(missing_ok=True)
            if not part["text"] and native_letters > 0:
                raise S.Review("unexpected_empty_azure_clip_" + str(i))
            parts.append(part)
            progress(i + 1, end, "transcribing")
    if not parts or not any(p["text"] for p in parts):
        raise S.Review("empty_azure_transcript")
    guard()
    return parts


def render(parts):
    def ts(ms):
        x = ms // 1000
        return "%02d:%02d:%02d" % (x // 3600, x // 60 % 60, x % 60)

    return "\n\n".join(
        "[%s - %s] %s" % (ts(p["start_ms"]), ts(p["end_ms"]), p["text"]) for p in parts if p["text"]
    )
