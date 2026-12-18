"""Command-line entry points for the public library."""

import argparse
import runpy
import sys
from pathlib import Path

from . import Connection, Plan, apply, audit, capture, connect, plan, read_shards, scan
from .analysis.audit import AUDIT_SIGNALS
from .connectors.providers import PROVIDERS
from .tracing.storage import exclusive


def _location(site):
    line, column, _, _ = site.span
    return f"{site.path}:{line}:{column + 1} {site.function} .{site.method}"


def _connect(args):
    config = Connection(
        provider=args.provider,
        endpoint=args.endpoint,
        service=args.service,
        auth=args.auth,
        env_prefix=args.env_prefix,
        tenant=args.tenant,
        ca_file=args.ca_file,
        timeout=args.timeout,
    )
    report = connect(
        config,
        root=args.root,
        lookback=args.lookback,
        end=args.end,
        limit=1 if args.check else args.limit,
    )
    if args.output:
        with exclusive(args.output) as stream:
            stream.write(report.json_line().encode() + b"\n")
    if args.json:
        print(report.json_line())
        return
    print(
        f"Connected to {report.provider} for {report.service} · {report.traces} traces · "
        f"{report.database_spans} database spans · {report.unmatched} without source matches"
    )
    if args.check:
        return
    if report.limit_reached:
        print("Trace limit reached. Narrow the time window or increase --limit.")
    for group in report.groups:
        elapsed = f"{group.elapsed_ns / 1e6:.3f}ms" if group.timed else "unavailable"
        print(
            group.backend,
            group.operation,
            f"calls={group.calls}",
            f"errors={group.errors}",
            f"total={elapsed}",
            f"timed={group.timed}",
            f"mode={group.mode}",
            f"lane={group.lane}",
            group.match,
            _location(group.site) if group.site else "",
        )
    for message in report.diagnostics:
        print(message, file=sys.stderr)


