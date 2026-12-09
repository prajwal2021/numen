"""The shared AI usage line and console routing helpers (ai_usage.py, ai_routing.py)."""
import io
import json
import os
import sys
from types import SimpleNamespace

try:                                  # chatbot: modules at the top level
    import ai_routing
    import ai_usage
except ImportError:                   # KB Curation (app.*) and Numen (numen.*)
    try:
        from app import ai_routing, ai_usage
    except ImportError:
        from numen import ai_routing, ai_usage


def _line(capsys):
    out = capsys.readouterr().out.strip().splitlines()
    assert out and out[-1].startswith("AI_USAGE ")
    return json.loads(out[-1][len("AI_USAGE "):])


def test_anthropic_usage_line_splits_cache_writes_and_never_has_text(capsys):
    msg = SimpleNamespace(model="claude-opus-5-5", stop_reason="end_turn", content=[SimpleNamespace(type="text", text="secret")],
                          usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=30,
                                                cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=10, ephemeral_1h_input_tokens=20),
                                                service_tier="standard", inference_geo="global", speed=None))
    ai_usage.record(app="chatbot", project="k12", feature="stream_answer", model="claude-opus-5-5", message=msg, ms=1234.4)
    e = _line(capsys)
    assert (e["input"], e["output"], e["cache_read"], e["cache_write_5m"], e["cache_write_1h"]) == (10, 5, 100, 10, 20)
    assert e["provider"] == "anthropic" and e["ms"] == 1234 and e["stop"] == "end_turn" and "secret" not in json.dumps(e)


def test_cache_writes_without_a_split_use_the_requested_lifetime(capsys):
    ai_usage.record(app="a", project="p", feature="f", model="claude-haiku-5-5",
                    usage={"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 50}, write_ttl="1h")
    e = _line(capsys)
    assert e["cache_write_1h"] == 50 and e["cache_write_5m"] == 0


def test_openai_cached_tokens_are_split_out_of_the_prompt(capsys):
    resp = SimpleNamespace(model="gpt-4.1-2025-04-14", choices=[SimpleNamespace(finish_reason="stop")],
                           usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=20,
                                                 prompt_tokens_details=SimpleNamespace(cached_tokens=800)))
    ai_usage.record(app="numen", project="agt_1", feature="conversation", model="gpt-4.1", message=resp)
    e = _line(capsys)
    assert (e["provider"], e["input"], e["cache_read"], e["output"], e["stop"]) == ("openai", 200, 800, 20, "stop")


def test_the_current_call_names_the_project(capsys):
    token = ai_usage.current.set(("agt_9", "Ava", "CA123"))
    try:
        ai_usage.record(app="numen", project=None, feature="kb-answer", model="gpt-5.4-mini", usage={"prompt_tokens": 1})
    finally:
        ai_usage.current.reset(token)
    e = _line(capsys)
    assert (e["project"], e["project_name"], e["ref"]) == ("agt_9", "Ava", "CA123")


def test_recording_never_raises(monkeypatch):
    class Broken(io.StringIO):
        def write(self, s):
            raise OSError("disk full")
    monkeypatch.setattr(sys, "stdout", Broken())
    ai_usage.record(app="a", project="p", feature="f", model="m")


def _routing(tmp_path, monkeypatch, data):
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)
    monkeypatch.setenv("AI_ROUTING_FILE", str(path))
    return path


def test_project_choice_wins_over_the_app_default(tmp_path, monkeypatch):
    _routing(tmp_path, monkeypatch, {"apps": {"chatbot": {
        "default": {"provider": "anthropic", "anthropic": {"main": "claude-opus-5-5", "small": "claude-haiku-5-5"}},
        "projects": {"k12": {"provider": "openai", "openai": {"main": "gpt-4.1"}}}}}})
    assert ai_routing.choice("chatbot", "k12") == {"provider": "openai", "main": "gpt-4.1", "small": "gpt-4.1", "source": "project"}
    assert ai_routing.choice("chatbot", "lms")["main"] == "claude-opus-5-5"
    assert ai_routing.choice("numen", "x") is None


def test_changes_are_picked_up_without_a_restart(tmp_path, monkeypatch):
    path = _routing(tmp_path, monkeypatch, {"apps": {"kb-curation": {"default": {"provider": "openai", "openai": {"main": "gpt-4.1"}}}}})
    assert ai_routing.choice("kb-curation")["main"] == "gpt-4.1"
    path.write_text(json.dumps({"apps": {"kb-curation": {"default": {"provider": "openai", "openai": {"main": "gpt-5.4-mini"}}}}}))
    os.utime(path, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns + 10_000_000))
    assert ai_routing.choice("kb-curation")["main"] == "gpt-5.4-mini"


def test_bad_or_missing_files_and_keyless_providers_fall_back_to_the_app(tmp_path, monkeypatch):
    for bad in ("{not json", json.dumps([1]), json.dumps({"apps": {"a": {"default": {"provider": "openai", "openai": {"main": "claude-opus-5-5"}}}}}),
                json.dumps({"apps": {"a": {"default": {"provider": "mistral", "mistral": {"main": "x"}}}}})):
        _routing(tmp_path, monkeypatch, bad)
        assert ai_routing.choice("a") is None
    monkeypatch.setenv("AI_ROUTING_FILE", str(tmp_path / "missing.json"))
    assert ai_routing.choice("a") is None
    _routing(tmp_path, monkeypatch, {"apps": {"a": {"default": {"provider": "anthropic", "anthropic": {"main": "claude-opus-5-5"}}}}})
    assert ai_routing.choice("a", keys={"anthropic": False, "openai": True}) is None


def test_openai_reasoning_settings():
    assert ai_routing.openai_effort("gpt-4.1") is None and not ai_routing.is_reasoning_openai("gpt-4o-mini")
    assert ai_routing.openai_effort("gpt-5-nano") == "minimal" and ai_routing.openai_effort("gpt-5-mini-2025-08-07") == "minimal"
    assert ai_routing.openai_effort("gpt-5.4-mini") == "none" and ai_routing.openai_effort("gpt-5.6-luna") == "none"
    assert ai_routing.openai_effort("o3") == "low"
