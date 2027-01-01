"""Build synthetic audio for the optional offline Whisper test on macOS."""

import subprocess
import tempfile
import wave
from pathlib import Path


def make(path, tmp):
    """Write a bilingual PCM fixture to the caller's temporary test directory."""
    samples = [
        (
            "Yuna",
            "자동 요약 연결 테스트입니다. 일정은 다음 주 수요일로 결정했습니다. 담당자는 아직 정하지 않았습니다. 회의록에 결정 사항과 확인할 점을 구분하는 연습입니다.",
        ),
        (
            "Samantha",
            "This is a sample recording for the automatic summary test. "
            "We agreed to meet on Wednesday next week. The time of the meeting is "
            "still open. There is no assigned owner yet.",
        ),
    ]
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        for index, (voice, sentence) in enumerate(samples):
            with tempfile.TemporaryDirectory(dir=tmp) as folder:
                part = str(Path(folder) / "sample.wav")
                subprocess.run(
                    [
                        "/usr/bin/say",
                        "-v",
                        voice,
                        "-r",
                        "145",
                        "--file-format=WAVE",
                        "--data-format=LEI16@16000",
                        "-o",
                        part,
                        sentence,
                    ],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
                with wave.open(part, "rb") as source:
                    output.writeframes(source.readframes(source.getnframes()))
            if index == 0:
                output.writeframes(bytes(48000))  # 1.5 seconds of silence
