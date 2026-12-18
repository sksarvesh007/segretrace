"""Static discovery never imports application code."""

import ast
import os
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import NamedTuple

from ..models import Inventory, Site, Span, digest

SKIP = {
    ".git",
    ".venv",
    "venv",
    ".tox",
    "node_modules",
    "__pycache__",
    "build",
    "dist",
    ".segretrace",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".nox",
}
FACTORIES = {
    "sqlalchemy.create_engine": "sqlalchemy.Engine",
    "sqlalchemy.engine.create_engine": "sqlalchemy.Engine",
    "sqlalchemy.ext.asyncio.create_async_engine": "sqlalchemy.AsyncEngine",
    "sqlalchemy.orm.Session": "sqlalchemy.Session",
    "sqlalchemy.ext.asyncio.AsyncSession": "sqlalchemy.AsyncSession",
    "sqlmodel.Session": "sqlmodel.Session",
    "psycopg.connect": "psycopg.Connection",
    "psycopg.Connection.connect": "psycopg.Connection",
    "psycopg.AsyncConnection.connect": "psycopg.AsyncConnection",
    "sqlite3.connect": "sqlite3.Connection",
    "aiosqlite.connect": "aiosqlite.Connection",
}
METHODS = {
    "execute",
    "exec",
    "executemany",
    "exec_driver_sql",
    "executescript",
    "stream",
    "stream_scalars",
    "scalars",
    "scalar",
    "fetchone",
    "fetchmany",
    "fetchall",
    "execute_fetchall",
    "execute_insert",
    "commit",
    "rollback",
    "refresh",
    "flush",
}
QUERY_TERMINALS = {"all", "one", "one_or_none", "first", "count"}
SESSION_METHODS = {"get", "query", "delete", "merge"}
CANDIDATES = METHODS | QUERY_TERMINALS | SESSION_METHODS
CANDIDATE_BYTES = tuple(name.encode() for name in sorted(CANDIDATES))
QUERY_STEPS = {
    "filter",
    "filter_by",
    "where",
    "order_by",
    "group_by",
    "having",
    "distinct",
    "join",
    "outerjoin",
    "options",
    "limit",
    "offset",
    "with_entities",
}


def span(node: ast.expr | ast.stmt) -> Span:
    return node.lineno, node.col_offset, node.end_lineno, node.end_col_offset


def imported(node: ast.Import | ast.ImportFrom):
    for name in node.names:
        if isinstance(node, ast.Import):
            bound = name.asname or name.name.split(".")[0]
            yield bound, name.name if name.asname else bound
        else:
            yield name.asname or name.name, "" if node.level else f"{node.module}.{name.name}"


