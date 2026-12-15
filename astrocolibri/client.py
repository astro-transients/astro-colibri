"""
astrocolibri/client.py

Astro-Colibri API client.

A synchronous wrapper around the public Astro-COLIBRI API at
https://astro-colibri.science. It looks up events and sources, searches for
transients by time window or around a position, and submits observation
reports for your observatory. Results are the API's own JSON as plain Python
objects: unknown fields are preserved and nothing is reshaped.

The client never retries a request on its own. A search can consume your
daily quota or start expensive processing on the server, so repeating one
is always your decision.
"""

from __future__ import annotations

import gzip
import json
import math
import numbers
import os
import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import quote, quote_plus

import requests

from ._parsing import (
    Angle,
    TimeLike,
    parse_dec,
    parse_ra,
    parse_radius,
    to_api_time_range,
)
from ._version import __version__
from .exceptions import (
    AstrocolibriAPIError,
    AstrocolibriAuthError,
    AstrocolibriConfigError,
    AstrocolibriNotFoundError,
    AstrocolibriRateLimitError,
    AstrocolibriTransportError,
)

#: Environment variable holding the user ID when ``uid`` is not passed.
UID_ENV_VAR = "ASTROCOLIBRI_UID"

#: Environment variable holding the personal API token when ``token`` is not passed.
TOKEN_ENV_VAR = "ASTROCOLIBRI_API_TOKEN"

#: Heavy event fields the API leaves out unless they are requested.
OPTIONAL_PARAMETERS = ("gw_contours", "archive")

# Where users find their user ID; linked from every UID-related error.
_ACCOUNT_URL = "https://astro-colibri.com/account"

# Where observatory members create their API token on that page.
_TOKEN_LOCATION = "Observatory & TOM access > Community observatories"

# Sent when no filter is given: every event the account may access. Sending
# it explicitly, instead of leaving the filter out, keeps the request
# cacheable on the server and independent of any filters saved in the app.
_MATCH_ALL_FILTER = {
    "type": "TrueSpecification",
    "isActivated": True,
    "defaultState": False,
}

_RETURN_FORMATS = ("json", "url", "votable")
_MISSING_POLICIES = ("raise", "skip")
_MAX_CONTOUR_MARGIN = 20.0

# /source_details answers an unknown name with these values, not a 404.
_SOURCE_SENTINEL = -1000

# /event marks an identifier that matched nothing with this error text.
_EVENT_NOT_FOUND = "event not found"
_EVENT_FAILURE_KEYS = frozenset({"trigger_id", "error", "message", "internal_error"})

_RESET_TIME = re.compile(r"Renewal at\s+(.+?)\s*$")
_ENVELOPE_KEYS = frozenset({"message", "status_code", "error"})
_SNIPPET_LENGTH = 200
_NOT_JSON = object()

SearchResult = Union[Dict[str, Any], str]


