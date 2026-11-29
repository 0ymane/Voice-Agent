import argparse
import datetime
import time
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

from my_hotel_voice_agent.front_desk.hotel_books import GUEST_NAME_INDEX
from my_hotel_voice_agent.settings import Settings


def delete_table(dynamodb, name: str) -> None:
    table = dynamodb.Table(name)
    try:
        table.delete()
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    table.wait_until_not_exists()
    print(f"Deleted {name}")


def wait_for_index(table, index_name: str, timeout_seconds: int = 120) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        table.reload()
        status = {i["IndexName"]: i["IndexStatus"] for i in (table.global_secondary_indexes or [])}
        if status.get(index_name) == "ACTIVE":
            return
        time.sleep(2)
    raise SystemExit(f"Index {index_name!r} did not become active in time.")


def create_tables(dynamodb, settings: Settings) -> None:
    guests = dynamodb.create_table(
        TableName=settings.guests_table,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "guestName", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "guestName", "AttributeType": "S"}],
    )
    guests.wait_until_exists()
    print(f"Ready: {settings.guests_table}")

    reservations = dynamodb.create_table(
        TableName=settings.reservations_table,
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "reservationId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "reservationId", "AttributeType": "S"},
            {"AttributeName": "guestName", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": GUEST_NAME_INDEX,
            "KeySchema": [{"AttributeName": "guestName", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
    )
    reservations.wait_until_exists()
    wait_for_index(reservations, GUEST_NAME_INDEX)
    print(f"Ready: {settings.reservations_table}")


def ensure_tables(dynamodb, settings: Settings) -> None:
    for name in (settings.guests_table, settings.reservations_table):
        try:
            dynamodb.Table(name).load()
        except ClientError as error:
            if error.response["Error"]["Code"] == "ResourceNotFoundException":
                raise SystemExit(f"Table {name!r} does not exist. Run with --reset to create it.")
            raise

    reservations = dynamodb.Table(settings.reservations_table)
    index_names = [i["IndexName"] for i in (reservations.global_secondary_indexes or [])]
    if GUEST_NAME_INDEX not in index_names:
        raise SystemExit(
            f"{settings.reservations_table!r} has no {GUEST_NAME_INDEX!r}. Run with --reset."
        )


def seed_guests(dynamodb, settings: Settings) -> None:
    table = dynamodb.Table(settings.guests_table)
    table.put_item(Item={
        "guestName": "Anna Smith",
        "dob": "1991-06-05",
        "loyaltyTier": "Gold",
        "phoneNumber": "+1-555-111-2222",
        "email": "anna.smith@example.com",
        "preferredLanguage": "en-US",
        "preferredBedType": "King",
        "preferredView": "Sea",
        "vipFlag": True,
    })
    table.put_item(Item={
        "guestName": "Mark Johnson",
        "dob": "1985-01-21",
        "loyaltyTier": "Standard",
        "phoneNumber": "+1-555-333-4444",
        "email": "mark.johnson@example.com",
        "preferredLanguage": "en-US",
        "preferredBedType": "Queen",
        "preferredView": "City",
        "vipFlag": False,
    })
    print("Seeded Anna Smith and Mark Johnson")


def seed_reservations(dynamodb, settings: Settings) -> None:
    table = dynamodb.Table(settings.reservations_table)
    today = datetime.date.today()
    tomorrow = (today + datetime.timedelta(days=1)).isoformat()
    day_after = (today + datetime.timedelta(days=2)).isoformat()
    next_week = (today + datetime.timedelta(days=7)).isoformat()
    next_week_plus_two = (today + datetime.timedelta(days=9)).isoformat()

    table.put_item(Item={
        "reservationId": "RES-1001",
        "guestName": "Anna Smith",
        "roomNumber": "1205",
        "roomType": "King Deluxe",
        "checkInDate": tomorrow,
        "checkOutDate": day_after,
        "status": "Confirmed",
        "paymentStatus": "Paid",
        "balanceDue": Decimal("0.00"),
        "bookingChannel": "Hotel Website",
        "specialRequests": ["High floor", "Late check-out"],
        "eligibleForLateCheckout": True,
        "allowVoiceAgentChanges": True,
    })
    table.put_item(Item={
        "reservationId": "RES-2001",
        "guestName": "Mark Johnson",
        "roomNumber": "0803",
        "roomType": "Queen Standard",
        "checkInDate": next_week,
        "checkOutDate": next_week_plus_two,
        "status": "Confirmed",
        "paymentStatus": "DepositPaid",
        "balanceDue": Decimal("240.50"),
        "bookingChannel": "Booking.com",
        "specialRequests": ["Airport pickup", "Feather-free pillows"],
        "eligibleForLateCheckout": False,
        "allowVoiceAgentChanges": True,
    })
    table.put_item(Item={
        "reservationId": "RES-1999",
        "guestName": "Mark Johnson",
        "roomNumber": "0502",
        "roomType": "Queen Standard",
        "checkInDate": (today - datetime.timedelta(days=10)).isoformat(),
        "checkOutDate": (today - datetime.timedelta(days=7)).isoformat(),
        "status": "CheckedOut",
        "paymentStatus": "Paid",
        "balanceDue": Decimal("0.00"),
        "bookingChannel": "Hotel Website",
        "specialRequests": ["Early check-in"],
        "eligibleForLateCheckout": False,
        "allowVoiceAgentChanges": False,
    })
    print("Seeded RES-1001, RES-2001 and RES-1999")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the hotel demo data")
    parser.add_argument("--reset", action="store_true", help="delete and recreate both tables")
    args = parser.parse_args()

    load_dotenv()
    settings = Settings.from_env()
    dynamodb = boto3.resource("dynamodb", region_name=settings.aws_region)

    if args.reset:
        print(f"Region: {settings.aws_region}")
        print(f"Tables to delete and recreate: {settings.guests_table}, {settings.reservations_table}")
        answer = input("Type RESET to delete and recreate both tables: ")
        if answer.strip() != "RESET":
            raise SystemExit("Reset cancelled; no tables were changed.")
        delete_table(dynamodb, settings.guests_table)
        delete_table(dynamodb, settings.reservations_table)
        create_tables(dynamodb, settings)
    else:
        ensure_tables(dynamodb, settings)

    seed_guests(dynamodb, settings)
    seed_reservations(dynamodb, settings)
    print("Setup complete.")
    print("Test callers: Anna Smith, born 5 June 1991; Mark Johnson, born 21 January 1985.")


if __name__ == "__main__":
    main()
