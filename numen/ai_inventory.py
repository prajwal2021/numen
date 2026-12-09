"""What the Compass Operations Console needs to list Numen: its agents and the conversation model each one is set
to in Numen. The Compass AI-usage collector runs `python -m numen.ai_inventory` now and then and reads the JSON it
prints. Settings only: no AI calls."""

from __future__ import annotations

import json

from . import ai_routing, store
from .models import Agent


def inventory() -> dict:
    s = store.get_settings()
    agents = sorted(store.list_all(Agent), key=lambda a: a.name.lower())
    return {
        "app": "numen",
        "keys": {"anthropic": bool(s.anthropic_api_key), "openai": bool(s.openai_api_key)},
        "roles": ["main"],
        "default": None,      # every Numen agent has its own model; there is no app-wide one
        "projects": [{"id": a.id, "name": a.name, "prompt_tokens": None, "own_model": a.llm.model,
                      "own_provider": ai_routing.provider_of(a.llm.model)} for a in agents],
    }


if __name__ == "__main__":
    print("AI_INVENTORY " + json.dumps(inventory(), separators=(",", ":")))
