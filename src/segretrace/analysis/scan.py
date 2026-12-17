"""Static discovery never imports application code."""

import ast
import os
from functools import lru_cache
from pathlib import Path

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
        if isinstance(func, ast.Attribute):
            binding = self.binding(func.value)
            method = func.attr
            session = "Session" in binding or (
                isinstance(func.value, ast.Name) and func.value.id in {"db", "session"}
            )
            if (
                method in METHODS
                or (session and method in {"get", "query", "delete", "merge"})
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
        self.generic_visit(node)


@lru_cache(maxsize=256)
def scan_source(path: str, data: bytes) -> tuple[Site, ...]:
    visitor = Visitor(path, digest(data))
    visitor.visit(ast.parse(data, filename=path))
    return tuple(sorted(visitor.sites, key=lambda site: site.span))


def scan(root: str | Path = ".") -> Inventory:
    base = Path(root).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("Scan root must be a directory")
    sites, diagnostics = [], []
    count = 0
    for directory, dirs, files in os.walk(
        base, onerror=lambda error: diagnostics.append(str(error))
    ):
        dirs[:] = sorted(set(dirs) - SKIP)
        for filename in sorted(files):
            path = Path(directory) / filename
            if path.suffix != ".py" or path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(base).as_posix()
            count += 1
            try:
                sites.extend(scan_source(relative, path.read_bytes()))
            except (OSError, SyntaxError, ValueError, RecursionError) as exc:
                diagnostics.append(f"{relative}: {type(exc).__name__}")
    return Inventory(sites=tuple(sites), diagnostics=tuple(diagnostics), files=count)
