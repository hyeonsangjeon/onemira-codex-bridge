"""Local ASR on C1 microphone audio. Uses the bundled Turbo Q8 model and whisper.cpp."""

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from array import array
from pathlib import Path

from settings import WHISPER_CLI, WHISPER_MODEL

try:
    from audioop import rms
except ImportError:  # audioop was removed in Python 3.13

    def rms(data, width):
        return math.isqrt(sum(n * n for n in memoryview(data).cast("h")) // (len(data) // width))


RATE = 16000
WINDOW = RATE // 10
CLI = WHISPER_CLI
MODEL = WHISPER_MODEL


class TranscriptionError(RuntimeError):
    """Only short, non-sensitive codes are exposed to the caller."""


def _chunks(src):
    """RMS at 100 ms intervals. Store one small integer per window, no full-file PCM."""
    if (src.getnchannels(), src.getsampwidth(), src.getframerate(), src.getcomptype()) != (
        1,
        2,
        RATE,
        "NONE",
    ):
        raise TranscriptionError("expected_pcm16_mono_16k")
    length = src.getnframes()
    levels = array("H")
    for pos in range(0, length, WINDOW):
        data = src.readframes(WINDOW)
        if len(data) != min(WINDOW, length - pos) * 2:
            raise TranscriptionError("incomplete_wave")
        levels.append(rms(data, 2))
    if not levels or max(levels) < 48:
        raise TranscriptionError("silent_audio")

    # Reproduce the C1 benchmark's 900 ms pauses and 10 s minimum edge distances.
    # For uninterrupted speech cap a clip near 90 s, preferring a local low point.
    boundaries = [0]

    def fill_to(stop):
        while stop - boundaries[-1] > 90 * RATE:
            start = boundaries[-1] // WINDOW
            cut = min(range(start + 700, start + 900), key=levels.__getitem__)
            boundaries.append(cut * WINDOW)

    start = None
    for i in range(length // WINDOW + 1):
        if i < length // WINDOW and levels[i] < 350:
            if start is None:
                start = i
            continue
        if start is not None and i - start >= 9:
            mid = (start + i) * WINDOW // 2
            if min(mid - boundaries[-1], length - mid) >= 10 * RATE:
                fill_to(mid)
                boundaries.append(mid)
        start = None
    fill_to(length)
    boundaries.append(length)
    for left, right in zip(boundaries, boundaries[1:]):
        if max(levels[left // WINDOW : (right + WINDOW - 1) // WINDOW], default=0) >= 48:
            yield left, right


def _clock(ms):
    seconds, ms = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{ms:03d}"


def _decode(src, spans, folder, lines, languages):
    files = []
    for n, (a, b) in enumerate(spans):
        path = folder / f"clip-{n}.wav"
        src.setpos(a)
        data = src.readframes(b - a)
        if len(data) != 2 * (b - a):
            raise TranscriptionError("incomplete_wave")
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            wav.writeframes(data)
        files.append(str(path))

    sandbox = shutil.which("sandbox-exec", path=os.defpath)
    if not sandbox:
        raise TranscriptionError("sandbox_unavailable")
    args = [
        sandbox,
        "-p",
        "(version 1)(allow default)(deny network*)",
        str(CLI),
        "-m",
        str(MODEL),
        "-t",
        "6",
        "-l",
        "auto",
        "-oj",
        *files,
    ]
    seconds = sum(b - a for a, b in spans) / RATE
    env = {
        "HOME": str(Path.home()),
        "PATH": os.defpath,
        "TMPDIR": str(folder),
        "LANG": "en_US.UTF-8",
        "OMP_NUM_THREADS": "6",
    }
    proc = subprocess.run(
        args,
        cwd=folder,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=120 + seconds,
    )
    if proc.returncode:
        raise TranscriptionError("whisper_failed")
    for path, (a, b) in zip(files, spans):
        report = json.loads(Path(path + ".json").read_text(encoding="utf-8"))
        lang = report["result"]["language"]
        languages.append(lang if re.fullmatch("[a-z]{2,3}", lang) else "und")
        count_before = len(lines)
        for item in report["transcription"]:
            text = " ".join(item["text"].split())
            if not text:
                continue
            start = max(0, int(item["offsets"]["from"]))
            stop = min((b - a) * 1000 // RATE, int(item["offsets"]["to"]))
            if stop <= start:
                continue
            offset = a * 1000 // RATE
            lines.append(f"[{_clock(offset + start)} --> {_clock(offset + stop)}] {text}")
        if len(lines) == count_before:
            raise TranscriptionError("no_text_in_clip")
    return b"metal" in proc.stderr.lower() and b"whisper_backend_init_gpu: found GPU" in proc.stderr


def transcribe(audio: Path, temp_root: Path) -> tuple[str, dict]:
    """Return plain timed transcript and non-content metrics. No source writes or uploads."""
    started = time.monotonic()
    if not MODEL.is_file() or not CLI.is_file():
        raise TranscriptionError("whisper_unavailable")
    lines, languages = [], []
    metal = True
    try:
        root = Path(temp_root).resolve()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if Path(audio).is_symlink() or not Path(audio).is_file():
            raise TranscriptionError("bad_audio_path")
        with wave.open(str(audio), "rb") as src:
            duration_ms = src.getnframes() * 1000 // RATE
            spans = list(_chunks(src))
            while spans:
                # One model load per batch. Bound temporary PCM to ~18 MiB.
                count = 1
                while count < min(24, len(spans)) and spans[count][1] - spans[0][0] <= RATE * 540:
                    count += 1
                with tempfile.TemporaryDirectory(dir=root, prefix="whisper-") as tmp:
                    metal &= _decode(src, spans[:count], Path(tmp), lines, languages)
                del spans[:count]
    except TranscriptionError:
        raise
    except subprocess.TimeoutExpired:
        raise TranscriptionError("whisper_timeout") from None
    except (OSError, TypeError, KeyError, ValueError, EOFError, wave.Error, AttributeError):
        raise TranscriptionError("invalid_wave_or_result") from None
    if not lines:
        raise TranscriptionError("empty_transcript")
    return "\n".join(lines), {
        "duration_ms": duration_ms,
        "clips": len(languages),
        "languages": languages,
        "segments": len(lines),
        "metal": metal,
        "seconds": round(time.monotonic() - started, 3),
    }
