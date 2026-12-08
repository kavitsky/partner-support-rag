"""Load the agent prompt and turn the description file into the tool list the model sees."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ROOT / "prompts" / "agent"


def load_system(version: str) -> str:
    path = PROMPTS / version / "system.txt"
    if not path.exists():
        raise FileNotFoundError(f"Prompt not found: prompts/agent/{version}/system.txt")
    return path.read_text(encoding="utf-8").strip()


def load_descriptions(version: str) -> dict:
    path = PROMPTS / f"tools-{version}.json"
    if not path.exists():
        raise FileNotFoundError(f"Tool descriptions not found: prompts/agent/tools-{version}.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _strip_titles(node) -> None:
    """Pydantic puts a title on every schema node. The model should see our descriptions, not those titles."""
    if isinstance(node, dict):
        node.pop("title", None)
        for value in node.values():
            _strip_titles(value)
    elif isinstance(node, list):
        for value in node:
            _strip_titles(value)


def tool_specs(descriptions: dict, arg_models: dict[str, type[BaseModel]]) -> list[dict]:
    """One OpenAI tool spec per model. A missing description is an error: the model would otherwise see a bare name."""
    specs = []
    for name, model in arg_models.items():
        entry = descriptions.get(name) or {}
        if not entry.get("description"):
            raise ValueError(f"missing description for {name}")
        schema = model.model_json_schema()
        _strip_titles(schema)
        documented = entry.get("params") or {}
        for prop, spec in schema.get("properties", {}).items():
            text = documented.get(prop)
            if not text:
                raise ValueError(f"missing description for {name}.{prop}")
            spec["description"] = text
        schema["additionalProperties"] = False
        specs.append({
            "type": "function",
            "function": {"name": name, "description": entry["description"], "parameters": schema},
        })
    return specs
