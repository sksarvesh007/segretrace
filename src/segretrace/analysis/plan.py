"""Plan from current sources and trace evidence. Only regenerate known edits on apply."""

import difflib
import os
import stat
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..models import Edit, Execution, Finding, Plan, Summary, digest, source_path
from ..tracing.capture import Capture
from ..tracing.storage import read_trace
from .rewrite import recipes, render
from .scan import scan, scan_source


@dataclass
class _Stats:
    count: int = 0
    elapsed: int = 0
    lanes: set = field(default_factory=set)
    modes: set = field(default_factory=set)
    operations: Counter = field(default_factory=Counter)
    outcomes: Counter = field(default_factory=Counter)
    connectors: set = field(default_factory=set)
    supported: bool = True
    successful: bool = True

    def add(self, event: Execution):
        self.count += 1
        self.elapsed += event.duration_ns
        self.lanes.add(event.lane)
        self.modes.add(event.mode)
        self.operations[event.operation] += 1
        self.outcomes[event.outcome] += 1
        self.connectors.add(f"{event.adapter}/{event.backend}/{event.driver}")
        self.successful &= event.outcome == "ok"
        self.supported &= (
            event.adapter == "sqlalchemy"
            and event.backend == "postgresql"
            and event.driver == "psycopg"
            and event.operation == "SELECT"
            and not event.many
        )

    def reason(self, site, dropped):
        if not self.count:
            return "unobserved"
        if self.modes == {"async"} and site.mode != "sync":
            return "already_async"
        if self.modes != {"sync"} or site.mode == "async":
            return "conflicting_evidence"
        if "loop" not in self.lanes:
            return "off_loop"
        if self.lanes != {"loop"}:
            return "mixed_execution_contexts"
        if dropped:
            return "incomplete_capture"
        if not self.successful:
            return "failed_execution"
        if not self.supported:
            return "unsupported_execution"
        if site.mode != "sync" or site.binding != "sqlalchemy.Connection":
            return "unresolved_binding"
        if not site.coroutine or site.method != "execute":
            return "unsupported_boundary"
        return "check_source"


def _edit(relative, before, after, ids):
    lines = difflib.unified_diff(
        before.decode().splitlines(keepends=True),
        after.decode().splitlines(keepends=True),
        fromfile=f"a/{relative}",
        tofile=f"b/{relative}",
    )
    diff = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )
    return Edit(
        path=relative,
        source_hash=digest(before),
        result_hash=digest(after),
        sites=tuple(sorted(ids)),
        diff=diff,
    )


def plan(root, trace) -> Plan:
    """Accept a JSONL path, a Capture, or an iterable of Execution and Summary records."""
    inventory = scan(root)
    stats = {site.id: _Stats() for site in inventory.sites}
    dropped = unmatched = 0
    if isinstance(trace, (str, Path)):
        trace = read_trace(trace)
    elif isinstance(trace, Capture):
        if trace.writer:
            trace = read_trace(trace.writer.path)
        else:
            dropped = trace.dropped
            trace = trace.events
    for event in trace:
        if isinstance(event, Summary):
            dropped += event.dropped
        elif event.site_id in stats:
            stats[event.site_id].add(event)
        else:
            unmatched += 1
    reasons = {}
    groups = defaultdict(list)
    for site in inventory.sites:
        reason = stats[site.id].reason(site, dropped)
        reasons[site.id] = reason
        if reason == "check_source":
            groups[site.path].append(site)
    edits = []
    diagnostics = list(inventory.diagnostics)
    for relative, sites in sorted(groups.items()):
        data = source_path(Path(root), relative).read_bytes()
        if digest(data) != sites[0].source_hash:
            raise ValueError(f"Source changed during scan: {relative}")
        options = recipes(data)
        selected = {}
        for site in sites:
            reasons[site.id] = "unsupported_ownership_or_query"
            if site.span in options:
                selected[site.id] = options[site.span]
        if selected:
            try:
                result = render(data, list(selected.values()))
                edits.append(_edit(relative, data, result, selected))
            except (ValueError, SyntaxError, UnicodeError) as exc:
                diagnostics.append(f"{relative}: rewrite skipped ({type(exc).__name__})")
                continue
            reasons.update(dict.fromkeys(selected, "eligible"))
    findings = []
    for site in inventory.sites:
        values = stats[site.id]
        findings.append(
            Finding(
                site=site,
                observations=values.count,
                elapsed_ns=values.elapsed,
                modes=tuple(sorted(values.modes)),
                lanes=tuple(sorted(values.lanes)),
                operations=dict(sorted(values.operations.items())),
                outcomes=dict(sorted(values.outcomes.items())),
                connectors=tuple(sorted(values.connectors)),
                reason=reasons[site.id],
            )
        )
    findings.sort(key=lambda f: (f.reason != "eligible", -f.elapsed_ns, f.site.path, f.site.span))
    return Plan(
        findings=tuple(findings),
        edits=tuple(edits),
        diagnostics=tuple(diagnostics),
        unmatched=unmatched,
        dropped=dropped,
    )


