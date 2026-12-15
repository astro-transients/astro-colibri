"""
tests/test_client_followup.py

Unit tests for get_followup_candidates (/followup_candidates).

Run:
    pytest tests/test_client_followup.py -v
"""

from __future__ import annotations

import pytest
from astrocolibri.exceptions import (
    AstrocolibriAPIError,
    AstrocolibriAuthError,
    AstrocolibriConfigError,
    AstrocolibriNotFoundError,
)

from .helpers import FAKE_UID, sent

REGISTRY = {
    "trigger_id": "S250206dm",
    "source_name": "S250206dm",
    "parent": {"trigger_id": "S250206dm", "source_name": "S250206dm", "type": "gw"},
    "candidates": [
        {
            "id": "2025bbo",
            "name": "AT 2025bbo",
            "aliases": ["PS25ov"],
            "status": "ruled_out",
            "points": [],
            "timeline": [],
        }
    ],
    "changes": [],
    "summary": {"total": 1, "live": 0},
    "reference": None,
    "status_code": "200",
}
CAMPAIGNS = {
    "candidate": "AT 2025bbo",
    "campaigns": [
        {"parent": REGISTRY["parent"], "candidate": REGISTRY["candidates"][0]}
    ],
    "status_code": "200",
}


class TestGetFollowupCandidates:
    def test_the_campaign_of_an_event(self, client, session, respond):
        respond(body=REGISTRY)

        result = client.get_followup_candidates(name=" S250206dm ")

        assert result == REGISTRY
        method, url, kwargs = sent(session)
        assert (method, url) == (
            "GET",
            "https://astro-colibri.science/followup_candidates",
        )
        # The user ID, charged to the daily quota; no token.
        assert kwargs["params"] == {"name": "S250206dm", "uid": FAKE_UID}
        assert "Authorization" not in kwargs["headers"]

    def test_without_a_user_id_nothing_is_sent(self, anonymous_client, session):
        with pytest.raises(AstrocolibriAuthError, match="user ID"):
            anonymous_client.get_followup_candidates(name="S250206dm")
        session.request.assert_not_called()

    def test_one_candidate_of_a_campaign(self, client, session, respond):
        respond(body=REGISTRY)

        client.get_followup_candidates("S250206dm", candidate="PS25ov")

        assert sent(session)[2]["params"] == {
            "trigger_id": "S250206dm",
            "candidate": "PS25ov",
            "uid": FAKE_UID,
        }

    def test_the_campaigns_of_a_transient(self, client, session, respond):
        respond(body=CAMPAIGNS)

        result = client.get_followup_candidates(candidate="AT 2025bbo")

        assert result["campaigns"][0]["parent"]["source_name"] == "S250206dm"
        assert sent(session)[2]["params"] == {
            "candidate": "AT 2025bbo",
            "uid": FAKE_UID,
        }

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({}, "Name the event"),
            ({"name": " "}, "name must be a non-empty string"),
            ({"trigger_id": 3}, "trigger_id"),
        ],
    )
    def test_invalid_arguments_send_nothing(self, client, session, kwargs, message):
        with pytest.raises(AstrocolibriConfigError, match=message):
            client.get_followup_candidates(**kwargs)
        session.request.assert_not_called()

    def test_no_follow_up_reports(self, client, respond):
        respond(
            404,
            {
                "message": "No follow-up reports found for this event.",
                "status_code": "404",
            },
        )

        with pytest.raises(AstrocolibriNotFoundError, match="No follow-up reports"):
            client.get_followup_candidates(name="GRB 000000A")

    def test_malformed_answer(self, client, respond):
        respond(body={"status_code": "200"})

        with pytest.raises(AstrocolibriAPIError, match="does not understand"):
            client.get_followup_candidates(name="S250206dm")
