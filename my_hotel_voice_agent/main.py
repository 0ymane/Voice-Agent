import argparse
import asyncio
import logging

import boto3
import pyaudio
from dotenv import load_dotenv

from .assistant.assistant_session import AssistantSession, check_credentials
from .assistant.conversation_recorder import ConversationRecorder
from .conversation.voice_conversation import VoiceConversation
from .diagnostics import setup_logging
from .front_desk.front_desk import FrontDesk
from .front_desk.hotel_books import GUEST_NAME_INDEX, GuestBook, ReservationBook
from .front_desk.hotel_persona import HOTEL_FRONT_DESK_PERSONA
from .front_desk.tool_processor import ToolProcessor
from .settings import Settings, StartupError

logger = logging.getLogger(__name__)


def check_tables(*tables, required_index: tuple[str, str] | None = None) -> None:
    for table in tables:
        try:
            table.load()
        except Exception as error:
            raise StartupError(f"Cannot read DynamoDB table {table.name!r}: {error}") from error
    if required_index:
        table, index_name = required_index
        indexes = {i["IndexName"]: i for i in (table.global_secondary_indexes or [])}
        index = indexes.get(index_name)
        if index is None:
            raise StartupError(f"Table {table.name!r} has no index {index_name!r}.")
        if index.get("IndexStatus") not in (None, "ACTIVE"):
            raise StartupError(f"Index {index_name!r} is not active yet.")
        key_schema = index.get("KeySchema") or []
        if not key_schema or key_schema[0].get("AttributeName") != "guestName":
            raise StartupError(f"Index {index_name!r} must partition by 'guestName'.")
        if index.get("Projection", {}).get("ProjectionType") != "ALL":
            raise StartupError(
                f"Index {index_name!r} on {table.name!r} must project all attributes."
            )


async def serve_one_call(
    guest_book: GuestBook,
    reservation_book: ReservationBook,
    audio_engine: pyaudio.PyAudio,
    settings: Settings,
) -> None:
    caller_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()
    assistant_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()

    front_desk = FrontDesk(guest_book, reservation_book)
    tool_processor = ToolProcessor(front_desk)
    recorder = (
        ConversationRecorder.for_new_call(settings.transcript_dir)
        if settings.save_transcript
        else None
    )
    if recorder:
        logger.info("Saving transcript to %s", recorder.path.resolve())

    session = AssistantSession(
        HOTEL_FRONT_DESK_PERSONA,
        tool_processor,
        assistant_audio_queue,
        model_id=settings.model_id,
        region=settings.aws_region,
        show_transcript=settings.show_transcript,
        recorder=recorder,
    )
    conversation = VoiceConversation(
        session, caller_audio_queue, assistant_audio_queue, audio_engine
    )
    session.when_caller_interrupts(conversation.register_interruption)
    session.when_session_ends(conversation.register_session_ended)

    try:
        async with session:
            await conversation.start_conversation()
    finally:
        if recorder:
            recorder.close()


async def main(
    show_transcript: bool = False,
    save_transcript: bool = False,
    debug: bool = False,
) -> None:
    load_dotenv()
    check_credentials()
    setup_logging(level=logging.DEBUG if debug else logging.INFO)
    settings = Settings.from_env(
        show_transcript=show_transcript,
        save_transcript=save_transcript,
    )

    dynamodb = boto3.resource("dynamodb", region_name=settings.aws_region)
    guests_table = dynamodb.Table(settings.guests_table)
    reservations_table = dynamodb.Table(settings.reservations_table)
    await asyncio.to_thread(
        check_tables,
        guests_table,
        reservations_table,
        required_index=(reservations_table, GUEST_NAME_INDEX),
    )

    guest_book = GuestBook(guests_table)
    reservation_book = ReservationBook(reservations_table)

    audio_engine = pyaudio.PyAudio()
    try:
        await serve_one_call(guest_book, reservation_book, audio_engine, settings)
    finally:
        audio_engine.terminate()


def cli() -> None:
    parser = argparse.ArgumentParser(description="Hotel voice agent")
    parser.add_argument(
        "--show-transcript",
        action="store_true",
        help="print spoken names and dates of birth to the console",
    )
    parser.add_argument(
        "--save-transcript",
        action="store_true",
        help="write one JSON line per conversation event to a file",
    )
    parser.add_argument("--debug", action="store_true", help="show debug logs")
    args = parser.parse_args()
    try:
        asyncio.run(main(
            show_transcript=args.show_transcript,
            save_transcript=args.save_transcript,
            debug=args.debug,
        ))
    except KeyboardInterrupt:
        pass
    except StartupError as error:
        raise SystemExit(f"Startup failed: {error}")


if __name__ == "__main__":
    cli()
