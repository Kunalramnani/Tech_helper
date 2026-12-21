"""Talks to ANY OpenAI-compatible endpoint and classifies failures so the agent can fail over and resume."""
import re
import time

import httpx

from .config import load_providers, resolve_key

COOLDOWN = {}  # "provider" or "provider::model" -> unix time until which it is skipped

QUOTA = re.compile(r"quota|billing|insufficient|credit|balance|payment|spend limit|usage limit|exhaust|out of (tokens|funds)", re.I)
CONTEXT = re.compile(r"context.{0,20}(length|window)|maximum context|too many tokens|prompt is too long|reduce the length", re.I)
MODEL = re.compile(r"model.{0,60}(not found|not available|does not exist|invalid|access)|invalid model|unknown model|user_model_access", re.I)
RETRY_IN = re.compile(r"(?:retry[^0-9]{0,20}|retrydelay\"?:\s*\"?)(\d+(?:\.\d+)?)\s*s", re.I)


class ProviderError(RuntimeError):
    """kind: quota | rate | auth | context | model | transient | other"""
    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind, self.retry_after = kind, retry_after


def _classify(status: int, text: str, headers) -> ProviderError:
    t = text[:600]
    ra = None
    try:
        ra = float(headers.get("retry-after")) if headers.get("retry-after") else None
    except ValueError:
        ra = None
    if ra is None and (m := RETRY_IN.search(t)):
        ra = float(m.group(1))
    if status == 401:
        return ProviderError("auth", t)
    if status == 402:
        return ProviderError("quota", t)
    if status == 429:
        if ra is not None and ra <= 120:
            return ProviderError("rate", t, ra)
        return ProviderError("quota" if QUOTA.search(t) else "rate", t, ra)
    if status in (400, 403, 404):
        if CONTEXT.search(t):
            return ProviderError("context", t)
        if QUOTA.search(t) and status != 404:
            return ProviderError("quota", t)
        if MODEL.search(t) or status == 404:
            return ProviderError("model", t)
    if status >= 500 or status in (408, 409):
        return ProviderError("transient", t)
    return ProviderError("other", t)


def chat_full(provider: dict, model: str, messages: list, tools: list | None = None, timeout: int = 180):
    """Returns (message_dict, finish_reason). Raises ProviderError with a classified kind."""
    url = provider["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {resolve_key(provider.get('api_key', ''))}", "Content-Type": "application/json"}
    body = {"model": model, "messages": messages}
    if tools:
        body["tools"] = tools
    try:
        r = httpx.post(url, json=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        raise ProviderError("transient", f"{type(e).__name__}: {e}")
    if r.status_code >= 400:
        err = _classify(r.status_code, r.text, r.headers)
        raise ProviderError(err.kind, f"{provider['name']} {r.status_code}: {str(err)[:250]}", err.retry_after)
    try:
        choice = r.json()["choices"][0]
        return choice["message"], choice.get("finish_reason")
    except (KeyError, IndexError, ValueError):
        raise ProviderError("other", f"{provider['name']}: unexpected response: {r.text[:200]}")


def chat(provider: dict, model: str, messages: list, tools: list | None = None, timeout: int = 180) -> dict:
    return chat_full(provider, model, messages, tools, timeout)[0]


def registry() -> list[dict]:
    """Flat list of every (provider, model) the user configured."""
    out = []
    for p in load_providers():
        for m in p.get("models", []):
            m = {"id": m} if isinstance(m, str) else m
            out.append({"provider": p, "id": m["id"], "tier": m.get("tier", "balanced"),
                        "vision": bool(m.get("vision", False))})
    return out


def mark_failed(provider_id: str, seconds: float = 60, model: str | None = None):
    COOLDOWN[f"{provider_id}::{model}" if model else provider_id] = time.time() + seconds


def mark_error(entry: dict, err: ProviderError):
    """Cool down the right thing for the kind of failure (whole provider vs one model)."""
    pid, mid = entry["provider"]["id"], entry["id"]
    if err.kind in ("quota", "auth"):
        mark_failed(pid, max(err.retry_after or 0, 3600))      # key/credits problem: whole provider
    elif err.kind == "rate":
        mark_failed(pid, err.retry_after or 60)
    elif err.kind == "model":
        mark_failed(pid, 3600, mid)                              # only this model is unavailable
    elif err.kind == "transient":
        mark_failed(pid, 60)
    elif err.kind == "other":
        mark_failed(pid, 60, mid)
    # "context": nothing cooled down; the next model simply gets the request


def healthy(entry: dict) -> bool:
    now = time.time()
    return COOLDOWN.get(entry["provider"]["id"], 0) < now and COOLDOWN.get(f"{entry['provider']['id']}::{entry['id']}", 0) < now
