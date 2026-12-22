"""Self profile IDs must not silently become calendar athlete IDs."""

from unittest.mock import AsyncMock

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.client.http import APIResponse, TPClient
from tp_mcp.tools.profile import tp_get_profile, tp_list_athletes

# Identity shape of a coach account whose own athlete id differs from its person id; all values synthetic.
USER = {
    "personId": 9900010,
    "firstName": "Alex",
    "lastName": "Example",
    "email": "user1@example.com",
    "athletes": [
        {
            "athleteId": 9900001,
            "firstName": "Blake",
            "lastName": "Sample",
            "email": "user1@example.com",
            "coachedBy": 9900010,
        },
        {
            "athleteId": 9900011,
            "firstName": "Alex",
            "lastName": "Example",
            "email": "user2@example.com",
            "coachedBy": 9900010,
        },
    ],
}


@pytest.fixture
def profile_client(monkeypatch):
    monkeypatch.setattr(TPClient, "_cached_user_data", None)
    monkeypatch.setattr(TPClient, "_cached_athlete_id", None)
    monkeypatch.setattr(TPClient, "_ensure_client", AsyncMock())
    monkeypatch.setattr(
        TPClient,
        "get",
        AsyncMock(return_value=APIResponse(success=True, data={"user": USER})),
    )


@pytest.mark.parametrize("target", ["9900010", "9999999"])
async def test_explicit_profile_identity(profile_client, target):
    token = athlete_override.set(target)
    try:
        result = await tp_get_profile()
    finally:
        athlete_override.reset(token)
    if target == "9900010":
        assert result == {
            "athlete_id": 9900010,
            "name": "Alex Example",
            "email": "user1@example.com",
            "account_type": "basic",
        }
    else:
        assert result["error_code"] == "NOT_FOUND"


async def test_calendar_uses_roster_athlete_not_person_id(profile_client):
    roster = (await tp_list_athletes())["athletes"]
    assert [a["athlete_id"] for a in roster if a["is_self"]] == [9900001]
    for target, expected in [
        ("9900010", None),
        ("9900001", 9900001),
        ("9900011", 9900011),
    ]:
        token = athlete_override.set(target)
        try:
            assert await TPClient().ensure_athlete_id() == expected
        finally:
            athlete_override.reset(token)
