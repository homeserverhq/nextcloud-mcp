"""Scenario registration, result collection, safety guards and cleanup."""

from __future__ import annotations

import re
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .mcp_client import AuditClient, AuditError, ToolCall
from .expect import require

REGISTRY: list["ScenarioDef"] = []

MUTATING_PREFIXES = (
    "create_", "update_", "delete_", "remove_", "bulk_", "set_", "add_",
    "assign_", "unassign_", "trash_", "restore_", "move_", "copy_",
    "send_", "clear_", "archive_", "unarchive_", "write_", "append_",
)
TARGET_KEYS = {
    "id", "ids", "note_id", "table_id", "row_id", "board_id", "stack_id",
    "card_id", "label_id", "calendar_uri", "event_uid", "todo_uid",
    "addressbook_uri", "contact_uid", "collective_id", "page_id", "tag_id",
    "circle_id", "member_id", "token", "room_token", "message_id",
    "file_id", "share_id", "resource_id", "destination_collective_id",
    "path", "source", "destination",
}


@dataclass
class ScenarioDef:
    domain: str
    name: str
    tools: tuple[str, ...]
    fn: Callable[["Scenario"], None]


def scenario(domain: str, name: str, tools: list[str] | tuple[str, ...]):
    """Register a scenario. ``tools`` is used by the coverage gate."""

    def decorator(fn: Callable[["Scenario"], None]):
        REGISTRY.append(ScenarioDef(domain, name, tuple(tools), fn))
        return fn

    return decorator


@dataclass
class Result:
    domain: str
    scenario: str
    label: str
    tool: str
    status: str
    detail: str = ""
    elapsed: float = 0.0
    args: dict[str, Any] = field(default_factory=dict)


class Run:
    def __init__(self, clients: dict[str, AuditClient], adapter: Any,
                 domains: set[str] | None = None,
                 run_id: str | None = None):
        self.clients = clients
        self.adapter = adapter
        self.domains = domains
        self.run_id = run_id or uuid.uuid4().hex[:8]
        self.prefix = f"MCPAudit-{self.run_id}"
        self.results: list[Result] = []
        self.failures = 0
        self.skips = 0
        self.tools_called: set[str] = set()
        self.declared_tools: set[str] = set()
        self.skipped_tools: dict[str, str] = {}
        self.owned_ids: set[str] = set()
        self.allowed_values: set[str] = set()
        self.warnings: list[str] = []
        self.tenant: dict[str, Any] = {}
        self.second_user: str = ""
        self.second_password: str = ""

    @property
    def client(self) -> AuditClient:
        return self.clients["primary"]

    def own(self, *values: Any) -> str:
        first = ""
        for value in values:
            if value is None:
                continue
            if isinstance(value, (dict, list, tuple, set)):
                continue
            text = str(value).strip()
            if not text or text in ("0", "None"):
                continue
            if first == "":
                first = text
            self.owned_ids.add(text)
        return first

    def own_from_response(self, data: Any) -> None:
        """Auto-own scalar ID-like values returned by create/add tools."""
        if isinstance(data, dict):
            for key, value in data.items():
                low = str(key).lower()
                id_like = (
                    low == "id" or low == "ids" or low.endswith("_id")
                    or low.endswith("_uid") or low.endswith("_uri")
                    or low == "uri" or low == "token" or low.endswith("_token")
                    or low == "calendar_uri" or low == "addressbook_uri"
                )
                if id_like:
                    if isinstance(value, list):
                        self.own(*value)
                    elif not isinstance(value, (dict, bool)):
                        self.own(value)
                if isinstance(value, (dict, list)):
                    self.own_from_response(value)
        elif isinstance(data, list):
            for item in data:
                self.own_from_response(item)

    def record(self, domain: str, scenario_name: str, label: str,
               tool: str, status: str, detail: str = "", elapsed: float = 0.0,
               args: dict[str, Any] | None = None) -> None:
        self.results.append(Result(
            domain=domain, scenario=scenario_name, label=label, tool=tool,
            status=status, detail=detail, elapsed=elapsed, args=args or {},
        ))
        if status == "FAIL":
            self.failures += 1
        elif status == "SKIP":
            self.skips += 1

    def scenarios(self) -> list[ScenarioDef]:
        selected = [
            sc for sc in REGISTRY
            if self.domains is None or sc.domain in self.domains
        ]
        order: dict[str, int] = {}
        for index, sc in enumerate(REGISTRY):
            order.setdefault(sc.domain, index)
        selected.sort(key=lambda sc: (order.get(sc.domain, 0), sc.name))
        return selected

    def run(self) -> None:
        for definition in self.scenarios():
            self.declared_tools.update(definition.tools)
            scenario = Scenario(self, definition)
            try:
                with scenario:
                    definition.fn(scenario)
            except Exception as exc:
                self.record(
                    definition.domain, definition.name, "scenario aborted",
                    "", "FAIL",
                    f"{type(exc).__name__}: {exc}\n"
                    f"{traceback.format_exc(limit=4)}",
                )


