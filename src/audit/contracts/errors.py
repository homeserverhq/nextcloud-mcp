"""Error behaviour contracts (Section 6.8 D5)."""

from __future__ import annotations

from ..harness import Scenario, scenario

ERROR_TOOLS = [
    "get_note", "get_table", "get_deck_board", "get_table_row",
    "get_share", "get_notification",
]
MISSING_ID = 999999999


@scenario("errors", "missing_ids_return_structured_errors", tools=ERROR_TOOLS)
def missing_ids_return_structured_errors(sc: Scenario) -> None:
    for label, tool, args in (
        ("missing note", "get_note", {"id": MISSING_ID}),
        ("missing table", "get_table", {"table_id": MISSING_ID}),
        ("missing deck board", "get_deck_board", {"board_id": MISSING_ID}),
        ("missing table row", "get_table_row", {"row_id": MISSING_ID}),
        ("missing share", "get_share", {"id": MISSING_ID}),
        ("missing notification", "get_notification", {"id": MISSING_ID}),
    ):
        sc.expect_error(
            label, tool, args,
            contains=("404", "not found", "does not exist", "notfound",
                      "no such", "error"),
        )