def _trace(args):
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    module = command[:1] == ["-m"]
    if module:
        command = command[1:]
    if not command:
        raise ValueError("Expected -- script.py [args] or -- -m module [args]")
    output = args.output.absolute()
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    argv, paths = sys.argv, sys.path[:]
    session = None
    try:
        with capture(
            args.root,
            limit=args.limit,
            templates=args.templates,
            output=output,
            queue_size=args.queue_size,
        ) as session:
            sys.argv = command
            if module:
                sys.path.insert(0, str(Path.cwd()))
                runpy.run_module(command[0], run_name="__main__", alter_sys=True)
            else:
                script = Path(command[0]).resolve(strict=True)
                sys.path.insert(0, str(script.parent))
                runpy.run_path(str(script), run_name="__main__")
    finally:
        sys.argv, sys.path[:] = argv, paths
        if session is not None:
            print(
                f"{session.recorded} executions, {session.dropped} dropped → {output}",
                file=sys.stderr,
            )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="segretrace")
    subs = parser.add_subparsers(dest="action", required=True)
    inventory = subs.add_parser("scan", help="index Python source without importing it")
    inventory.add_argument("--json", action="store_true")
    remote = subs.add_parser("connect", help="analyze spans directly from a tracing service")
    remote.add_argument("provider", choices=sorted(PROVIDERS))
    remote.add_argument("--endpoint", required=True, help="base URL of the trace query service")
    remote.add_argument("--service", required=True, help="instrumented service name")
    remote.add_argument("--auth", choices=["none", "bearer", "basic", "api-key"], default="none")
    remote.add_argument(
        "--env-prefix",
        default="SEGRETRACE",
        help="prefix for _TOKEN, _USERNAME and _PASSWORD, or _API_KEY",
    )
    remote.add_argument("--tenant", help="Tempo tenant for X-Scope-OrgID")
    remote.add_argument(
        "--ca-file", type=Path, help="PEM bundle for an internal certificate authority"
    )
    remote.add_argument(
        "--timeout", type=float, default=10, help="per-operation timeout in seconds"
    )
    remote.add_argument("--lookback", type=int, default=900, help="window length in seconds")
    remote.add_argument("--end", type=int, help="exclusive Unix end time in seconds (default now)")
    remote.add_argument("--limit", type=int, default=50, help="maximum traces, 1 to 500")
    remote.add_argument("--root", type=Path, help="optional checkout for local source matching")
    remote.add_argument("--check", action="store_true", help="check access with a one-trace search")
    remote.add_argument("--json", action="store_true")
    remote.add_argument("-o", "--output", type=Path, help="save the sanitized workload report")
    trace = subs.add_parser("trace", help="run a Python script or module with tracing")
    trace.add_argument("-o", "--output", required=True, type=Path)
    trace.add_argument("--limit", type=int)
    trace.add_argument("--queue-size", type=int, default=4096)
    trace.add_argument("--templates", action="store_true")
    trace.add_argument("command", nargs=argparse.REMAINDER)
    review = subs.add_parser(
        "audit", help="report blocking, slow, repeated, failed and incomplete calls"
    )
    review.add_argument("trace", type=Path, nargs="+")
    review.add_argument("--slow-ms", type=float, default=100.0)
    review.add_argument(
        "--repeat-threshold",
        type=int,
        default=5,
        help="Minimum SELECTs per site in one origin scope",
    )
    review.add_argument(
        "--max-groups", type=int, default=50_000, help="Maximum tracked scope/site groups"
    )
    review.add_argument(
        "--fail-on",
        choices=AUDIT_SIGNALS,
        action="append",
        default=[],
        help="Exit 1 when this signal is present. Repeat to select multiple signals.",
    )
    review.add_argument("--json", action="store_true")
    preview = subs.add_parser("plan", help="classify evidence and preview changes")
    preview.add_argument("trace", type=Path, nargs="+")
    preview.add_argument("-o", "--output", type=Path)
    preview.add_argument("--json", action="store_true")
    write = subs.add_parser("apply", help="validate and apply a saved plan")
    write.add_argument("plan", type=Path)
    for sub in (inventory, trace, review, preview, write):
        sub.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        if args.action == "connect":
            _connect(args)
        elif args.action == "trace":
            _trace(args)
        elif args.action == "audit":
            report = audit(
                args.root,
                read_shards(args.trace),
                slow_ms=args.slow_ms,
                repeat_threshold=args.repeat_threshold,
                max_groups=args.max_groups,
            )
            if args.json:
                print(report.json_line())
            else:
                for issue in report.issues:
                    print(
                        issue.category,
                        _location(issue.site) if issue.site else "<unmatched>",
                        f"calls={issue.occurrences}",
                        f"max={issue.max_duration_ns / 1e6:.3f}ms"
                        + (
                            f" peak_reads={issue.max_reads_per_scope}"
                            if issue.max_reads_per_scope
                            else ""
                        ),
                    )
                for diagnostic in report.diagnostics:
                    print(diagnostic, file=sys.stderr)
                print(
                    f"{report.executions} executions, {report.unmatched} unmatched, "
                    f"{report.dropped} dropped"
                )
            failed = report.signals.intersection(args.fail_on)
            if failed:
                print("Audit failed on " + ", ".join(sorted(failed)), file=sys.stderr)
                return 1
        elif args.action == "apply":
            proposal = Plan.model_validate_json(args.plan.read_bytes())
            changed = apply(args.root, proposal)
            print(f"Updated {len(changed)} file(s)")
        elif args.action == "scan":
            index = scan(args.root)
            if args.json:
                print(index.json_line())
            else:
                for site in index.sites:
                    print(_location(site), site.mode, site.binding)
                for message in index.diagnostics:
                    print(message, file=sys.stderr)
                print(f"{index.files} files, {len(index.sites)} candidate sites")
        else:
            proposal = plan(args.root, read_shards(args.trace))
            if args.output:
                with exclusive(args.output) as out:
                    out.write(proposal.json_line().encode() + b"\n")
            if args.json:
                print(proposal.json_line())
            else:
                for finding in proposal.findings:
                    print(
                        _location(finding.site),
                        finding.reason,
                        f"calls={finding.observations}",
                        ",".join(finding.modes),
                        ",".join(finding.lanes),
                        ",".join(finding.connectors),
                        ",".join(finding.operations),
                        ",".join(finding.outcomes),
                        f"{finding.elapsed_ns / 1e6:.3f}ms",
                    )
                for message in proposal.diagnostics:
                    print(message, file=sys.stderr)
                print(f"{proposal.unmatched} unmatched, {proposal.dropped} dropped")
                print(proposal.diff, end="")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0
