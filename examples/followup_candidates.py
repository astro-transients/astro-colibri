"""
List the follow-up candidates of an event, or show one of them in detail.

Setup:
    pip install "astro-colibri>=1.5.0"
    export ASTROCOLIBRI_UID="your-user-id"    # shown at https://astro-colibri.com/account

Run:
    python examples/followup_candidates.py S250818k
    python examples/followup_candidates.py S250818k "AT 2025ulz"

Astro-COLIBRI reads the follow-up reports of an event and keeps one record
per candidate counterpart they name. The first form lists the candidates; the
second shows one of them, by name, alias or id: what the reports conclude
about it, its position, redshift and distance, and its lightcurve.

Each run needs your user ID and counts once against your daily API quota.
Magnitudes and fluxes are shown as the reports give them: read the linked
report before you combine them (AB or Vega, extinction).

For a gravitational-wave event the answer can carry the ranking of TROVE.
Candidates marked "(TROVE)" are ranked there and named in no report. If you
use the ranks, cite TROVE: https://trove.as.arizona.edu/docs/citations.html
"""

from __future__ import annotations

import sys
import textwrap

from astrocolibri import (
    AstrocolibriAuthError,
    AstrocolibriError,
    AstrocolibriNotFoundError,
    AstrocolibriRateLimitError,
    Client,
)

STATUS = {
    "candidate": "candidate (named, no conclusion yet)",
    "promising": "promising (evidence for a link to the event)",
    "disfavoured": "disfavoured (evidence against a link to the event)",
    "ruled_out": "ruled out (concluded to be unrelated to the event)",
    "counterpart": "counterpart of the event",
}
RULE = {
    "sn_classification": "Astro-COLIBRI rule: a supernova is not the counterpart of a merger",
    "discovered_before_event": "Astro-COLIBRI rule: discovered more than 1 h before the event",
    "outside_localisation": "Astro-COLIBRI rule: clearly outside the localisation of the event",
}
REASON = {
    "sn_ia": "type Ia supernova",
    "sn_other": "supernova (not type Ia)",
    "cv": "cataclysmic variable",
    "agn": "active galactic nucleus",
    "stellar_flare": "stellar flare",
    "variable_star": "variable star",
    "artefact": "artefact, not a real source",
    "moving_object": "moving object",
    "pre_existing": "existed before the event",
    "redshift_mismatch": "redshift does not match the event",
    "outside_region": "outside the localisation of the event",
    "other": "other (see the quote)",
}
VERDICT = {
    "reported": "reports it as a new candidate",
    "observed": "observed it, no conclusion about a link",
    "supports": "supports a link to the event",
    "disfavours": "disfavours a link to the event",
    "rules_out": "rules out a link to the event",
    "retracts": "withdraws its own candidate",
    "assumes": "treats it as the counterpart",
    "confirms": "confirms it as the counterpart",
}
REDSHIFT_SOURCE = {
    "transient": "spectrum of the transient",
    "host_spec": "spectrum of the host galaxy",
    "host_phot": "photometry of the host galaxy",
    "tns": "TNS",
    "report": "follow-up report",
}
# The same unit, the way different reports write it.
FLUX_UNIT = {
    "uJy": "µJy",
    "microJy": "µJy",
    "microJanksy": "µJy",
    "microJansky": "µJy",
    "microJy/beam": "µJy/beam",
    "uJy/beam": "µJy/beam",
    "cts/s": "counts/s",
    "erg/cm^2/s": "erg/cm²/s",
}


def is_trove_only(c):
    return c.get("source") == "trove"  # ranked by TROVE, named in no report


def sexagesimal(value, hours=False):
    """Degrees as 15h51m54.20s or +30d54m08.7s."""
    digits, scale = (2, 100) if hours else (1, 10)
    total = round(abs(value) / (15 if hours else 1) * 3600 * scale)
    whole, rest = divmod(total, 3600 * scale)
    minutes, seconds = divmod(rest, 60 * scale)
    seconds = f"{seconds / scale:0{digits + 3}.{digits}f}"
    if hours:
        return f"{whole % 24:02d}h{minutes:02d}m{seconds}s"
    return f"{'-' if value < 0 else '+'}{whole:02d}d{minutes:02d}m{seconds}s"


def duration(seconds):
    """Seconds relative to the event as hours or days, with their sign."""
    if abs(seconds) < 86400:
        return f"{seconds / 3600:+.2f} h"
    return f"{seconds / 86400:+.2f} d"


def source_text(source):
    """Where a value comes from: "report:41532" is GCN Circular 41532."""
    kind, _, number = str(source or "").partition(":")
    if kind == "report" and number:
        return f"GCN {number}" if number.isdigit() else f"report {number}"
    return {"tns": "TNS", "trove": "TROVE"}.get(kind, str(source or ""))


