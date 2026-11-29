import json


class AssistantEventHandler:
    """Turns Nova Sonic output events into conversation reactions."""

    def __init__(self, voice_conversation):
        self.voice_conversation = voice_conversation

    def on_assistant_output_event(self, event: dict):
        """Call this for every output event you receive from Nova Sonic."""
        if self._is_interruption_event(event):
            self.voice_conversation.register_interruption()

    @staticmethod
    def _is_interruption_event(event: dict) -> bool:
        """Nova Sonic signals an interruption as a text output event whose content is {"interrupted": true}."""
        text_output = event.get("event", {}).get("textOutput")
        if not text_output:
            return False

        try:
            payload = json.loads(text_output.get("content", ""))
        except (TypeError, json.JSONDecodeError):
            return False  # ordinary assistant text, not a signal

        return isinstance(payload, dict) and payload.get("interrupted") is True