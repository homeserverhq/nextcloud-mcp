"""Datetime and date-only class contracts (Section 3I / 6.8 D4)."""

from __future__ import annotations

from ..expect import require, require_iso
from ..harness import Scenario, scenario

DATE_TOOLS = [
    "create_calendar", "delete_calendar", "create_event", "get_event",
    "update_event", "delete_event", "set_ooo", "get_ooo", "clear_ooo",
]
REJECT_CONTAINS = (
    "ISO 8601", "timezone offset", "must use format", "missing a UTC offset",
    "not a valid ISO", "valid string", "date format", "Input should",
)


@scenario("dates", "datetime_validation_and_roundtrip", tools=DATE_TOOLS)
def datetime_validation_and_roundtrip(sc: Scenario) -> None:
    cal = sc.call("create dates calendar", "create_calendar", {
        "display_name": f"{sc.prefix}-dates-cal",
    })
    calendar_uri = cal.data.get("calendar_uri")
    sc.own(calendar_uri)
    sc.cleanup("delete_calendar", {"calendar_uri": calendar_uri},
               "cleanup dates calendar")
    require(bool(calendar_uri), "create_calendar returned no calendar_uri")

    event = sc.call("create offset datetime event", "create_event", {
        "calendar_uri": calendar_uri,
        "summary": "Dates Event",
        "dtstart": "2030-12-31T12:00:00-04:00",
        "dtend": "2030-12-31T13:00:00-04:00",
        "description": "dates",
    })
    event_uid = event.data.get("event_uid")
    sc.own(event_uid)
    require(bool(event_uid), "create_event returned no event_uid")

    got = sc.call("read normalized offset event", "get_event",
                  {"calendar_uri": calendar_uri, "event_uid": event_uid})
    require(require_iso(got.data.get("dtstart"), "dtstart"),
            "dtstart is not ISO 8601")
    require(str(got.data.get("dtstart")).startswith("2030-12-31T16:00:00"),
            f"offset datetime did not normalize to UTC: {got.data.get('dtstart')!r}")

    sc.call("accept Z datetime", "update_event", {
        "calendar_uri": calendar_uri, "event_uid": event_uid,
        "dtstart": "2030-12-31T12:00:00Z",
    })
    got = sc.call("read normalized Z event", "get_event",
                  {"calendar_uri": calendar_uri, "event_uid": event_uid})
    require(str(got.data.get("dtstart")).startswith("2030-12-31T12:00:00"),
            f"Z datetime did not normalize to UTC: {got.data.get('dtstart')!r}")
    require(require_iso(got.data.get("dtstart"), "dtstart"),
            "Z datetime response is not ISO 8601")

    for label, value in (
        ("naive datetime", "2030-12-31T12:00:00"),
        ("space separated datetime", "2030-12-31 12:00:00"),
        ("date-only datetime", "2030-12-31"),
        ("epoch datetime", "1893456000"),
    ):
        call = sc.expect_error(label + " rejected", "update_event", {
            "calendar_uri": calendar_uri, "event_uid": event_uid,
            "dtstart": value,
        }, contains=REJECT_CONTAINS)
        require(call.is_error, f"{label} was accepted")

    sc.call("delete dates event", "delete_event",
            {"calendar_uri": calendar_uri, "event_uid": event_uid})

    # Date-only class: out-of-office firstDay/lastDay.
    sc.call("set date-only ooo", "set_ooo", {
        "first_day": "2030-06-22",
        "last_day": "2030-06-23",
        "status": "Away",
        "message": "Dates audit OOO",
    })
    sc.cleanup("clear_ooo", {}, "cleanup date-only ooo")
    got = sc.call("read date-only ooo", "get_ooo", {})
    require(str(got.data.get("firstDay", "")).startswith("2030-06-22"),
            f"date-only firstDay round-trip failed: {got.data}")
    require(str(got.data.get("lastDay", "")).startswith("2030-06-23"),
            f"date-only lastDay round-trip failed: {got.data}")
    require("T" not in str(got.data.get("firstDay", "")),
            f"firstDay is not date-only: {got.data.get('firstDay')!r}")

    for label, value in (
        ("datetime in date-only field", "2030-06-22T00:00:00+00:00"),
        ("naive datetime in date-only field", "2030-06-22T00:00:00"),
        ("epoch in date-only field", "1893456000"),
    ):
        call = sc.expect_error(label + " rejected", "set_ooo", {
            "first_day": value, "last_day": "2030-06-23",
            "status": "Away", "message": "bad",
        }, contains=REJECT_CONTAINS)
        require(call.is_error, f"{label} was accepted")

    sc.call("clear date-only ooo", "clear_ooo", {})
    sc.call("delete dates calendar", "delete_calendar",
            {"calendar_uri": calendar_uri})
