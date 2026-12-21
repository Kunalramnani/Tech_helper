"""Agent loop: classify -> pick model -> run tool-calling loop -> fall back to the next model on failure."""
import base64
import json
import mimetypes
import time

from . import codetools, filereader, providers, router, video
from .providers import ProviderError
from .config import UPLOADS

MAX_TURNS = 10

CAPS = ("You CAN run Python with the run_python tool (pass the file_ids of attachments; they appear in the working "
        "directory under their original filenames; files you save there are returned to the user) and install libraries "
        "with pip_install (do not ask permission to install libraries; just install them). Attached files are copied "
        "into the script working folder automatically under their original names. When asked to process images, files or data, write and run the code yourself instead of "
        "telling the user to run it. " if codetools.ENABLED else
        "You cannot execute code here: if the user needs a script, write it and explain how to run it. ")

SYSTEM = CAPS + """You are TechHelper AI, an autonomous assistant for coding, writing, analysis and video editing.
For multi-step tasks, first call `plan` with a short list of steps, then do the work with tools, calling
`mark_done` after each finished step. For attached Terraform, Kubernetes YAML, Dockerfiles, pipelines or other text files, review the content given; if it says truncated, use read_attachment to read the rest before answering. Secret values are redacted as ***REDACTED*** - never ask for them. Videos are referenced by file id (given in the message); never invent ids.
Originals are never modified; edits produce new files. Finish with a concise summary of what you did and what the user got."""


def _obj(props: dict, req: list | None = None):
    return {"type": "object", "properties": props, "required": req or []}


def _tool(name, desc, params):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}


NUM = {"type": "number"}
TOOLS = [
    _tool("plan", "Declare the step list for a multi-step task.", _obj({"steps": {"type": "array", "items": {"type": "string"}}}, ["steps"])),
    _tool("mark_done", "Mark plan step N (1-based) as completed.", _obj({"step": {"type": "integer"}}, ["step"])),
    _tool("read_attachment", "Read an attached text/config/IaC file in chunks (offset, length), or a file inside an attached zip (member). Omit member on a zip to list it.",
          _obj({"file_id": {"type": "string"}, "member": {"type": "string"}, "offset": {"type": "integer"}, "length": {"type": "integer"}}, ["file_id"])),
    _tool("video_info", "Duration, fps, resolution, audio presence of an uploaded video.", _obj({"file_id": {"type": "string"}}, ["file_id"])),
    _tool("detect_silence", "Find silent ranges in a video's audio.", _obj({"file_id": {"type": "string"}, "noise_db": NUM, "min_silence": NUM}, ["file_id"])),
    _tool("remove_silence", "Cut silent parts and render a new mp4.", _obj({"file_id": {"type": "string"}, "noise_db": NUM, "min_silence": NUM, "padding": NUM}, ["file_id"])),
    _tool("export_edl", "Export a cut list (EDL) of non-silent parts for Premiere Pro / DaVinci Resolve.", _obj({"file_id": {"type": "string"}, "noise_db": NUM, "min_silence": NUM, "padding": NUM}, ["file_id"])),
    _tool("extract_frames", "Pull evenly spaced frames from a video so a vision model can see them.", _obj({"file_id": {"type": "string"}, "count": {"type": "integer"}}, ["file_id"])),
]
if codetools.ENABLED:
    TOOLS += [
        _tool("run_python", "Run a Python script on the user's machine (working dir has the attached files). Save outputs as files.",
              _obj({"code": {"type": "string"}, "file_ids": {"type": "array", "items": {"type": "string"}}}, ["code"])),
        _tool("pip_install", "Install Python packages with pip (e.g. rembg, pillow).",
              _obj({"packages": {"type": "array", "items": {"type": "string"}}}, ["packages"])),
    ]
VIDEO_FUNCS = {"read_attachment": filereader.read_attachment, "video_info": video.video_info, "detect_silence": video.detect_silence, "remove_silence": video.remove_silence,
               "export_edl": video.export_edl, "extract_frames": video.extract_frames,
               "run_python": codetools.run_python, "pip_install": codetools.pip_install}
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".py", ".js", ".ts", ".yaml", ".yml", ".log", ".tf", ".sh", ".html", ".css", ".sql"}


