"""Offline tests (no API keys, no network): routing, failover, resume, error classification."""
import json

import pytest

from app import agent, providers, router
from app.providers import ProviderError


def tool_call(name, args, cid):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def entries():
    p = lambda i: {"id": i, "name": i.upper(), "base_url": "x", "api_key": "k"}
    return [dict(provider=p("a"), id="a-deep", tier="deep", vision=False),
            dict(provider=p("b"), id="b-bal", tier="balanced", vision=False),
            dict(provider=p("c"), id="c-fast", tier="fast", vision=False)]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(providers, "registry", entries)
    monkeypatch.setattr(router, "classify", lambda t, a: dict(tier="deep", task_type="chat", vision=False, reason="t", source="test"))
    monkeypatch.setattr(agent.time, "sleep", lambda s: None)
    providers.COOLDOWN.clear()
    yield
    providers.COOLDOWN.clear()


def run(msg="task"):
    return list(agent.run(msg, [], []))


def test_quota_exhausted_switches_model_and_resumes(monkeypatch):
    calls, first_b = {"a": 0}, {}

    def fake(provider, model, messages, tools=None, timeout=180):
        if model == "a-deep":
            calls["a"] += 1
            if calls["a"] == 1:
                return tool_call("plan", {"steps": ["one", "two"]}, "1"), "tool_calls"
            if calls["a"] == 2:
                return tool_call("mark_done", {"step": 1}, "2"), "tool_calls"
            raise ProviderError("quota", "insufficient_quota")
        first_b.setdefault("msg", messages[-1]["content"])
        return {"role": "assistant", "content": "finished"}, "stop"

    monkeypatch.setattr(providers, "chat_full", fake)
    evs = run()
    assert evs[-1] == {"type": "final", "text": "finished"}
    assert "[HANDOFF]" in first_b["msg"] and "DONE 1. one" in first_b["msg"] and "TODO 2. two" in first_b["msg"]
    # provider A is cooled down, so the next request skips it
    models = [e["model"] for e in run() if e["type"] == "model"]
    assert "a-deep" not in models


def test_token_limit_truncation_is_continued_then_handed_off(monkeypatch):
    n = {"i": 0}

    def fake(provider, model, messages, tools=None, timeout=180):
        n["i"] += 1
        if model == "a-deep":
            if n["i"] <= 2:
                return {"role": "assistant", "content": f"part{n['i']} "}, "length"
            raise ProviderError("rate", "429", 30)
        assert "part1 part2" in messages[-1]["content"]
        return {"role": "assistant", "content": "end"}, "stop"

    monkeypatch.setattr(providers, "chat_full", fake)
    assert run()[-1]["text"] == "part1 part2 end"


def test_transient_error_is_retried_on_same_model(monkeypatch):
    n = {"i": 0}

    def fake(provider, model, messages, tools=None, timeout=180):
        n["i"] += 1
        if n["i"] <= 2:
            raise ProviderError("transient", "503")
        return {"role": "assistant", "content": "ok"}, "stop"

    monkeypatch.setattr(providers, "chat_full", fake)
    evs = run()
    assert evs[-1]["text"] == "ok" and not any(e["type"] == "fallback" for e in evs)


def test_model_unavailable_only_cools_that_model(monkeypatch):
    def fake(provider, model, messages, tools=None, timeout=180):
        if model == "a-deep":
            raise ProviderError("model", "not available for this API key")
        return {"role": "assistant", "content": "b"}, "stop"

    monkeypatch.setattr(providers, "chat_full", fake)
    assert run()[-1]["text"] == "b"
    by_id = {e["id"]: providers.healthy(e) for e in entries()}
    assert by_id == {"a-deep": False, "b-bal": True, "c-fast": True}


def test_all_models_failing_reports_reasons(monkeypatch):
    def fake(*a, **k):
        raise ProviderError("quota", "no credits")

    monkeypatch.setattr(providers, "chat_full", fake)
    last = run()[-1]
    assert last["type"] == "error" and "quota" in last["message"]


@pytest.mark.parametrize("status,body,kind", [
    (429, "You exceeded your current quota, check billing", "quota"),
    (429, "Rate limit reached. Please retry in 12s", "rate"),
    (402, "Insufficient Balance", "quota"),
    (403, '{"code":"user_model_access_denied","message":"model not available for this API key"}', "model"),
    (400, "This model's maximum context length is 8192 tokens", "context"),
    (401, "bad key", "auth"),
    (503, "overloaded", "transient"),
])
def test_error_classification(status, body, kind):
    assert providers._classify(status, body, {}).kind == kind


def test_heuristic_routing():
    assert router.heuristic("hi", [])["tier"] == "fast"
    assert router.heuristic("write a terraform script", [])["tier"] == "balanced"
    assert router.heuristic("security review of this design", [])["tier"] == "deep"
    assert router.heuristic("remove silence", [{"kind": "video"}])["task_type"] == "video_edit"