def region_text(c):
    """The localisation region of the event that holds the candidate.

    The X% credible region is the part of the sky that contains the true
    position of the event with a probability of X%. The API names the
    smallest one that holds the candidate.
    """
    region = str(c.get("credible_region") or "unknown")
    if region.isdigit():
        return f"inside the {region}% credible region of the event"
    if region == "outside":
        distance = c.get("region_separation_deg")
        away = "" if distance is None else f", {distance:g} deg from their edge"
        return f"outside the credible regions of the event{away}"
    if region == "region":
        return "inside the localisation region of the event"
    if region == "error_circle":
        return "inside the error circle of the event"
    if region == "overlaps_error_circle":
        return "its own error circle overlaps the error circle of the event"
    if region.startswith("overlaps_"):
        level = region.removeprefix("overlaps_")
        area = f"{level}% credible region" if level.isdigit() else "localisation region"
        return f"its own error circle overlaps the {area} of the event"
    return "unknown (no position or no localisation)"


def redshift_text(c):
    given = c.get("redshift_reported") or {}
    if given.get("values"):
        text = ("-" if given.get("is_range") else " or ").join(given["values"])
        text = (
            f"{given.get('limit') or ''}{'~' if given.get('approximate') else ''}{text}"
        )
        if given.get("error"):
            text += f" +/- {given['error']}"
        if given.get("uncertain"):
            text += " (uncertain)"
    elif c.get("redshift") is not None:
        text = f"{c['redshift']:g}"
    else:
        return None
    sources = [REDSHIFT_SOURCE.get(c.get("redshift_source"))]
    if c.get("redshift_report_id"):
        sources.append(source_text(f"report:{c['redshift_report_id']}"))
    sources = ", ".join(s for s in sources if s)
    return f"z = {text}" + (f"  [{sources}]" if sources else "")


def brightness_text(point):
    limit = point.get("upper_limit")
    if point.get("mag") is not None:
        value, error, unit = point["mag"], point.get("mag_err"), "mag"
        sign = ">" if limit else ""  # fainter than
    elif point.get("flux") is not None:
        value, error = point["flux"], None
        unit = FLUX_UNIT.get(
            point.get("flux_unit"), point.get("flux_unit") or "(no unit given)"
        )
        sign = "<" if limit else ""
    else:
        return "-"
    text = f"{sign}{value:g}"
    if error is not None and not limit:
        text += f" +/- {error:g}"
    return f"{text} {unit}"


def print_row(label, value):
    if value:
        print(
            textwrap.fill(
                str(value),
                100,
                initial_indent=f"  {label:<17}",
                subsequent_indent=" " * 19,
            )
        )


def print_text(text, indent=6):
    print(
        textwrap.fill(
            text, 100, initial_indent=" " * indent, subsequent_indent=" " * indent
        )
    )


def print_event(registry):
    event = registry.get("parent") or {}
    print(f"Event {event.get('source_name') or registry.get('source_name')}")
    time = str(registry.get("event_time_utc") or event.get("time") or "")[:19]
    print_row("Time (T0)", f"{time.replace('T', ' ')} UTC" if time else None)
    distance, error = event.get("distance"), event.get("distance_error")
    if distance and distance > 0:
        text = f"{distance:.0f}"
        if error and error > 0:
            text += f" +/- {error:.0f}"
        print_row("Distance", f"{text} Mpc")
    extraction = registry.get("extraction") or {}
    if extraction.get("reports"):
        print_row(
            "Reports read", f"{extraction.get('done')} of {extraction['reports']}"
        )


def print_list(registry):
    candidates = registry["candidates"]
    print(f"\n{len(candidates)} candidates")
    for number, c in enumerate(candidates, 1):
        print(f"\n{number}. {c['name']}")
        status = (c.get("status") or "-").replace("_", " ")
        if is_trove_only(c):
            status += " (TROVE)"
        if c.get("contested"):
            status += ", contested (the reports disagree)"
        print_row("Status", status)
        if c.get("ra") is None or c.get("dec") is None:
            print_row("Position", "not known")
        else:
            print_row(
                "Position", f"RA {c['ra']:.5f} deg, Dec {c['dec']:+.5f} deg (J2000)"
            )
        print_row("Region", region_text(c))
        print_row("Classification", c.get("classification"))
        print_row("Redshift", redshift_text(c))
        points = len(c.get("points") or [])
        print_row("Lightcurve", f"{points} points" if points else None)
        trove = c.get("trove") or {}
        if trove.get("rank"):
            print_row("TROVE rank", f"{trove['rank']} of {trove['of']} transients")
    print(
        "\nRegion: the smallest credible region of the event that holds the candidate."
    )
    print(
        "The 90% region contains the true position of the event with 90% probability."
    )


