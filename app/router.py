"""Task classification + model selection across all configured providers."""
import json
import re

from . import providers

TIERS = ["fast", "balanced", "deep"]

SYSTEM = """You route requests to AI models. Reply ONLY with JSON:
{"tier":"fast|balanced|deep","task_type":"chat|coding|creative|analysis|video_edit|vision","vision":true|false,"reason":"<12 words"}
fast = simple/quick. balanced = normal coding, writing, multi-step work, tool use. deep = hard reasoning, architecture, tricky bugs.
vision=true only if an image must be looked at (attached image, or asked to look at/describe video content)."""

DEEP = re.compile(r"\b(architect|root cause|security|threat model|prove|design (a|the) system|trade-?offs?)\b", re.I)
CODE = re.compile(r"(```|\b(code|script|function|bug|error|terraform|docker|kubernetes|pipeline|python|sql|debug)\b)", re.I)
VIDEO = re.compile(r"\b(video|silence|trim|cut|clip|subtitle|edl|premiere|resolve|render|export)\b", re.I)
IAC = re.compile(r"(\.(tf|tfvars|hcl|ya?ml|bicep|dockerfile)$|^dockerfile|^jenkinsfile|\.zip$)", re.I)
LOOK = re.compile(r"\b(look|describe|what('s| is) in|scene|thumbnail|frame)\b", re.I)
CREATIVE = re.compile(r"\b(story|poem|script for|caption|slogan|creative|lyrics|blog)\b", re.I)


def heuristic(text: str, attachments: list) -> dict:
    has_img = any(a["kind"] == "image" for a in attachments)
    has_vid = any(a["kind"] == "video" for a in attachments)
    if has_vid or VIDEO.search(text):
        return dict(tier="balanced", task_type="video_edit", vision=bool(has_img or (has_vid and LOOK.search(text))),
                    reason="video workflow needs tool use")
    if DEEP.search(text) or len(text) > 5000:
        return dict(tier="deep", task_type="analysis", vision=has_img, reason="complex reasoning keywords")
    if CODE.search(text) or any(IAC.search(a.get("name", "")) for a in attachments):
        return dict(tier="balanced", task_type="coding", vision=has_img, reason="coding/technical request")
    if CREATIVE.search(text):
        return dict(tier="balanced", task_type="creative", vision=has_img, reason="creative writing request")
    return dict(tier="fast" if not has_img else "balanced", task_type="vision" if has_img else "chat",
                vision=has_img, reason="short simple request")


def classify(text: str, attachments: list) -> dict:
    base = heuristic(text, attachments)
    base["source"] = "heuristic"
    fast = [e for e in providers.registry() if e["tier"] == "fast" and providers.healthy(e)]
    if not fast:
        return base
    summary = f"{text[:3000]}\n[attachments: {[a['kind'] + ':' + a.get('name', '') for a in attachments]}]"
    try:
        msg = providers.chat(fast[0]["provider"], fast[0]["id"],
                             [{"role": "system", "content": SYSTEM}, {"role": "user", "content": summary}], timeout=30)
        data = json.loads(re.search(r"\{.*\}", msg.get("content") or "", re.S).group(0))
        if data.get("tier") in TIERS:
            data["vision"] = bool(data.get("vision")) or base["vision"]
            data["source"] = "llm"
            data.setdefault("task_type", base["task_type"])
            return data
    except Exception:
        pass
    return base


def candidates(tier: str, vision: bool) -> tuple[list, str]:
    """Ordered (entries, note). Closest tier first; vision-capable only if vision is needed."""
    entries = [e for e in providers.registry() if providers.healthy(e)]
    note = ""
    if vision:
        v = [e for e in entries if e["vision"]]
        if v:
            entries = v
        else:
            note = "no vision-capable model configured; using text-only model"
    idx = TIERS.index(tier)
    entries.sort(key=lambda e: (abs(TIERS.index(e["tier"]) - idx), TIERS.index(e["tier"]) < idx))
    return entries, note
