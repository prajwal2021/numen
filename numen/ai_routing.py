"""Which AI provider and model an app, agent or job uses, as chosen in the Compass Operations Console.

The console writes ``routing.json`` into a folder on the host that every app mounts read-only (``AI_ROUTING_FILE``,
default ``/run/ai-control/routing.json``). The file is read on every call and parsed again only when it changes, so
a switch in the console takes effect on the next request without a restart.

No file, an unreadable file, no entry for this app, or an entry whose provider has no key here all mean the same
thing: the app keeps its own settings (its .env or its database), exactly as before this file existed.

File shape::

    {"version": 1, "apps": {"chatbot": {
        "default":  {"provider": "anthropic", "anthropic": {"main": "claude-opus-5-5", "small": "claude-haiku-5-5"},
                     "openai": {"main": "gpt-4.1", "small": "gpt-4.1-mini"}},
        "projects": {"k12": {...same shape...}}}}}

A project entry replaces the app default for that project. ``main`` does the real work (answers, articles,
conversations); ``small`` does quick jobs (routing, sorting, yes/no checks) and falls back to ``main``.
"""

from __future__ import annotations

import json
import os
import re
import threading

PATH = os.getenv("AI_ROUTING_FILE", "/run/ai-control/routing.json")
PROVIDERS = ("anthropic", "openai")
_MODEL = re.compile(r"^[a-z0-9][a-z0-9.\-]{1,63}$")

_lock = threading.Lock()
_cache: dict = {"key": None, "data": {}}


def _load(path: str | None = None) -> dict:
    path = path or os.getenv("AI_ROUTING_FILE", PATH)
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (path, st.st_mtime_ns, st.st_size)
    with _lock:
        if _cache["key"] == key:
            return _cache["data"]
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    with _lock:
        _cache["key"], _cache["data"] = key, data
    return data


def provider_of(model: str | None) -> str | None:
    if not model:
        return None
    return "anthropic" if model.startswith("claude-") else "openai"


def _valid(provider: str, model) -> bool:
    return isinstance(model, str) and bool(_MODEL.match(model)) and provider_of(model) == provider


def choice(app: str, project: str | None = None, keys: dict | None = None) -> dict | None:
    """The console's choice for ``project`` in ``app``: {"provider", "main", "small", "source"}, or None.

    ``keys`` maps provider -> whether this app has that provider's key; a choice whose key is missing is ignored
    so the app never switches to a provider it cannot call.
    """
    try:
        app_cfg = ((_load().get("apps") or {}).get(app)) or {}
        projects = app_cfg.get("projects") or {}
        entry, source = (projects.get(project), "project") if project and projects.get(project) else (app_cfg.get("default"), "default")
        if not isinstance(entry, dict):
            return None
        provider = entry.get("provider")
        if provider not in PROVIDERS or (keys is not None and not keys.get(provider)):
            return None
        models = entry.get(provider) or {}
        main = models.get("main")
        if not _valid(provider, main):
            return None
        small = models.get("small") if _valid(provider, models.get("small")) else main
        return {"provider": provider, "main": main, "small": small, "source": source}
    except Exception:  # noqa: BLE001 - a bad file must never stop an answer
        return None


def is_reasoning_openai(model: str) -> bool:
    """OpenAI models that think before answering: they take no temperature and count thinking in the token cap."""
    return model.startswith(("gpt-5", "o1", "o3", "o4"))


def openai_effort(model: str) -> str | None:
    """The lightest thinking setting each OpenAI reasoning family accepts (None for the GPT-4 families)."""
    if not is_reasoning_openai(model):
        return None
    if model.startswith(("o1", "o3", "o4")) or "-pro" in model:
        return "low"
    if re.match(r"^gpt-5(-mini|-nano)?(-\d{4}-\d{2}-\d{2})?$", model):
        return "minimal"                      # the first GPT-5 models: minimal, low, medium, high
    return "none"                             # GPT-5.1 and later: none, low, medium, high
