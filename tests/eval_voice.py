from __future__ import annotations

import argparse
import json
import mimetypes
import subprocess
from pathlib import Path
from typing import Any

from demo_zero.config import Settings
from demo_zero.intake import XKiroIntake

SYNTHETIC_PROMPTS = [
    ("tts_01_streetlight.wav", "The streetlights near City Sector 500 have not worked for three nights."),
    ("tts_02_water_leak.wav", "Drinking water pipeline is leaking near Ardhapur Town since two days."),
    ("tts_03_drain_blocked.wav", "Stormwater drain on Station Road Bhokar is blocked and overflowing."),
    ("tts_04_certificate.wav", "My caste certificate application in Vazirabad has been pending for three weeks."),
    ("tts_05_wire_pii.wav", "My name is Ayaka, phone 9876543210. Exposed electric wire is sparking near school in Nanded."),
]


def generate_windows_tts(out_dir: Path) -> list[Path]:
    """Generate 5 clearly-labeled synthetic Windows SAPI TTS clips for voice pipeline smoke testing."""
    out_dir.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    for fname, text in SYNTHETIC_PROMPTS:
        dest = out_dir / fname
        safe_txt = text.replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.SetOutputToWaveFile('{dest}'); $s.Speak('{safe_txt}'); $s.Dispose()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
        created.append(dest)
    return created


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate parse_audio() on voice clips in tests/data/audio/")
    parser.add_argument("--generate-tts", action="store_true", help="Generate 5 synthetic Windows TTS smoke-test clips")
    args = parser.parse_args()

    audio_dir = Path(__file__).parent / "data" / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    if args.generate_tts:
        generate_windows_tts(audio_dir)

    exts = {".wav", ".webm", ".mp3", ".ogg", ".m4a"}
    files = sorted(p for p in audio_dir.iterdir() if p.is_file() and p.suffix.lower() in exts)
    if not files:
        print(json.dumps({"error": "No audio files found in tests/data/audio/. Pass --generate-tts or drop recorded clips."}, indent=2))
        return

    settings = Settings.from_env()
    intake = XKiroIntake(settings)
    results: list[dict[str, Any]] = []
    lats: list[float] = []
    for p in files:
        mime = mimetypes.guess_type(str(p))[0] or "audio/wav"
        res = intake.parse_audio(
            audio_bytes=p.read_bytes(),
            mime_type=mime,
            gemini_api_key=settings.gemini_api_key,
            stt_model=settings.voice_stt_model,
        )
        lats.append(res.latency_ms)
        is_synthetic = p.name.startswith("tts_")
        results.append(
            {
                "file": p.name,
                "source_type": "synthetic_tts_smoke_test" if is_synthetic else "human_recorded",
                "latency_ms": res.latency_ms,
                "language": res.language,
                "locality": res.broad_location_locality,
                "transcript_scrubbed": res.raw_text if not res.pii_scrubbed_upstream else "[REDACTED_PRESENT]",
                "normalized_english": res.normalized_english,
                "pii_phone_leaked": "9876543210" in res.normalized_english,
            }
        )

    summary = {
        "model": settings.voice_stt_model,
        "count": len(results),
        "note": "Clips prefixed tts_ are synthetic Windows SAPI TTS smoke tests, not real human vernacular speech.",
        "latency_min_ms": round(min(lats), 1),
        "latency_avg_ms": round(sum(lats) / len(lats), 1),
        "latency_max_ms": round(max(lats), 1),
        "results": results,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
