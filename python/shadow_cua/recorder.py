"""Session trajectory recorder with password redaction and optional ffmpeg MP4 export."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel


def find_ffmpeg() -> Optional[str]:
    env_p = os.environ.get("FFMPEG_PATH")
    if env_p and Path(env_p).is_file():
        return env_p
    found = shutil.which("ffmpeg")
    if found:
        return found
    known = [
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
    ]
    for p in known:
        if p.is_file():
            return str(p)
    return None


class RecordingState(BaseModel):
    active: bool = False
    output_dir: Optional[str] = None
    turn_count: int = 0
    redact_values: bool = True
    record_video: bool = False
    ffmpeg_path: Optional[str] = None
    video_path: Optional[str] = None
    started_at_ms: Optional[float] = None


def _redact_payload(obj: Any, *, redact: bool) -> Any:
    if not redact:
        return obj
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        is_pw = bool(obj.get("is_password") or (obj.get("extra") or {}).get("is_password"))
        for k, v in obj.items():
            if k in ("text", "value", "new_value") and is_pw and v is not None:
                out[k] = "***REDACTED***"
            elif k in ("password", "secret", "api_key", "token") and isinstance(v, str) and v:
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact_payload(v, redact=redact)
        return out
    if isinstance(obj, list):
        return [_redact_payload(x, redact=redact) for x in obj]
    return obj


class TrajectoryRecorder:
    """Writes per-turn structured JSON + PNG screenshots and optional MP4 compilation."""

    def __init__(self) -> None:
        self._state = RecordingState(ffmpeg_path=find_ffmpeg())
        self._frames: list[Path] = []

    def get_state(self) -> RecordingState:
        return self._state.model_copy()

    def start(
        self,
        output_dir: str | os.PathLike[str],
        *,
        redact_values: bool = True,
        record_video: bool = False,
    ) -> RecordingState:
        out_path = Path(output_dir).expanduser().resolve()
        out_path.mkdir(parents=True, exist_ok=True)
        self._frames.clear()
        ffmpeg = find_ffmpeg()
        self._state = RecordingState(
            active=True,
            output_dir=str(out_path),
            turn_count=0,
            redact_values=bool(redact_values),
            record_video=bool(record_video and ffmpeg is not None),
            ffmpeg_path=ffmpeg,
            video_path=None,
            started_at_ms=time.time() * 1000.0,
        )
        return self.get_state()

    def record_turn(
        self,
        *,
        action: dict[str, Any],
        result: dict[str, Any],
        image_b64: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        if not self._state.active or not self._state.output_dir:
            return None
        self._state.turn_count += 1
        idx = self._state.turn_count
        out_dir = Path(self._state.output_dir)

        png_path: Optional[Path] = None
        if image_b64:
            png_path = out_dir / f"turn_{idx:04d}.png"
            try:
                png_path.write_bytes(base64.b64decode(image_b64))
                self._frames.append(png_path)
            except Exception:
                png_path = None

        record = {
            "turn": idx,
            "timestamp_ms": time.time() * 1000.0,
            "action": _redact_payload(action, redact=self._state.redact_values),
            "result": _redact_payload(result, redact=self._state.redact_values),
            "screenshot": str(png_path) if png_path else None,
            "metadata": _redact_payload(metadata or {}, redact=self._state.redact_values),
        }
        json_path = out_dir / f"turn_{idx:04d}.json"
        json_path.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return str(json_path)

    def stop(self) -> RecordingState:
        if not self._state.active:
            return self.get_state()
        video_path: Optional[str] = None
        if self._state.record_video and self._state.ffmpeg_path and self._frames and self._state.output_dir:
            out_dir = Path(self._state.output_dir)
            target_mp4 = out_dir / "recording.mp4"
            concat_file = out_dir / "_frames.txt"
            try:
                lines = []
                for f in self._frames:
                    escaped = str(f).replace("'", "'\\''")
                    lines.append(f"file '{escaped}'")
                    lines.append("duration 0.5")
                lines.append(f"file '{str(self._frames[-1]).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'")
                concat_file.write_text("\n".join(lines), encoding="utf-8")
                proc = subprocess.run(
                    [
                        self._state.ffmpeg_path,
                        "-y",
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        str(concat_file),
                        "-vf",
                        "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(target_mp4),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and target_mp4.is_file():
                    video_path = str(target_mp4)
            except Exception:
                video_path = None
            finally:
                try:
                    concat_file.unlink(missing_ok=True)
                except Exception:
                    pass

        self._state.active = False
        self._state.video_path = video_path
        return self.get_state()
