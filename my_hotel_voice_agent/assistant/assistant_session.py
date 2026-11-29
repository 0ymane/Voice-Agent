import asyncio
import json
import logging
import os
import uuid
from typing import Callable

from aws_sdk_bedrock_runtime.client import (
    BedrockRuntimeClient,
    InvokeModelWithBidirectionalStreamOperationInput,
)
from aws_sdk_bedrock_runtime.config import Config
from aws_sdk_bedrock_runtime.models import (
    BidirectionalInputPayloadPart,
    InvokeModelWithBidirectionalStreamInputChunk,
)

try:
    from smithy_aws_core.credentials_resolvers.environment import EnvironmentCredentialsResolver
except ImportError:  # older smithy-aws-core releases
    from smithy_aws_core.identity.environment import EnvironmentCredentialsResolver

from ..diagnostics import clock
from ..settings import DEFAULT_MODEL_ID, DEFAULT_REGION, StartupError
from . import nova_sonic_events as events
from .assistant_persona import AssistantPersona
from .conversation_recorder import ConversationRecorder

logger = logging.getLogger(__name__)

CLOSE_PATIENCE_SECONDS = 3.0

TOOL_FAILURE_MESSAGE = "Something went wrong at the front desk. Please try again."


def check_credentials() -> None:
    missing = [
        name for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY") if not os.environ.get(name)
    ]
    if missing:
        raise StartupError(
            f"Bedrock needs {', '.join(missing)} in the environment "
            "(AWS_SESSION_TOKEN is also needed for temporary credentials). "
            "EnvironmentCredentialsResolver ignores profiles, SSO and the boto3 default chain."
        )


