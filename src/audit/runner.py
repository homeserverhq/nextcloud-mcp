"""CLI for the Nextcloud MCP semantic audit suite (Section 6.8).

Examples:
    python -m src.audit.runner --list-domains
    python -m src.audit.runner --l0
    python -m src.audit.runner --domain calendar,deck
    python -m src.audit.runner --all --report /tmp/nextcloud-audit.md --json /tmp/nextcloud-audit.json
"""

from __future__ import annotations

import argparse
import importlib
import os
import pkgutil
import platform
import sys
from pathlib import Path

from . import contracts
from .backend import NextcloudAdapter
from .harness import Run
from .mcp_client import AuditClient, token_from_env
from .report import coverage, summarize, write_json, write_markdown


def _load_contracts() -> None:
    package_dir = Path(contracts.__file__).parent
    for module in pkgutil.iter_modules([str(package_dir)]):
        if module.name.startswith("_"):
            continue
        importlib.import_module(f"{contracts.__name__}.{module.name}")


def _domains() -> list[str]:
    from .harness import REGISTRY

    return sorted({definition.domain for definition in REGISTRY})


def _parse_domains(values: list[str] | None) -> set[str] | None:
    if not values:
        return None
    domains: set[str] = set()
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if part:
                domains.add(part)
    return domains


def _fingerprint() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "ALLOW_ALL_AGGREGATE": os.getenv("ALLOW_ALL_AGGREGATE", "false"),
        "IS_STATEFUL": os.getenv("IS_STATEFUL", "false"),
        "MCP_URL": os.getenv("MCP_URL", ""),
        "NEXTCLOUD_PUBLIC_URL": os.getenv("NEXTCLOUD_PUBLIC_URL", ""),
    }


