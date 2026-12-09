"""One log line per Claude call, so the Compass Operations Console can show what each app, agent and job spends.

Every call prints ``AI_USAGE {json}`` to standard output. The Compass AI-usage collector reads those lines from the
container log once a minute; nothing is sent anywhere from here. The line carries token counts, the model, timing
and which app, agent and job made the call, never any prompt or answer text. Recording never raises: a problem
here must not break an answer.
"""

from __future__ import annotations

import contextvars
import json
import sys
import uuid
from datetime import datetime, timezone

MARK = "AI_USAGE "

#: (project, project name, ref) for calls made while serving something, e.g. one phone call to one agent. A call
#: to ``record`` without a project uses it, so code deep inside the work need not know who it is working for.
current = contextvars.ContextVar("ai_usage_current", default=None)


def _int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _field(obj, name):
    if obj is None:
        return None
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def usage_fields(usage, write_ttl: str = "5m") -> dict:
    """Token counts from an Anthropic ``usage`` object (or a dict with the same names).

    Cache writes are split by lifetime because a 1-hour write costs more than a 5-minute one. When the response
    has no split, every write is counted at ``write_ttl``, the lifetime the caller asked for.
    """
    written = _int(_field(usage, "cache_creation_input_tokens"))
    split = _field(usage, "cache_creation")
    if split is not None:
        w1h = _int(_field(split, "ephemeral_1h_input_tokens"))
        w5m = _int(_field(split, "ephemeral_5m_input_tokens"))
        if w1h + w5m < written:                       # a split that leaves some out: the rest at the asked lifetime
            if write_ttl == "1h":
                w1h = written - w5m
            else:
                w5m = written - w1h
    elif write_ttl == "1h":
        w1h, w5m = written, 0
    else:
        w1h, w5m = 0, written
    return {
        "input": _int(_field(usage, "input_tokens")),
        "output": _int(_field(usage, "output_tokens")),
        "cache_read": _int(_field(usage, "cache_read_input_tokens")),
        "cache_write_5m": w5m,
        "cache_write_1h": w1h,
        "service_tier": _field(usage, "service_tier"),
        "geo": _field(usage, "inference_geo"),
        "speed": _field(usage, "speed"),
    }


def openai_usage_fields(usage) -> dict:
    """Token counts from an OpenAI ``usage`` object or dict (chat completions or embeddings).

    OpenAI counts cached input inside ``prompt_tokens``; it is split out here so that ``input`` always means
    input billed at the full rate, the same as for Anthropic.
    """
    prompt = _int(_field(usage, "prompt_tokens") if _field(usage, "prompt_tokens") is not None else _field(usage, "input_tokens"))
    details = _field(usage, "prompt_tokens_details") or _field(usage, "input_tokens_details")
    cached = min(prompt, _int(_field(details, "cached_tokens")))
    output = _field(usage, "completion_tokens")
    return {
        "input": prompt - cached,
        "output": _int(output if output is not None else _field(usage, "output_tokens")),
        "cache_read": cached, "cache_write_5m": 0, "cache_write_1h": 0,
        "service_tier": None, "geo": None, "speed": None,
    }


def record(*, app: str, project: str | None, feature: str, model: str, usage=None, message=None, ms: float | None = None,
           ok: bool = True, error: str | None = None, project_name: str | None = None, ref: str | None = None,
           write_ttl: str = "5m", provider: str | None = None, kind: str = "chat") -> None:
    """Print one usage line. ``message`` is an Anthropic or OpenAI response: its model and usage are used when given."""
    try:
        if not project and current.get():
            project, ctx_name, ctx_ref = current.get()
            project_name = project_name or ctx_name
            ref = ref or ctx_ref
        provider = provider or ("anthropic" if (model or "").startswith("claude-") else "openai")
        stop = None
        if message is not None:
            usage = usage if usage is not None else getattr(message, "usage", None)
            model = getattr(message, "model", None) or model
            stop = getattr(message, "stop_reason", None)
            if stop is None and getattr(message, "choices", None):
                stop = getattr(message.choices[0], "finish_reason", None)
        fields = openai_usage_fields(usage) if provider == "openai" else usage_fields(usage, write_ttl)
        line = {
            "v": 1,
            "id": uuid.uuid4().hex,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "app": app,
            "project": project or "unknown",
            "project_name": project_name,
            "feature": feature or "unknown",
            "provider": provider,
            "kind": kind,
            "model": model,
            **fields,
            "ms": round(ms) if ms is not None else None,
            "ok": bool(ok),
            "stop": stop,
            "error": (error or None) and str(error)[:120],
            "ref": ref,
        }
        sys.stdout.write(MARK + json.dumps(line, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - recording must never break a call
        pass