def print_details(c):
    print(f"\nCandidate {c['name']}")
    print_row("Other names", ", ".join(c.get("aliases") or []))
    status = STATUS.get(c.get("status"), c.get("status") or "-")
    if is_trove_only(c):
        status = "candidate (TROVE): ranked by TROVE, named in no report"
    print_row("Status", status)
    if c.get("contested"):
        print_row("Contested", "yes, the reports disagree")
    print_row("Reason", REASON.get(c.get("reason"), c.get("reason")))
    set_by = RULE.get(c.get("status_rule"), c.get("status_rule"))
    if not set_by and c.get("status_report_id"):
        set_by = source_text(f"report:{c['status_report_id']}")
    print_row("Status set by", set_by)
    if c.get("status_excerpt"):
        print_row("Quote", f'"{c["status_excerpt"]}"')

    print("\nPosition (J2000)")
    if c.get("ra") is None or c.get("dec") is None:
        print_row("RA, Dec", "not known")
    else:
        print_row("RA", f"{c['ra']:.5f} deg  =  {sexagesimal(c['ra'], hours=True)}")
        print_row("Dec", f"{c['dec']:+.5f} deg  =  {sexagesimal(c['dec'])}")
        error = c.get("pos_err_arcsec")
        print_row("Position error", None if error is None else f"{error:g} arcsec")
        print_row("Position from", source_text(c.get("position_source")))
    print_row("Region", region_text(c))

    print("\nProperties")
    print_row(
        "Found in",
        {"xray": "X-ray", "gw": "gravitational waves"}.get(
            c.get("kind"), c.get("kind")
        ),
    )
    discovery = c.get("discovery_dt_s")
    print_row(
        "Discovery", None if discovery is None else f"T0 {duration(discovery)}  [TNS]"
    )
    if c.get("classification"):
        origin = "TNS" if c.get("classification_source") == "tns" else ""
        if c.get("classification_report_id"):
            origin = source_text(f"report:{c['classification_report_id']}")
        print_row(
            "Classification", c["classification"] + (f"  [{origin}]" if origin else "")
        )
    print_row("Redshift", redshift_text(c))
    distance = c.get("distance_consistency")
    if distance:
        print_row(
            "Distance",
            f"{distance['candidate_distance_mpc']:g} Mpc (from the redshift); the event is at "
            f"{distance['event_distance_mpc']:g} +/- {distance['event_distance_error_mpc']:g} Mpc, "
            f"a difference of {distance['sigma']:g} sigma",
        )
    print_row("Host galaxy", c.get("host"))
    trove = c.get("trove") or {}
    if trove.get("rank"):
        score = "" if trove.get("score") is None else f", score {trove['score']:.3g}"
        print_row("TROVE rank", f"{trove['rank']} of {trove['of']} transients{score}")
        print_row("TROVE page", trove.get("url"))

    timeline = c.get("timeline") or []
    print(f"\nReports ({len(timeline)}, times in UTC)")
    for entry in timeline:
        date = str(entry.get("date") or "")[:16].replace("T", " ") or "no date"
        verdict = VERDICT.get(entry.get("verdict"), entry.get("verdict") or "-")
        reason = entry.get("reason")
        reason = "" if reason == "other" else REASON.get(reason, reason)
        print(
            f"  {date}  {entry.get('observatory') or 'unknown observatory'}: {verdict}"
            + (f" ({reason})" if reason else "")
        )
        if entry.get("excerpt"):
            print_text(f'"{entry["excerpt"]}"')
        if entry.get("url"):
            print(f"      {entry['url']}")

    points = c.get("points") or []
    print(
        f"\nLightcurve ({len(points)} points, as reported; > and < mark upper limits)"
    )
    if points:
        print(
            f"  {'Time since T0':<14} {'Date (UTC)':<17} {'Filter/band':<16} {'Brightness':<22} {'Source':<11} Observatory"
        )
    for point in points:
        seconds = point.get("t_s")
        when = "unknown" if seconds is None else duration(seconds)
        date = str(point.get("time_utc") or "-")[:16].replace("T", " ")
        print(
            f"  {when:<14} {date:<17} {point.get('filter') or '-':<16} {brightness_text(point):<22} "
            f"{source_text('report:' + str(point.get('report_id') or '')):<11} {point.get('observatory') or '-'}"
        )


def main(event, candidate=None) -> int:
    with Client() as client:
        try:
            registry = client.get_followup_candidates(name=event, candidate=candidate)
        except AstrocolibriAuthError as error:
            # No user ID configured, or one the API does not recognise. The
            # message says which, and never contains the ID itself.
            print(error)
            return 1
        except AstrocolibriNotFoundError as error:
            # No follow-up reports for this event, or no such candidate.
            print(f"Nothing found: {error}")
            return 1
        except AstrocolibriRateLimitError as error:
            renewal = error.reset_time or "an unreported time"
            print(
                f"Your daily API quota is used up. It renews at {renewal} (server time)."
            )
            return 1
        except AstrocolibriError as error:
            print(f"The request failed: {error}")
            return 1

    print_event(registry)
    if candidate:
        print_details(registry["candidates"][0])
    else:
        print_list(registry)
    if any(c.get("trove") for c in registry["candidates"]):
        print(
            "\nRanks by TROVE, https://trove.as.arizona.edu: cite it if you use them."
        )
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        print(__doc__)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
