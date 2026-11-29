import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_REGION = "us-east-1"
DEFAULT_MODEL_ID = "amazon.nova-sonic-v1:0"
DEFAULT_GUESTS_TABLE = "Hotel_Guests"
DEFAULT_RESERVATIONS_TABLE = "Hotel_Reservations"
DEFAULT_TRANSCRIPT_DIR = Path("transcripts")


class StartupError(RuntimeError):
    """The app can't start. The message says what to fix."""


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    aws_region: str
    guests_table: str
    reservations_table: str
    model_id: str
    show_transcript: bool = False
    save_transcript: bool = False
    transcript_dir: Path = DEFAULT_TRANSCRIPT_DIR

    @classmethod
    def from_env(
        cls,
        show_transcript: bool = False,
        save_transcript: bool = False,
    ) -> "Settings":
        return cls(
            aws_region=(
                os.environ.get("AWS_REGION")
                or os.environ.get("AWS_DEFAULT_REGION")
                or DEFAULT_REGION
            ),
            guests_table=os.environ.get("HOTEL_GUESTS_TABLE") or DEFAULT_GUESTS_TABLE,
            reservations_table=(
                os.environ.get("HOTEL_RESERVATIONS_TABLE") or DEFAULT_RESERVATIONS_TABLE
            ),
            model_id=os.environ.get("NOVA_MODEL_ID") or DEFAULT_MODEL_ID,
            show_transcript=show_transcript or _env_flag("SHOW_TRANSCRIPT"),
            save_transcript=save_transcript or _env_flag("SAVE_TRANSCRIPT"),
            transcript_dir=Path(os.environ.get("TRANSCRIPT_DIR") or DEFAULT_TRANSCRIPT_DIR),
        )
