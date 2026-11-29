"""The Nova Sonic wire format. Nothing here knows about conversations or hotels."""
import base64
import json

CALLER_AUDIO_SAMPLE_RATE = 16000      # what the caller says
ASSISTANT_AUDIO_SAMPLE_RATE = 24000   # what the assistant says
SAMPLE_SIZE_BITS = 16
CHANNEL_COUNT = 1

MAX_TOKENS = 1024
TOP_P = 0.9
TEMPERATURE = 0.7

SYSTEM, USER, ASSISTANT, TOOL = "SYSTEM", "USER", "ASSISTANT", "TOOL"
SPECULATIVE = "SPECULATIVE"

PLAIN_TEXT = {"mediaType": "text/plain"}


def _event(name: str, **body) -> str:
    return json.dumps({"event": {name: body}})


# --- Session and prompt -------------------------------------------------

def session_start() -> str:
    return _event(
        "sessionStart",
        inferenceConfiguration={"maxTokens": MAX_TOKENS, "topP": TOP_P, "temperature": TEMPERATURE},
    )


def prompt_start(prompt_name: str, tools, voice_id: str) -> str:
    return _event(
        "promptStart",
        promptName=prompt_name,
        textOutputConfiguration=PLAIN_TEXT,
        audioOutputConfiguration={
            "mediaType": "audio/lpcm",
            "sampleRateHertz": ASSISTANT_AUDIO_SAMPLE_RATE,
            "sampleSizeBits": SAMPLE_SIZE_BITS,
            "channelCount": CHANNEL_COUNT,
            "voiceId": voice_id,
            "encoding": "base64",
            "audioType": "SPEECH",
        },
        toolUseOutputConfiguration={"mediaType": "application/json"},
        toolConfiguration={"tools": list(tools)},
    )


def prompt_end(prompt_name: str) -> str:
    return _event("promptEnd", promptName=prompt_name)


def session_end() -> str:
    return _event("sessionEnd")


# --- Content blocks -----------------------------------------------------

def content_end(prompt_name: str, content_name: str) -> str:
    return _event("contentEnd", promptName=prompt_name, contentName=content_name)


def text_content_start(prompt_name: str, content_name: str, role: str) -> str:
    return _event(
        "contentStart",
        promptName=prompt_name,
        contentName=content_name,
        type="TEXT",
        role=role,
        interactive=False,
        textInputConfiguration=PLAIN_TEXT,
    )


def text_input(prompt_name: str, content_name: str, text: str) -> str:
    return _event("textInput", promptName=prompt_name, contentName=content_name, content=text)


def audio_content_start(prompt_name: str, content_name: str) -> str:
    return _event(
        "contentStart",
        promptName=prompt_name,
        contentName=content_name,
        type="AUDIO",
        interactive=True,
        role=USER,
        audioInputConfiguration={
            "mediaType": "audio/lpcm",
            "sampleRateHertz": CALLER_AUDIO_SAMPLE_RATE,
            "sampleSizeBits": SAMPLE_SIZE_BITS,
            "channelCount": CHANNEL_COUNT,
            "audioType": "SPEECH",
            "encoding": "base64",
        },
    )


def audio_input(prompt_name: str, content_name: str, caller_audio: bytes) -> str:
    return _event(
        "audioInput",
        promptName=prompt_name,
        contentName=content_name,
        content=base64.b64encode(caller_audio).decode("utf-8"),
    )


def tool_content_start(prompt_name: str, content_name: str, tool_use_id: str) -> str:
    return _event(
        "contentStart",
        promptName=prompt_name,
        contentName=content_name,
        interactive=False,
        type="TOOL",
        role=TOOL,
        toolResultInputConfiguration={
            "toolUseId": tool_use_id,
            "type": "TEXT",
            "textInputConfiguration": PLAIN_TEXT,
        },
    )


def tool_result(prompt_name: str, content_name: str, result) -> str:
    # default=str turns any leftover Decimal (or other odd type) into text instead of crashing
    content = result if isinstance(result, str) else json.dumps(result, default=str)
    return _event("toolResult", promptName=prompt_name, contentName=content_name, content=content)


# --- Reading what the assistant sends back --------------------------------

def assistant_audio_from(audio_output: dict) -> bytes:
    return base64.b64decode(audio_output["content"])


def generation_stage_of(content_start: dict) -> str | None:
    try:
        return json.loads(content_start.get("additionalModelFields", "{}")).get("generationStage")
    except (TypeError, json.JSONDecodeError):
        return None


def is_interruption_signal(text: str) -> bool:
    """Nova Sonic reports an interruption as text whose content is {"interrupted": true}."""
    try:
        signal = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return False  # ordinary speech text
    return isinstance(signal, dict) and signal.get("interrupted") is True