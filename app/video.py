"""Video tools (FFmpeg). Originals are never modified; results go to data/outputs."""
import base64
import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from .config import OUTPUTS, UPLOADS


def _need_ffmpeg():
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise RuntimeError("FFmpeg is not installed or not on PATH")


def _path(file_id: str) -> Path:
    fid = re.sub(r"[^a-f0-9]", "", str(file_id))
    m = list(UPLOADS.glob(f"{fid}_*")) if fid else []
    if not m:
        raise FileNotFoundError(f"no uploaded file with id {file_id}")
    return m[0]


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def probe(p: Path) -> dict:
    r = _run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)])
    if r.returncode:
        raise RuntimeError(r.stderr[-300:])
    d = json.loads(r.stdout)
    v = next((s for s in d["streams"] if s["codec_type"] == "video"), {})
    num, _, den = (v.get("r_frame_rate") or "30/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    return {"duration": float(d["format"].get("duration", 0)), "fps": fps,
            "width": v.get("width"), "height": v.get("height"),
            "has_audio": any(s["codec_type"] == "audio" for s in d["streams"])}


def video_info(file_id: str) -> dict:
    _need_ffmpeg()
    return probe(_path(file_id))


def _silences(p: Path, noise_db: float, min_silence: float, duration: float):
    r = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(p), "-af",
              f"silencedetect=noise={noise_db}dB:d={min_silence}", "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    if len(starts) > len(ends):
        ends.append(duration)
    return list(zip(starts, ends))


def _speech_segments(sil, duration, pad):
    segs, cur = [], 0.0
    for s, e in sil:
        if s - cur > 0.2:
            segs.append((max(0, cur - pad), min(duration, s + pad)))
        cur = e
    if duration - cur > 0.2:
        segs.append((max(0, cur - pad), duration))
    merged = []
    for a, b in segs:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def detect_silence(file_id: str, noise_db: float = -30, min_silence: float = 0.5) -> dict:
    _need_ffmpeg()
    p = _path(file_id)
    info = probe(p)
    if not info["has_audio"]:
        return {"error": "video has no audio track"}
    sil = _silences(p, noise_db, min_silence, info["duration"])
    total = sum(e - s for s, e in sil)
    return {"duration": round(info["duration"], 2), "silent_ranges": [[round(s, 2), round(e, 2)] for s, e in sil][:60],
            "silent_count": len(sil), "silent_seconds": round(total, 2)}


def remove_silence(file_id: str, noise_db: float = -30, min_silence: float = 0.5, padding: float = 0.08) -> dict:
    _need_ffmpeg()
    p = _path(file_id)
    info = probe(p)
    if not info["has_audio"]:
        return {"error": "video has no audio track"}
    segs = _speech_segments(_silences(p, noise_db, min_silence, info["duration"]), info["duration"], padding)
    if not segs:
        return {"error": "no speech found; try a lower noise_db (e.g. -40)"}
    expr = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in segs)
    out = OUTPUTS / f"{p.stem.split('_', 1)[-1]}_nosilence_{uuid.uuid4().hex[:6]}.mp4"
    r = _run(["ffmpeg", "-y", "-i", str(p),
              "-vf", f"select='{expr}',setpts=N/FRAME_RATE/TB", "-af", f"aselect='{expr}',asetpts=N/SR/TB",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", str(out)])
    if r.returncode:
        return {"error": r.stderr[-400:]}
    new = probe(out)["duration"]
    return {"output_name": out.name, "output_url": f"/files/outputs/{out.name}", "kind": "video",
            "original_seconds": round(info["duration"], 2), "new_seconds": round(new, 2), "segments_kept": len(segs)}


def _tc(sec: float, fps: int) -> str:
    f = int(round(sec * fps))
    return f"{f // (fps * 3600):02d}:{f // (fps * 60) % 60:02d}:{f // fps % 60:02d}:{f % fps:02d}"


def export_edl(file_id: str, noise_db: float = -30, min_silence: float = 0.5, padding: float = 0.08) -> dict:
    """CMX3600 cut list of the non-silent parts. Imports into Premiere Pro and DaVinci Resolve."""
    _need_ffmpeg()
    p = _path(file_id)
    info = probe(p)
    fps = int(round(info["fps"])) or 30
    segs = _speech_segments(_silences(p, noise_db, min_silence, info["duration"]), info["duration"], padding)
    name = p.name.split("_", 1)[-1]
    lines, rec = [f"TITLE: {Path(name).stem}", "FCM: NON-DROP FRAME", ""], 0.0
    for i, (a, b) in enumerate(segs, 1):
        lines += [f"{i:03d}  AX       AA/V  C        {_tc(a, fps)} {_tc(b, fps)} {_tc(rec, fps)} {_tc(rec + b - a, fps)}",
                  f"* FROM CLIP NAME: {name}", ""]
        rec += b - a
    out = OUTPUTS / f"{Path(name).stem}_cuts_{uuid.uuid4().hex[:6]}.edl"
    out.write_text("\n".join(lines))
    return {"output_name": out.name, "output_url": f"/files/outputs/{out.name}", "kind": "file",
            "cuts": len(segs), "fps": fps, "tip": "In Resolve: File > Import > Timeline. In Premiere: File > Import."}


def extract_frames(file_id: str, count: int = 6) -> dict:
    _need_ffmpeg()
    p = _path(file_id)
    dur = probe(p)["duration"]
    count = max(1, min(int(count), 8))
    images, tmp = [], OUTPUTS / "_frames"
    tmp.mkdir(exist_ok=True)
    for i in range(count):
        f = tmp / f"{uuid.uuid4().hex}.jpg"
        t = dur * (i + 0.5) / count
        _run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", str(p), "-frames:v", "1", "-vf", "scale=640:-2", str(f)])
        if f.exists():
            images.append("data:image/jpeg;base64," + base64.b64encode(f.read_bytes()).decode())
            f.unlink()
    return {"text": f"Extracted {len(images)} evenly spaced frames from a {dur:.1f}s video (shown next).", "images": images}
