import json
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

ROOT = Path(__file__).resolve().parent.parent
UPLOADS = ROOT / "data" / "uploads"
OUTPUTS = ROOT / "data" / "outputs"
PROVIDERS_FILE = ROOT / "providers.json"
for d in (UPLOADS, OUTPUTS):
    d.mkdir(parents=True, exist_ok=True)


def resolve_key(v: str) -> str:
    if isinstance(v, str) and v.startswith("env:"):
        return os.getenv(v[4:], "")
    return v or ""


def load_providers() -> list[dict]:
    if not PROVIDERS_FILE.exists():
        return []
    try:
        return json.loads(PROVIDERS_FILE.read_text())
    except json.JSONDecodeError:
        return []


def save_providers(providers: list[dict]) -> None:
    PROVIDERS_FILE.write_text(json.dumps(providers, indent=2))
