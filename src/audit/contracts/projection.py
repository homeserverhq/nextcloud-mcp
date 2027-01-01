"""Projection and aggregate-gate contracts (Section 3G/3J)."""

from __future__ import annotations

import os

from ..expect import require
from ..harness import Scenario, scenario

PROJECTION_TOOLS = [
    "create_note", "get_note", "update_note", "list_notes", "delete_note",
    "list_notes_by_category", "search_notes",
]


@scenario("projection", "projection_and_aggregate_gate", tools=PROJECTION_TOOLS)
def projection_and_aggregate_gate(sc: Scenario) -> None:
    flag = os.getenv("ALLOW_ALL_AGGREGATE", "false").lower() in ("true", "1", "yes")
    title = sc.fixture("projection-note")
    category = f"AuditProj-{sc.run.run_id}"

    created = sc.call("create projection note", "create_note", {
        "title": title, "content": "projection body", "category": category,
    })
    note_id = created.data.get("id")
    sc.own(note_id)
    sc.cleanup("delete_note", {"id": note_id}, "cleanup projection note")
    require(note_id is not None, "create_note returned no id")
    created_keys = set(created.data)

    default_call = sc.call("note get default", "get_note", {"id": note_id})
    full_call = sc.call("note get full", "get_note",
                        {"id": note_id, "include_all_fields": True})
    default_entity = default_call.data
    full_entity = full_call.data
    require(str(default_entity.get("id")) == str(full_entity.get("id")),
            "get_note default/full responses are different records")
    require(len(default_entity) < len(full_entity),
            "get_note include_all_fields=True returned no additional fields")
    require(set(default_entity) < set(full_entity),
            "get_note default fields are not a subset of full fields")
    require("etag" in full_entity and "etag" not in default_entity,
            "get_note default projection leaked or full projection lacks etag")
    default_keys = set(default_entity)

    if flag:
        require(bool(created_keys - default_keys),
                "create_note response was not expanded with ALLOW_ALL_AGGREGATE=true")
    else:
        require(created_keys <= default_keys,
                f"ALLOW_ALL_AGGREGATE=false but create_note response leaked fields "
                f"{sorted(created_keys - default_keys)}")

    updated = sc.call("update projection note", "update_note", {
        "id": note_id, "content": "projection body v2",
    })
    updated_keys = set(updated.data)
    if flag:
        require(bool(updated_keys - default_keys),
                "update_note response was not expanded with ALLOW_ALL_AGGREGATE=true")
    else:
        require(updated_keys <= default_keys,
                f"ALLOW_ALL_AGGREGATE=false but update_note response leaked fields "
                f"{sorted(updated_keys - default_keys)}")

    list_default = sc.call("list notes default", "list_notes", {})
    list_full = sc.call("list notes full", "list_notes",
                        {"include_all_fields": True})
    default_items = {
        str(item.get("id")): set(item)
        for item in sc.items("list_notes default returns items", list_default)
        if isinstance(item, dict)
    }
    full_items = {
        str(item.get("id")): set(item)
        for item in sc.items("list_notes full returns items", list_full)
        if isinstance(item, dict)
    }
    require(str(note_id) in default_items, "created note missing from default list")
    require(str(note_id) in full_items, "created note missing from full list")
    if flag:
        require(bool(full_items[str(note_id)] - default_items[str(note_id)]),
                "ALLOW_ALL_AGGREGATE=true but list_notes full projection added no fields")
    else:
        require(default_items[str(note_id)] == full_items[str(note_id)],
                "ALLOW_ALL_AGGREGATE=false but list_notes include_all_fields=True changed projection")

    # list_notes_by_category is an aggregate list tool; its full projection is
    # gated by ALLOW_ALL_AGGREGATE like list_notes.
    by_category = sc.call("list notes by category", "list_notes_by_category",
                          {"category": category, "include_all_fields": True})
    category_items = sc.items("list_notes_by_category returns items", by_category)
    match = [item for item in category_items if isinstance(item, dict)
             and str(item.get("id")) == str(note_id)]
    require(bool(match), "list_notes_by_category missing created note")
    if flag:
        require(bool(set(match[0]) - default_keys),
                "ALLOW_ALL_AGGREGATE=true but list_notes_by_category was gated")
    else:
        require(set(match[0]) == default_keys,
                "ALLOW_ALL_AGGREGATE=false but list_notes_by_category was not gated")

    search = sc.call("search notes full", "search_notes",
                     {"query": title, "include_all_fields": True})
    search_items = sc.items("search_notes returns items", search)
    found = [item for item in search_items if isinstance(item, dict)
             and str(item.get("id")) == str(note_id)]
    require(bool(found), "search_notes missing created note")
    require(bool(set(found[0]) - default_keys),
            "domain tool search_notes include_all_fields=True was gated")

    sc.call("delete projection note", "delete_note", {"id": note_id})