class AssistantSession:
    """A live Nova Sonic session: the assistant's ears and voice.

    Ubiquitous language:
      - persona:       the assistant's instructions, tools and voice
      - hear:          send caller audio to the assistant
      - speak:         the assistant's audio arrives in assistant_audio_queue
      - interruption:  the caller cut in while the assistant was speaking
      - tool call:     the assistant asks the front desk for something
      - session lost:  the connection ended without us closing it

    Usage:
        session = AssistantSession(persona, tool_processor, assistant_audio_queue)
        session.when_caller_interrupts(conversation.register_interruption)
        session.when_session_ends(conversation.register_session_ended)
        async with session:
            await conversation.start_conversation()
    """

    def __init__(
        self,
        persona: AssistantPersona,
        tool_processor,
        assistant_audio_queue: asyncio.Queue[bytes],
        model_id: str = DEFAULT_MODEL_ID,
        region: str = DEFAULT_REGION,
        show_transcript: bool = False,
        recorder: ConversationRecorder | None = None,
    ):
        self.persona = persona
        self.tool_processor = tool_processor
        self.assistant_audio_queue = assistant_audio_queue  # unbounded, so put_nowait never blocks
        self.model_id = model_id
        self.region = region
        self.show_transcript = show_transcript
        self.recorder = recorder

        self.prompt_name = str(uuid.uuid4())
        self.instructions_content_name = str(uuid.uuid4())
        self.caller_audio_content_name = str(uuid.uuid4())

        self.stream = None
        self.is_open = False
        self.is_closing = False
        self.is_hearing_caller = False
        self.listening_task: asyncio.Task | None = None

        self.tool_calls_awaiting_end: dict[str | None, dict] = {}
        self.tool_calls_in_progress: set[asyncio.Task] = set()

        # What is currently being said, for the transcript
        self.current_speaker_role: str | None = None
        self.current_content_is_speculative = False

        self._on_caller_interrupted: Callable[[], None] = lambda: None
        self._on_session_ended: Callable[[], None] = lambda: None
        self._deliver_one_at_a_time = asyncio.Lock()

        self._reactions = {
            "contentStart": self._on_content_start,
            "textOutput": self._on_text_output,
            "audioOutput": self._on_assistant_audio,
            "toolUse": self._on_tool_use,
            "contentEnd": self._on_content_end,
        }

    # ------------------------------------------------------------------
    # Wiring
    # ------------------------------------------------------------------

    def when_caller_interrupts(self, reaction: Callable[[], None]):
        """Say what should happen when Nova Sonic reports an interruption."""
        self._on_caller_interrupted = reaction

    def when_session_ends(self, reaction: Callable[[], None]):
        """Say what should happen when the session is lost without us closing it."""
        self._on_session_ended = reaction

    def _record(self, kind: str, **details):
        if self.recorder is not None:
            self.recorder.record(kind, **details)

    async def __aenter__(self):
        await self.open()
        return self

    async def __aexit__(self, *exc_info):
        await self.close()

    # ------------------------------------------------------------------
    # Opening and closing the session
    # ------------------------------------------------------------------

    async def open(self):
        check_credentials()
        await self._open_stream()
        self.is_open = True  # before sending, so close() runs its full path

        try:
            for event in self._opening_events():
                await self._send(event)
            if not self.is_open:
                raise ConnectionError("The assistant session dropped while opening")
            self.listening_task = asyncio.create_task(self._listen_to_assistant())
        except BaseException:
            logger.exception("Failed to open the assistant session")
            try:
                await self.close()  # __aexit__ never runs when __aenter__ raises
            except Exception:
                logger.exception("Failed to close the assistant session after opening failed")
            raise

        logger.debug("Assistant session open")

    @clock
    async def _open_stream(self):
        client = BedrockRuntimeClient(
            config=Config(
                endpoint_uri=f"https://bedrock-runtime.{self.region}.amazonaws.com",
                region=self.region,
                aws_credentials_identity_resolver=EnvironmentCredentialsResolver(),
            )
        )
        self.stream = await client.invoke_model_with_bidirectional_stream(
            InvokeModelWithBidirectionalStreamOperationInput(model_id=self.model_id)
        )

    def _opening_events(self) -> list[str]:
        prompt, instructions = self.prompt_name, self.instructions_content_name
        return [
            events.session_start(),
            events.prompt_start(prompt, self.persona.tools, self.persona.voice_id),
            events.text_content_start(prompt, instructions, events.SYSTEM),
            events.text_input(prompt, instructions, self.persona.instructions),
            events.content_end(prompt, instructions),
        ]

    async def close(self):
        if self.stream is None:
            return

        self.is_closing = True
        await self._stop_tool_calls()

        if self.is_open:
            await self.stop_hearing_caller()
            await self._send(events.prompt_end(self.prompt_name))
            await self._send(events.session_end())
            self.is_open = False

        try:
            await self.stream.input_stream.close()
        except Exception:
            logger.debug("Input stream was already closed", exc_info=True)

        await self._let_assistant_finish()
        self.stream = None
        logger.debug("Assistant session closed")

    async def _let_assistant_finish(self, patience_seconds: float = CLOSE_PATIENCE_SECONDS):
        """After sessionEnd the server closes the stream. Wait for that instead of cancelling
        the listener in the middle of a read."""
        task, self.listening_task = self.listening_task, None
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), patience_seconds)
        except asyncio.TimeoutError:
            logger.warning("The assistant did not finish in time, stopping the listener")
            await self._stop(task)

    def _lose_session(self):
        """The session ended without us closing it. Tell the conversation, once."""
        was_open = self.is_open
        self.is_open = False
        if was_open and not self.is_closing:
            logger.error("The assistant session was lost")
            self._on_session_ended()

    # ------------------------------------------------------------------
    # Hearing the caller
    # ------------------------------------------------------------------

    @clock
    async def start_hearing_caller(self):
        await self._send(events.audio_content_start(self.prompt_name, self.caller_audio_content_name))
        if self.is_open:
            self.is_hearing_caller = True

    async def hear(self, caller_audio: bytes):
        """Send one buffer of caller audio to the assistant."""
        if not self.is_hearing_caller or not caller_audio:
            return
        await self._send(
            events.audio_input(self.prompt_name, self.caller_audio_content_name, caller_audio),
            quiet=True,
        )

    async def stop_hearing_caller(self):
        if not self.is_hearing_caller:
            return
        self.is_hearing_caller = False
        await self._send(events.content_end(self.prompt_name, self.caller_audio_content_name))

    # ------------------------------------------------------------------
    # Listening to the assistant
    # ------------------------------------------------------------------

    async def _listen_to_assistant(self):
        try:
            output = await self.stream.await_output()
            receiver = output[1]
            while True:
                message = await receiver.receive()
                if message is None:
                    break
                if message.value and message.value.bytes_:
                    self._react_to(message.value.bytes_)
        except StopAsyncIteration:
            logger.debug("The assistant ended the stream")
        except Exception:
            if self.is_closing:
                logger.debug("Stream ended with an error while closing", exc_info=True)
            else:
                logger.exception("Lost the assistant's stream")
        finally:
            self._lose_session()

    def _react_to(self, raw_message: bytes):
        try:
            payload = json.loads(raw_message.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring a message that is not valid JSON")
            return

        for name, body in payload.get("event", {}).items():
            reaction = self._reactions.get(name)
            if reaction is None:
                logger.debug(f"Assistant event: {name}")
            else:
                reaction(body)

    def _on_content_start(self, content_start: dict):
        self.current_speaker_role = content_start.get("role")
        self.current_content_is_speculative = (
            events.generation_stage_of(content_start) == events.SPECULATIVE
        )

    def _on_text_output(self, text_output: dict):
        text = text_output.get("content", "")

        if events.is_interruption_signal(text):
            self._record("interruption")
            logger.debug("Nova Sonic reported an interruption")
            self._on_caller_interrupted()
            return

        if self.current_speaker_role == events.ASSISTANT and self.current_content_is_speculative:
            speaker = "assistant"
        elif self.current_speaker_role == events.USER:
            speaker = "user"
        else:
            return

        self._record(speaker, text=text)
        if self.show_transcript:
            print(f"{speaker.capitalize()}: {text}")

    def _on_assistant_audio(self, audio_output: dict):
        self.assistant_audio_queue.put_nowait(events.assistant_audio_from(audio_output))

    # ------------------------------------------------------------------
    # Tool calls
    # ------------------------------------------------------------------

    def _on_tool_use(self, tool_use: dict):
        logger.debug(f"Tool call requested: {tool_use.get('toolName')}")
        self.tool_calls_awaiting_end[tool_use.get("contentId")] = tool_use

    def _on_content_end(self, content_end: dict):
        if content_end.get("type") != events.TOOL:
            return

        tool_use = self.tool_calls_awaiting_end.pop(content_end.get("contentId"), None)
        if tool_use is None:
            logger.warning("A tool call ended that was never requested")
            return

        self._start_tool_call(tool_use)

    def _start_tool_call(self, tool_use: dict):
        """Carry the tool call out in the background so the assistant can keep talking."""
        if self.is_closing:
            logger.debug("Ignoring a tool call that arrived while closing")
            return
        tool_call = asyncio.create_task(self._carry_out_tool_call(tool_use))
        self.tool_calls_in_progress.add(tool_call)
        tool_call.add_done_callback(self._tool_call_finished)

    def _tool_call_finished(self, tool_call: asyncio.Task):
        self.tool_calls_in_progress.discard(tool_call)
        if not tool_call.cancelled() and tool_call.exception():
            logger.error("Tool call crashed", exc_info=tool_call.exception())

    async def _carry_out_tool_call(self, tool_use: dict):
        tool_name = tool_use.get("toolName", "unknown")
        tool_use_id = tool_use.get("toolUseId")
        if tool_use_id is None:
            logger.error("Tool call without a toolUseId, cannot answer it")
            return
        try:
            result = await self.tool_processor.process_tool_async(tool_name, tool_use)
        except Exception:
            logger.exception(f"Tool call {tool_name} failed")
            result = {"error": TOOL_FAILURE_MESSAGE}

        self._record("tool_call", name=tool_name, failed="error" in result)

        try:
            await self._deliver_tool_result(tool_use_id, result)
        except Exception:
            # Never leave the assistant waiting for a result that will not come
            logger.exception(f"Could not deliver the result of {tool_name}")
            await self._deliver_tool_result(tool_use_id, {"error": TOOL_FAILURE_MESSAGE})

        logger.debug(f"Tool call complete: {tool_name}")

    async def _deliver_tool_result(self, tool_use_id: str, result: dict):
        async with self._deliver_one_at_a_time:
            content_name = str(uuid.uuid4())
            await self._send(events.tool_content_start(self.prompt_name, content_name, tool_use_id))
            await self._send(events.tool_result(self.prompt_name, content_name, result))
            await self._send(events.content_end(self.prompt_name, content_name))

    async def _stop_tool_calls(self):
        tool_calls = list(self.tool_calls_in_progress)
        for tool_call in tool_calls:
            tool_call.cancel()
        await asyncio.gather(*tool_calls, return_exceptions=True)

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    async def _send(self, event_json: str, quiet: bool = False):
        if self.stream is None or not self.is_open:
            return

        chunk = InvokeModelWithBidirectionalStreamInputChunk(
            value=BidirectionalInputPayloadPart(bytes_=event_json.encode("utf-8"))
        )
        try:
            await self.stream.input_stream.send(chunk)
        except Exception:
            logger.exception("Failed to send an event to the assistant")
            self._lose_session()  # stops one logged error per 64 ms audio buffer
            return

        if not quiet:
            logger.debug(f"Sent {self._event_name(event_json)}")  # name only, never the content

    @staticmethod
    def _event_name(event_json: str) -> str:
        return next(iter(json.loads(event_json)["event"]), "unknown")

    @staticmethod
    async def _stop(task: asyncio.Task | None):
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)