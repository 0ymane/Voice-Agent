import json
import sys


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python scripts/show_transcript.py <transcript.jsonl>")

    with open(sys.argv[1], encoding="utf-8") as transcript:
        for line in transcript:
            event = json.loads(line)
            time = event["time"][11:19]
            if event["kind"] in ("user", "assistant"):
                print(f"{time}  {event['kind'].capitalize()}: {event['text']}")
            else:
                print(f"{time}  [{event['kind']}] {event.get('name', '')}")


if __name__ == "__main__":
    main()
