import json
import re
import uuid
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import agent, providers
from .config import OUTPUTS, ROOT, UPLOADS, load_providers, save_providers

app = FastAPI(title="TechHelper AI")
app.mount("/files/outputs", StaticFiles(directory=OUTPUTS), name="outputs")
app.mount("/files/uploads", StaticFiles(directory=UPLOADS), name="uploads")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    fid = uuid.uuid4().hex
    safe = re.sub(r"[^\w.\-]", "_", file.filename or "file")
    dest = UPLOADS / f"{fid}_{safe}"
    with dest.open("wb") as f:
        while chunk := await file.read(1024 * 1024):
            f.write(chunk)
    ext = Path(safe).suffix.lower()
    kind = "video" if ext in VIDEO_EXT else "image" if ext in IMAGE_EXT else "file"
    return {"id": fid, "name": file.filename, "kind": kind, "url": f"/files/uploads/{dest.name}"}


class ChatReq(BaseModel):
    message: str
    attachments: list[dict] = []
    history: list[dict] = []


@app.post("/api/chat")
def chat(req: ChatReq):
    def stream():
        try:
            for ev in agent.run(req.message, req.attachments, req.history):
                yield json.dumps(ev) + "\n"
        except Exception as e:
            yield json.dumps({"type": "error", "message": str(e)}) + "\n"
    return StreamingResponse(stream(), media_type="application/x-ndjson")


def _masked(p):
    key = p.get("api_key", "")
    return {**p, "api_key": "env var" if key.startswith("env:") else ("•••" + key[-4:] if len(key) > 4 else "")}


@app.get("/api/providers")
def list_providers():
    return [_masked(p) for p in load_providers()]


class ProviderReq(BaseModel):
    name: str
    base_url: str
    api_key: str
    models: list[dict]  # [{"id","tier","vision"}]


@app.post("/api/providers")
def add_provider(req: ProviderReq):
    if not req.models:
        raise HTTPException(400, "add at least one model")
    plist = load_providers()
    pid = re.sub(r"\W+", "-", req.name.lower()).strip("-") or uuid.uuid4().hex[:6]
    plist = [p for p in plist if p["id"] != pid]
    plist.append({"id": pid, "name": req.name, "base_url": req.base_url, "api_key": req.api_key, "models": req.models})
    save_providers(plist)
    return {"ok": True, "id": pid}


@app.delete("/api/providers/{pid}")
def delete_provider(pid: str):
    save_providers([p for p in load_providers() if p["id"] != pid])
    return {"ok": True}


@app.post("/api/providers/{pid}/test")
def test_provider(pid: str):
    p = next((p for p in load_providers() if p["id"] == pid), None)
    if not p or not p.get("models"):
        raise HTTPException(404, "provider not found")
    m = p["models"][0]
    mid = m if isinstance(m, str) else m["id"]
    try:
        r = providers.chat(p, mid, [{"role": "user", "content": "Reply with the single word: ok"}], timeout=30)
        providers.COOLDOWN.pop(pid, None)
        return {"ok": True, "model": mid, "reply": (r.get("content") or "")[:50]}
    except Exception as e:
        return {"ok": False, "model": mid, "error": str(e)[:300]}