def _stage(path, data, cleanup, retained):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)

        def discard():
            if staged not in retained:
                staged.unlink(missing_ok=True)

        cleanup.callback(discard)
        stream.write(data)
        os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode))
        stream.flush()
        os.fsync(stream.fileno())
    return staged


def apply(root, proposal: Plan) -> tuple[str, ...]:
    """Check the full plan, stage replacements, then roll back on a write failure."""
    if not proposal.edits:
        return ()
    eligible = {
        item.site.id: item.site
        for item in proposal.findings
        if item.reason == "eligible"
        and item.observations > 0
        and item.modes == ("sync",)
        and item.lanes == ("loop",)
    }
    if proposal.dropped or set(eligible) != {key for edit in proposal.edits for key in edit.sites}:
        raise ValueError("Plan lacks complete migration evidence")
    base = Path(root).resolve(strict=True)
    staged = {}
    retained = set()
    with ExitStack() as cleanup:
        lock = base / ".segretrace-apply.lock"
        lock.open("x").close()
        cleanup.callback(lock.unlink)
        for edit in proposal.edits:
            path = source_path(base, edit.path)
            if path in staged or not edit.sites or len(set(edit.sites)) != len(edit.sites):
                raise ValueError("Duplicate or empty edit")
            data = path.read_bytes()
            if digest(data) != edit.source_hash:
                raise ValueError(f"Stale plan for {edit.path}")
            allowed = recipes(data)
            sites = {s.id: s for s in scan_source(edit.path, data)}
            if any(sites.get(key) != eligible[key] for key in edit.sites):
                raise ValueError("Site mismatch in plan")
            try:
                selected = [allowed[sites[key].span] for key in edit.sites]
            except KeyError as exc:
                raise ValueError("Unsupported edit in plan") from exc
            result = render(data, selected)
            if _edit(edit.path, data, result, edit.sites) != edit:
                raise ValueError("Plan does not match regenerated patch")
            staged[path] = (
                edit,
                _stage(path, result, cleanup, retained),
                _stage(path, data, cleanup, retained),
            )
        written = []
        try:
            for path, (edit, replacement, backup) in staged.items():
                if (
                    source_path(base, edit.path) != path
                    or digest(path.read_bytes()) != edit.source_hash
                ):
                    raise ValueError(f"Source changed before apply: {edit.path}")
                os.replace(replacement, path)
                written.append((path, backup))
        except BaseException:
            for path, backup in reversed(written):
                try:
                    os.replace(backup, path)
                except OSError:
                    retained.add(backup)
            if retained:
                raise RuntimeError(
                    f"Rollback failed. Original files retained at {sorted(retained)}"
                )
            raise
    return tuple(edit.path for edit in proposal.edits)
