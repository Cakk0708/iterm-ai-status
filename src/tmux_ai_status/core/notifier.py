"""Plugin-managed async audio & TTS notifier for tmux-ai-status.

Design goals:
- Replaces noisy raw terminal BEL ("嘟") with intentional, state-aware audio or
  Chinese/English TTS announcements (e.g. "<session> 的 <window> 任务已完成").
- Dedicated local config file: ``~/.config/tmux-ai-status/notifier.json`` (mode 0600).
- Zero third-party dependencies:
  - ``tts_provider="say"``: macOS native ``say``
  - ``tts_provider="volc"``: Volcengine Doubao Seed-TTS 3.0 HTTP Streaming
    (``POST /api/v3/text-to-speech/{voice_id}/streaming``) + ``afplay`` + local MP3 cache
  - ``mode="custom"``: extensible stdin JSON hook for arbitrary TTS scripts
- Strictly non-blocking on the AI hook hot path: spawns a detached worker passing
  metadata via a self-deleting 0600 temp file (never on argv/ps).
- Serializes overlapping announcements via a per-user ``flock`` audio queue lock
  and applies per-pane cooldown deduplication.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from tmux_ai_status.core.config import (
    load_config_file,
    load_effective_env,
    load_unified_section,
)
from tmux_ai_status.models import (
    STATE_DONE,
    STATE_ERROR,
    STATE_WAITING,
    VALID_STATES,
)
from tmux_ai_status.tmux.status_line import GENERIC_WINDOW_NAMES

DEFAULT_NOTIFIER_CONFIG_PATH = Path.home() / ".config" / "tmux-ai-status" / "notifier.json"
DEFAULT_TTS_CACHE_DIR = Path.home() / ".cache" / "tmux-ai-status" / "tts"
DEFAULT_TONE_CACHE_DIR = Path.home() / ".cache" / "tmux-ai-status" / "tones"
MAX_TTS_CACHE_FILES = 64

VALID_MODES = ("silent", "tone", "sound", "tts", "tone+tts", "sound+tts", "custom")
VALID_OVERRIDE_MODES = ("inherit", "off", *VALID_MODES)
VALID_TTS_PROVIDERS = ("say", "volc")
DEFAULT_NOTIFY_STATES: Tuple[str, ...] = (STATE_DONE, STATE_WAITING, STATE_ERROR)
DEFAULT_VOICE = "Tingting"
DEFAULT_RATE = 210
DEFAULT_VOLUME = 0.6
DEFAULT_COOLDOWN_SECONDS = 3.0
SYSTEM_SOUNDS_DIR = Path("/System/Library/Sounds")

# Built-in lightweight synthesized tone presets: sequence of (frequency_hz, duration_ms).
# frequency_hz == 0 represents a short silent gap between notes.
TONE_PRESETS: Dict[str, Tuple[Tuple[float, int], ...]] = {
    "rise": ((880.0, 55), (0.0, 25), (1174.66, 80)),
    "double": ((659.25, 50), (0.0, 45), (659.25, 50)),
    "fall": ((523.25, 70), (0.0, 30), (349.23, 110)),
    "single": ((783.99, 65),),
    "soft": ((587.33, 60),),
    "crisp": ((1046.5, 45), (0.0, 20), (1318.51, 65)),
    "triple": ((783.99, 40), (0.0, 25), (987.77, 40), (0.0, 25), (1174.66, 70)),
}

TONE_PRESET_DESCRIPTIONS: Dict[str, str] = {
    "rise": "上扬双短音 (880Hz→1175Hz，轻快完成提示)",
    "double": "温和双轻音 (659Hz×2，等待确认提醒)",
    "fall": "低沉下行音 (523Hz→349Hz，异常出错提醒)",
    "single": "清脆单嘀音 (784Hz)",
    "soft": "柔和低频单嘀音 (587Hz)",
    "crisp": "高频清亮双音 (1047Hz→1319Hz)",
    "triple": "轻快三连音 (784Hz→988Hz→1175Hz)",
}

DEFAULT_TONES: Dict[str, str] = {
    STATE_DONE: "rise",
    STATE_WAITING: "double",
    STATE_ERROR: "fall",
}

DEFAULT_VOLC_BASE_URL = "https://voice.cn-beijing.volces.com"
DEFAULT_VOLC_MODEL_ID = "doubao-seed-tts-3.0"
DEFAULT_VOLC_TIMEOUT_SECONDS = 12.0

DEFAULT_SOUNDS: Dict[str, str] = {
    STATE_DONE: "Glass",
    STATE_WAITING: "Ping",
    STATE_ERROR: "Basso",
}

DEFAULT_STATE_LABELS: Dict[str, str] = {
    STATE_DONE: "已完成",
    STATE_WAITING: "等待确认",
    STATE_ERROR: "执行出错",
}

DEFAULT_TEMPLATES: Dict[str, str] = {
    STATE_DONE: "{session} 的 {window} 任务已完成",
    STATE_WAITING: "{session} 的 {window} 等待确认",
    STATE_ERROR: "{session} 的 {window} 执行出错",
}

DEFAULT_GENERIC_TEMPLATES: Dict[str, str] = {
    STATE_DONE: "{session} 的 {provider} 任务已完成",
    STATE_WAITING: "{session} 的 {provider} 等待确认",
    STATE_ERROR: "{session} 的 {provider} 执行出错",
}

DEFAULT_VOLC_INSTRUCTIONS: Dict[str, str] = {
    STATE_DONE: "轻松自然地简短提醒",
    STATE_WAITING: "礼貌清晰地提醒确认",
    STATE_ERROR: "冷静清晰地提示异常",
}

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SAFE_SOUND_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


@dataclass(frozen=True)
class VolcTTSConfig:
    """Volcengine Doubao Seed-TTS 3.0 HTTP Streaming configuration."""

    api_key: str = ""
    api_key_env: str = "VOLC_TTS_API_KEY"
    voice_id: str = ""
    voice_id_env: str = "VOLC_TTS_VOICE_ID"
    model_id: str = DEFAULT_VOLC_MODEL_ID
    base_url: str = DEFAULT_VOLC_BASE_URL
    speed: float = 1.0
    volume: float = 1.0
    pitch: int = 0
    timeout_seconds: float = DEFAULT_VOLC_TIMEOUT_SECONDS
    fallback_to_say: bool = True
    instructions: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_VOLC_INSTRUCTIONS))

    @property
    def is_ready(self) -> bool:
        return bool(self.api_key and self.voice_id and self.base_url and self.model_id)

    def build_url(self) -> str:
        encoded = urllib.parse.quote(self.voice_id, safe="")
        return f"{self.base_url.rstrip('/')}/api/v3/text-to-speech/{encoded}/streaming"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "api_key": self.api_key,
            "api_key_env": self.api_key_env,
            "voice_id": self.voice_id,
            "voice_id_env": self.voice_id_env,
            "model_id": self.model_id,
            "base_url": self.base_url,
            "speed": self.speed,
            "volume": self.volume,
            "pitch": self.pitch,
            "timeout_seconds": self.timeout_seconds,
            "fallback_to_say": self.fallback_to_say,
            "instructions": dict(self.instructions),
        }


@dataclass(frozen=True)
class NotifierConfig:
    enabled: bool = False
    mode: str = "tts"  # silent | tone | sound | tts | tone+tts | sound+tts | custom
    tts_provider: str = "say"  # say | volc
    silence_bell: bool = True
    respect_system_mute: bool = True
    notify_states: Tuple[str, ...] = DEFAULT_NOTIFY_STATES
    background_only: bool = False
    foreground_mode: str = ""  # optional override when window_active=True ("" = inherit)
    state_modes: Dict[str, str] = field(default_factory=dict)  # optional per-state mode overrides
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    voice: str = DEFAULT_VOICE
    rate: int = DEFAULT_RATE
    volume: float = DEFAULT_VOLUME
    tones: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TONES))
    sounds: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SOUNDS))
    templates: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_TEMPLATES))
    volc_tts: VolcTTSConfig = field(default_factory=VolcTTSConfig)
    custom_command: str = ""
    config_path: Path = DEFAULT_NOTIFIER_CONFIG_PATH

    @property
    def is_active(self) -> bool:
        if not self.enabled:
            return False
        if self.mode != "silent":
            return True
        if self.foreground_mode and self.foreground_mode != "silent":
            return True
        return any(m != "silent" for m in self.state_modes.values())

    def resolve_mode(
        self,
        state: str,
        *,
        window_active: bool = False,
        override_mode: Optional[str] = None,
    ) -> str:
        """Resolve effective notification mode considering master switch, tmux override,
        foreground policy, per-state overrides, and global default."""
        if not self.enabled:
            return "silent"
        if state not in self.notify_states:
            return "silent"

        override = (override_mode or "").strip().lower()
        if override and override != "inherit":
            if override in ("off", "silent"):
                return "silent"
            if override in VALID_MODES:
                return override

        if window_active:
            if self.foreground_mode in VALID_MODES:
                return self.foreground_mode
            if self.background_only:
                return "silent"

        state_mode = self.state_modes.get(state, "").strip().lower()
        if state_mode in VALID_MODES:
            return state_mode

        return self.mode if self.mode in VALID_MODES else "silent"

    def should_notify(
        self,
        state: str,
        *,
        window_active: bool = False,
        override_mode: Optional[str] = None,
    ) -> bool:
        return self.resolve_mode(
            state,
            window_active=window_active,
            override_mode=override_mode,
        ) != "silent"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "tts_provider": self.tts_provider,
            "silence_bell": self.silence_bell,
            "respect_system_mute": self.respect_system_mute,
            "notify_states": list(self.notify_states),
            "background_only": self.background_only,
            "foreground_mode": self.foreground_mode,
            "state_modes": dict(self.state_modes),
            "cooldown_seconds": self.cooldown_seconds,
            "voice": self.voice,
            "rate": self.rate,
            "volume": self.volume,
            "tones": dict(self.tones),
            "sounds": dict(self.sounds),
            "templates": dict(self.templates),
            "volc_tts": self.volc_tts.to_dict(),
            "custom_command": self.custom_command,
        }


def resolve_notifier_config_path(
    explicit: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser()
    source = os.environ if env is None else env
    override = source.get("TMUX_AI_STATUS_NOTIFIER_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_NOTIFIER_CONFIG_PATH


def _parse_volc_tts_config(raw: Any, env: Mapping[str, str]) -> VolcTTSConfig:
    if not isinstance(raw, dict):
        raw = {}
    api_key_env = str(raw.get("api_key_env") or "VOLC_TTS_API_KEY").strip() or "VOLC_TTS_API_KEY"
    voice_id_env = str(raw.get("voice_id_env") or "VOLC_TTS_VOICE_ID").strip() or "VOLC_TTS_VOICE_ID"

    api_key = str(raw.get("api_key") or "").strip()
    if not api_key and api_key_env:
        api_key = env.get(api_key_env, "").strip()

    voice_id = str(raw.get("voice_id") or "").strip()
    if not voice_id:
        voice_id = env.get(voice_id_env, "").strip() or env.get("VOLC_TTS_SPEAKER", "").strip()

    try:
        speed = max(0.5, min(2.0, float(raw.get("speed", 1.0))))
    except (TypeError, ValueError):
        speed = 1.0
    try:
        volume = max(0.5, min(2.0, float(raw.get("volume", 1.0))))
    except (TypeError, ValueError):
        volume = 1.0
    try:
        pitch = max(-12, min(12, int(raw.get("pitch", 0))))
    except (TypeError, ValueError):
        pitch = 0
    try:
        timeout = max(2.0, min(60.0, float(raw.get("timeout_seconds", DEFAULT_VOLC_TIMEOUT_SECONDS))))
    except (TypeError, ValueError):
        timeout = DEFAULT_VOLC_TIMEOUT_SECONDS

    instructions = dict(DEFAULT_VOLC_INSTRUCTIONS)
    if isinstance(raw.get("instructions"), dict):
        for k, v in raw["instructions"].items():
            if isinstance(v, str):
                instructions[str(k)] = v.strip()

    return VolcTTSConfig(
        api_key=api_key,
        api_key_env=api_key_env,
        voice_id=voice_id,
        voice_id_env=voice_id_env,
        model_id=str(raw.get("model_id") or DEFAULT_VOLC_MODEL_ID).strip() or DEFAULT_VOLC_MODEL_ID,
        base_url=str(raw.get("base_url") or DEFAULT_VOLC_BASE_URL).strip().rstrip("/") or DEFAULT_VOLC_BASE_URL,
        speed=speed,
        volume=volume,
        pitch=pitch,
        timeout_seconds=timeout,
        fallback_to_say=bool(raw.get("fallback_to_say", True)),
        instructions=instructions,
    )


def load_notifier_config(
    config_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> NotifierConfig:
    raw_env = os.environ if env is None else env
    explicit_override = config_path is not None or bool(
        raw_env.get("TMUX_AI_STATUS_NOTIFIER_CONFIG", "").strip()
    )

    if explicit_override:
        path = resolve_notifier_config_path(config_path, env=raw_env)
        source, _ = load_effective_env(
            env=raw_env,
            config_path=path,
            include_defaults=(env is None and not raw_env.get("TMUX_AI_STATUS_NOTIFIER_CONFIG")),
        )
        if not path.exists():
            return NotifierConfig(
                enabled=False,
                mode="silent",
                volc_tts=_parse_volc_tts_config({}, source),
                config_path=path,
            )
        raw = load_config_file(path)
        if isinstance(raw.get("notifier"), dict):
            raw = raw["notifier"]
    else:
        sec, unified_path = load_unified_section("notifier", env=raw_env)
        if sec is not None and unified_path is not None:
            path = unified_path
            raw = sec
            source, _ = load_effective_env(env=raw_env, config_path=unified_path, include_defaults=True)
        else:
            path = DEFAULT_NOTIFIER_CONFIG_PATH
            source, _ = load_effective_env(env=raw_env, config_path=path, include_defaults=True)
            if not path.exists():
                return NotifierConfig(
                    enabled=False,
                    mode="silent",
                    volc_tts=_parse_volc_tts_config({}, source),
                    config_path=path,
                )
            raw = load_config_file(path)

    if not isinstance(raw, dict) or not raw:
        return NotifierConfig(
            enabled=False,
            mode="silent",
            volc_tts=_parse_volc_tts_config({}, source),
            config_path=path,
        )

    mode = str(raw.get("mode") or "tts").strip().lower()
    if mode not in VALID_MODES:
        mode = "silent"

    tts_provider = str(raw.get("tts_provider") or "say").strip().lower()
    if tts_provider not in VALID_TTS_PROVIDERS:
        tts_provider = "say"

    raw_states = raw.get("notify_states")
    if isinstance(raw_states, list) and raw_states:
        states = tuple(str(s).strip().lower() for s in raw_states if str(s).strip())
    else:
        states = DEFAULT_NOTIFY_STATES

    try:
        cooldown = max(0.0, min(60.0, float(raw.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))))
    except (TypeError, ValueError):
        cooldown = DEFAULT_COOLDOWN_SECONDS

    try:
        rate = max(80, min(400, int(raw.get("rate", DEFAULT_RATE))))
    except (TypeError, ValueError):
        rate = DEFAULT_RATE

    try:
        volume = max(0.0, min(1.0, float(raw.get("volume", DEFAULT_VOLUME))))
    except (TypeError, ValueError):
        volume = DEFAULT_VOLUME

    foreground_mode = str(raw.get("foreground_mode") or "").strip().lower()
    if foreground_mode not in VALID_MODES:
        foreground_mode = ""

    state_modes: Dict[str, str] = {}
    if isinstance(raw.get("state_modes"), dict):
        for k, v in raw["state_modes"].items():
            sk = str(k).strip().lower()
            sv = str(v or "").strip().lower()
            if sk and sv in VALID_MODES:
                state_modes[sk] = sv

    tones = dict(DEFAULT_TONES)
    if isinstance(raw.get("tones"), dict):
        for k, v in raw["tones"].items():
            if isinstance(v, str) and v.strip():
                tones[str(k).strip().lower()] = v.strip()

    sounds = dict(DEFAULT_SOUNDS)
    if isinstance(raw.get("sounds"), dict):
        for k, v in raw["sounds"].items():
            if isinstance(v, str) and v.strip():
                sounds[str(k)] = v.strip()

    templates = dict(DEFAULT_TEMPLATES)
    if isinstance(raw.get("templates"), dict):
        for k, v in raw["templates"].items():
            if isinstance(v, str) and v.strip():
                templates[str(k)] = v.strip()

    return NotifierConfig(
        enabled=bool(raw.get("enabled", False)),
        mode=mode,
        tts_provider=tts_provider,
        silence_bell=bool(raw.get("silence_bell", True)),
        respect_system_mute=bool(raw.get("respect_system_mute", True)),
        notify_states=states,
        background_only=bool(raw.get("background_only", False)),
        foreground_mode=foreground_mode,
        state_modes=state_modes,
        cooldown_seconds=cooldown,
        voice=str(raw.get("voice") or DEFAULT_VOICE).strip(),
        rate=rate,
        volume=volume,
        tones=tones,
        sounds=sounds,
        templates=templates,
        volc_tts=_parse_volc_tts_config(raw.get("volc_tts"), source),
        custom_command=str(raw.get("custom_command") or "").strip(),
        config_path=path,
    )


def save_notifier_config(cfg: NotifierConfig, config_path: Optional[Path] = None) -> Path:
    path = resolve_notifier_config_path(config_path or cfg.config_path)
    if path.suffix.lower() in (".yaml", ".yml"):
        raise ValueError(
            f"refusing to overwrite YAML config {path} with JSON; "
            f"edit {path} directly or pass --config <path.json>"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".notifier.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cfg.to_dict(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path


def init_notifier_config(
    config_path: Optional[Path] = None,
    *,
    force: bool = False,
    mode: str = "tts",
    tts_provider: str = "say",
    enabled: bool = True,
) -> Tuple[Path, bool]:
    path = resolve_notifier_config_path(config_path)
    if path.exists() and not force:
        return path, False
    norm_mode = mode.strip().lower()
    if norm_mode not in VALID_MODES:
        raise ValueError(f"invalid notifier mode: {mode!r} (valid: {', '.join(VALID_MODES)})")
    norm_prov = tts_provider.strip().lower()
    if norm_prov not in VALID_TTS_PROVIDERS:
        raise ValueError(f"invalid tts_provider: {tts_provider!r} (valid: {', '.join(VALID_TTS_PROVIDERS)})")
    cfg = NotifierConfig(
        enabled=enabled and norm_mode != "silent",
        mode=norm_mode,
        tts_provider=norm_prov,
        config_path=path,
    )
    save_notifier_config(cfg, path)
    return path, True


def _clean_token(raw: str, max_len: int = 40) -> str:
    text = _CTRL_RE.sub(" ", str(raw or "")).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:max_len]


def format_speech_text(
    *,
    state: str,
    session_name: str,
    window_name: str,
    provider: str,
    config: NotifierConfig,
) -> str:
    """Build a concise, natural announcement string without leaking prompts or secrets."""
    sess = _clean_token(session_name or "终端", max_len=32)
    win = _clean_token(window_name, max_len=32)
    prov = _clean_token(provider or "AI", max_len=16)
    state_label = DEFAULT_STATE_LABELS.get(state, state)

    is_generic_win = (not win) or (win.lower() in GENERIC_WINDOW_NAMES) or (win.lower() == sess.lower())
    if is_generic_win:
        tpl = DEFAULT_GENERIC_TEMPLATES.get(state, "{session} 的 {provider} 任务{state_label}")
    else:
        tpl = config.templates.get(state) or DEFAULT_TEMPLATES.get(state, "{session} 的 {window} {state_label}")

    try:
        rendered = tpl.format(
            session=sess,
            window=win or prov,
            provider=prov,
            state=state,
            state_label=state_label,
        )
    except (KeyError, ValueError):
        rendered = f"{sess} 的 {win or prov} {state_label}"
    return _clean_token(rendered, max_len=120)


def resolve_sound_file(sound_name: str) -> Optional[Path]:
    """Resolve a macOS system sound name or explicit .aiff/.wav/.mp3 path."""
    if not sound_name:
        return None
    if _SAFE_SOUND_NAME_RE.fullmatch(sound_name):
        candidate = SYSTEM_SOUNDS_DIR / f"{sound_name}.aiff"
        if candidate.is_file():
            return candidate
        return None
    path = Path(sound_name).expanduser()
    if path.is_file():
        return path
    return None


def parse_tone_spec(spec: str) -> Optional[Tuple[Tuple[float, int], ...]]:
    """Parse a preset name (e.g. 'rise') or custom 'freq:ms,freq:ms' sequence.

    Frequency 0 denotes a silent gap. Frequencies are clamped to [100, 4000] Hz
    and durations to [15, 500] ms (up to 8 segments).
    """
    cleaned = str(spec or "").strip().lower()
    if not cleaned:
        return None
    if cleaned in TONE_PRESETS:
        return TONE_PRESETS[cleaned]
    steps: List[Tuple[float, int]] = []
    for part in cleaned.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            return None
        freq_s, dur_s = part.split(":", 1)
        try:
            freq = float(freq_s.strip())
            dur = int(float(dur_s.strip()))
        except ValueError:
            return None
        if freq < 0 or dur <= 0:
            return None
        clamped_freq = 0.0 if freq == 0 else max(100.0, min(4000.0, freq))
        clamped_dur = max(15, min(500, dur))
        steps.append((clamped_freq, clamped_dur))
        if len(steps) >= 8:
            break
    return tuple(steps) if steps else None


def synthesize_tone_wav(
    steps: Tuple[Tuple[float, int], ...],
    *,
    sample_rate: int = 24000,
) -> bytes:
    """Synthesize a clean, click-free 16-bit mono PCM WAV tone using stdlib only."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        two_pi = 2.0 * math.pi
        for freq, duration_ms in steps:
            n_samples = max(1, int(sample_rate * duration_ms / 1000))
            if freq <= 0.0:
                frames.extend(b"\x00\x00" * n_samples)
                continue
            fade_in = min(max(1, int(sample_rate * 0.006)), n_samples // 3 or 1)
            fade_out = min(max(1, int(sample_rate * 0.012)), n_samples // 2 or 1)
            for i in range(n_samples):
                env = 1.0
                if i < fade_in:
                    env = 0.5 * (1.0 - math.cos(math.pi * i / fade_in))
                elif i >= n_samples - fade_out:
                    rem = n_samples - 1 - i
                    env = 0.5 * (1.0 - math.cos(math.pi * rem / fade_out))
                t = i / sample_rate
                # Warm sine + subtle 2nd harmonic so it sounds soft rather than harsh.
                sample = env * (0.45 * math.sin(two_pi * freq * t) + 0.07 * math.sin(2.0 * two_pi * freq * t))
                clamped = max(-1.0, min(1.0, sample))
                frames.extend(struct.pack("<h", int(clamped * 32767)))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def ensure_tone_wav(
    tone_spec: str,
    *,
    cache_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Return a cached .wav file for ``tone_spec``, synthesizing it on first use."""
    steps = parse_tone_spec(tone_spec)
    if not steps:
        return None
    tdir = Path(cache_dir) if cache_dir is not None else DEFAULT_TONE_CACHE_DIR
    tdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(tdir, 0o700)
    except OSError:
        pass
    key = hashlib.sha256(json.dumps(steps).encode("ascii")).hexdigest()[:16]
    wav_path = tdir / f"tone-{key}.wav"
    if wav_path.is_file() and wav_path.stat().st_size > 44:
        return wav_path
    data = synthesize_tone_wav(steps)
    fd, tmp = tempfile.mkstemp(dir=tdir, prefix=".tone-", suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, wav_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return wav_path


def synthesize_volc_tts(
    text: str,
    volc_cfg: VolcTTSConfig,
    *,
    instruction: Optional[str] = None,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> bytes:
    """Synthesize MP3 audio via Volcengine Doubao Seed-TTS 3.0 HTTP JSONL streaming."""
    if not volc_cfg.is_ready:
        raise ValueError("volc_tts not ready: configure api_key and voice_id in notifier.json")

    voice_settings: Dict[str, Any] = {
        "speed": volc_cfg.speed,
        "volume": volc_cfg.volume,
        "pitch": volc_cfg.pitch,
        "fidelity_boost": True,
    }
    if instruction and instruction.strip():
        voice_settings["instructions"] = [instruction.strip()]

    payload: Dict[str, Any] = {
        "model_id": volc_cfg.model_id,
        "language_code": "auto",
        "output_format": {
            "format": "mp3",
            "sample_rate": 24000,
            "bit_rate": 160000,
        },
        "voice_settings": voice_settings,
        "enable_subtitle": False,
        "text_normalization": True,
        "enable_markdown_filter": True,
        "text": text,
    }
    req = urllib.request.Request(
        volc_cfg.build_url(),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "X-Api-Key": volc_cfg.api_key,
            "Content-Type": "application/json",
            "X-Request-Id": str(uuid.uuid4()),
        },
        method="POST",
    )

    chunks: List[bytes] = []
    with urlopen_fn(req, timeout=volc_cfg.timeout_seconds) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                continue
            event = obj.get("event")
            if event == "audio":
                b64 = obj.get("audio")
                if b64:
                    chunks.append(base64.b64decode(b64))
            elif event == "error" or "error" in obj:
                err = obj.get("error") or obj
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise RuntimeError(f"volc_tts error: {msg}")

    if not chunks:
        raise RuntimeError("volc_tts returned no audio chunks")
    return b"".join(chunks)


def _tts_cache_path(
    cache_dir: Path,
    text: str,
    volc_cfg: VolcTTSConfig,
    instruction: Optional[str],
) -> Path:
    key_src = json.dumps(
        [
            volc_cfg.model_id,
            volc_cfg.voice_id,
            volc_cfg.speed,
            volc_cfg.volume,
            volc_cfg.pitch,
            instruction or "",
            text,
        ],
        ensure_ascii=False,
    )
    digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:24]
    return cache_dir / f"volc-{digest}.mp3"


def _prune_tts_cache(cache_dir: Path, max_files: int = MAX_TTS_CACHE_FILES) -> None:
    try:
        files = sorted(
            (p for p in cache_dir.glob("volc-*.mp3") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[max_files:]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def _speak_with_say(
    speech: str,
    config: NotifierConfig,
    *,
    run_fn: Callable[..., Any],
    which_fn: Callable[[str], Optional[str]],
) -> Optional[str]:
    say_bin = which_fn("say")
    if not say_bin or not speech:
        return None
    cmd = [say_bin]
    if config.voice:
        cmd.extend(["-v", config.voice])
    if config.rate:
        cmd.extend(["-r", str(config.rate)])
    cmd.append(speech)
    run_fn(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=15.0,
    )
    return f"tts(say:{config.voice or 'default'})"


def _speak_with_volc(
    speech: str,
    state: str,
    config: NotifierConfig,
    *,
    cache_dir: Optional[Path] = None,
    run_fn: Callable[..., Any],
    which_fn: Callable[[str], Optional[str]],
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> Optional[str]:
    afplay = which_fn("afplay")
    if not afplay or not speech:
        return None
    volc = config.volc_tts
    if not volc.is_ready:
        return None

    cdir = Path(cache_dir) if cache_dir is not None else DEFAULT_TTS_CACHE_DIR
    cdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cdir, 0o700)
    except OSError:
        pass

    instruction = volc.instructions.get(state, "")
    cached = _tts_cache_path(cdir, speech, volc, instruction)
    cache_hit = cached.is_file() and cached.stat().st_size > 0
    if not cache_hit:
        audio_bytes = synthesize_volc_tts(
            speech,
            volc,
            instruction=instruction,
            urlopen_fn=urlopen_fn,
        )
        fd, tmp = tempfile.mkstemp(dir=cdir, prefix=".volc-", suffix=".mp3")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(audio_bytes)
            os.chmod(tmp, 0o600)
            os.replace(tmp, cached)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        _prune_tts_cache(cdir)
    else:
        try:
            os.utime(cached, None)
        except OSError:
            pass

    run_fn(
        [afplay, "-v", f"{config.volume:.2f}", str(cached)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=20.0,
    )
    return f"tts(volc:{'cache' if cache_hit else 'live'})"


def _check_and_update_cooldown(work_dir: Path, pane_id: str, state: str, cooldown: float) -> bool:
    """Return True if notification should proceed, False if suppressed by cooldown."""
    if cooldown <= 0:
        return True
    state_file = work_dir / "notifier-cooldown.json"
    wall = time.time()
    data: Dict[str, Any] = {}
    try:
        if state_file.exists():
            parsed = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
    except (OSError, ValueError):
        data = {}

    key = f"{pane_id}:{state}"
    prev_ts = data.get(key)
    if isinstance(prev_ts, (int, float)) and (wall - prev_ts) < cooldown:
        return False

    cleaned = {k: v for k, v in data.items() if isinstance(v, (int, float)) and (wall - v) < 3600}
    cleaned[key] = wall
    try:
        fd, tmp = tempfile.mkstemp(dir=work_dir, prefix=".cooldown.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cleaned, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, state_file)
    except OSError:
        pass
    return True


def parse_macos_volume_settings(output: str) -> bool:
    """Return True if macOS ``osascript -e 'get volume settings'`` indicates muted audio."""
    text = (output or "").strip().lower()
    if not text:
        return False
    muted_match = re.search(r"output\s+muted\s*:\s*(true|false)", text)
    if muted_match and muted_match.group(1) == "true":
        return True
    vol_match = re.search(r"output\s+volume\s*:\s*(\d+)", text)
    if vol_match and int(vol_match.group(1)) == 0:
        return True
    return False


def is_system_muted(
    *,
    run_fn: Callable[..., Any] = subprocess.run,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> bool:
    """Detect whether macOS system audio output is muted (fail-open on non-macOS/errors)."""
    if sys.platform != "darwin":
        return False
    osascript = which_fn("osascript")
    if not osascript:
        return False
    try:
        res = run_fn(
            [osascript, "-e", "get volume settings"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=2.0,
        )
        if getattr(res, "returncode", 1) != 0:
            return False
        stdout = getattr(res, "stdout", "")
        return parse_macos_volume_settings(stdout if isinstance(stdout, str) else "")
    except (OSError, subprocess.SubprocessError):
        return False


def play_notification(
    *,
    state: str,
    session_name: str,
    window_name: str,
    provider: str,
    config: NotifierConfig,
    pane_id: str = "",
    mode_override: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    tone_cache_dir: Optional[Path] = None,
    is_muted_fn: Optional[Callable[[], bool]] = None,
    run_fn: Callable[..., Any] = subprocess.run,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> str:
    """Synchronously execute the configured audio/TTS notification (intended for worker process)."""
    if mode_override is not None:
        effective_mode = mode_override.strip().lower()
        if effective_mode in ("", "off", "silent") or effective_mode not in VALID_MODES:
            return "silent"
    else:
        effective_mode = config.resolve_mode(state)
        if effective_mode == "silent":
            return "silent"

    if effective_mode != "custom" and config.respect_system_mute:
        muted_check = is_muted_fn if is_muted_fn is not None else is_system_muted
        if muted_check():
            return "muted"

    speech = format_speech_text(
        state=state,
        session_name=session_name,
        window_name=window_name,
        provider=provider,
        config=config,
    )
    actions: List[str] = []

    if effective_mode in ("tone", "tone+tts"):
        tone_spec = config.tones.get(state, DEFAULT_TONES.get(state, "single"))
        wav_path = ensure_tone_wav(tone_spec, cache_dir=tone_cache_dir)
        afplay = which_fn("afplay")
        if wav_path and afplay:
            run_fn(
                [afplay, "-v", f"{config.volume:.2f}", str(wav_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8.0,
            )
            actions.append(f"tone({tone_spec})")

    if effective_mode in ("sound", "sound+tts"):
        sound_name = config.sounds.get(state, DEFAULT_SOUNDS.get(state, "Glass"))
        sound_path = resolve_sound_file(sound_name)
        afplay = which_fn("afplay")
        if sound_path and afplay:
            run_fn(
                [afplay, "-v", f"{config.volume:.2f}", str(sound_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=8.0,
            )
            actions.append(f"sound({sound_name})")

    if effective_mode in ("tts", "tone+tts", "sound+tts"):
        tts_outcome: Optional[str] = None
        if config.tts_provider == "volc":
            try:
                tts_outcome = _speak_with_volc(
                    speech,
                    state,
                    config,
                    cache_dir=cache_dir,
                    run_fn=run_fn,
                    which_fn=which_fn,
                    urlopen_fn=urlopen_fn,
                )
            except (OSError, ValueError, RuntimeError, urllib.error.URLError):
                tts_outcome = None
            if tts_outcome is None and config.volc_tts.fallback_to_say:
                tts_outcome = _speak_with_say(speech, config, run_fn=run_fn, which_fn=which_fn)
                if tts_outcome:
                    tts_outcome = f"{tts_outcome}[fallback]"
        else:
            tts_outcome = _speak_with_say(speech, config, run_fn=run_fn, which_fn=which_fn)

        if tts_outcome:
            actions.append(tts_outcome)

    if effective_mode == "custom" and config.custom_command:
        argv = shlex.split(config.custom_command)
        if argv:
            payload = json.dumps(
                {
                    "state": state,
                    "session_name": session_name,
                    "window_name": window_name,
                    "provider": provider,
                    "pane_id": pane_id,
                    "text": speech,
                },
                ensure_ascii=False,
            )
            run_fn(
                argv,
                input=payload,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15.0,
            )
            actions.append("custom")

    return "+".join(actions) if actions else "noop"


def notification_source(provider: str, run_id: str) -> str:
    """Keep arbitrary provider payloads and free text out of diagnostics."""
    name = provider if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", provider) else "-"
    run = run_id if re.fullmatch(r"run-[0-9a-f]{12}", run_id) else "-"
    return f"provider={name} run_id={run}"


def spawn_async_notify_worker(
    *,
    pane_id: str,
    state: str,
    session_name: str,
    window_name: str,
    provider: str,
    source_provider: str = "",
    run_id: str = "",
    window_active: bool = False,
    override_mode: str = "",
    log_path: Optional[Path] = None,
    config_path: Optional[Path] = None,
    work_dir: Optional[Path] = None,
) -> bool:
    """Write notification metadata to a 0600 temp file and spawn a detached worker subprocess."""
    base = Path(work_dir) if work_dir is not None else Path(tempfile.gettempdir()) / f"tmux-ai-status-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass

    job_file = base / f"notify-{uuid.uuid4().hex[:12]}.json"
    job = {
        "pane_id": pane_id,
        "state": state,
        "session_name": session_name,
        "window_name": window_name,
        "provider": provider,
        "source_provider": source_provider or provider,
        "run_id": run_id,
        "window_active": bool(window_active),
        "override_mode": override_mode or "",
        "config_path": str(config_path) if config_path is not None else None,
        "work_dir": str(base),
    }
    fd = os.open(job_file, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(job, handle, ensure_ascii=False)
    except OSError:
        try:
            os.unlink(job_file)
        except OSError:
            pass
        return False

    src_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    if log_path is not None:
        env["TMUX_AI_STATUS_LOG"] = str(log_path)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_root}:{existing_pp}" if existing_pp else str(src_root)
    try:
        subprocess.Popen(
            [sys.executable, "-m", "tmux_ai_status.cli", "_notify-worker", "--job-file", str(job_file)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=env,
        )
        return True
    except OSError:
        try:
            os.unlink(job_file)
        except OSError:
            pass
        return False


def execute_notify_job(
    job_file: Path,
    *,
    log_context: Optional[Dict[str, str]] = None,
    cache_dir: Optional[Path] = None,
    tone_cache_dir: Optional[Path] = None,
    is_muted_fn: Optional[Callable[[], bool]] = None,
    run_fn: Callable[..., Any] = subprocess.run,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
) -> str:
    """Read and delete ``job_file``, serialize via audio lock, apply cooldown, and play."""
    try:
        raw = job_file.read_text(encoding="utf-8")
    except OSError:
        return "missing"
    finally:
        try:
            os.unlink(job_file)
        except OSError:
            pass

    try:
        job = json.loads(raw)
        if not isinstance(job, dict):
            return "invalid"
        pane_id = str(job.get("pane_id") or "")
        state = str(job["state"])
        session_name = str(job.get("session_name") or "")
        window_name = str(job.get("window_name") or "")
        provider = str(job.get("provider") or "")
        window_active = bool(job.get("window_active", False))
        override_mode = str(job.get("override_mode") or "")
        cfg_raw = job.get("config_path")
        cfg_path = Path(cfg_raw) if cfg_raw else None
        work_dir = Path(job.get("work_dir") or job_file.parent)
    except (KeyError, TypeError, ValueError):
        return "invalid"

    if log_context is not None:
        pane = pane_id if re.fullmatch(r"%[0-9]+", pane_id) else "-"
        source = notification_source(str(job.get("source_provider") or provider), str(job.get("run_id") or ""))
        log_context.update(state=state if state in VALID_STATES else "-", detail=f"pane={pane} {source}")

    config = load_notifier_config(cfg_path)
    effective_mode = config.resolve_mode(
        state,
        window_active=window_active,
        override_mode=override_mode or None,
    )
    if effective_mode == "silent":
        return "silent"

    if effective_mode != "custom" and config.respect_system_mute:
        muted_check = is_muted_fn if is_muted_fn is not None else is_system_muted
        if muted_check():
            return "muted"

    work_dir.mkdir(parents=True, exist_ok=True)
    lock_path = work_dir / "audio.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not _check_and_update_cooldown(work_dir, pane_id, state, config.cooldown_seconds):
            return "cooldown"
        return play_notification(
            state=state,
            session_name=session_name,
            window_name=window_name,
            provider=provider,
            config=config,
            pane_id=pane_id,
            mode_override=effective_mode,
            cache_dir=cache_dir,
            tone_cache_dir=tone_cache_dir,
            is_muted_fn=lambda: False,
            run_fn=run_fn,
            which_fn=which_fn,
            urlopen_fn=urlopen_fn,
        )
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
