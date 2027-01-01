"""Schema/metadata-only contract checks (Section 6.8 A/D9)."""

from __future__ import annotations

import re
from typing import Any

from ..harness import Scenario, scenario

DATETIME_HINT = "ISO 8601 format (2026-06-22T15:00:00-04:00)."
DATE_HINT = "ISO 8601 date format (2026-06-22)."
DURATION_HINT = "ISO 8601 duration (e.g. PT45M)."
INCLUDE_DOC = "Default False (common fields only). Set True for all fields."

DATE_ONLY_PARAMS = {
    ("create_share", "expire_date"),
    ("update_share", "expire_date"),
    ("set_ooo", "first_day"),
    ("set_ooo", "last_day"),
}

DATE_PARAM_EXCLUDE_TOKENS = {
    "timezone", "tz", "zone", "format", "unit", "units", "interval",
    "granularity", "sort", "order", "orderby", "type", "datatype",
    "operator", "bucket", "budget", "range", "include", "limit", "by",
    "fixed", "icon", "color", "emoji", "status",
}


def _prop(tool: dict[str, Any], name: str) -> dict[str, Any]:
    return ((tool.get("inputSchema") or {}).get("properties") or {}).get(name) or {}


NON_RECORD_GET_HELPERS = {
    "get_direct_download_url",
    "get_note_attachment",
    "get_message_body",
}


def _is_aggregate_list_name(name: str, description: str) -> bool:
    if name.startswith("list_"):
        return True
    if name.startswith(("create_", "update_", "delete_", "remove_", "add_",
                        "send_", "clear_", "assign_", "unassign_", "move_",
                        "copy_", "set_", "trash_", "restore_", "append_")):
        return False
    first = (description or "").strip().lower().split(".")[0]
    return first.startswith(("list ", "lists ", "get all ", "fetch all "))


def _is_record_get_name(name: str, description: str) -> bool:
    return (
        name.startswith("get_")
        and not _is_aggregate_list_name(name, description)
        and name not in NON_RECORD_GET_HELPERS
    )


def _datey_param(name: str) -> bool:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    tokens = set(snake.split("_"))
    if tokens & DATE_PARAM_EXCLUDE_TOKENS:
        return False
    if tokens & {"date", "datetime", "timestamp", "duration", "due", "expire", "from", "to"}:
        if "from" in tokens or "to" in tokens:
            return "date" in snake or "date" in tokens
        return True
    if snake.endswith(("_at", "_on", "_time")):
        return True
    return False


def _nested_object_props(spec: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, dict):
        return {}
    if spec.get("type") == "object" and isinstance(spec.get("properties"), dict):
        return spec["properties"]
    if spec.get("type") == "array":
        item = spec.get("items") or {}
        if isinstance(item, dict) and item.get("type") == "object":
            return item.get("properties") or {}
    for variant in spec.get("anyOf") or []:
        inner = _nested_object_props(variant)
        if inner:
            return inner
    return {}