class Visitor(ast.NodeVisitor):
    def __init__(self, path: str, sha: str):
        self.path = path
        self.sha = sha
        self.names = {}
        self.function = []
        self.coroutine = False
        self.sites = []
        self.awaits = {}

    def binding(self, node):
        match node:
            case ast.Name(id=name):
                return self.names.get(name, "")
            case ast.Attribute(value=obj, attr=attr):
                base = self.binding(obj)
                return f"{base}.{attr}" if base else ""
            case ast.Await(value=value):
                return self.binding(value)
            case ast.Call(func=func):
                target = self.binding(func)
                if target.endswith(("Engine.connect", "Engine.begin")):
                    return target.rsplit("Engine.", 1)[0] + "Connection"
                if target.endswith("Connection.cursor"):
                    return target.removesuffix("Connection.cursor") + "Cursor"
                return FACTORIES.get(target, "")
        return ""

    def visit_Import(self, node):
        self.names.update(imported(node))

    visit_ImportFrom = visit_Import

    def visit_Assign(self, node):
        self.visit(node.value)
        binding = self.binding(node.value)
        for target in node.targets:
            self.visit(target)
            if isinstance(target, ast.Name):
                self.names[target.id] = binding

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            self.names[node.target.id] = self.binding(node.value) or self.binding(node.annotation)

    # These high-frequency nodes have no children relevant to call discovery
    # beyond the expressions below. Avoid walking Load/Store and scalar fields.
    def visit_Constant(self, node):
        pass

    def visit_Attribute(self, node):
        self.visit(node.value)

    visit_keyword = visit_Attribute

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names[node.id] = ""

    def visit_With(self, node):
        for item in node.items:
            self.visit(item.context_expr)
            if isinstance(item.optional_vars, ast.Name):
                self.names[item.optional_vars.id] = self.binding(item.context_expr)
        for statement in node.body:
            self.visit(statement)

    visit_AsyncWith = visit_With

    def visit_FunctionDef(self, node):
        for decorator in node.decorator_list:
            self.visit(decorator)
        if not isinstance(node, ast.ClassDef):
            for default in [*node.args.defaults, *node.args.kw_defaults]:
                if default:
                    self.visit(default)
        outer, previous = self.names, self.coroutine
        outer[node.name] = ""
        self.names = outer.copy()
        self.function.append(node.name)
        self.coroutine = isinstance(node, ast.AsyncFunctionDef)
        if not isinstance(node, ast.ClassDef):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg:
                    self.names[arg.arg] = self.binding(arg.annotation)
        for statement in node.body:
            self.visit(statement)
        self.function.pop()
        self.names, self.coroutine = outer, previous

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_If(self, node):
        self.visit(node.test)
        before = self.names.copy()
        for statement in node.body:
            self.visit(statement)
        affirmative, self.names = self.names, before
        for statement in node.orelse:
            self.visit(statement)
        self.names = {
            name: binding
            for name, binding in self.names.items()
            if affirmative.get(name) == binding
        }

    def visit_Lambda(self, node):
        outer = self.names
        self.names = outer.copy()
        args = node.args
        for arg in [*args.args, *args.posonlyargs, *args.kwonlyargs, args.vararg, args.kwarg]:
            if arg:
                self.names[arg.arg] = ""
        self.visit(node.body)
        self.names = outer

    def visit_ListComp(self, node):
        outer = self.names
        self.names = outer.copy()
        for generator in node.generators:
            self.visit(generator.iter)
            self.visit(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.names = outer

    visit_SetComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp
    visit_DictComp = visit_ListComp

    def visit_Await(self, node):
        self.awaits[node.value] = span(node)
        self.generic_visit(node)

    def legacy_query(self, call):
        # Query construction is lazy. The cursor runs at the outer terminal call.
        while isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
            if call.func.attr == "query":
                owner = call.func.value
                return "Session" in self.binding(owner) or (
                    isinstance(owner, ast.Name) and owner.id in {"db", "session"}
                )
            if call.func.attr not in QUERY_STEPS:
                break
            call = call.func.value
        return False

    def visit_Call(self, node):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in CANDIDATES:
            binding = self.binding(func.value)
            method = func.attr
            session = "Session" in binding or (
                isinstance(func.value, ast.Name) and func.value.id in {"db", "session"}
            )
            if (
                method in METHODS
                or (session and method in SESSION_METHODS)
                or (method in QUERY_TERMINALS and self.legacy_query(func.value))
            ):
                mode = "unknown"
                if binding.startswith(
                    ("sqlalchemy.", "psycopg.", "sqlite3.", "aiosqlite.", "sqlmodel.")
                ):
                    mode = (
                        "async"
                        if "Async" in binding or binding.startswith("aiosqlite.")
                        else "sync"
                    )
                key = f"{self.path}\0{self.sha}\0{span(node)}"
                self.sites.append(
                    Site(
                        id=digest(key.encode()),
                        path=self.path,
                        source_hash=self.sha,
                        span=span(node),
                        await_span=self.awaits.get(node),
                        function=".".join(self.function) or "<module>",
                        coroutine=self.coroutine,
                        binding=binding or "unknown",
                        method=method,
                        mode=mode,
                    )
                )
        self.visit(func)
        for argument in node.args:
            self.visit(argument)
        for keyword in node.keywords:
            self.visit(keyword.value)


class _CacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int
    currsize: int


class _SourceCache:
    """Cache immutable site tuples by content. Never retain the raw source bytes."""

    def __init__(self, maxsize=16384, max_sites=65536):
        self.maxsize = maxsize
        self.max_sites = max_sites
        self._lock = Lock()
        self._data = OrderedDict()
        self._hits = self._misses = self._sites = 0

    def reset_after_fork(self):
        # A parent thread might have held the lock while forking.
        self._lock = Lock()
        self.cache_clear()

    def cache_clear(self):
        with self._lock:
            self._data.clear()
            self._hits = self._misses = self._sites = 0

    def cache_info(self):
        with self._lock:
            return _CacheInfo(self._hits, self._misses, self.maxsize, len(self._data))

    def __call__(self, path: str, data: bytes) -> tuple[Site, ...]:
        sha = digest(data)
        key = path, sha
        with self._lock:
            cached = self._data.get(key)
            if cached is not None:
                self._data.move_to_end(key)
                self._hits += 1
                return cached
            self._misses += 1
        tree = ast.parse(data, filename=path)
        # Always parse for diagnostics. Unicode identifiers can normalize to ASCII
        # and encoding declarations can change how even ASCII bytes are decoded.
        if (
            data.isascii()
            and b"coding" not in data
            and not any(word in data for word in CANDIDATE_BYTES)
        ):
            result = ()
        else:
            visitor = Visitor(path, sha)
            visitor.visit(tree)
            result = tuple(sorted(visitor.sites, key=lambda site: site.span))
        if len(result) <= self.max_sites:
            with self._lock:
                # Parsing is outside the lock. Another caller may have won the race.
                if key not in self._data:
                    self._data[key] = result
                    self._sites += len(result)
                    while len(self._data) > self.maxsize or self._sites > self.max_sites:
                        _, removed = self._data.popitem(last=False)
                        self._sites -= len(removed)
        return result


scan_source = _SourceCache()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=scan_source.reset_after_fork)


def scan(root: str | Path = ".") -> Inventory:
    base = Path(root).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("Scan root must be a directory")
    sites, diagnostics = [], []
    count = 0
    pending = [(base, "")]
    while pending:
        directory, prefix = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            diagnostics.append(str(exc))
            continue
        directories = []
        for entry in entries:
            relative = prefix + entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP:
                        directories.append((entry.path, relative + "/"))
                elif (
                    entry.name.endswith(".py")
                    and entry.name != ".py"
                    and entry.is_file(follow_symlinks=False)
                ):
                    count += 1
                    with open(entry.path, "rb") as source:
                        data = source.read()
                    sites.extend(scan_source(relative, data))
            except (OSError, SyntaxError, ValueError, RecursionError) as exc:
                diagnostics.append(f"{relative}: {type(exc).__name__}")
        pending.extend(reversed(directories))
    return Inventory(sites=tuple(sites), diagnostics=tuple(diagnostics), files=count)
