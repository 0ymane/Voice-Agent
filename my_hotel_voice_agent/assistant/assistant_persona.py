"""Who the assistant is: its instructions, its tools, its voice."""
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class AssistantPersona:
    instructions: str
    tools: tuple
    voice_id: str


def tool(name: str, description: str, properties: dict, required: tuple = ()) -> dict:
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return {
        "toolSpec": {
            "name": name,
            "description": description,
            "inputSchema": {"json": json.dumps(schema)},
        }
    }
