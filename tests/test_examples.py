"""
tests/test_examples.py

Smoke tests for the scripts in examples/.

Examples rot quietly: an API change that breaks one is only noticed by the
next person who copies it. Each script's main() runs here against mocked
responses, so a renamed method, a changed return shape or a typo fails the
test suite instead.

Run:
    pytest tests/test_examples.py -v
"""

from __future__ import annotations

import importlib.util
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from .helpers import FAKE_UID, make_response

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
VOEVENTS = Path(__file__).resolve().parent / "data" / "voevents"

XRT = {
    "trigger_id": "922968",
    "source_name": "GRB 190829A",
    "type": "grb",
    "observatory": "swift",
    "instrument": "xrt",
    "time": "2019-08-29T19:56:44.600",
    "ra": 44.5423,
    "dec": -8.9576,
    "err": 0.0016,
}
ALL_EVENTS = {
    "name": "GRB 190829A",
    "events": [
        {
            "trigger_id": "922968",
            "ra": 44.5423,
            "dec": -8.9576,
            "err": 0.0016,
            "timestamp": 1567108604600.0,
            "observatory": "swift",
            "instrument": "xrt",
        },
        {
            "trigger_id": "588801358",
            "ra": 45.62,
            "dec": -7.06,
            "err": 2.21,
            "timestamp": 1567108553130.0,
            "observatory": "fermi",
            "instrument": "gbm",
        },
    ],
}
GW = {
    "trigger_id": "S230518h",
    "source_name": "S230518h",
    "type": "gw",
    "time": "2023-05-18T12:59:08",
    "ra": 100.72265625,
    "dec": -22.1048,
    "err": -1.0,
}
MISS = [{"trigger_id": "NOPE", "error": "event not found"}]
RATE_LIMITED = {
    "message": "Rate limit exceeded. Renewal at 2026-09-13T08:00:00",
    "status_code": 429,
}
UNKNOWN_SOURCE = {
    "name": "QQQ",
    "ra": -1000,
    "dec": -1000,
    "err": -1000,
    "trigger_id": "",
    "timestamp": -1,
    "origin": "Astro-COLIBRI",
}


