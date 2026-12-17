"""Optional local-only speech recognition adapters.

This module is deliberately not imported by the package or CLI entry points.
The optional faster-whisper dependency is imported only inside transcription.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path

from . import safety

VOICE_BACKENDS = ("auto", "faster-whisper", "whisper-cpp", "off")
MAX_WAV_BYTES = 25 * 1024 * 1024

# Audio-capture libraries checked by `audio_capture_status`, in preference
# order. None are imported here; only `importlib.util.find_spec` probes them.
_AUDIO_CAPTURE_LIBS = ("sounddevice", "pyaudio", "soundcard")


@dataclass(frozen=True)
class VoiceStatus:
    available: bool
    backend: str
    model: str
    detail: str
    install_hint: str


@dataclass(frozen=True)
class TranscriptionResult:
    ok: bool
    text: str
    backend: str
    language: str = ""
    duration_s: float = 0.0
    error: str = ""


def _whisper_cpp_bin(cfg=None) -> str:
    configured = str(getattr(cfg, "whisper_cpp_bin", "") or "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        return ""
    return shutil.which("whisper-cli") or ""


def _audio_capture_backend() -> str:
    """The first importable audio-capture library, or '' when none is present."""
    for lib in _AUDIO_CAPTURE_LIBS:
        if importlib.util.find_spec(lib) is not None:
            return lib
    return ""


def audio_capture_status() -> tuple[bool, str]:
    """``(available, detail)`` for OS microphone capture (WP-8109).

    Voice dictation needs a capture wheel on top of the transcription backend:
    WASAPI on Windows, CoreAudio on macOS (where macOS TCC may block the mic
    until the terminal is granted Microphone access), and PipeWire/PulseAudio
    on Linux. The detail names the exact per-OS requirement so a missing mic
    is never a silent failure.
    """
    backend = _audio_capture_backend()
    if sys.platform == "win32":
        transport = "WASAPI"
        hint = ("WASAPI capture needs a PortAudio wheel; "
                "`pip install sounddevice` (or pyaudio)")
    elif sys.platform == "darwin":
        transport = "CoreAudio"
        hint = ("CoreAudio capture; grant Microphone access to your terminal "
                "in System Settings > Privacy & Security > Microphone (TCC)")
    else:
        transport = "PipeWire/PulseAudio"
        hint = ("PipeWire/PulseAudio capture via sounddevice (PortAudio); "
                "ensure pipewire-pulse or pulseaudio is running")
    if backend:
        return True, f"capture via {backend} on {transport}; {hint}"
    return False, f"no audio-capture library installed ({transport}); {hint}"


def _hf_hub_cache_root() -> Path:
    """Resolve the single local Hugging Face hub cache root (pure stdlib)."""
    hub_cache = str(os.environ.get("HF_HUB_CACHE", "") or "").strip()
    if hub_cache:
        return Path(hub_cache).expanduser()
    hf_home = str(os.environ.get("HF_HOME", "") or "").strip()
    if hf_home:
        return Path(hf_home).expanduser() / "hub"
    xdg_cache = str(os.environ.get("XDG_CACHE_HOME", "") or "").strip()
    if xdg_cache:
        return Path(xdg_cache).expanduser() / "huggingface" / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _faster_whisper_model_cached(model: str) -> bool:
    """True when ``model`` is a local model directory or a cached HF snapshot.

    Pure stdlib and offline: no ML imports and no network calls. A local
    directory (``voice_model`` pointing at a CTranslate2 model) is accepted as
    is; a hub model name must resolve to a snapshot containing ``model.bin``.
    """
    name = str(model or "").strip()
    if not name:
        return False
    try:
        if Path(name).expanduser().is_dir():
            return True
    except OSError:
        pass
    repo_names = {
        f"models--Systran--faster-whisper-{name}",
        f"models--mobiuslabsgmbh--faster-whisper-{name}",
    }
    if "/" in name:
        repo_names.add("models--" + name.replace("/", "--"))
    if name.startswith("faster-whisper-"):
        suffix = name[len("faster-whisper-"):]
        repo_names.add(f"models--Systran--faster-whisper-{suffix}")
    try:
        hub = _hf_hub_cache_root()
        for repo_name in repo_names:
            repo_dir = hub / repo_name
            if not repo_dir.is_dir():
                continue
            if (repo_dir / "model.bin").is_file():
                return True
            snapshots = repo_dir / "snapshots"
            if snapshots.is_dir():
                for snapshot in snapshots.iterdir():
                    if (snapshot / "model.bin").is_file():
                        return True
    except OSError:
        return False
    return False


def voice_status(cfg=None) -> VoiceStatus:
    """Check local adapter availability without importing ML packages."""
    selected = str(getattr(cfg, "voice_backend", "auto") or "auto")
    model = str(getattr(cfg, "voice_model", "base") or "base")
    if selected == "off":
        return VoiceStatus(False, "none", model, "Voice dictation is disabled.",
                           "")
    cpp = _whisper_cpp_bin(cfg)
    has_fw = importlib.util.find_spec("faster_whisper") is not None
    backend = selected
    if selected == "auto":
        backend = "faster-whisper" if has_fw else "whisper-cpp" if cpp else "none"
    if backend == "faster-whisper" and has_fw \
            and not _faster_whisper_model_cached(model):
        return VoiceStatus(
            False, "faster-whisper", model,
            f"faster-whisper is installed, but the local model snapshot "
            f"'{model}' is not cached for offline use.",
            f"Pre-cache '{model}' once while online or point voice_model at a "
            f"local CTranslate2 model directory.")
    available = (backend == "faster-whisper" and has_fw) or (
        backend == "whisper-cpp" and bool(cpp))
    detail = (f"Using local {backend} backend." if available else
              f"Local backend {backend!r} is unavailable.")
    hint = "" if available else "Install with: pip install 'pedacito[voice]'"
    return VoiceStatus(available, backend if available else "none", model,
                       detail, hint)


def transcribe_wav(wav_path: Path, cfg=None, *, language: str | None = None,
                   timeout_s: float = 60.0) -> TranscriptionResult:
    """Transcribe a bounded WAV file entirely on-device."""
    path = Path(wav_path)
    try:
        if not path.is_file() or path.stat().st_size > MAX_WAV_BYTES:
            raise ValueError("WAV file is missing or exceeds the 25 MB limit")
        with path.open("rb") as fh:
            header = fh.read(12)
        if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            raise ValueError("audio must be a valid WAV file")
        with wave.open(str(path), "rb") as wav:
            duration = wav.getnframes() / float(wav.getframerate() or 1)
        status = voice_status(cfg)
        if not status.available:
            return TranscriptionResult(False, "", "none", duration_s=duration,
                                       error=status.detail)
        if status.backend == "faster-whisper":
            from faster_whisper import WhisperModel
            model = WhisperModel(status.model, local_files_only=True)
            segments, info = model.transcribe(
                str(path), language=language, beam_size=5)
            text = " ".join(str(segment.text).strip() for segment in segments).strip()
            return TranscriptionResult(
                True, safety.redact(text), "faster-whisper",
                str(getattr(info, "language", "") or ""), duration)
        binary = _whisper_cpp_bin(cfg)
        model_path = str(getattr(cfg, "voice_model", "base") or "base")
        argv = [binary, "-m", model_path, "-f", str(path),
                "--no-timestamps"]
        done = subprocess.run(
            argv, shell=False, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            env=safety.child_env(cfg), timeout=max(0.1, float(timeout_s)),
            stdin=subprocess.DEVNULL, check=False)
        output = (done.stdout or "").strip()
        if done.returncode:
            error = safety.redact((done.stderr or output or
                                   f"whisper-cli exited {done.returncode}").strip())
            return TranscriptionResult(False, "", "whisper-cpp",
                                       duration_s=duration, error=error)
        return TranscriptionResult(True, safety.redact(output), "whisper-cpp",
                                   duration_s=duration)
    except (OSError, ValueError, wave.Error, subprocess.SubprocessError) as exc:
        return TranscriptionResult(False, "", "none", error=safety.redact(str(exc)))


__all__ = ["VOICE_BACKENDS", "VoiceStatus", "TranscriptionResult",
           "voice_status", "transcribe_wav", "audio_capture_status"]