def _user_content(message: str, attachments: list, vision: bool, stats: dict | None = None):
    parts, text = [], message
    for a in attachments:
        if a["kind"] == "video":
            text += f"\n[Attached video: name={a['name']} file_id={a['id']}]"
        elif a["kind"] == "image":
            f = next(iter(UPLOADS.glob(f"{a['id']}_*")), None)
            if f and vision:
                mime = mimetypes.guess_type(f.name)[0] or "image/png"
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(f.read_bytes()).decode()}})
                text += f"\n[Attached image: name={a['name']} file_id={a['id']} (also available to run_python under this filename)]"
            else:
                text += (f"\n[Attached image: name={a['name']} file_id={a['id']}. The selected model cannot view images"
                         + ("; use run_python to process the file]" if codetools.ENABLED else "]"))
        else:
            f = next(iter(UPLOADS.glob(f"{a['id']}_*")), None)
            if f:
                section, n = filereader.prompt_section(f, a["name"], a["id"])
                text += "\n\n" + section
                if stats is not None:
                    stats["redacted"] = stats.get("redacted", 0) + n
    return ([{"type": "text", "text": text}] + parts) if parts else text


REASONS = {"quota": "token quota / credits used up", "rate": "rate limit", "auth": "API key rejected",
           "context": "context window exceeded", "model": "model unavailable", "transient": "service unavailable",
           "other": "error"}


class Work:
    """Everything achieved so far. Survives a model switch so the next model resumes instead of restarting."""
    def __init__(self):
        self.plan, self.done, self.log, self.outputs, self.partial = [], set(), [], [], ""

    def handoff(self, prev: str) -> str:
        t = [f"[HANDOFF] You are taking over a task from another model ({prev}) that ran out of tokens or became unavailable. "
             "Do NOT redo finished work and do NOT call `plan` again."]
        if self.plan:
            t.append("Plan status:\n" + "\n".join(f"{'DONE' if i + 1 in self.done else 'TODO'} {i + 1}. {st}"
                                                  for i, st in enumerate(self.plan)))
        if self.log:
            t.append("Tool calls already completed:\n" + "\n".join("- " + x for x in self.log[-15:]))
        if self.outputs:
            t.append("Files already created for the user: " + ", ".join(self.outputs))
        if self.partial:
            t.append("The previous model was partway through its final answer. Text so far:\n<<<\n"
                     + self.partial[-6000:] + "\n>>>\nContinue seamlessly from exactly where it stops.")
        t.append("Continue with the next unfinished step and finish the task.")
        return "\n\n".join(t)


def _with_handoff(content, extra: str):
    if isinstance(content, str):
        return content + "\n\n" + extra
    return list(content) + [{"type": "text", "text": extra}]


def _short(x, n=240):
    return (x if isinstance(x, str) else json.dumps(x, default=str))[:n]