def _schema_checks(sc: Scenario) -> None:
    tools = sc.run.client.tools()
    by_name = {str(t.get("name")): t for t in tools}
    names = sorted(by_name)

    def check(label: str, ok: bool, detail: str = "") -> None:
        sc._record(label, "", "PASS" if ok else "FAIL", detail)

    check("tool count is 187", len(tools) == 187, f"found {len(tools)}")
    check("tool names unique", len(names) == len(tools), "duplicate names found")
    check("tool names snake_case",
          all(re.fullmatch(r"[a-z][a-z0-9_]*", n) for n in names),
          f"invalid: {[n for n in names if not re.fullmatch(r'[a-z][a-z0-9_]*', n)]}")
    check("all tools have descriptions",
          all(str(t.get("description") or "").strip() for t in tools),
          f"missing: {[n for n, t in by_name.items() if not str(t.get('description') or '').strip()]}")
    check("all input schemas are objects",
          all((t.get("inputSchema") or {}).get("type") == "object" for t in tools), "")

    missing_param_desc: list[str] = []
    for name, tool in by_name.items():
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        for prop, spec in props.items():
            if not str(spec.get("description") or "").strip():
                missing_param_desc.append(f"{name}.{prop}")
    check("all parameters have schema descriptions", not missing_param_desc,
          f"missing: {missing_param_desc[:30]}")

    missing_ann: list[str] = []
    for name, tool in by_name.items():
        ann = tool.get("annotations") or {}
        required = ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        missing = [k for k in required if k not in ann or ann[k] is None]
        if missing:
            missing_ann.append(f"{name}:{missing}")
        elif not isinstance(ann.get("title"), str) or not ann["title"].strip():
            missing_ann.append(f"{name}:empty-title")
    check("all annotations have five fields", not missing_ann, f"issues: {missing_ann[:30]}")

    conflicts: list[str] = []
    delete_like = (
        lambda n: n.startswith(("delete_", "remove_", "bulk_delete", "untag_",
                                "revoke_", "disable_", "empty_", "dismiss_",
                                "purge_", "destroy_"))
    )
    write_like = (
        lambda n: n.startswith(("create_", "update_", "delete_", "remove_",
                                "add_", "send_", "set_", "clear_", "assign_",
                                "unassign_", "move_", "copy_", "write_",
                                "append_", "trash_", "restore_", "archive_",
                                "unarchive_"))
    )
    for name, tool in by_name.items():
        ann = tool.get("annotations") or {}
        if name.startswith("create_") and ann.get("idempotentHint") is True:
            conflicts.append(f"{name}:create-idempotent")
        if delete_like(name) and ann.get("destructiveHint") is not True:
            conflicts.append(f"{name}:destructive")
        if name.startswith(("get_", "list_", "search_", "find_", "check_")) and ann.get("readOnlyHint") is not True:
            conflicts.append(f"{name}:readonly")
        if write_like(name) and ann.get("readOnlyHint") is True:
            conflicts.append(f"{name}:mutation-readonly")
    check("annotation safety hints consistent", not conflicts,
          f"conflicts: {conflicts[:30]}")

    bad_dates: list[str] = []
    for name, tool in by_name.items():
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        for prop, spec in props.items():
            if prop == "ctx":
                continue
            desc = str(spec.get("description") or "")
            expected = None
            if (name, prop) in DATE_ONLY_PARAMS:
                expected = DATE_HINT
            elif "ISO 8601 duration" in desc or prop.lower().endswith("duration"):
                expected = DURATION_HINT
            elif _datey_param(prop) or "ISO 8601" in desc or "ISO8601" in desc:
                expected = DATETIME_HINT
            if expected and expected not in desc:
                bad_dates.append(f"{name}.{prop}:expected {expected!r} got {desc[:120]!r}")
    check("canonical date/datetime/duration hints on schema", not bad_dates,
          f"bad: {bad_dates[:20]}")
    sc.skip("duration class params", "", "server exposes no ISO duration parameters")

    bad_pagination: list[str] = []
    for name, tool in by_name.items():
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        if "limit" in props:
            spec = props["limit"]
            if spec.get("type") != "integer" or not isinstance(spec.get("default"), int) or spec.get("default", -1) < 0:
                bad_pagination.append(f"{name}.limit")
        if "offset" in props:
            spec = props["offset"]
            if spec.get("type") != "integer" or spec.get("default") != 0:
                bad_pagination.append(f"{name}.offset")
        if "page" in props:
            spec = props["page"]
            if spec.get("type") != "integer" or spec.get("default") != 1:
                bad_pagination.append(f"{name}.page")
    check("pagination fields are typed integers with sensible defaults",
          not bad_pagination, f"bad: {bad_pagination}")

    bad_include: list[str] = []
    for name, tool in by_name.items():
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        description = str(tool.get("description") or "")
        if "include_all_fields" in props:
            spec = props["include_all_fields"]
            if spec.get("type") != "boolean" or spec.get("default") is not False:
                bad_include.append(f"{name}:param")
            desc = str(spec.get("description") or "")
            if desc != INCLUDE_DOC:
                bad_include.append(f"{name}:doc={desc!r}")
        elif _is_aggregate_list_name(name, description):
            bad_include.append(f"{name}:missing-param")
        elif _is_record_get_name(name, description):
            bad_include.append(f"{name}:missing-param")
    circle_include = _prop(by_name.get("get_circle", {}), "include_all_fields")
    if not (circle_include.get("type") == "boolean"
            and circle_include.get("default") is False
            and str(circle_include.get("description") or "") == INCLUDE_DOC):
        bad_include.append("get_circle:exact-description-required")
    check("include_all_fields exact canonical schema description on every list/get tool",
          not bad_include, f"bad: {bad_include[:30]}")

    exposed: list[str] = []
    for name, tool in by_name.items():
        if name.startswith(("create_", "update_", "delete_", "remove_", "untag_")):
            props = (tool.get("inputSchema") or {}).get("properties") or {}
            if "include_all_fields" in props:
                exposed.append(name)
    check("create/update/delete do not expose include_all_fields", not exposed,
          f"exposed: {exposed}")

    update_missing_id: list[str] = []
    id_like = lambda k: (k == "id" or k.endswith("_id") or k.endswith("_uid")
                         or k.endswith("_uri") or k == "token")
    for name, tool in by_name.items():
        if not name.startswith(("update_", "patch_")):
            continue
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        required = (tool.get("inputSchema") or {}).get("required") or []
        if not any(id_like(k) for k in required if k in props):
            update_missing_id.append(name)
    check("update tools require a target id-like parameter", not update_missing_id,
          f"missing target: {update_missing_id}")

    nested_issues: list[str] = []
    nested_count = 0
    for name, tool in by_name.items():
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        for prop, spec in props.items():
            nested = _nested_object_props(spec)
            if not nested:
                continue
            nested_count += 1
            for p, p_spec in nested.items():
                if not str(p_spec.get("description") or "").strip():
                    nested_issues.append(f"{name}.{prop}.{p}:no-desc")
    check("nested model fields have descriptions", not nested_issues,
          f"issues: {nested_issues}; models={nested_count}")
    if nested_count == 0:
        sc.skip("nested parameter coverage", "", "server exposes no nested object parameters")


@scenario("schema", "metadata_contract", tools=[])
def metadata_contract(sc: Scenario) -> None:
    _schema_checks(sc)
