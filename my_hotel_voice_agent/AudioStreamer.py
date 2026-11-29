import pyaudio
import asyncio
import  logging

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.DEBUG, format="%(level)s %(name)s %(message)s")

OUTPUT_SAMPLE_RATE = 24000   # Nova Sonic audio output is 24 kHz, 16-bit, mono PCM
OUTPUT_FRAMES_PER_BUFFER = 1024
BYTES_PER_FRAME = 2 


class AudioStreamer:
    """ Handles continuous microphone input and audio output """

    def __init__(self, input_queue :asyncio.Queue[bytes], output_queue :asyncio.Queue[bytes]):
        self.mic_audio_input_queue = input_queue
        self.speaker_audio_output_queue = output_queue
        self.is_listening = False
        self.is_speaking = False
        self.event_loop = asyncio.get_event_loop()

        self.barge_in = False        
        self.output_stream = None    

        
        # Initialize PyAudio
        self.audio_engine = pyaudio.PyAudio()
    
    def listening_handler(self, audio_chunk , frame_count, time_info, status):
        """Callback function that schedules audio processing in the asyncio event loop"""
        
        if self.is_listening and audio_chunk :
            # Schedule the task in the event loop
            self.event_loop.call_soon_threadsafe(
                self.mic_audio_input_queue.put_nowait, 
                audio_chunk
                )
        # or (None, pyaudio.paComplete) to stop; paContinue is the heartbeat signal that keeps the microphone streaming chunk after chunk.
        return (None, pyaudio.paContinue) 

#########################
# the play output audio 5 helper functions
#########################

    async def receive_audio_response(self):
        """ Get audio data from the queue """

        try:
            audio_response = await asyncio.wait_for(
                    self.speaker_audio_output_queue.get(), timeout=0.1
                )
            
        except asyncio.TimeoutError:
            logger.debug(f"No speech audio received from queue, doing a timeout")
            return b""
        
        logger.debug(f"received {len(audio_response)} bytes")
        return audio_response 

    def prepare_speaking_audio(self):
        """Open the speaker output stream if it isn't open yet and return it."""
        if self.output_stream is None:
            self.output_stream = self.audio_engine.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=OUTPUT_SAMPLE_RATE,
                output=True,
                frames_per_buffer=OUTPUT_FRAMES_PER_BUFFER,
            )
            logger.debug("Opened speaker output stream")
        return self.output_stream

    def check_barge_in(self) -> bool:
        """True if the user has interrupted and playback should stop."""
        return self.barge_in

    async def speak_audio_chunk(self, audio_data: bytes):
        """Play one received audio buffer in small slices, stopping early on barge-in."""
        if not audio_data:
            return

        stream = self.prepare_speaking_audio()
        loop = asyncio.get_running_loop()
        step = OUTPUT_FRAMES_PER_BUFFER * BYTES_PER_FRAME

        self.is_speaking = True
        try:
            for i in range(0, len(audio_data), step):
                if self.check_barge_in():
                    self.shut_up()
                    return
                # stream.write blocks, so run it in a thread to keep the event loop free
                await loop.run_in_executor(None, stream.write, audio_data[i:i + step])
        finally:
            self.is_speaking = False

    def shut_up(self):
        """Stop talking now: drop everything still queued and reset the barge-in flag."""
        dropped = 0
        while True:
            try:
                self.speaker_audio_output_queue.get_nowait()
                dropped += 1
            except asyncio.QueueEmpty:
                break

        self.is_speaking = False
        self.barge_in = False
        logger.debug(f"shut_up: dropped {dropped} queued audio buffers")

    async def play_output_audio(self):
        while self.is_listening:  
            if self.check_barge_in():
                self.shut_up()
                continue
            audio = await self.receive_audio_response()   # b"" on timeout
            if audio:
                await self.speak_audio_chunk(audio)