def _residue(run: Run, adapter: NextcloudAdapter) -> None:
    report = adapter.residue(run.run_id)
    for resource, count in report["counts"].items():
        examples = ", ".join(report.get("examples", {}).get(resource, []))
        run.record(
            "residue", "fixture_scan", f"{resource} fixtures removed", "",
            "PASS" if count == 0 else "FAIL",
            f"{count} record(s) still match {report['prefix']}: {examples}",
        )
    for resource, error in report["errors"].items():
        run.record("residue", "fixture_scan", f"{resource} scan skipped",
                   "", "SKIP", error)
    for resource, key in adapter.snapshot_errors.items():
        run.record("residue", "snapshot", f"{resource} snapshot skipped",
                   "", "SKIP", key)
    for resource, reason in report.get("side_effects", {}).items():
        run.record("residue", "side_effect",
                   f"{resource} snapshot documented skip", "", "SKIP", reason)
    for resource, diff in report["count_diffs"].items():
        detail = f"before={diff['before']} after={diff['after']}"
        if resource == "talk_rooms" and diff["after"] > diff["before"]:
            # 1:1 Talk rooms created by send_direct_message may not be deletable.
            run.record("residue", "count_diff",
                       f"{resource} count changed (documented side effect)",
                       "", "SKIP", detail)
        else:
            run.record(
                "residue", "count_diff", f"{resource} count unchanged", "",
                "PASS" if diff["before"] == diff["after"] else "FAIL",
                detail,
            )
    for resource, leaked in report.get("missing_pre_existing", {}).items():
        run.record(
            "residue", "pre_existing", f"{resource} pre-existing records preserved",
            "", "PASS" if not leaked else "FAIL",
            f"missing ids: {leaked[:5]}",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nextcloud MCP semantic audit")
    parser.add_argument("--domain", action="append",
                        help="Domain or comma-separated domains (repeatable)")
    parser.add_argument("--all", action="store_true",
                        help="Run every contract and enforce coverage/residue gates")
    parser.add_argument("--l0", "--schema-only", dest="l0", action="store_true",
                        help="Run only schema/metadata checks; no token or coverage gate")
    parser.add_argument("--list-domains", action="store_true",
                        help="List registered domains and exit")
    parser.add_argument("--url", help="MCP endpoint (default: MCP_URL env)")
    parser.add_argument("--report", default="/tmp/nextcloud-mcp-audit.md",
                        help="Markdown report path")
    parser.add_argument("--json", dest="json_path",
                        default="/tmp/nextcloud-mcp-audit.json",
                        help="JSON report path")
    parser.add_argument("--quiet", action="store_true",
                        help="Only print the summary")
    parser.add_argument("--no-tenant", action="store_true",
                        help="Do not create a disposable second user")
    args = parser.parse_args(argv)

    _load_contracts()
    if args.list_domains:
        for domain in _domains():
            print(domain)
        return 0

    if args.l0:
        domains = {"schema"}
    elif args.all:
        domains = None
    else:
        domains = _parse_domains(args.domain)
        if not domains:
            parser.error("pass --domain <domain>, --all, or --l0")

    token = token_from_env()
    if not token and not args.l0:
        parser.error("set API_KEY (base64 user:password) before running the live audit")

    if args.no_tenant:
        os.environ["AUDIT_TENANT"] = "false"

    primary = AuditClient(url=args.url, token=token, require_token=not args.l0)
    adapter: NextcloudAdapter | None = None
    warnings: list[str] = []
    clients: dict[str, AuditClient] = {"primary": primary}
    run = Run(clients, adapter, domains=domains)

    if not args.l0:
        adapter = NextcloudAdapter(token)
        run.adapter = adapter
        warnings = adapter.preflight(run.run_id, full=bool(args.all))
        run.allowed_values.update(adapter.allowed_mutation_ids)
        run.own(adapter.own_user_id)
        run.warnings.extend(warnings)
        if adapter.tenant:
            clients["tenant"] = AuditClient(url=args.url, token=adapter.tenant_token())
            user_id = adapter.tenant.get("user_id", "")
            if user_id:
                run.own(user_id)
                run.allowed_values.add(user_id)
            run.second_user = user_id
            run.second_password = adapter.tenant.get("password", "")
            run.second_display = adapter.tenant.get("display_name", "") or user_id
            run.tenant = {
                "created": bool(adapter.tenant.get("created")),
                "user_id_prefix": user_id[:6],
            }

    live_tools = primary.tool_names()
    if not args.quiet:
        print(f"Audit {run.run_id} against {primary.url}", file=sys.stderr)
        print(f"Live tools: {len(live_tools)}", file=sys.stderr)
        for warning in warnings:
            print(f"WARN {warning}", file=sys.stderr)

    run.run()

    teardown_errors: list[str] = []
    if adapter is not None:
        teardown_errors = adapter.teardown_tenant()
        for error in teardown_errors:
            run.record("residue", "tenant_teardown", "audit tenant cleanup",
                       "", "FAIL", error)

    if args.all and adapter is not None:
        _residue(run, adapter)

    metadata = {
        "identity": {
            "role": "admin" if (adapter and adapter.is_admin) else "user",
            "user_id_prefix": (adapter.own_user_id[:6] if adapter else ""),
        } if adapter else {},
        "tenant": run.tenant,
        "fingerprint": _fingerprint(),
    }
    write_markdown(run, live_tools, args.report, metadata,
                   sorted(domains) if domains else None)
    write_json(run, live_tools, args.json_path, metadata)

    summary = summarize(run)
    total_pass = sum(row["PASS"] for row in summary.values())
    total_fail = sum(row["FAIL"] for row in summary.values())
    total_skip = sum(row["SKIP"] for row in summary.values())
    total_warn = sum(row["WARN"] for row in summary.values())
    cov = coverage(run, live_tools)

    print("")
    print("| Domain | PASS | FAIL | SKIP | WARN |")
    print("|---|---:|---:|---:|---:|")
    for domain in sorted(summary):
        row = summary[domain]
        print(f"| {domain} | {row['PASS']} | {row['FAIL']} | "
              f"{row['SKIP']} | {row['WARN']} |")
    print(f"| Total | {total_pass} | {total_fail} | {total_skip} | {total_warn} |")
    print("")
    if not args.l0:
        print(f"Coverage: {cov['declared']}/{cov['live']} tools declared, "
              f"{cov['called']} called, {cov['skipped']} explicitly skipped")
        if cov["missing_contracts"]:
            print(f"Missing contracts: {len(cov['missing_contracts'])}")
            for name in cov["missing_contracts"]:
                print(f"  - {name}")
        if cov["unknown_contract_tools"]:
            print(f"Unknown contract tools: {cov['unknown_contract_tools']}")
        if cov["uncalled"]:
            print(f"Declared but not called: {len(cov['uncalled'])}")
            for name in cov["uncalled"]:
                print(f"  - {name}")
        if cov["unexercised_nested"]:
            print(f"Nested parameters never exercised: "
                  f"{len(cov['unexercised_nested'])}")
            for name in cov["unexercised_nested"][:30]:
                print(f"  - {name}")
    print(f"Report: {args.report}")
    print(f"JSON:   {args.json_path}")

    coverage_failure = bool(cov["unknown_contract_tools"])
    if args.all and (cov["missing_contracts"] or cov["uncalled"]
                     or cov["unexercised_nested"]):
        coverage_failure = True
    primary.close()
    for client in clients.values():
        if client is not primary:
            client.close()
    if adapter is not None:
        adapter.close()
    return 1 if (total_fail or coverage_failure or teardown_errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