class Client:
    """
    Astro-Colibri API client.

    Looks up events and sources, and searches for transients by time window
    or around a sky position, through the public Astro-COLIBRI API.

    Event and source lookups are free. The two searches,
    :meth:`latest_transients` and :meth:`cone_search`, and
    :meth:`get_saved_filters` need your Astro-COLIBRI user ID and count
    against a daily per-account quota (100 requests at the time of writing).
    An identical search repeated within the same half hour is normally
    answered from the API's cache and does not count again.

    Get your user ID from https://astro-colibri.com/account, then either
    export it::

        export ASTROCOLIBRI_UID="your-user-id"

    or pass it to the constructor. The explicit argument wins.

    Quick start::

        from astrocolibri import Client

        with Client() as client:              # reads ASTROCOLIBRI_UID
            event = client.get_event("GRB 190829A")
            print(event["trigger_id"], event["ra"], event["dec"])

            results = client.latest_transients(
                start="2026-09-01T00:00:00Z",
                end="2026-09-02T00:00:00Z",
            )
            for transient in results["voevents"]:
                print(transient.get("source_name"), transient.get("type"))

    Submitting observation reports (:meth:`submit_observation_report`)
    needs your personal API token instead. Members of an observatory create
    it in the app at https://astro-colibri.com/account, under *Observatory &
    TOM access* > *Community observatories*. Export it as
    ``ASTROCOLIBRI_API_TOKEN`` or pass ``Client(token=...)``.

    The user ID and the token live only in memory: they are never written to
    disk, never shown by ``repr()``, and replaced by ``<uid>`` and
    ``<token>`` in every error message.

    A ``Client`` holds a :class:`requests.Session`, which is not thread-safe.
    Use one ``Client`` per thread.
    """

    #: Base URL of the public Astro-COLIBRI API.
    API_URL: str = "https://astro-colibri.science"

    #: Seconds a request may take before it is abandoned, unless overridden.
    DEFAULT_TIMEOUT: float = 30.0

    def __init__(
        self,
        uid: Optional[str] = None,
        *,
        token: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        session: Optional[requests.Session] = None,
    ) -> None:
        """
        Create an API client.

        Args:
            uid:
                Your Astro-COLIBRI user ID, from
                https://astro-colibri.com/account. Surrounding whitespace is
                removed.

                - Omitted (default): read from the ``ASTROCOLIBRI_UID``
                  environment variable when the client is created. If the
                  variable is unset or empty the client has no user ID,
                  which is enough for event and source lookups.
                - Given: takes precedence over the environment variable. An
                  empty string is rejected, since it is almost always a
                  configuration mistake.
            token:
                Your personal API token, needed only to submit observation
                reports. Read from ``ASTROCOLIBRI_API_TOKEN`` when omitted,
                with the same rules as ``uid``. It is sent only in the
                ``Authorization`` header of the requests that need it.
            timeout:
                Seconds a request may take before it is abandoned. Every
                method also accepts its own ``timeout``.
            session:
                A :class:`requests.Session` to send requests through, for
                example one configured with a proxy or a custom CA bundle.
                The client sets its own headers per request and leaves the
                session's settings untouched. A session you pass in is not
                closed by :meth:`close`: it belongs to you.

        Raises:
            AstrocolibriConfigError: If ``uid`` or ``token`` is given but
                empty or not a string, or ``timeout`` is not a positive number.

        Example::

            client = Client()                 # reads ASTROCOLIBRI_UID
            client = Client(uid=my_uid)       # explicit, wins over the variable
        """
        self._uid = _resolve_uid(uid)
        self._token = _resolve_token(token)
        self._timeout = _positive_timeout(timeout)
        self._owns_session = session is None
        self._session = requests.Session() if session is None else session

    @property
    def has_uid(self) -> bool:
        """Whether a user ID is configured, without revealing it."""
        return self._uid is not None

    @property
    def has_token(self) -> bool:
        """Whether an API token is configured, without revealing it."""
        return self._token is not None

    # ── Events ───────────────────────────────────────────────────────────────

    def get_event(
        self,
        identifier: str,
        *,
        optional_parameters: Union[str, Sequence[str], None] = (),
        simbad: bool = False,
        include_custom_events: bool = False,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Retrieve one event by trigger ID or name.

        The API matches ``identifier`` against trigger IDs, source names and
        discoverer designations, and tolerates spacing differences
        (``"GRB190829A"`` finds ``"GRB 190829A"``). When several events share
        a name, only one of them is returned, and not necessarily the
        best-localized one. To see every event recorded under a name, list
        them with :meth:`resolve_source` and fetch the one you want by its
        ``trigger_id``.

        Event lookups do not count against your API quota.

        Args:
            identifier:
                A trigger ID, source name or discoverer designation.
            optional_parameters:
                Heavy fields to include, ``"gw_contours"`` and/or
                ``"archive"``. Fields you do not request come back as
                ``{"Parameter": "Not requested"}``.
            simbad:
                Build the event from SIMBAD instead of the Astro-COLIBRI
                database. Intended for sources that
                :meth:`get_source_summary` reports with
                ``origin == "SIMBAD"``.
            include_custom_events:
                Also search the events you created yourself in the
                Astro-COLIBRI app. Needs a user ID, which is then sent with
                the request.
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            The event as a ``dict``, with every field the API returns.

        Raises:
            AstrocolibriNotFoundError: If no event matches ``identifier``.
            AstrocolibriConfigError: If an argument is invalid. Nothing is
                sent in that case.
            AstrocolibriAuthError: If ``include_custom_events`` is set and no
                user ID is configured.
            AstrocolibriAPIError: If the API fails to process the request.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            event = client.get_event("GRB 190829A")
            print(event["trigger_id"], event["ra"], event["dec"], event["err"])

            event = client.get_event("GRB 190829A", optional_parameters=["archive"])
        """
        events = self._fetch_events(
            [identifier],
            optional_parameters=optional_parameters,
            simbad=simbad,
            include_custom_events=include_custom_events,
            missing="raise",
            timeout=timeout,
        )
        return events[0]

    def get_events(
        self,
        identifiers: Sequence[str],
        *,
        optional_parameters: Union[str, Sequence[str], None] = (),
        simbad: bool = False,
        include_custom_events: bool = False,
        missing: str = "raise",
        timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """
        Retrieve several events in a single request.

        Each identifier is resolved exactly as in :meth:`get_event`, and the
        events come back in the order the identifiers were given.

        Event lookups do not count against your API quota.

        Args:
            identifiers:
                Trigger IDs, source names or discoverer designations.
            missing:
                What to do when some identifiers match no event.

                - ``"raise"`` (default): raise
                  :exc:`AstrocolibriNotFoundError` naming them.
                - ``"skip"``: return only the events that were found.
            optional_parameters, simbad, include_custom_events, timeout:
                As in :meth:`get_event`.

        Returns:
            A list of event dicts.

        Raises:
            AstrocolibriNotFoundError: If ``missing="raise"`` and an
                identifier matches no event.
            AstrocolibriConfigError: If an argument is invalid. Nothing is
                sent in that case.
            AstrocolibriAuthError: If ``include_custom_events`` is set and no
                user ID is configured.
            AstrocolibriAPIError: If the API fails to process the request, or
                fails on one of the identifiers while ``missing="raise"``.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            events = client.get_events(
                ["GRB 190829A", "922968", "not-an-event"],
                missing="skip",
            )
        """
        return self._fetch_events(
            identifiers,
            optional_parameters=optional_parameters,
            simbad=simbad,
            include_custom_events=include_custom_events,
            missing=missing,
            timeout=timeout,
        )

    def get_event_voevent(
        self,
        identifier: str,
        *,
        optional_parameters: Union[str, Sequence[str], None] = (),
        timeout: Optional[float] = None,
    ) -> str:
        """
        Retrieve one event as a VOEvent XML document.

        The event is resolved exactly as in :meth:`get_event`.

        Args:
            identifier:
                A trigger ID, source name or discoverer designation.
            optional_parameters, timeout:
                As in :meth:`get_event`.

        Returns:
            The VOEvent document as ``str``.

        Raises:
            AstrocolibriNotFoundError: If no event matches ``identifier``.
            AstrocolibriConfigError: If an argument is invalid.
            AstrocolibriAPIError: If the API fails to process the request.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            xml = client.get_event_voevent("GRB 190829A")
            with open("GRB190829A.xml", "w") as f:
                f.write(xml)

            event = parse_voevent(xml)      # from astrocolibri import parse_voevent
            print(event.time, event.position, event.get("observatory"))
        """
        name = _required_text(identifier, "identifier")
        params: List[Tuple[str, str]] = [("trigger_id", name)]
        params += [
            ("optional_parameters", key)
            for key in _optional_parameters(optional_parameters)
        ]
        return self._request_text(
            "GET",
            "/get_event_as_voevent",
            params=params,
            timeout=timeout,
            not_found=f"No event found for {name!r}.",
        )

    # ── Sources ──────────────────────────────────────────────────────────────

    def resolve_source(
        self, name: str, *, timeout: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        """
        List every event recorded under a source name.

        One source often has several localizations, for example a GRB seen
        by both Swift/XRT and Fermi/GBM. This returns a short summary of
        each, best-localized first, so you can choose one and fetch it in
        full with :meth:`get_event`.

        Each summary has ``trigger_id``, ``ra``, ``dec``, ``err`` (the
        localization uncertainty, in degrees) and ``timestamp`` (milliseconds
        since the Unix epoch), plus ``observatory`` and ``instrument`` when
        they are known.

        Only transient events are searched. A catalog source (TeVCat, 4FGL,
        X-ray binaries), a bright star or an object known only to SIMBAD
        gives an empty list: use :meth:`get_source_summary` for those.

        Source lookups do not count against your API quota.

        Args:
            name:
                The source name, e.g. ``"GRB 190829A"``.
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            Event summaries sorted by ascending ``err``. An empty list when
            no transient event is recorded under ``name``.

        Raises:
            AstrocolibriConfigError: If ``name`` is empty.
            AstrocolibriAPIError: If the API fails to process the request.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            summaries = client.resolve_source("GRB 190829A")
            for summary in summaries:
                print(summary["trigger_id"], summary.get("observatory"), summary["err"])

            best = client.get_event(summaries[0]["trigger_id"])
        """
        source = _required_text(name, "name")
        payload = self._request_json(
            "GET",
            "/source_details",
            params={"name": source, "all_events": "true"},
            timeout=timeout,
        )
        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list):
            raise self._malformed("/source_details", payload)
        return events

    def get_source_summary(
        self, name: str, *, timeout: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Position of a source, from any catalog Astro-COLIBRI knows.

        Unlike :meth:`resolve_source`, this also covers catalog sources
        (TeVCat, 4FGL, X-ray binaries), bright stars and, as a last resort,
        SIMBAD. It returns a single summary: for a source with several
        localizations, the best-localized one.

        The summary includes the position (``ra``, ``dec``) and, depending
        on where the source was found, fields such as ``err``,
        ``trigger_id``, ``timestamp`` (milliseconds since the Unix epoch)
        and ``origin`` (``"Astro-COLIBRI"`` or ``"SIMBAD"``). For a SIMBAD
        source, ``get_event(name, simbad=True)`` builds a full event.

        A SIMBAD lookup can take much longer than the default timeout. When
        you expect one, pass a generous ``timeout``, e.g. ``timeout=300``.

        Source lookups do not count against your API quota.

        Args:
            name:
                The source name, e.g. ``"Crab"`` or ``"GRB 190829A"``.
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            The summary as a ``dict``, or ``None`` if no catalog knows
            ``name``.

        Raises:
            AstrocolibriConfigError: If ``name`` is empty.
            AstrocolibriAPIError: If the API fails to process the request.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            summary = client.get_source_summary("Crab", timeout=300)
            if summary is None:
                print("unknown source")
            else:
                print(summary["ra"], summary["dec"], summary.get("origin"))
        """
        source = _required_text(name, "name")
        payload = self._request_json(
            "GET",
            "/source_details",
            params={"name": source},
            timeout=timeout,
        )
        if not isinstance(payload, dict):
            raise self._malformed("/source_details", payload)
        if (
            payload.get("ra") == _SOURCE_SENTINEL
            and payload.get("dec") == _SOURCE_SENTINEL
        ):
            return None
        return payload

    # ── Follow-up candidates ─────────────────────────────────────────────────

    def get_followup_candidates(
        self,
        trigger_id: Optional[str] = None,
        name: Optional[str] = None,
        candidate: Optional[str] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        The candidate counterparts named in an event's follow-up reports.

        Astro-COLIBRI reads the follow-up reports of an event (GCN Circulars
        and the reports observatories file) and keeps one record per
        candidate counterpart they name: its status, position,
        classification, redshift, lightcurve points and a timeline of the
        reports with quotes.

        A status follows what the report authors conclude, except for three
        rules of Astro-COLIBRI, which ``status_rule`` names:

        - ``"sn_classification"``: for a gravitational-wave event, a
          candidate classified as a supernova is ``disfavoured``;
        - ``"discovered_before_event"``: for a gravitational-wave event, a
          candidate whose TNS discovery date is more than one hour before
          the event is ``disfavoured``;
        - ``"outside_localisation"``: for any event, a candidate that lies
          clearly outside the latest localisation is ``ruled_out``, unless a
          report confirms it as the counterpart.

        A status set by a rule has an empty ``status_report_id``; a status
        that follows a report names it there and has an empty
        ``status_rule``.

        For a gravitational-wave event the answer can also carry the ranking
        of TROVE (https://trove.as.arizona.edu; Franz, Vieira et al. 2026,
        arXiv:2612.06408): ``trove`` on a candidate is its rank among the
        transients TROVE scores for the event, ``trove`` on the answer says
        when the ranks were fetched, and candidates with ``source: "trove"``
        are TROVE's best-ranked transients that no report names (no status
        of the reports). Scores compare only within one event. If you use
        the ranks, cite TROVE as asked on
        https://trove.as.arizona.edu/docs/citations.html.

        Give the event by ``trigger_id`` and/or ``name`` for its campaign;
        add ``candidate`` (an id, name or alias) to keep only that candidate.
        ``candidate`` alone lists the campaigns that name that transient.

        Needs your user ID: each call counts against your daily API quota.

        Args:
            trigger_id:
                Trigger ID of the event.
            name:
                Name of the event, for example ``"S250206dm"``.
            candidate:
                A candidate's id, name or alias, for example ``"AT 2025bbo"``.
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            The API's answer as a ``dict``. For an event: ``candidates``
            (each with ``id``, ``name``, ``aliases``, ``status``,
            ``points``, ``timeline``, ``history`` and more), ``changes``,
            ``summary``, ``unattributed``, ``extraction``, ``parent`` and
            ``reference``. For ``candidate`` alone: ``candidate`` and
            ``campaigns``, a list of ``{"parent": ..., "candidate": ...}``.

        Raises:
            AstrocolibriConfigError: If no argument is given, or one is
                empty. Nothing is sent then.
            AstrocolibriNotFoundError: If the event has no follow-up reports,
                or the campaign has no such candidate.
            AstrocolibriAPIError: If the API fails to process the request.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            registry = client.get_followup_candidates(name="S250206dm")
            for found in registry["candidates"]:
                print(found["name"], found["status"], len(found["points"]))

            campaigns = client.get_followup_candidates(candidate="AT 2025bbo")
            for entry in campaigns["campaigns"]:
                print(entry["parent"]["source_name"], entry["candidate"]["status"])
        """
        params: Dict[str, str] = {}
        for key, value in (
            ("trigger_id", trigger_id),
            ("name", name),
            ("candidate", candidate),
        ):
            if value is not None:
                params[key] = _required_text(value, key)
        if not params:
            raise AstrocolibriConfigError(
                "Name the event (trigger_id, name) or the candidate."
            )
        params["uid"] = self._require_uid("get_followup_candidates()")
        payload = self._request_json(
            "GET",
            "/followup_candidates",
            params=params,
            timeout=timeout,
        )
        expected = "campaigns" if set(params) == {"candidate", "uid"} else "candidates"
        if not isinstance(payload, dict) or not isinstance(payload.get(expected), list):
            raise self._malformed("/followup_candidates", payload)
        return payload

    # ── Searches ─────────────────────────────────────────────────────────────

    def latest_transients(
        self,
        *,
        start: TimeLike,
        end: TimeLike,
        event_filter: Optional[Dict[str, Any]] = None,
        use_saved_filters: bool = False,
        optional_parameters: Union[str, Sequence[str], None] = (),
        include_watchlist: bool = False,
        return_format: str = "json",
        timeout: Optional[float] = None,
    ) -> SearchResult:
        """
        Search for transients within a time window.

        Needs a user ID and counts against your daily API quota. Fixed
        window bounds make repeated calls cacheable: a window ending at
        ``datetime.now()`` is a new search every time.

        By default every event your account may access is returned. Narrow
        the search with ``event_filter``, an API filter dictionary as
        documented at https://astro-colibri.science/apidoc#endpoint-latest_transients,
        or apply the
        filters saved in your Astro-COLIBRI app with
        ``use_saved_filters=True``.

        Args:
            start, end:
                The search window, as timezone-aware datetimes or ISO 8601
                strings with a timezone (``"2026-09-01T00:00:00Z"``). Times
                without a timezone are rejected rather than guessed.
            event_filter:
                An API filter dictionary. Cannot be combined with
                ``use_saved_filters``.
            use_saved_filters:
                Apply the latest filters saved in the Astro-COLIBRI app for
                your account; the API fails if none were saved. Such a search
                is never answered from the API's cache, so every call counts
                against your quota.
            optional_parameters:
                Heavy event fields to include, ``"gw_contours"`` and/or
                ``"archive"``.
            include_watchlist:
                Also return the events on your watchlist, whether or not they
                match the search, under a separate ``"watchlist"`` key.
            return_format:
                - ``"json"`` (default): the results as a ``dict``.
                - ``"votable"``: a VOTable XML document embedding one VOEvent
                  per event, as ``str``.
                - ``"url"``: a link to the results stored as a JSON file, as
                  ``str``. Watchlist events are not included in that file.
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            With ``return_format="json"``, a dict whose ``"voevents"`` list
            holds the transient events, plus a ``"watchlist"`` list when
            ``include_watchlist`` is set. Unknown groups and fields are
            preserved.

        Raises:
            AstrocolibriAuthError: If no user ID is configured, or the API
                does not accept it.
            AstrocolibriRateLimitError: If the daily quota is exhausted.
            AstrocolibriConfigError: If an argument is invalid. Nothing is
                sent and no quota is used.
            AstrocolibriAPIError: If the API rejects the request, for
                example because of an invalid filter.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            results = client.latest_transients(
                start="2026-09-01T00:00:00Z",
                end="2026-09-02T00:00:00Z",
            )
            for event in results["voevents"]:
                print(event.get("source_name"), event.get("type"), event.get("time"))
        """
        uid = self._require_uid("latest_transients()")
        return self._search(
            "/latest_transients",
            uid=uid,
            start=start,
            end=end,
            event_filter=event_filter,
            use_saved_filters=use_saved_filters,
            optional_parameters=optional_parameters,
            include_watchlist=include_watchlist,
            return_format=return_format,
            timeout=timeout,
        )

    def cone_search(
        self,
        *,
        ra: Angle,
        dec: Angle,
        radius: Angle,
        start: TimeLike,
        end: TimeLike,
        event_filter: Optional[Dict[str, Any]] = None,
        use_saved_filters: bool = False,
        contour_trigger_id: Optional[str] = None,
        contour_margin: Optional[float] = None,
        optional_parameters: Union[str, Sequence[str], None] = (),
        include_watchlist: bool = False,
        return_format: str = "json",
        timeout: Optional[float] = None,
    ) -> SearchResult:
        """
        Search for transients around a sky position within a time window.

        Needs a user ID and counts against your daily API quota.

        Angles accept decimal degrees or sexagesimal strings. The unit is
        read from the notation, never guessed from the size of the number:

        - numbers and plain numeric strings are degrees: ``83.63``, ``"83.63"``
        - ``h``/``m``/``s`` is an hour angle: ``"05h34m31.94s"``
        - ``d``/``m``/``s`` or ``°``/``′``/``″`` is degrees: ``"+22d00m52.2s"``
        - colon notation is hours for ``ra`` and degrees for ``dec`` and
          ``radius``: ``ra="05:34:31.94"``, ``dec="+22:00:52.2"``

        Args:
            ra:
                Right ascension of the search center, within [0, 360).
            dec:
                Declination of the search center, within [-90, 90].
            radius:
                Search radius, within (0, 180]. ``"30′"`` is 0.5°. The API
                sets no upper limit of its own, and a wide cone is an
                expensive query.
            start, end:
                The search window, as in :meth:`latest_transients`.
            contour_trigger_id:
                Search inside this event's 90% localization contour instead
                of the circle, for events with extended localizations such as
                gravitational waves, Fermi/GBM and IPN bursts, IceCube
                neutrinos or MAXI transients. Events that store a single
                region are searched inside it: 99% for IPN bursts, the
                containment level of the notice for MAXI. If the event has
                no stored contour, the API falls back to the circle.
                ``"search_region"`` in the result says which was used.
            contour_margin:
                Degrees, within [0, 20], by which to widen the contour. Only
                valid together with ``contour_trigger_id``.
            event_filter, use_saved_filters, optional_parameters, return_format, timeout:
                As in :meth:`latest_transients`.
            include_watchlist:
                Also return the events on your watchlist that lie inside the
                search circle, whatever their date and whether or not they
                match the filter. They are merged into ``"voevents"``, each
                with its distance from the center in degrees as ``"sep"``.

        Returns:
            With ``return_format="json"``, a dict of result groups:
            ``"voevents"`` holds the transient events, ``"sources"``,
            ``"Xsources"`` and ``"icecat"`` hold catalog matches, and
            ``"search_region"`` is ``"circle"`` or ``"contour_90"`` (any
            contour search, whatever the level of the region).
            Catalog sources are not constrained by the time window.

        Raises:
            AstrocolibriAuthError: If no user ID is configured, or the API
                does not accept it.
            AstrocolibriRateLimitError: If the daily quota is exhausted.
            AstrocolibriConfigError: If an argument is invalid, including a
                malformed or out-of-range angle. Nothing is sent and no quota
                is used.
            AstrocolibriAPIError: If the API rejects the request.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            results = client.cone_search(
                ra="05h34m31.94s",
                dec="+22d00m52.2s",
                radius="30′",
                start="2026-09-01T00:00:00Z",
                end="2026-09-08T00:00:00Z",
            )
            print(results["search_region"], len(results["voevents"]))
        """
        uid = self._require_uid("cone_search()")
        properties: Dict[str, Any] = {
            "position": {"ra": parse_ra(ra), "dec": parse_dec(dec)},
            "radius": parse_radius(radius),
        }
        if contour_trigger_id is not None:
            properties["trigger_id"] = _required_text(
                contour_trigger_id, "contour_trigger_id"
            )
        if contour_margin is not None:
            if contour_trigger_id is None:
                raise AstrocolibriConfigError(
                    "contour_margin only applies together with contour_trigger_id; "
                    "without a contour the API would silently ignore it."
                )
            properties["margin"] = _contour_margin(contour_margin)

        return self._search(
            "/cone_search",
            uid=uid,
            start=start,
            end=end,
            event_filter=event_filter,
            use_saved_filters=use_saved_filters,
            optional_parameters=optional_parameters,
            include_watchlist=include_watchlist,
            return_format=return_format,
            timeout=timeout,
            properties=properties,
        )

    # ── Saved filters ────────────────────────────────────────────────────────

    def get_saved_filters(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        """
        The filters saved in the Astro-COLIBRI app for your account.

        Needs a user ID and counts once against your daily API quota. The
        result is a single API filter dictionary: pass it as
        ``event_filter`` to a search, or to :class:`~astrocolibri.EventFilter`
        to filter broker alerts with it. :meth:`EventFilter.from_saved_filters`
        does the latter in one step.

        Args:
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            The filter dictionary, as the API applies it when a search is
            sent with ``use_saved_filters=True``.

        Raises:
            AstrocolibriAuthError: If no user ID is configured, or the API
                does not accept it.
            AstrocolibriNotFoundError: If no filters were ever saved in the
                app for this account.
            AstrocolibriRateLimitError: If the daily quota is exhausted.
            AstrocolibriAPIError: If the API fails otherwise.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            saved = client.get_saved_filters()
            results = client.latest_transients(
                start="2026-09-01T00:00:00Z",
                end="2026-09-02T00:00:00Z",
                event_filter=saved,
            )
        """
        uid = self._require_uid("get_saved_filters()")
        # The user ID goes in the body: a query string would put it in logs.
        payload = self._request_json(
            "POST",
            "/saved_filters",
            json_body={"uid": uid},
            timeout=timeout,
            not_found=(
                "No filters are saved for your account. Set them up in the "
                "Astro-COLIBRI app, or build the filter from a filter "
                "dictionary or an exported filter file instead."
            ),
        )
        spec = payload.get("filter") if isinstance(payload, dict) else None
        if not isinstance(spec, dict) or not spec:
            raise self._malformed("/saved_filters", payload)
        return spec

    # ── Observation reports ──────────────────────────────────────────────────

    def submit_observation_report(
        self,
        observatory: str,
        *,
        trigger_id: Optional[str] = None,
        source_name: Optional[str] = None,
        observations: Optional[Sequence[Dict[str, Any]]] = None,
        redshift: Optional[float] = None,
        comments: Optional[str] = None,
        observation_category: str = "general_report",
        contact_name: Optional[str] = None,
        contact_email: Optional[str] = None,
        update_figure: bool = False,
        candidate: Optional[str] = None,
        candidates: Optional[Sequence[Dict[str, Any]]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Submit an observation report for an event on behalf of your observatory.

        Does what the report form in the app does: the report appears with the
        event's follow-up information, the observatory is added to the event,
        and the observatory's members are notified. Needs your personal API
        token, and you must be a member of ``observatory``. It does not count
        against the search quota.

        The event must already exist in Astro-COLIBRI. Its stored event time
        and Galactic extinction are used to compute the time since trigger and
        the corrected photometry. Submitting the same content again stores
        nothing new: the result then has ``status`` ``"unchanged"``, so a
        failed request can safely be repeated.

        Args:
            observatory:
                Short name of your observatory, for example ``"MYOBS"``.
            trigger_id:
                Trigger ID of the event. Give this, ``source_name``, or both.
            source_name:
                Name of the event, for example ``"GRB 251020A"``.
            observations:
                Up to 1000 measurements, each a dictionary such as::

                    {"observation_type": "detection",   # or "upper_limit"
                     "filter": "r",
                     "magnitude": 18.2, "magnitude_error": 0.1,
                     "time_utc_mid": "2025-10-20T21:14:05Z"}

                The accepted fields are listed at
                https://astro-colibri.science/apidoc#endpoint-observation_report;
                the API rejects any other field.
            redshift:
                Measured redshift.
            comments:
                Free-text summary of the observation.
            observation_category:
                Category of the report, for example ``"photometric"``.
            contact_name, contact_email:
                Who to contact about the report. Default to the name and
                email of your account.
            update_figure:
                Redraw the event's optical afterglow figure with the new data
                (GRBs and other bursts with optical photometry only).
            candidate:
                The candidate counterpart the report is about, by the id,
                name or alias :meth:`get_followup_candidates` gives for the
                event. The report and its observations are then filed under
                that candidate and appear in its lightcurve. The event's
                follow-up campaign must already list the candidate. Not
                together with ``candidates``.
            candidates:
                Candidate counterparts the report submits, at most 20: one
                dictionary per source you propose as a possible counterpart
                of the event, or per candidate of its campaign you have
                something to say about. Each needs ``candidate`` (the id,
                name or alias of one the campaign lists), ``name`` or a
                position (``ra`` and ``dec`` in degrees, or ``position`` as
                text). A ``name`` without a position is enough only for a
                source Astro-COLIBRI knows (a TNS object or one of its
                events); for any other, add the coordinates. Everything
                else is optional: ``aliases``,
                ``position_error`` (arcseconds, or text with a unit),
                ``kind`` (``optical``, ``nir``, ``uv``, ``xray``, ``radio``,
                ``gamma``, ``neutrino``, ``frb``, ``gw``, ``other``; default:
                your observatory's band, and required for a new candidate
                when your observatory has no single one), ``status``
                (``candidate``,
                ``promising``, ``disfavoured``, ``ruled_out``,
                ``counterpart``), ``reason`` (with the two negative
                statuses), ``classification``, ``redshift``,
                ``redshift_source``, ``host``, ``comment`` and
                ``observations`` (the indices of the rows of
                ``observations`` that are about the candidate; with a single
                candidate and no list, all rows are). The candidates join the
                event's follow-up campaign at once, attributed to your
                observatory. A report may consist of candidates alone. The
                API documentation lists the fields in full.
            timeout:
                Seconds before the request is abandoned. Defaults to the
                client's timeout.

        Returns:
            The API's answer: ``report_id``, ``trigger_id``, ``source_name``,
            ``status`` (``"created"``, ``"updated"`` or ``"unchanged"``) and
            ``observations``, plus ``img_url`` or ``plot_message`` when
            ``update_figure`` was set, ``candidate`` and
            ``candidate_name`` when ``candidate`` was given, and
            ``candidates`` when candidates were submitted: one dictionary per
            candidate as the campaign now lists it, with ``id``, ``name``,
            ``status`` and ``new`` (true for one the campaign did not list
            before).

        Raises:
            AstrocolibriConfigError: If an argument is invalid. Nothing is
                sent then.
            AstrocolibriAuthError: If no token is configured, the API does not
                accept it, or you are not a member of the observatory.
            AstrocolibriNotFoundError: If the observatory or the event is
                unknown.
            AstrocolibriAPIError: If the API rejects the report (the message
                names the offending field, or says the campaign has no such
                candidate) or fails otherwise.
            AstrocolibriTransportError: If the API cannot be reached.

        Example::

            client = Client()                 # reads ASTROCOLIBRI_API_TOKEN
            result = client.submit_observation_report(
                "MYOBS",
                source_name="GRB 251020A",
                observations=[{
                    "observation_type": "detection",
                    "filter": "r",
                    "magnitude": 18.2,
                    "magnitude_error": 0.1,
                    "time_utc_mid": "2025-10-20T21:14:05Z",
                }],
                comments="Optical counterpart detected.",
            )
            print(result["report_id"], result["status"])

            # A source you propose as a counterpart: a name or a position is
            # enough.
            result = client.submit_observation_report(
                "MYOBS",
                source_name="S250206dm",
                candidates=[{
                    "name": "AT 2026abc",
                    "ra": 34.302,
                    "dec": 53.360,
                    "status": "promising",
                }],
            )
            print(result["candidates"])
        """
        token = self._require_token("submit_observation_report()")
        body: Dict[str, Any] = {
            "observatory": _required_text(observatory, "observatory").upper(),
            "observation_category": _required_text(
                observation_category, "observation_category"
            ),
            "update_figure": _flag(update_figure, "update_figure"),
        }
        for key, value in (("trigger_id", trigger_id), ("source_name", source_name)):
            if value is not None:
                body[key] = _required_text(value, key)
        if "trigger_id" not in body and "source_name" not in body:
            raise AstrocolibriConfigError(
                "Name the event: pass trigger_id, source_name, or both."
            )
        if observations is not None:
            body["observations"] = _observations(observations)
        if redshift is not None:
            if (
                isinstance(redshift, bool)
                or not isinstance(redshift, numbers.Real)
                or not math.isfinite(redshift)
                or redshift < 0
            ):
                raise AstrocolibriConfigError(
                    f"redshift must be a non-negative number, got {redshift!r}."
                )
            body["redshift"] = float(redshift)
        if comments is not None:
            if not isinstance(comments, str):
                raise AstrocolibriConfigError(
                    f"comments must be a string, got {type(comments).__name__}."
                )
            body["comments"] = comments
        if candidates is not None:
            submitted = _candidates(candidates)
            # An empty list submits none: candidate= then stands as given.
            if submitted and candidate is not None:
                raise AstrocolibriConfigError(
                    "Pass either candidate (one the campaign lists) or candidates, "
                    "not both."
                )
            if submitted:
                body["candidates"] = submitted
        if (
            not body.get("observations")
            and "redshift" not in body
            and not (comments or "").strip()
            and not body.get("candidates")
        ):
            raise AstrocolibriConfigError(
                "A report needs observations, a redshift, comments or candidates."
            )
        contact = {
            key: _required_text(value, f"contact_{key}")
            for key, value in (("name", contact_name), ("email", contact_email))
            if value is not None
        }
        if contact:
            body["contact"] = contact
        if candidate is not None:
            body["candidate"] = _required_text(candidate, "candidate")

        payload = self._request_json(
            "POST",
            "/observation_report",
            json_body=body,
            timeout=timeout,
            token=token,
        )
        if not isinstance(payload, dict) or "report_id" not in payload:
            raise self._malformed("/observation_report", payload)
        return payload

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def close(self) -> None:
        """
        Release the client's network resources.

        Closes the underlying session if the client created it. A session
        passed to the constructor stays open.
        """
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        self.close()
        return False

    def __repr__(self) -> str:
        uid = "set" if self._uid is not None else "unset"
        token = "set" if self._token is not None else "unset"
        return f"<Client uid={uid} token={token} timeout={self._timeout:g}s>"

    # ── Request building ─────────────────────────────────────────────────────

    def _fetch_events(
        self,
        identifiers: Sequence[str],
        *,
        optional_parameters: Union[str, Sequence[str], None],
        simbad: bool,
        include_custom_events: bool,
        missing: str,
        timeout: Optional[float],
    ) -> List[Dict[str, Any]]:
        if missing not in _MISSING_POLICIES:
            raise AstrocolibriConfigError(
                f"missing must be 'raise' or 'skip', got {missing!r}."
            )
        names = _identifiers(identifiers)
        params: List[Tuple[str, str]] = [("trigger_id", name) for name in names]
        params += [
            ("optional_parameters", key)
            for key in _optional_parameters(optional_parameters)
        ]
        if _flag(simbad, "simbad"):
            # The API treats any non-empty value as true, so only send it when set.
            params.append(("simbad", "true"))
        if _flag(include_custom_events, "include_custom_events"):
            params.append(("uid", self._require_uid("include_custom_events=True")))

        payload = self._request_json("GET", "/event", params=params, timeout=timeout)

        # One identifier that resolves comes back as a bare object; anything
        # else, including one identifier that does not, comes back as a list.
        entries = [payload] if isinstance(payload, dict) else payload
        if (
            not isinstance(entries, list)
            or len(entries) != len(names)
            or not all(isinstance(entry, dict) for entry in entries)
        ):
            raise self._malformed("/event", payload)

        events: List[Dict[str, Any]] = []
        not_found: List[str] = []
        failed: List[str] = []
        for requested, entry in zip(names, entries):
            if not _is_event_failure(entry):
                events.append(entry)
            elif entry.get("error") == _EVENT_NOT_FOUND:
                not_found.append(requested)
            else:
                detail = (
                    entry.get("internal_error")
                    or entry.get("error")
                    or entry.get("message")
                )
                failed.append(f"{requested!r} ({self._scrub(detail)})")

        if missing == "raise":
            if failed:
                raise AstrocolibriAPIError(
                    f"The API could not process {', '.join(failed)}.", endpoint="/event"
                )
            if not_found:
                raise AstrocolibriNotFoundError(
                    f"No event found for {', '.join(repr(name) for name in not_found)}.",
                    endpoint="/event",
                )
        return events

    def _search(
        self,
        path: str,
        *,
        uid: str,
        start: TimeLike,
        end: TimeLike,
        event_filter: Optional[Dict[str, Any]],
        use_saved_filters: bool,
        optional_parameters: Union[str, Sequence[str], None],
        include_watchlist: bool,
        return_format: str,
        timeout: Optional[float],
        properties: Optional[Dict[str, Any]] = None,
    ) -> SearchResult:
        time_min, time_max = to_api_time_range(start, end)
        if return_format not in _RETURN_FORMATS:
            raise AstrocolibriConfigError(
                f"return_format must be one of {', '.join(map(repr, _RETURN_FORMATS))}, "
                f"got {return_format!r}."
            )

        body: Dict[str, Any] = {
            "time_range": {"min": time_min, "max": time_max},
            "uid": uid,
            "return_format": return_format,
            "optional_parameters": list(_optional_parameters(optional_parameters)),
            "include_watchlist": _flag(include_watchlist, "include_watchlist"),
        }
        search_filter = _search_filter(
            event_filter, _flag(use_saved_filters, "use_saved_filters")
        )
        if search_filter is not None:
            body["filter"] = search_filter
        if properties is not None:
            body["properties"] = properties

        if return_format == "votable":
            return self._request_text(
                "POST", path, json_body=body, timeout=timeout, compress=True
            )

        payload = self._request_json(
            "POST", path, json_body=body, timeout=timeout, compress=True
        )
        if return_format == "url":
            url = payload.get("url") if isinstance(payload, dict) else None
            if not isinstance(url, str):
                raise self._malformed(path, payload)
            return url
        if not isinstance(payload, dict):
            raise self._malformed(path, payload)
        return payload

    def _require_uid(self, purpose: str) -> str:
        if self._uid is None:
            raise AstrocolibriAuthError(
                f"{purpose} needs your Astro-COLIBRI user ID. Pass Client(uid=...) "
                f"or set the {UID_ENV_VAR} environment variable; your user ID is "
                f"shown at {_ACCOUNT_URL}."
            )
        return self._uid

    def _require_token(self, purpose: str) -> str:
        if self._token is None:
            raise AstrocolibriAuthError(
                f"{purpose} needs your personal API token. Create it in the app "
                f"at {_ACCOUNT_URL}, under {_TOKEN_LOCATION}, then pass "
                f"Client(token=...) or set the {TOKEN_ENV_VAR} environment variable."
            )
        return self._token

    # ── Transport ────────────────────────────────────────────────────────────

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        not_found: Optional[str] = None,
        compress: bool = False,
        token: Optional[str] = None,
    ) -> Any:
        response = self._send(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
            compress=compress,
            accept="application/json",
            token=token,
        )
        payload = _decode_json(response)
        self._raise_for_error(
            response, payload, path, not_found=not_found, token_auth=token is not None
        )
        if payload is _NOT_JSON:
            raise self._malformed(path, response.text)
        return payload

    def _request_text(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        not_found: Optional[str] = None,
        compress: bool = False,
    ) -> str:
        response = self._send(
            method,
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
            compress=compress,
            accept="application/xml",
        )
        # Success is XML, but failures still arrive as JSON envelopes.
        looks_like_json = response.text.lstrip()[:1] in ("{", "[")
        payload = _decode_json(response) if looks_like_json else _NOT_JSON
        self._raise_for_error(response, payload, path, not_found=not_found)
        return response.text

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: Any,
        json_body: Optional[Dict[str, Any]],
        timeout: Optional[float],
        accept: str,
        token: Optional[str] = None,
        compress: bool = False,
    ) -> requests.Response:
        seconds = self._timeout if timeout is None else _positive_timeout(timeout)
        headers = {
            "User-Agent": f"astro-colibri-python/{__version__}",
            "Accept": accept,
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"

        compressed = _gzip_json(json_body) if compress else None
        if compressed is not None:
            response = self._transmit(
                method,
                path,
                params=params,
                body={"data": compressed},
                headers={**headers, **_GZIP_JSON_HEADERS},
                seconds=seconds,
            )
            if not _gzip_refused(response):
                return response
            # An API from before compressed bodies cannot read one; send the
            # same request again the way older SDK versions did.
        return self._transmit(
            method,
            path,
            params=params,
            body={"json": json_body},
            headers=headers,
            seconds=seconds,
        )

    def _transmit(
        self,
        method: str,
        path: str,
        *,
        params: Any,
        body: Dict[str, Any],
        headers: Dict[str, str],
        seconds: float,
    ) -> requests.Response:
        try:
            return self._session.request(
                method,
                f"{self.API_URL}{path}",
                params=params,
                headers=headers,
                timeout=seconds,
                **body,
            )
        # `from None` throughout: the original exception text includes the
        # full URL, and with it any user ID sent as a query parameter.
        except requests.Timeout:
            raise AstrocolibriTransportError(
                f"{method} {path} timed out after {seconds:g} s. Pass a larger "
                f"timeout= if the request is expected to be slow."
            ) from None
        except requests.RequestException as exc:
            raise AstrocolibriTransportError(
                f"{method} {path} failed: {self._scrub(exc)}"
            ) from None

    def _raise_for_error(
        self,
        response: requests.Response,
        payload: Any,
        path: str,
        *,
        not_found: Optional[str] = None,
        token_auth: bool = False,
    ) -> None:
        status = response.status_code
        message: Optional[str] = None

        envelope = _error_envelope(payload)
        if envelope is not None:
            envelope_status, message = envelope
            if 200 <= status < 300:
                # Some endpoints serialize an error under HTTP 200: the body wins.
                status = envelope_status
        if 200 <= status < 300:
            return

        if not message:
            message = (
                _payload_message(payload)
                or _snippet(response.text)
                or response.reason
                or "request failed"
            )
        message = self._scrub(message)

        if token_auth and status == 401:
            raise AstrocolibriAuthError(
                f"{path}: {_sentence(message)} The API does not accept the "
                f"configured API token: create a new one in the app at "
                f"{_ACCOUNT_URL}, under {_TOKEN_LOCATION}."
            )
        if token_auth and status == 403:
            raise AstrocolibriAuthError(f"{path}: {_sentence(message)}")
        if status == 401:
            if self._uid is None:
                hint = (
                    f"Pass Client(uid=...) or set {UID_ENV_VAR}; your user ID is "
                    f"shown at {_ACCOUNT_URL}."
                )
            else:
                hint = f"Check the configured user ID against {_ACCOUNT_URL}."
            raise AstrocolibriAuthError(f"{path}: {_sentence(message)} {hint}")
        if status == 403:
            raise AstrocolibriAuthError(
                f"{path}: {_sentence(message)} The API does not accept the "
                f"configured user ID: copy it again from {_ACCOUNT_URL}."
            )
        if status == 404:
            raise AstrocolibriNotFoundError(
                not_found or message, status_code=404, endpoint=path
            )
        if status == 429:
            raise AstrocolibriRateLimitError(
                message, status_code=429, endpoint=path, reset_time=_reset_time(message)
            )
        raise AstrocolibriAPIError(message, status_code=status, endpoint=path)

    def _malformed(self, path: str, payload: Any) -> AstrocolibriAPIError:
        text = payload if isinstance(payload, str) else repr(payload)
        return AstrocolibriAPIError(
            f"The API returned a response this client does not understand: "
            f"{_snippet(self._scrub(text))}",
            endpoint=path,
        )

    def _scrub(self, text: Any) -> str:
        """``text`` with the token and every form of the user ID replaced."""
        text = "" if text is None else str(text)
        if self._token:
            text = text.replace(self._token, "<token>")
        if self._uid:
            # requests form-encodes query strings (a space becomes "+"); other
            # layers percent-encode. Cover the raw ID and both encodings.
            for form in {
                self._uid,
                quote(self._uid, safe=""),
                quote_plus(self._uid, safe=""),
            }:
                text = text.replace(form, "<uid>")
        return text


# ── Argument validation ──────────────────────────────────────────────────────


# Search bodies at least this large are sent gzip-compressed with
# `Content-Encoding: gzip`, which the API accepts on /cone_search and
# /latest_transients. A detailed filter makes a body of tens of KB; compressed
# it is a few KB, which matters on slow or unreliable connections. Smaller
# bodies gain nothing and are sent as plain JSON, exactly as before.
_GZIP_MIN_BYTES = 4096
_GZIP_JSON_HEADERS = {"Content-Type": "application/json", "Content-Encoding": "gzip"}


def _gzip_json(body: Optional[Dict[str, Any]]) -> Optional[bytes]:
    """`body` as gzip-compressed JSON, or None when it should go out plain."""
    if body is None:
        return None
    try:
        # Same encoding as `requests` uses for json=.
        raw = json.dumps(body, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        # Leave the error to the plain path, which reports it as before.
        return None
    if len(raw) < _GZIP_MIN_BYTES:
        return None
    return gzip.compress(raw)


def _gzip_refused(response: requests.Response) -> bool:
    """Whether an API that predates compressed bodies failed to read one."""
    return response.status_code == 400 and "could not understand" in response.text


def _resolve_token(token: Optional[str]) -> Optional[str]:
    if token is not None:
        if not isinstance(token, str):
            raise AstrocolibriConfigError(
                f"token must be a string, got {type(token).__name__}."
            )
        stripped = token.strip()
        if not stripped:
            raise AstrocolibriConfigError(
                f"token was given but is empty. Pass your personal API token "
                f"(created in the app at {_ACCOUNT_URL}), or leave token out to "
                f"read it from {TOKEN_ENV_VAR}."
            )
        return stripped
    return os.environ.get(TOKEN_ENV_VAR, "").strip() or None


def _resolve_uid(uid: Optional[str]) -> Optional[str]:
    if uid is not None:
        if not isinstance(uid, str):
            raise AstrocolibriConfigError(
                f"uid must be a string, got {type(uid).__name__}."
            )
        stripped = uid.strip()
        if not stripped:
            raise AstrocolibriConfigError(
                f"uid was given but is empty. Pass your Astro-COLIBRI user ID "
                f"(shown at {_ACCOUNT_URL}), or leave uid out to read it from "
                f"{UID_ENV_VAR}."
            )
        return stripped
    # An empty variable counts as unset: CI templates often define them blank.
    return os.environ.get(UID_ENV_VAR, "").strip() or None


def _positive_timeout(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, numbers.Real)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise AstrocolibriConfigError(
            f"timeout must be a positive number of seconds, got {value!r}."
        )
    return float(value)


def _identifiers(values: Iterable[str]) -> List[str]:
    if isinstance(values, str):
        raise AstrocolibriConfigError(
            "identifiers must be a list of strings, not a single string. "
            "Use get_event() to look up one identifier."
        )
    try:
        items = list(values)
    except TypeError:
        raise AstrocolibriConfigError(
            f"identifiers must be a list of strings, got {type(values).__name__}."
        ) from None
    if not items:
        raise AstrocolibriConfigError("identifiers is empty.")
    return [_required_text(item, "identifier") for item in items]


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AstrocolibriConfigError(
            f"{name} must be a non-empty string, got {value!r}."
        )
    return value.strip()


def _optional_parameters(values: Union[str, Sequence[str], None]) -> Tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        values = (values,)
    try:
        keys = tuple(values)
    except TypeError:
        raise AstrocolibriConfigError(
            f"optional_parameters must be a list of strings, got {type(values).__name__}."
        ) from None
    # Checked here because the API does not reject an unknown key: on /event
    # it reports the whole event as not found instead.
    unknown = [key for key in keys if key not in OPTIONAL_PARAMETERS]
    if unknown:
        raise AstrocolibriConfigError(
            f"optional_parameters accepts {', '.join(map(repr, OPTIONAL_PARAMETERS))}, "
            f"got {', '.join(map(repr, unknown))}."
        )
    return keys


def _flag(value: Any, name: str) -> bool:
    # Strict on purpose: bool("false") is True.
    if not isinstance(value, bool):
        raise AstrocolibriConfigError(f"{name} must be True or False, got {value!r}.")
    return value


def _observations(values: Any) -> List[Dict[str, Any]]:
    if isinstance(values, (str, bytes, dict)):
        raise AstrocolibriConfigError(
            "observations must be a list of dictionaries, one per measurement."
        )
    try:
        items = list(values)
    except TypeError:
        raise AstrocolibriConfigError(
            f"observations must be a list of dictionaries, got {type(values).__name__}."
        ) from None
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise AstrocolibriConfigError(
                f"observations[{index}] must be a dictionary, got {type(item).__name__}."
            )
    return [dict(item) for item in items]


MAX_REPORT_CANDIDATES = 20


def _candidates(values: Any) -> List[Dict[str, Any]]:
    """The candidates of a report, checked for their shape only: what each
    field may hold is the API's to say, as for the observations."""
    if isinstance(values, (str, bytes, dict)):
        raise AstrocolibriConfigError(
            "candidates must be a list of dictionaries, one per candidate."
        )
    try:
        items = list(values)
    except TypeError:
        raise AstrocolibriConfigError(
            f"candidates must be a list of dictionaries, got {type(values).__name__}."
        ) from None
    if len(items) > MAX_REPORT_CANDIDATES:
        raise AstrocolibriConfigError(
            f"A report carries at most {MAX_REPORT_CANDIDATES} candidates, "
            f"got {len(items)}."
        )
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise AstrocolibriConfigError(
                f"candidates[{index}] must be a dictionary, got {type(item).__name__}."
            )
        placed = (item.get("ra") is not None and item.get("dec") is not None) or bool(
            item.get("position")
        )
        if not (item.get("candidate") or item.get("name") or placed):
            raise AstrocolibriConfigError(
                f"candidates[{index}] needs a candidate (one the campaign lists), "
                "a name, or a position (ra and dec, or position)."
            )
    return [dict(item) for item in items]


def _contour_margin(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, numbers.Real)
        or not math.isfinite(value)
        or not 0.0 <= value <= _MAX_CONTOUR_MARGIN
    ):
        raise AstrocolibriConfigError(
            f"contour_margin must be a number of degrees within [0, "
            f"{_MAX_CONTOUR_MARGIN:g}], got {value!r}."
        )
    return float(value)


def _search_filter(
    event_filter: Optional[Dict[str, Any]], use_saved_filters: bool
) -> Optional[Dict[str, Any]]:
    """The ``filter`` to send, or ``None`` to let the API load the saved filters."""
    if use_saved_filters:
        if event_filter is not None:
            raise AstrocolibriConfigError(
                "Pass either event_filter or use_saved_filters=True, not both."
            )
        return None
    if event_filter is None:
        return dict(_MATCH_ALL_FILTER)
    if not isinstance(event_filter, dict):
        raise AstrocolibriConfigError(
            f"event_filter must be an API filter dictionary, got {type(event_filter).__name__}."
        )
    if not event_filter:
        # The API reads an empty filter as "no filter" and would quietly
        # switch to the filters saved in the app.
        raise AstrocolibriConfigError(
            "event_filter is empty. Leave it out to search every event you may "
            "access, or pass use_saved_filters=True to apply your saved filters."
        )
    return event_filter


# ── Response parsing ─────────────────────────────────────────────────────────


def _decode_json(response: requests.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return _NOT_JSON


def _is_event_failure(entry: Dict[str, Any]) -> bool:
    """Whether a /event list entry reports a failure rather than an event."""
    return ("error" in entry or "internal_error" in entry) and set(
        entry
    ) <= _EVENT_FAILURE_KEYS


def _error_envelope(payload: Any) -> Optional[Tuple[int, str]]:
    """``(status, message)`` if ``payload`` is one of the API's error envelopes."""
    # [{"message": ..., "status_code": 401}, 401]: a Flask error tuple that
    # reached the client serialized as JSON, typically under HTTP 200.
    if isinstance(payload, list) and len(payload) == 2 and isinstance(payload[0], dict):
        status = _as_status(payload[1])
        if status is not None and status >= 400:
            return status, _payload_message(payload[0]) or ""
    if (
        isinstance(payload, dict)
        and "status_code" in payload
        and set(payload) <= _ENVELOPE_KEYS
    ):
        status = _as_status(payload["status_code"])
        if status is not None and status >= 400:
            return status, _payload_message(payload) or ""
    return None


def _as_status(value: Any) -> Optional[int]:
    # Envelopes carry the status as an int or as a string, depending on the
    # endpoint that built them.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _payload_message(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        for key in ("message", "error"):
            if isinstance(payload.get(key), str) and payload[key].strip():
                return payload[key].strip()
    return None


def _reset_time(message: str) -> Optional[datetime]:
    match = _RESET_TIME.search(message or "")
    if not match:
        return None
    try:
        return datetime.fromisoformat(match.group(1))
    except ValueError:
        return None


def _snippet(text: Optional[str]) -> str:
    text = (text or "").strip()
    if len(text) > _SNIPPET_LENGTH:
        return text[:_SNIPPET_LENGTH] + "…"
    return text


def _sentence(text: str) -> str:
    return text.rstrip(". ") + "."
