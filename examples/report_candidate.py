"""
Report a source as a possible counterpart of an event.

Setup:
    pip install astro-colibri
    export ASTROCOLIBRI_API_TOKEN="colibri_..."

    Create the token in the app at astro-colibri.com/account, under
    Observatory & TOM access > Community observatories.

Run:
    python examples/report_candidate.py MYOBS S250206dm "AT 2026abc" 34.302 53.360
    python examples/report_candidate.py MYOBS S250206dm "AT 2026abc" 34.302 53.360 promising

You must be a member of the observatory (MYOBS here). The candidate joins
the event's follow-up campaign at once, attributed to your observatory. A
name or a position is enough; pass "" as the name to report a position
only. The optional last argument says how likely you consider it the
counterpart: candidate (the default), promising, disfavoured, ruled_out or
counterpart.

To add your measurements of the candidate, pass ``observations=[...]`` to
``submit_observation_report`` as in submit_observation_report.py: with one
candidate, all rows of the report are about it.
"""

from __future__ import annotations

import sys

from astrocolibri import (
    AstrocolibriAuthError,
    AstrocolibriConfigError,
    AstrocolibriError,
    AstrocolibriNotFoundError,
    Client,
)


def main(
    observatory: str,
    event: str,
    name: str,
    ra: str,
    dec: str,
    status: str = "candidate",
) -> int:
    try:
        candidate = {"ra": float(ra), "dec": float(dec), "status": status}
    except ValueError:
        print(f"RA and Dec must be numbers in degrees, got {ra!r} and {dec!r}.")
        return 1
    if name.strip():
        candidate["name"] = name.strip()

    with Client() as client:
        try:
            result = client.submit_observation_report(
                observatory,
                source_name=event,
                candidates=[candidate],
            )
        except AstrocolibriConfigError as error:
            # Rejected before anything was sent.
            print(f"Invalid report: {error}")
            return 1
        except AstrocolibriAuthError as error:
            print(f"Not allowed: {error}")
            return 1
        except AstrocolibriNotFoundError as error:
            print(f"Not found: {error}")
            return 1
        except AstrocolibriError as error:
            print(f"The submission failed: {error}")
            return 1

    if result["status"] == "unchanged":
        print(f"This report was already submitted as {result['report_id']}.")
        return 0
    for listed in result.get("candidates", []):
        known = "a new candidate" if listed.get("new") else "already listed"
        print(
            f"{listed.get('name')}: {listed.get('status')} "
            f"({known}) in the follow-up of {result['source_name']}."
        )
    print(f"Stored report {result['report_id']}.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (6, 7):
        print(__doc__)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