def _loop(prov, model, messages, vision, att_ids=(), work=None):
    work = work or Work()
    cuts = 0
    for _ in range(MAX_TURNS):
        msg, finish = providers.chat_full(prov["provider"], model, messages, TOOLS)
        calls = msg.get("tool_calls") or []
        if finish == "length":                      # the model hit its output-token limit mid-reply
            cuts += 1
            if cuts > 6:
                raise ProviderError("context", "output keeps hitting the token limit")
            if calls:                               # a cut-off tool call is unusable: ask for a smaller step
                messages.append({"role": "user", "content": "Your last output was cut off at the token limit. "
                                 "Redo that step in smaller pieces."})
            else:                                   # cut-off text: keep it and ask to continue
                work.partial += msg.get("content") or ""
                messages.append({"role": "assistant", "content": msg.get("content") or ""})
                messages.append({"role": "user", "content": "Continue exactly where you stopped. Do not repeat anything."})
                yield {"type": "note", "text": "token limit reached mid-answer; continuing"}
            continue
        messages.append(msg)
        if not calls:
            text, work.partial = work.partial + (msg.get("content") or ""), ""
            return text
        extra_images = []
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            yield {"type": "tool", "name": name, "args": args, "status": "running"}
            try:
                if name == "plan":
                    work.plan = list(args.get("steps", []))
                    yield {"type": "plan", "steps": work.plan}
                    res = {"ok": True}
                elif name == "mark_done":
                    work.done.add(args.get("step"))
                    yield {"type": "progress", "done": args.get("step")}
                    res = {"ok": True}
                else:
                    if name == "run_python":
                        args["file_ids"] = list(dict.fromkeys(list(args.get("file_ids") or []) + list(att_ids)))
                    res = VIDEO_FUNCS[name](**args)
            except Exception as e:
                res = {"error": f"{type(e).__name__}: {e}"}
            if isinstance(res, dict) and res.get("images"):
                if vision:
                    extra_images = res["images"]
                res = {"text": res["text"] if vision else "Frames extracted but the selected model cannot view images."}
            if isinstance(res, dict) and res.get("_outputs"):
                for o in res.pop("_outputs"):
                    work.outputs.append(o["name"])
                    yield {"type": "output", "name": o["name"], "url": o["url"], "kind": o["kind"]}
            if isinstance(res, dict) and res.get("output_url"):
                work.outputs.append(res["output_name"])
                yield {"type": "output", "name": res["output_name"], "url": res["output_url"], "kind": res.get("kind", "file")}
            if name not in ("plan", "mark_done"):
                work.log.append(f"{name}({_short(args, 120)}) -> {_short(res)}")
            yield {"type": "tool", "name": name, "status": "error" if isinstance(res, dict) and "error" in res else "done"}
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(res)[:6000]})
        if extra_images:
            messages.append({"role": "user", "content": [{"type": "text", "text": "Frames from the video:"}] +
                             [{"type": "image_url", "image_url": {"url": u}} for u in extra_images]})
    return "Stopped: tool-turn limit reached."


def run(message: str, attachments: list, history: list):
    att_ids = [a["id"] for a in attachments]
    info = router.classify(message, attachments)
    cands, note = router.candidates(info["tier"], info["vision"])
    note = (note + " | " if note else "") + f"code execution {'ON' if codetools.ENABLED else 'OFF'}"
    yield {"type": "route", **info, "note": note}
    if not cands:
        yield {"type": "error", "message": "No models configured or all providers are cooling down. Add a provider in the dashboard."}
        return
    work, prev, reasons = Work(), None, []
    for cand in cands:
        if not providers.healthy(cand):               # cooled down earlier, possibly during this very task
            continue
        yield {"type": "model", "provider": cand["provider"]["name"], "model": cand["id"], "tier": cand["tier"]}
        use_vision = info["vision"] and cand["vision"]
        stats = {}
        user = _user_content(message, attachments, use_vision, stats)
        if stats.get("redacted") and not prev:
            yield {"type": "note", "text": f"{stats['redacted']} secret value(s) redacted before sending to the model"}
        if prev and (work.plan or work.log or work.outputs or work.partial):   # resuming: give the new model everything achieved so far
            user = _with_handoff(user, work.handoff(prev))
            yield {"type": "note", "text": f"resuming on {cand['id']} with progress from {prev}"}
        messages = [{"role": "system", "content": SYSTEM}] + [m for m in history if m.get("role") in ("user", "assistant")] + \
                   [{"role": "user", "content": user}]
        retries = 0
        while True:
            try:
                answer = yield from _loop(cand, cand["id"], messages, use_vision, att_ids, work)
                yield {"type": "final", "text": answer}
                return
            except ProviderError as e:
                if e.kind == "transient" and retries < 2:
                    retries += 1
                    time.sleep(2 * retries)
                    continue
                providers.mark_error(cand, e)
                reasons.append(f"{cand['id']}: {REASONS.get(e.kind, 'error')}")
                yield {"type": "fallback", "provider": cand["provider"]["name"], "model": cand["id"],
                       "error": f"{REASONS.get(e.kind, 'error')} - {str(e)[:140]}"}
                break
            except Exception as e:
                providers.mark_failed(cand["provider"]["id"], 60, cand["id"])
                reasons.append(f"{cand['id']}: {type(e).__name__}")
                yield {"type": "fallback", "provider": cand["provider"]["name"], "model": cand["id"], "error": str(e)[:200]}
                break
        prev = cand["id"]
    done = f" {len(work.outputs)} file(s) were already created (see Outputs)." if work.outputs else ""
    yield {"type": "error", "message": "All configured models failed (" + "; ".join(reasons) + ")." + done +
           " Add credits or another provider, then resend your request."}
