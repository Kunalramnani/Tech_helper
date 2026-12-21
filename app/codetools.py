"""Optional code-execution tools. OFF by default: enable with ALLOW_CODE_EXEC=1 in .env.

WARNING: this runs Python the AI writes, with your user's permissions, on your computer.
Only enable it on a machine you trust, and keep the server on localhost.
"""
import os
import re
import shutil
import subprocess
import sys
import uuid

from .config import OUTPUTS, ROOT, UPLOADS
from .filereader import redact

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", encoding="utf-8-sig", override=True)
except Exception:
    pass

ENABLED = os.getenv("ALLOW_CODE_EXEC", "0").strip() == "1"
print(f"[TechHelper] code execution: {'ON' if ENABLED else 'OFF (set ALLOW_CODE_EXEC=1 in .env)'}")
TIMEOUT = int(os.getenv("CODE_TIMEOUT", "600"))
WORK = ROOT / "data" / "work"
IMG = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VID = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


def _recent_ids(n: int = 5):
    files = sorted(UPLOADS.glob("*_*"), key=lambda f: f.stat().st_mtime, reverse=True)[:n]
    return [f.name.split("_", 1)[0] for f in files]


def _stage(file_ids) -> "Path":
    job = WORK / uuid.uuid4().hex[:8]
    job.mkdir(parents=True, exist_ok=True)
    file_ids = list(file_ids or []) or _recent_ids()   # follow-up messages: use the latest uploads
    for fid in file_ids:
        fid = re.sub(r"[^a-f0-9]", "", str(fid))
        for f in (UPLOADS.glob(f"{fid}_*") if fid else []):
            shutil.copy(f, job / f.name.split("_", 1)[1])   # original filename, e.g. selfie.jpg
    return job


def run_python(code: str, file_ids: list | None = None) -> dict:
    job = _stage(file_ids)
    before = {p.name: p.stat().st_mtime_ns for p in job.iterdir()}
    (job / "_run.py").write_text(code)
    try:
        r = subprocess.run([sys.executable, "_run.py"], cwd=job, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"error": f"script timed out after {TIMEOUT}s"}
    outs = []
    for p in job.iterdir():
        if p.is_file() and p.name != "_run.py" and (p.name not in before or p.stat().st_mtime_ns != before[p.name]):
            dest = OUTPUTS / f"{p.stem}_{uuid.uuid4().hex[:6]}{p.suffix}"
            shutil.copy(p, dest)
            kind = "image" if p.suffix.lower() in IMG else "video" if p.suffix.lower() in VID else "file"
            outs.append({"name": dest.name, "url": f"/files/outputs/{dest.name}", "kind": kind})
    res = {"returncode": r.returncode, "stdout": redact(r.stdout[-3000:])[0], "stderr": redact(r.stderr[-3000:])[0],
           "new_files": [o["name"] for o in outs], "_outputs": outs}
    if r.returncode:
        res["error"] = "script failed (see stderr)"
    return res


def pip_install(packages: list) -> dict:
    pk = [str(p) for p in packages or []]
    if not pk or any(not re.fullmatch(r"[A-Za-z0-9_.\-\[\]=<>,]+", p) for p in pk):
        return {"error": "invalid package name(s)"}
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *pk], capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return {"error": "pip timed out"}
    return {"returncode": r.returncode, "output": (r.stdout + r.stderr)[-1500:]}
