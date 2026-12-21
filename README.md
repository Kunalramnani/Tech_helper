# TechHelper AI

[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions)

A self-hosted **multi-model AI agent** with a chat UI and a video-editing toolkit. It accepts **any OpenAI-compatible
provider** (base URL + API key), picks the right model for every request, **fails over to another model when one runs out
of tokens or credits, and resumes the task where it left off.**

## Features
- **Automatic model routing** - classifies each request (task type, difficulty, vision needed) and chooses the closest-tier
  model across all configured providers. A live dashboard shows which model was chosen and why.
- **Failover with resume** - classifies provider errors (quota, rate limit, bad key, unavailable model, context overflow,
  transient). Cools down only what failed, hands the next model the plan, completed tool calls, created files and any
  half-written answer. Output cut off by a token limit is continued automatically.
- **Tool-using agent** - plan/progress tracking, FFmpeg video tools (silence detection and removal, frame sampling,
  CMX3600 EDL export for Premiere Pro / DaVinci Resolve), optional sandboxed-by-working-directory Python execution.
- **DevOps file review** - attach Terraform (`.tf`, `.tfvars`, `.hcl`), Kubernetes/Helm YAML, Bicep, Dockerfiles, Jenkinsfiles,
  scripts and configs, or a **zip of a whole repo**. Large files are paged via a `read_attachment` tool. **Secrets are redacted
  before anything is sent to a provider** (passwords, tokens, cloud keys, private keys); references like `var.x` or
  `secretName:` are kept so the review still makes sense. State files, `.env` and private keys are never sent.
- **Multimodal chat UI** - attach videos, images and text/code files; streamed progress events (NDJSON).
- **Ops-ready** - Dockerfile (non-root, healthcheck), docker-compose, GitHub Actions CI, 38 offline tests.

## Architecture
```
Browser (chat UI + dashboard)
   |  POST /api/chat  (NDJSON event stream)         POST /api/upload
   v
FastAPI --> agent.run()
              |-- router.classify()    fast model -> {task, tier, vision}  (keyword fallback)
              |-- router.candidates()  all providers, ordered by tier fit, vision-capable first
              |-- _loop()              OpenAI-style tool-calling loop
              |       tools: plan, mark_done, video_*, export_edl, [run_python, pip_install]
              |-- Work{plan, log, files, partial}  -> handoff text for the next model
              '-- providers.chat_full() -> ProviderError(kind) -> per-provider / per-model cooldown
```

## Run
**Docker (recommended)**
```bash
cp providers.example.json providers.json   # add your base URLs + API keys
docker compose up --build                  # http://localhost:8000
```
**Local (Python 3.11+, FFmpeg on PATH)**: run `run.bat` (Windows) or `./run.sh`.

Add models in the UI (**Add provider**) or in `providers.json`: one line per model as `model_id | tier | vision`
(tier = fast / balanced / deep). Use `env:NAME` as `api_key` to read a key from `.env`.

## Test
```bash
pip install -r requirements-dev.txt && pytest -q
```

## Security notes
- Secret redaction is best-effort pattern matching, not a guarantee. Review sensitive files first; set `REDACT_SECRETS=0` to disable.
- Binds to localhost only. API keys are stored in `providers.json` (git-ignored) - never commit it.
- `ALLOW_CODE_EXEC=1` lets the model run Python on the host with your permissions. It is **off by default**, and inside
  Docker it runs as a non-root user. Enable only on machines you trust.

## Limitations / roadmap
- Replies are not token-streamed, so a request that dies mid-flight loses only that one reply (finished steps are kept).
- Speech-to-text (subtitles), an approval step before export, auth for multi-user use, and persistent agent memory are next.
