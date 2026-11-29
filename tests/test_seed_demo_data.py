import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

_SPEC = importlib.util.spec_from_file_location(
    "seed_demo_data",
    Path(__file__).resolve().parents[1] / "scripts" / "seed_demo_data.py",
)
seed_demo_data = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(seed_demo_data)


class FakeTable:
    def __init__(self, indexes=None, missing=False):
        self.global_secondary_indexes = indexes or []
        self.missing = missing
        self.reload_count = 0

    def load(self):
        if self.missing:
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "missing"}},
                "DescribeTable",
            )
        return self

    def reload(self):
        self.reload_count += 1

    def wait_until_exists(self):
        pass


class FakeDynamoDB:
    def __init__(self, tables=None):
        self.tables = tables or {}
        self.created = []

    def Table(self, name):
        return self.tables[name]

    def create_table(self, **kwargs):
        self.created.append(kwargs)
        return self.tables[kwargs["TableName"]]


@pytest.fixture
def settings():
    return SimpleNamespace(
        aws_region="us-east-1",
        guests_table="Hotel_Guests",
        reservations_table="Hotel_Reservations",
    )


def test_ensure_tables_rejects_reservations_without_the_index(settings):
    dynamodb = FakeDynamoDB({
        settings.guests_table: FakeTable(),
        settings.reservations_table: FakeTable(),
    })

    with pytest.raises(SystemExit, match="has no 'guest-name-index'"):
        seed_demo_data.ensure_tables(dynamodb, settings)


def test_ensure_tables_accepts_the_shared_index(settings):
    reservations = FakeTable([{
        "IndexName": seed_demo_data.GUEST_NAME_INDEX,
        "IndexStatus": "ACTIVE",
    }])
    dynamodb = FakeDynamoDB({
        settings.guests_table: FakeTable(),
        settings.reservations_table: reservations,
    })

    seed_demo_data.ensure_tables(dynamodb, settings)


def test_create_tables_uses_on_demand_billing_and_the_shared_index(settings):
    reservations = FakeTable([{
        "IndexName": seed_demo_data.GUEST_NAME_INDEX,
        "IndexStatus": "ACTIVE",
    }])
    dynamodb = FakeDynamoDB({
        settings.guests_table: FakeTable(),
        settings.reservations_table: reservations,
    })

    seed_demo_data.create_tables(dynamodb, settings)

    assert all(call["BillingMode"] == "PAY_PER_REQUEST" for call in dynamodb.created)
    assert dynamodb.created[1]["GlobalSecondaryIndexes"] == [{
        "IndexName": "guest-name-index",
        "KeySchema": [{"AttributeName": "guestName", "KeyType": "HASH"}],
        "Projection": {"ProjectionType": "ALL"},
    }]
    assert reservations.reload_count == 1


def test_wait_for_index_times_out():
    table = FakeTable()

    with pytest.raises(SystemExit, match="did not become active in time"):
        seed_demo_data.wait_for_index(table, "guest-name-index", timeout_seconds=0)