class Scenario:
    def __init__(self, run: Run, definition: ScenarioDef):
        self.run = run
        self.definition = definition
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{definition.domain}-{definition.name}")
        self.prefix = f"{run.prefix}-{safe[:12]}"
        self.cleanups: list[tuple[str, dict[str, Any], str]] = []
        self.cleanup_fns: list[Callable[[], Any]] = []
        self.failed = False
        self._last: ToolCall | None = None

    def __enter__(self) -> "Scenario":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._run_cleanups()
        return False

    def _record(self, label: str, tool: str, status: str,
                detail: str = "", elapsed: float = 0.0,
                args: dict[str, Any] | None = None) -> None:
        if status == "FAIL":
            self.failed = True
        self.run.record(
            self.definition.domain, self.definition.name, label, tool,
            status, detail, elapsed, args,
        )

    @property
    def second_user(self) -> str:
        return self.run.second_user

    @property
    def second_password(self) -> str:
        return self.run.second_password

    def own(self, *values: Any) -> str:
        return self.run.own(*values)

    def allow(self, *values: Any) -> None:
        for value in values:
            if value is not None and str(value).strip():
                self.run.allowed_values.add(str(value))

    def fixture(self, suffix: str = "") -> str:
        value = f"{self.prefix}-{suffix}" if suffix else self.prefix
        return value[:200]

    # -- guard -------------------------------------------------------------

    def _targets(self, args: dict[str, Any]) -> list[str]:
        targets: list[str] = []
        path_keys = {"path", "source", "destination"}
        for key, value in args.items():
            if key not in TARGET_KEYS:
                continue
            if isinstance(value, str):
                if key in path_keys and "/" not in value:
                    continue
                targets.append(value)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                targets.append(str(value))
            elif isinstance(value, list):
                targets.extend(str(item) for item in value if isinstance(item, (str, int, float)))
        return [t for t in targets if t and t not in ("0", "None")]

    def _guard(self, tool: str, args: dict[str, Any]) -> None:
        if not tool.startswith(MUTATING_PREFIXES):
            return
        for target in self._targets(args):
            if target in self.run.owned_ids or target in self.run.allowed_values:
                continue
            if self.run.run_id in target or self.run.prefix in target:
                continue
            raise AuditError(
                f"{tool}: refusing to mutate {target!r}; it was not created by "
                "this audit run and is not allowlisted."
            )

    # -- calls -------------------------------------------------------------

    def _client(self, account: str) -> AuditClient:
        client = self.run.clients.get(account)
        if client is None:
            raise AuditError(f"no audit client for account {account!r}")
        return client

    def call(self, label: str, tool: str, args: dict[str, Any] | None = None,
             required: bool = True, account: str = "primary") -> ToolCall:
        args = args or {}
        self._guard(tool, args)
        call = self._client(account).call(tool, args)
        self.run.tools_called.add(tool)
        self._last = call
        if call.is_error:
            self._record(label, tool, "FAIL", call.error, call.elapsed, args)
            if required:
                raise AuditError(f"{tool}: {call.error}")
        else:
            if tool.startswith(("create_", "add_", "send_")):
                self.run.own_from_response(call.data)
            self._record(label, tool, "PASS", "", call.elapsed, args)
        return call

    def call_any(self, label: str, tool: str,
                 args: dict[str, Any] | None = None) -> ToolCall:
        """Call a tool whose failure is reported but does not abort."""
        return self.call(label, tool, args, required=False)

    def expect_error(self, label: str, tool: str,
                     args: dict[str, Any] | None = None,
                     contains: tuple[str, ...] = ("404", "not found",
                                                  "does not exist"),
                     account: str = "primary") -> ToolCall:
        """Assert that a tool rejects the call, without recording a false FAIL."""
        args = args or {}
        self._guard(tool, args)
        call = self._client(account).call(tool, args)
        self.run.tools_called.add(tool)
        lowered = call.error.lower()
        needles = tuple(needle.lower() for needle in contains)
        ok = call.is_error and any(needle in lowered for needle in needles)
        self._record(
            label, tool, "PASS" if ok else "FAIL",
            "" if ok else (
                f"expected error containing {contains}, got is_error={call.is_error} "
                f"text={call.error[:500]}"
            ),
            call.elapsed, args,
        )
        return call

    def attempt(self, label: str, tool: str,
                args: dict[str, Any] | None = None,
                account: str = "primary") -> ToolCall:
        """Best-effort call: success is PASS, failure is SKIP (e.g. cleanup)."""
        args = args or {}
        try:
            self._guard(tool, args)
        except AuditError as exc:
            self._record(label, tool, "FAIL", str(exc), 0.0, args)
            return ToolCall(tool, args, {"isError": True,
                                         "content": [{"type": "text", "text": str(exc)}]}, 0.0)
        call = self._client(account).call(tool, args)
        self.run.tools_called.add(tool)
        self._record(
            label, tool, "PASS" if not call.is_error else "SKIP",
            "" if not call.is_error else call.error, call.elapsed, args,
        )
        return call

    # -- checks ------------------------------------------------------------

    def check(self, label: str, fn: Callable[[], Any],
              tool: str = "assert") -> Any:
        try:
            value = fn()
        except Exception as exc:
            self._record(label, tool, "FAIL", str(exc))
            return None
        self._record(label, tool, "PASS")
        return value

    def require(self, label: str, condition: Any, detail: str = "") -> bool:
        return bool(self.check(
            label,
            lambda: require(condition, detail or f"condition failed: {label}"),
        ))

    def items(self, label: str, call: ToolCall,
              field: str = "items") -> list[Any]:
        holder: dict[str, list[Any]] = {}

        def _decode():
            holder["items"] = call.items(field)
            return holder["items"]

        self.check(label, _decode, tool=call.name)
        return holder.get("items", [])

    def skip(self, label: str, tool: str, reason: str) -> None:
        if tool:
            self.run.skipped_tools[tool] = reason
        self._record(label, tool, "SKIP", reason)

    # -- cleanup -----------------------------------------------------------

    def cleanup(self, tool: str, args: dict[str, Any],
                label: str | None = None) -> None:
        self.cleanups.append((tool, dict(args), label or f"cleanup {tool}"))

    def cleanup_fn(self, fn: Callable[[], Any]) -> None:
        self.cleanup_fns.append(fn)

    def _run_cleanups(self) -> None:
        for fn in reversed(self.cleanup_fns):
            try:
                fn()
            except Exception as exc:
                self._record("cleanup failed", "", "FAIL",
                             f"{type(exc).__name__}: {exc}")
        for tool, args, label in reversed(self.cleanups):
            try:
                self._guard(tool, args)
                call = self.run.client.call(tool, args)
            except Exception as exc:
                self._record(label, tool, "FAIL", f"{type(exc).__name__}: {exc}", 0.0, args)
                continue
            self.run.tools_called.add(tool)
            if call.is_error:
                lowered = call.error.lower()
                benign = any(
                    phrase in lowered
                    for phrase in (
                        "not found", "does not exist", "404", "forbidden",
                        "403", "no such", "400", "bad request", "deleted",
                    )
                )
                self._record(label, tool, "PASS" if benign else "FAIL",
                             call.error, call.elapsed, args)
            else:
                self._record(label, tool, "PASS", "", call.elapsed, args)
