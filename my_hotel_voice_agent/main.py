import asyncio

import boto3
import pyaudio

from .assistant.assistant_session import AssistantSession
from .conversation.voice_conversation import VoiceConversation
from .diagnostics import setup_logging
from .front_desk.front_desk import FrontDesk
from .front_desk.hotel_books import GuestBook, ReservationBook
from .front_desk.hotel_persona import HOTEL_FRONT_DESK_PERSONA
from .front_desk.tool_processor import ToolProcessor

AWS_REGION = "us-east-1"
GUESTS_TABLE = "Hotel_Guests"
RESERVATIONS_TABLE = "Hotel_Reservations"


async def main():
    setup_logging()

    dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    guest_book = GuestBook(dynamodb.Table(GUESTS_TABLE))
    reservation_book = ReservationBook(dynamodb.Table(RESERVATIONS_TABLE))

    audio_engine = pyaudio.PyAudio()   # long-lived application resource
    caller_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()
    assistant_audio_queue: asyncio.Queue[bytes] = asyncio.Queue()

    # One FrontDesk per conversation: it remembers who was verified
    front_desk = FrontDesk(guest_book, reservation_book)
    tool_processor = ToolProcessor(front_desk)

    try:
        async with AssistantSession(
            HOTEL_FRONT_DESK_PERSONA, tool_processor, assistant_audio_queue
        ) as assistant_session:
            conversation = VoiceConversation(
                assistant_session, caller_audio_queue, assistant_audio_queue, audio_engine
            )
            assistant_session.when_caller_interrupts(conversation.register_interruption)
            assistant_session.when_session_ends(conversation.register_session_ended)

            await conversation.start_conversation()
    finally:
        audio_engine.terminate()   # only when the whole application shuts down


if __name__ == "__main__":
    asyncio.run(main())