def load(name):
    """Import examples/<name>.py as a module, without running its __main__ block."""
    spec = importlib.util.spec_from_file_location(
        f"example_{name}", EXAMPLES / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api():
    """The mocked session behind every Client an example creates."""
    with patch("astrocolibri.client.requests.Session") as session_cls:
        yield session_cls.return_value


@pytest.fixture
def uid(monkeypatch):
    monkeypatch.setenv("ASTROCOLIBRI_UID", FAKE_UID)


def test_every_example_is_covered():
    # A new script without a test class here would escape the smoke tests.
    scripts = {path.stem for path in EXAMPLES.glob("*.py")}
    assert scripts == {
        "get_event",
        "resolve_source",
        "latest_transients",
        "cone_search",
        "contour_search",
        "parse_voevent",
        "filter_stream",
        "submit_observation_report",
        "report_candidate",
        "followup_candidates",
    }


class TestGetEvent:
    def test_prints_the_event(self, api, capsys):
        api.request.return_value = make_response(200, XRT)
        assert load("get_event").main("GRB 190829A") == 0
        out = capsys.readouterr().out
        assert "922968" in out
        assert "GRB 190829A" in out

    def test_needs_no_uid(self, api):
        api.request.return_value = make_response(200, XRT)
        assert load("get_event").main("GRB 190829A") == 0

    def test_missing_event(self, api, capsys):
        api.request.return_value = make_response(207, MISS)
        assert load("get_event").main("NOPE") == 1
        assert "No event matches 'NOPE'" in capsys.readouterr().out


class TestResolveSource:
    def test_lists_localizations_and_fetches_the_best(self, api, capsys):
        api.request.side_effect = [
            make_response(200, ALL_EVENTS),
            make_response(200, XRT),
        ]
        assert load("resolve_source").main("GRB 190829A") == 0
        out = capsys.readouterr().out
        assert "2 localization(s)" in out
        # Millisecond timestamps are converted, not misread as seconds.
        assert "2019-08-29 19:56:44 UTC" in out
        assert api.request.call_args_list[1][1]["params"] == [("trigger_id", "922968")]

    def test_catalog_source_falls_back_to_the_summary(self, api, capsys):
        api.request.side_effect = [
            make_response(200, {"name": "Crab", "events": []}),
            make_response(
                200,
                {"name": "Crab", "ra": 83.63, "dec": 22.01, "origin": "Astro-COLIBRI"},
            ),
        ]
        assert load("resolve_source").main("Crab") == 0
        assert "no transient events" in capsys.readouterr().out
        # A SIMBAD resolution can be slow; the fallback call allows for it.
        assert api.request.call_args_list[1][1]["timeout"] == 300.0

    def test_unknown_source(self, api, capsys):
        api.request.side_effect = [
            make_response(200, {"name": "QQQ", "events": []}),
            make_response(200, UNKNOWN_SOURCE),
        ]
        assert load("resolve_source").main("QQQ") == 1
        assert "No source named 'QQQ'" in capsys.readouterr().out


class TestLatestTransients:
    START = "2026-09-01T00:00:00Z"
    END = "2026-09-02T00:00:00Z"

    def test_prints_transients(self, api, uid, capsys):
        api.request.return_value = make_response(200, {"voevents": [XRT]})
        assert load("latest_transients").main(self.START, self.END) == 0
        assert "Trigger ID: 922968" in capsys.readouterr().out

    def test_empty_window(self, api, uid, capsys):
        api.request.return_value = make_response(200, {"voevents": []})
        assert load("latest_transients").main(self.START, self.END) == 0
        assert "No transients" in capsys.readouterr().out

    def test_default_window_is_the_previous_utc_day(self):
        start, end = load("latest_transients").previous_utc_day()
        assert end - start == timedelta(days=1)
        assert end.utcoffset() == timedelta(0)
        assert (end.hour, end.minute, end.second, end.microsecond) == (0, 0, 0, 0)

    def test_missing_uid_explains_the_setup(self, api, capsys):
        assert load("latest_transients").main(self.START, self.END) == 1
        assert "ASTROCOLIBRI_UID" in capsys.readouterr().out
        api.request.assert_not_called()

    def test_exhausted_quota(self, api, uid, capsys):
        api.request.return_value = make_response(429, RATE_LIMITED)
        assert load("latest_transients").main(self.START, self.END) == 1
        assert "renews at 2026-09-13 08:00:00" in capsys.readouterr().out

    def test_uid_is_never_printed(self, api, uid, capsys):
        api.request.return_value = make_response(
            403, {"message": "User does not exist", "status_code": 403}
        )
        assert load("latest_transients").main(self.START, self.END) == 1
        assert FAKE_UID not in capsys.readouterr().out


class TestConeSearch:
    RESULTS = {
        "voevents": [XRT],
        "sources": [{"source_name": "4FGL J0534.5+2201i", "assoc": "Crab Nebula"}],
        "Xsources": [],
        "icecat": [],
        "search_region": "circle",
    }

    def test_prints_transients_and_catalog_sources(self, api, uid, capsys):
        api.request.return_value = make_response(200, self.RESULTS)
        assert load("cone_search").main() == 0
        out = capsys.readouterr().out
        assert "GRB 190829A" in out
        assert "4FGL J0534.5+2201i" in out

    def test_sends_the_crab_position_in_degrees(self, api, uid):
        api.request.return_value = make_response(200, self.RESULTS)
        load("cone_search").main()
        position = api.request.call_args[1]["json"]["properties"]["position"]
        assert position["ra"] == pytest.approx(83.633083, abs=1e-6)
        assert position["dec"] == pytest.approx(22.0145, abs=1e-6)


class TestContourSearch:
    def test_searches_the_contour_in_the_week_after_the_merger(self, api, uid, capsys):
        api.request.side_effect = [
            make_response(200, GW),
            make_response(200, {"voevents": [], "search_region": "contour_90"}),
        ]
        assert load("contour_search").main("S230518h") == 0
        body = api.request.call_args_list[1][1]["json"]
        assert body["properties"]["trigger_id"] == "S230518h"
        assert body["properties"]["margin"] == 1.0
        assert body["time_range"] == {
            "min": "2023-05-18T12:59:08+00:00",
            "max": "2023-05-25T12:59:08+00:00",
        }
        assert (
            "Searched the localization contour of S230518h" in capsys.readouterr().out
        )

    def test_reports_the_circle_fallback(self, api, uid, capsys):
        api.request.side_effect = [
            make_response(200, GW),
            make_response(200, {"voevents": [], "search_region": "circle"}),
        ]
        assert load("contour_search").main("S230518h") == 0
        assert "No contour is stored" in capsys.readouterr().out

    def test_unknown_event_spends_no_search(self, api, uid, capsys):
        api.request.return_value = make_response(207, MISS)
        assert load("contour_search").main("NOPE") == 1
        assert api.request.call_count == 1


class TestParseVoevent:
    def test_downloads_and_parses_an_event(self, api, capsys):
        xml = (VOEVENTS / "astrocolibri_grb_190829A_swift.xml").read_text(
            encoding="utf-8"
        )
        api.request.return_value = make_response(
            200, text=xml, content_type="application/xml"
        )
        assert load("parse_voevent").main("GRB 190829A") == 0
        out = capsys.readouterr().out
        assert "Name         GRB 190829A" in out
        assert "Time         2019-08-29T19:56:44.600000+00:00" in out
        assert "error radius 0.0016°" in out
        assert "Measurements" in out
        assert api.request.call_args[1]["params"] == [("trigger_id", "GRB 190829A")]

    def test_parses_a_gcn_notice_from_a_file(self, api, capsys):
        path = VOEVENTS / "gcn_fermi_gbm_fin_pos.xml"
        assert load("parse_voevent").main(str(path)) == 0
        out = capsys.readouterr().out
        assert "Fermi (via VO-GCN)" in out
        assert "Trigger_ID" in out
        assert "Cites        ivo://nasa.gsfc.gcn/Fermi#GBM_Alert" in out
        api.request.assert_not_called()

    def test_test_notice_without_position(self, api, capsys):
        assert (
            load("parse_voevent").main(str(VOEVENTS / "gcn_lvk_preliminary.xml")) == 0
        )
        out = capsys.readouterr().out
        assert "(a test, not a real event)" in out
        assert "Position     none given" in out

    def test_missing_event(self, api, capsys):
        api.request.return_value = make_response(
            404, {"message": "not found", "status_code": "404"}
        )
        assert load("parse_voevent").main("NOPE") == 1
        assert "Could not read a VOEvent from 'NOPE'" in capsys.readouterr().out


GRB_ONLY = {
    "type": "FieldSpecification",
    "field": "type",
    "operation": "==",
    "typeField": "string",
    "value": "grb",
}


def broker_message(payload, topic="astrocolibri.all.JSON"):
    msg = MagicMock()
    msg.value.return_value = (
        json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload
    )
    msg.topic.return_value = topic
    msg.error.return_value = None
    return msg


@pytest.fixture
def broker():
    """The mocked Kafka consumer behind the example's Consumer."""
    with patch("astrocolibri.consumer._ConfluentConsumer") as consumer_cls:
        kafka = consumer_cls.return_value
        kafka.consume.side_effect = [
            [broker_message(XRT), broker_message(GW)],
            [],
        ]
        yield kafka


class TestFilterStream:
    def test_applies_the_saved_app_filters(self, api, uid, broker, capsys):
        api.request.return_value = make_response(200, {"filter": GRB_ONLY})
        assert load("filter_stream").main(timeout=0.1) == 0
        out = capsys.readouterr().out
        assert "922968  type=grb" in out
        assert "S230518h" not in out
        assert api.request.call_args[0][1].endswith("/saved_filters")
        broker.subscribe.assert_called_once()

    def test_applies_a_filter_file_without_a_uid(self, api, broker, tmp_path, capsys):
        path = tmp_path / "Astro-COLIBRI_filters.json"
        path.write_text(json.dumps(GRB_ONLY), encoding="utf-8")
        assert load("filter_stream").main(str(path), timeout=0.1) == 0
        assert "922968" in capsys.readouterr().out
        api.request.assert_not_called()

    def test_no_saved_filters(self, api, uid, broker, capsys):
        api.request.return_value = make_response(
            404, {"message": "No saved filters for this user", "status_code": 404}
        )
        assert load("filter_stream").main(timeout=0.1) == 1
        assert "No filters are saved" in capsys.readouterr().out
        broker.subscribe.assert_not_called()

    def test_missing_uid_explains_the_setup(self, api, broker, capsys):
        assert load("filter_stream").main(timeout=0.1) == 1
        assert "ASTROCOLIBRI_UID" in capsys.readouterr().out
        api.request.assert_not_called()


class TestSubmitObservationReport:
    CSV = (
        "observation_type,filter,magnitude,magnitude_error,time_utc_mid\n"
        "detection,r,18.21,0.05,2025-10-20T21:14:05Z\n"
        "upper_limit,g,20.5,,2025-10-20T21:20:00Z\n"
    )
    STORED = {
        "trigger_id": "1234",
        "source_name": "GRB 251020A",
        "report_id": "AC 2025abc_1",
        "observations": 2,
        "status": "created",
    }

    @pytest.fixture
    def photometry(self, tmp_path):
        path = tmp_path / "photometry.csv"
        path.write_text(self.CSV, encoding="utf-8")
        return str(path)

    @pytest.fixture
    def token(self, monkeypatch):
        monkeypatch.setenv("ASTROCOLIBRI_API_TOKEN", "colibri_TESTtoken")

    def test_submits_the_csv_rows(self, api, token, photometry, capsys):
        api.request.return_value = make_response(200, self.STORED)
        assert (
            load("submit_observation_report").main("MYOBS", "GRB 251020A", photometry)
            == 0
        )
        body = api.request.call_args[1]["json"]
        assert body["observatory"] == "MYOBS"
        assert body["observations"] == [
            {
                "observation_type": "detection",
                "filter": "r",
                "magnitude": 18.21,
                "magnitude_error": 0.05,
                "time_utc_mid": "2025-10-20T21:14:05Z",
            },
            {
                "observation_type": "upper_limit",
                "filter": "g",
                "magnitude": 20.5,
                "time_utc_mid": "2025-10-20T21:20:00Z",
            },
        ]
        assert "Stored report AC 2025abc_1" in capsys.readouterr().out

    def test_resubmission_is_reported(self, api, token, photometry, capsys):
        api.request.return_value = make_response(
            200, {**self.STORED, "status": "unchanged"}
        )
        assert (
            load("submit_observation_report").main("MYOBS", "GRB 251020A", photometry)
            == 0
        )
        assert "already submitted" in capsys.readouterr().out

    def test_missing_token_explains_the_setup(self, api, photometry, capsys):
        assert (
            load("submit_observation_report").main("MYOBS", "GRB 251020A", photometry)
            == 1
        )
        assert "ASTROCOLIBRI_API_TOKEN" in capsys.readouterr().out
        api.request.assert_not_called()

    def test_not_a_member(self, api, token, photometry, capsys):
        api.request.return_value = make_response(
            403,
            {
                "message": "you are not a member of this observatory",
                "status_code": "403",
            },
        )
        assert (
            load("submit_observation_report").main("MYOBS", "GRB 251020A", photometry)
            == 1
        )
        assert "not a member" in capsys.readouterr().out


class TestReportCandidate:
    STORED = {
        "trigger_id": "S250206dm",
        "source_name": "S250206dm",
        "report_id": "AC 2025abc_1",
        "observations": 0,
        "status": "created",
        "candidates": [
            {"id": "2026abc", "name": "AT 2026abc", "status": "promising", "new": True}
        ],
    }

    @pytest.fixture
    def token(self, monkeypatch):
        monkeypatch.setenv("ASTROCOLIBRI_API_TOKEN", "colibri_TESTtoken")

    def test_submits_the_candidate(self, api, token, capsys):
        api.request.return_value = make_response(200, self.STORED)
        assert (
            load("report_candidate").main(
                "MYOBS", "S250206dm", "AT 2026abc", "34.302", "53.360", "promising"
            )
            == 0
        )
        body = api.request.call_args[1]["json"]
        assert body["observatory"] == "MYOBS"
        assert body["source_name"] == "S250206dm"
        assert body["candidates"] == [
            {"ra": 34.302, "dec": 53.36, "status": "promising", "name": "AT 2026abc"}
        ]
        out = capsys.readouterr().out
        assert "AT 2026abc: promising (a new candidate)" in out
        assert "Stored report AC 2025abc_1" in out

    def test_a_position_alone_is_enough(self, api, token):
        api.request.return_value = make_response(200, self.STORED)
        assert load("report_candidate").main("MYOBS", "S250206dm", "", "1", "2") == 0
        assert api.request.call_args[1]["json"]["candidates"] == [
            {"ra": 1.0, "dec": 2.0, "status": "candidate"}
        ]

    def test_coordinates_must_be_numbers(self, api, token, capsys):
        assert (
            load("report_candidate").main("MYOBS", "S250206dm", "X", "north", "2") == 1
        )
        assert "must be numbers" in capsys.readouterr().out
        api.request.assert_not_called()

    def test_missing_token_explains_the_setup(self, api, capsys):
        assert load("report_candidate").main("MYOBS", "S250206dm", "X", "1", "2") == 1
        assert "ASTROCOLIBRI_API_TOKEN" in capsys.readouterr().out
        api.request.assert_not_called()

    def test_the_api_refusing_is_reported(self, api, token, capsys):
        api.request.return_value = make_response(
            400,
            {
                "message": "candidates[0]: 'X' is the event itself",
                "status_code": "400",
            },
        )
        assert load("report_candidate").main("MYOBS", "S250206dm", "X", "1", "2") == 1
        assert "the event itself" in capsys.readouterr().out


class TestFollowupCandidates:
    KNOWN = {
        "id": "2025ulz",
        "name": "SN 2025ulz",
        "aliases": ["AT2025ulz", "ZTF25abjmnps"],
        "kind": "optical",
        "ra": 237.97583781,
        "dec": 30.9024079686,
        "position_source": "tns",
        "status": "ruled_out",
        "reason": "sn_other",
        "contested": True,
        "status_report_id": "41532",
        "status_rule": "",
        "status_excerpt": "We suggest that SN 2025ulz is a type II supernova.",
        "classification": "SN II or IIb",
        "classification_source": "report",
        "classification_report_id": "41540",
        "redshift": 0.0848,
        "redshift_source": "host_spec",
        "redshift_report_id": "41532",
        "redshift_reported": {"values": ["0.0848"]},
        "credible_region": "50",
        "discovery_dt_s": 11469.0,
        "distance_consistency": {
            "candidate_distance_mpc": 399.4,
            "event_distance_mpc": 236.9,
            "event_distance_error_mpc": 61.9,
            "sigma": 2.62,
        },
        "timeline": [
            {
                "report_id": "41414",
                "date": "2025-08-18T17:01:30Z",
                "observatory": "ZTF",
                "url": "https://gcn.nasa.gov/circulars/41414",
                "verdict": "supports",
                "reason": "",
                "excerpt": "Consistent with the distance of S250818k.",
            }
        ],
        "points": [
            {
                "t_s": 9864.0,
                "time_utc": "2025-08-18T04:04:30Z",
                "filter": "r",
                "mag": 21.29,
                "mag_err": 0.13,
                "flux": None,
                "upper_limit": False,
                "report_id": "41414",
                "observatory": "ZTF",
            },
            {
                "t_s": -841676.4,
                "time_utc": "2025-08-08T07:32:09Z",
                "filter": "i",
                "mag": 21.0,
                "mag_err": None,
                "flux": None,
                "upper_limit": True,
                "report_id": "41439",
                "observatory": "Pan-STARRS",
            },
            {
                "t_s": None,
                "time_utc": None,
                "filter": "10 GHz",
                "mag": None,
                "flux": 30.0,
                "flux_unit": "microJy/beam",
                "upper_limit": True,
                "report_id": "41464",
                "observatory": "Very Large Array",
            },
        ],
    }
    TROVE_ONLY = {
        "id": "trove:9",
        "source": "trove",
        "name": "AT 2025xyz",
        "aliases": [],
        "kind": "optical",
        "ra": None,
        "dec": None,
        "status": "candidate",
        "status_rule": "",
        "credible_region": "unknown",
        "timeline": [],
        "points": [],
        "trove": {"rank": 3, "of": 40, "score": 0.02, "url": "https://example.org"},
    }

    def answer(self, *candidates):
        return make_response(
            200,
            {
                "source_name": "S250818k",
                "event_time_utc": "2025-08-18T01:20:06.029785Z",
                "parent": {
                    "source_name": "S250818k",
                    "distance": 236.9,
                    "distance_error": 61.9,
                },
                "extraction": {"reports": 50, "done": 50},
                "candidates": list(candidates),
            },
        )

    def test_lists_the_candidates(self, api, uid, capsys):
        api.request.return_value = self.answer(self.KNOWN, self.TROVE_ONLY)
        assert load("followup_candidates").main("S250818k") == 0
        out = capsys.readouterr().out
        assert "2 candidates" in out and "237 +/- 62 Mpc" in out
        assert "ruled out, contested" in out
        assert "RA 237.97584 deg, Dec +30.90241 deg (J2000)" in out
        assert "inside the 50% credible region of the event" in out
        # Named in no report: no status of the reports.
        assert "candidate (TROVE)" in out
        assert "3 of 40 transients" in out and "cite it" in out

    def test_shows_one_candidate(self, api, uid, capsys):
        api.request.return_value = self.answer(self.KNOWN)
        assert load("followup_candidates").main("S250818k", "AT 2025ulz") == 0
        params = api.request.call_args[1]["params"]
        assert dict(params)["candidate"] == "AT 2025ulz"
        out = capsys.readouterr().out
        assert "15h51m54.20s" in out and "+30d54m08.7s" in out
        assert "z = 0.0848  [spectrum of the host galaxy, GCN 41532]" in out
        assert "T0 +3.19 h" in out
        assert "supports a link to the event" in out
        assert "21.29 +/- 0.13 mag" in out
        # Fainter than a magnitude, below a flux.
        assert ">21 mag" in out and "<30 \u00b5Jy/beam" in out
        assert "cite it" not in out

    def test_shows_a_candidate_with_little_known(self, api, uid, capsys):
        api.request.return_value = self.answer(self.TROVE_ONLY)
        assert load("followup_candidates").main("S250818k", "AT 2025xyz") == 0
        out = capsys.readouterr().out
        assert "named in no report" in out and "not known" in out
        assert "Lightcurve (0 points" in out

    @pytest.mark.parametrize(
        ("value", "hours", "expected"),
        [
            (0.0, True, "00h00m00.00s"),
            (359.9999999, True, "00h00m00.00s"),
            (-0.5, False, "-00d30m00.0s"),
            (29.99999999, False, "+30d00m00.0s"),
        ],
    )
    def test_sexagesimal_rounds_up_through_the_minutes(self, value, hours, expected):
        assert load("followup_candidates").sexagesimal(value, hours) == expected

    @pytest.mark.parametrize(
        ("region", "expected"),
        [
            ("90", "inside the 90% credible region"),
            ("outside", "0.1 deg from their edge"),
            ("error_circle", "inside the error circle"),
            ("overlaps_90", "overlaps the 90% credible region"),
            ("overlaps_error_circle", "overlaps the error circle"),
            (None, "unknown"),
        ],
    )
    def test_names_the_region(self, region, expected):
        candidate = {"credible_region": region, "region_separation_deg": 0.1}
        assert expected in load("followup_candidates").region_text(candidate)

    def test_unknown_event(self, api, uid, capsys):
        api.request.return_value = make_response(
            404,
            {
                "message": "No follow-up reports found for this event.",
                "status_code": "404",
            },
        )
        assert load("followup_candidates").main("NOPE") == 1
        assert "Nothing found" in capsys.readouterr().out

    def test_missing_uid_explains_the_setup(self, api, capsys):
        assert load("followup_candidates").main("S250818k") == 1
        assert "ASTROCOLIBRI_UID" in capsys.readouterr().out
        api.request.assert_not_called()
