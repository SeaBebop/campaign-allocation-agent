"""Multimodal creative inspection.

Each media file is described once by a vision-language model and cached. Videos are
sampled into timestamped frames with ffmpeg (bundled by imageio-ffmpeg), so the model can
cite on-screen moments as mm:ss ranges measured from the start of the original video.
"""
from __future__ import annotations

import asyncio
import base64
import json
import subprocess
from pathlib import Path

import imageio_ffmpeg
from pydantic import BaseModel, ConfigDict

from .data import DATASET

FRAMES_DIR = Path(__file__).resolve().parents[1] / ".cache" / "frames"
DESC_DIR = Path(__file__).resolve().parents[1] / ".cache" / "media"
PROMPT = (Path(__file__).resolve().parents[1] / "prompts" / "media.md").read_text(encoding="utf-8")


class Moment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: str  # mm:ss.s from the start of the original video, or "image N" for stills
    end: str | None
    shown: str
    on_screen_text: str | None


class MediaDescription(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str
    moments: list[Moment]
    product_first_visible: str | None
    call_to_action_visible: str | None
    people: str | None
    text_languages: list[str]
    notable_details: list[str]


def _ffmpeg() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def video_duration(path: Path) -> float:
    proc = subprocess.run([_ffmpeg(), "-i", str(path)], capture_output=True, text=True)
    for line in proc.stderr.splitlines():
        line = line.strip()
        if line.startswith("Duration:"):
            h, m, s = line.split(",")[0].split()[1].split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    return 0.0


def extract_frames(path: Path) -> list[tuple[float, Path]]:
    """Sample frames: 2 fps for short clips, 1 fps for longer ones (max ~40 frames)."""
    dur = video_duration(path)
    fps = 2 if dur <= 15 else 1
    if dur * fps > 40:
        fps = 40 / dur
    out = FRAMES_DIR / path.stem
    if not (out.exists() and any(out.iterdir())):
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run([_ffmpeg(), "-loglevel", "error", "-i", str(path), "-vf",
                        f"fps={fps},scale=360:-2", "-q:v", "4", str(out / "f_%03d.jpg")], check=True)
    frames = sorted(out.glob("f_*.jpg"))
    # The fps filter emits frame k at ~k/fps seconds (k from 0).
    return [(i / fps, f) for i, f in enumerate(frames)]


def mmss(t: float) -> str:
    return f"{int(t // 60):02d}:{t % 60:04.1f}"


def _img_part(p: Path, detail: str = "auto") -> dict:
    mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
    return {"type": "input_image", "detail": detail,
            "image_url": f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"}


def media_parts(media_path: str) -> tuple[list[dict], str]:
    """Content parts for one ad's media field (may hold several newline-separated files)."""
    parts, kinds = [], []
    files = [m for m in media_path.split("\n") if m.strip()]
    for i, rel in enumerate(files, 1):
        p = DATASET / rel
        if p.suffix.lower() == ".mp4":
            dur = video_duration(p)
            kinds.append(f"video {rel} ({dur:.1f}s)")
            parts.append({"type": "input_text", "text": f"VIDEO {rel}, duration {dur:.1f}s. Frames follow, each labelled with its timestamp."})
            for t, f in extract_frames(p):
                parts.append({"type": "input_text", "text": f"Frame at {mmss(t)}"})
                parts.append(_img_part(f, "low"))
        else:
            kinds.append(f"image {i} of {len(files)}: {rel}")
            parts.append({"type": "input_text", "text": f"IMAGE {i} of {len(files)}: {rel}"})
            parts.append(_img_part(p, "high"))
    return parts, "; ".join(kinds)


async def describe(llm, model: str, media_path: str, brand: str) -> dict:
    """Describe one media field once; cached on disk by path."""
    DESC_DIR.mkdir(parents=True, exist_ok=True)
    key = media_path.replace("/", "_").replace("\n", "+")[:180]
    cache = DESC_DIR / f"{key}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    parts, kinds = media_parts(media_path)
    _, parsed, _ = await llm.call(
        purpose="media_description", model=model, text_format=MediaDescription,
        reasoning={"effort": "low"}, max_output_tokens=12000,
        input=[{"role": "developer", "content": PROMPT},
               {"role": "user", "content": [{"type": "input_text", "text": f"Brand: {brand}. Media: {kinds}"}] + parts}])
    desc = {"media_path": media_path, "kind": kinds, **parsed.model_dump()}
    cache.write_text(json.dumps(desc, ensure_ascii=False, indent=1), encoding="utf-8")
    return desc


async def describe_all(llm, model: str, ads: list[dict]) -> dict[str, dict]:
    todo = {}
    for a in ads:
        if a["media_path"].strip():
            todo.setdefault(a["media_path"], a["brand"])
    results = await asyncio.gather(*(describe(llm, model, mp, br) for mp, br in todo.items()))
    return {r["media_path"]: r for r in results}
