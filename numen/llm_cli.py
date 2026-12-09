"""Server helper: install the Anthropic key and move agents between OpenAI and Claude.

Run inside the backend container (deploy/numen-llm does that for you):

  python -m numen.llm_cli status                 keys set, and each agent's model
  python -m numen.llm_cli set-anthropic-key      asks for the key (hidden), checks it, saves it
  python -m numen.llm_cli use claude [AGENT_ID]  every agent (or one) on Claude Opus 5.5
  python -m numen.llm_cli use openai [AGENT_ID]  back on OpenAI (gpt-4.1, or --model)

The OpenAI key stays set either way: document knowledge bases always use it, and switching
back to OpenAI needs nothing but `use openai`. Every change is written to the audit log.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from . import audit, integrations, store
from .models import Agent

CLAUDE_MODEL = "claude-opus-5-5"
OPENAI_MODEL = "gpt-4.1"


def _mask(key: str) -> str:
    return f"set (…{key[-4:]})" if key else "not set"


def status() -> int:
    s = store.get_settings()
    print(f"OpenAI key:    {_mask(s.openai_api_key)}")
    print(f"Anthropic key: {_mask(s.anthropic_api_key)}")
    print()
    for a in store.list_all(Agent):
        print(f"  {a.id}  {a.llm.model:18s} {a.name}")
    return 0


def set_anthropic_key() -> int:
    if sys.stdin.isatty():
        key = getpass.getpass("Paste the Anthropic API key (hidden), then Enter: ").strip()
    else:
        key = sys.stdin.readline().strip()
    if not key.startswith("sk-ant-"):
        print("That doesn't look like an Anthropic key (they start with sk-ant-). Nothing saved.")
        return 1
    stored = store.get_stored_settings()
    previous = stored.anthropic_api_key
    stored.anthropic_api_key = key
    store.save_settings(stored)
    check = asyncio.run(integrations.anthropic_check())
    if not check["ok"]:
        stored.anthropic_api_key = previous
        store.save_settings(stored)
        print(f"Anthropic refused the key ({check['detail']}). Nothing saved.")
        return 1
    audit.record("admin", "Anthropic API key set (server helper)", target="settings")
    print(f"Saved and checked: the key works with {CLAUDE_MODEL}.")
    return 0


def use(provider: str, agent_id: str | None, model: str | None) -> int:
    model = model or (CLAUDE_MODEL if provider == "claude" else OPENAI_MODEL)
    if model.startswith("claude-") != (provider == "claude"):
        print(f"{model} isn't a {provider} model.")
        return 1
    s = store.get_settings()
    if provider == "claude":
        if not s.anthropic_api_key:
            print("Set the Anthropic key first: set-anthropic-key")
            return 1
        check = asyncio.run(integrations.anthropic_check())
        if not check["ok"]:
            print(f"The Anthropic key doesn't work ({check['detail']}). Nothing changed.")
            return 1
    elif not s.openai_api_key:
        print("The OpenAI key isn't set. Nothing changed.")
        return 1
    agents = [a for a in store.list_all(Agent) if agent_id in (None, a.id)]
    if not agents:
        print(f"No agent {agent_id}.")
        return 1
    for a in agents:
        old = a.llm.model
        if old == model:
            print(f"  {a.name}: already {model}")
            continue
        a.llm.model = model
        a.llm = type(a.llm).model_validate(a.llm.model_dump())  # provider follows the model
        store.save(a)
        audit.record("admin", f"{a.name}: language model {old} -> {model} (server helper)", target=a.id)
        print(f"  {a.name}: {old} -> {model}")
    print("New calls use it straight away; calls in progress keep their model.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="numen-llm", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("set-anthropic-key")
    u = sub.add_parser("use")
    u.add_argument("provider", choices=["claude", "openai"])
    u.add_argument("agent_id", nargs="?")
    u.add_argument("--model")
    args = p.parse_args(argv)
    if args.cmd == "status":
        return status()
    if args.cmd == "set-anthropic-key":
        return set_anthropic_key()
    return use(args.provider, args.agent_id, args.model)


if __name__ == "__main__":
    sys.exit(main())
