"""Local capture. Only sanitized operation metadata crosses the listener boundary."""

import ast
import asyncio
import itertools
import os
import re
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from time import perf_counter_ns
from types import CodeType
from uuid import uuid4

from greenlet import getcurrent
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.engine import Engine

from ..analysis.scan import scan, span
from ..connectors.drivers import django, driver
from ..models import Execution, Inventory, Summary, digest
from .storage import TraceWriter, encode, exclusive

_ORIGIN = ContextVar("segretrace_origin", default=(None, None))
_OPERATION = re.compile(r"\s*([A-Za-z]+)\b")
_OPERATIONS = {"SELECT", "INSERT", "UPDATE", "DELETE"}
_TOKEN = re.compile(r"\s+|%\(\w+\)s|%s|\?|\$\d+|\d+|[a-zA-Z_]\w*|[=.,()*<>]")
_KEYWORDS = {"SELECT", "WHERE", "FROM", "ORDER", "BY", "ASC", "DESC", "LIMIT", "AND", "AS"}


@contextmanager
def origin(label: str):
    """Mark one request or job with a static, non-sensitive label and a fresh scope ID."""
    if not isinstance(label, str) or len(label) > 256:
        raise ValueError("Expected a static label of up to 256 characters")
    scope = uuid4().hex
    token = _ORIGIN.set((label, scope))
    try:
        yield scope
    finally:
        _ORIGIN.reset(token)


def _shape(statement, enabled):
    if not isinstance(statement, str):
        return "OTHER", None
    word = _OPERATION.match(statement, 0, 128)
    op = word[1].upper() if word else "OTHER"
    if op not in _OPERATIONS:
        return "OTHER", None
    if not enabled or op != "SELECT" or len(statement) > 4096:
        return op, None
    # No raw identifiers, quoted text or comments reach the output.
    offset = 0
    tokens = []
    for match in _TOKEN.finditer(statement):
        if offset != match.start():
            return op, None
        offset = match.end()
        token = match[0]
        if token.isspace():
            continue
        if token.upper() in _KEYWORDS:
            tokens.append(token.upper())
        elif token[0].isalpha() or token[0] == "_":
            tokens.append("<id>")
        elif token in "=.,()*<>":
            tokens.append(token)
        else:
            tokens.append("?")
    return op, " ".join(tokens) if offset == len(statement) else None


def _lane():
    try:
        asyncio.get_running_loop()
        return "loop"
    except RuntimeError:
        return "sync" if threading.current_thread() is threading.main_thread() else "worker"


def _nested_code(code):
    yield code
    for const in code.co_consts:
        if isinstance(const, CodeType):
            yield from _nested_code(const)


@lru_cache(maxsize=4096)
def _canonical(filename):
    if filename.startswith("<"):
        return filename
    return str(Path(filename).resolve())


class Locator:
    def __init__(self, root: Path, inventory: Inventory):
        self.root = root
        self.by_file = {}
        self.hashes = {}
        for site in inventory.sites:
            filename = str(root / site.path)
            self.hashes[filename] = site.source_hash
            spans = self.by_file.setdefault(filename, {})
            for position in (site.span, site.await_span):
                if position:
                    spans[position] = site.id if position not in spans else None
        self.app_file = lru_cache(4096)(self._app_file)
        self.resolve = lru_cache(4096)(self._resolve)
        self.codes = lru_cache(64)(self._codes)
        self.chains = lru_cache(64)(self._chains)

    def _app_file(self, filename):
        if filename not in self.by_file:
            filename = _canonical(filename)
        return filename if filename in self.by_file else None

    def _codes(self, filename):
        data = Path(filename).read_bytes()
        if digest(data) != self.hashes[filename]:
            return set()
        return set(_nested_code(compile(data, filename, "exec", dont_inherit=True)))

    def _chains(self, filename):
        # CPython can position a CALL on just the method suffix in a multiline
        # chain. Resolve only exact AST-backed suffixes in the verified source.
        data = Path(filename).read_bytes()
        if digest(data) != self.hashes[filename]:
            return {}
        suffixes = {}
        for node in ast.walk(ast.parse(data, filename)):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            method = node.func
            if method.end_lineno <= node.lineno:
                continue
            start = method.end_col_offset - len(method.attr.encode())
            key = method.end_lineno, start, node.end_lineno, node.end_col_offset
            suffixes[key] = self.by_file[filename].get(span(node)) if key not in suffixes else None
        return suffixes

    def _resolve(self, filename, code, offset):
        # CPython monitoring can specialize instructions in the live code object.
        # Reconstruct its original bytecode for comparison on a cache miss.
        if offset < 0 or code.replace() not in self.codes(filename):
            return None
        position = next(itertools.islice(code.co_positions(), offset // 2, None), None)
        if not position:
            return None
        line, end, column, end_column = position
        key = line, column, end, end_column
        if key in self.by_file[filename]:
            return self.by_file[filename][key]
        return self.chains(filename).get(key)

    def current(self):
        if not self.by_file:
            return None
        frame = sys._getframe(1)
        parent = getcurrent().parent
        for _ in range(64):
            if frame is None:
                if parent is None or parent.gr_frame is None:
                    return None
                frame, parent = parent.gr_frame, parent.parent
            code = frame.f_code
            filename = self.app_file(code.co_filename)
            if filename is not None:
                return self.resolve(filename, code, frame.f_lasti)
            frame = frame.f_back
        return None


class Capture:
    driver = driver
    django = django

    def __init__(self, root, inventory, limit, templates, output, queue_size):
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive")
        self.inventory = inventory
        self.locator = Locator(Path(root).resolve(), inventory)
        self.limit = limit if limit is not None or output else 100_000
        self.writer = TraceWriter(output, queue_size) if output else None
        self.recorded = 0
        self.templates = templates
        self._events = []
        self._pending = {}
        self._ids = itertools.count(1)
        self._lock = threading.RLock()
        self._closed = False
        self.key = object()
        self.dropped = 0

    @property
    def events(self):
        if self.writer:
            raise ValueError("Use read_trace(path) to stream a saved capture")
        with self._lock:
            return tuple(self._events)

    def begin(self, adapter, backend, driver, mode, statement, many=False, invocation=None):
        with self._lock:
            if self._closed:
                return None
            if self.limit is not None and self.recorded + len(self._pending) >= self.limit:
                self.dropped += 1
                return None
            token = next(self._ids)
            self._pending[token] = None
        try:
            op, template = _shape(statement, self.templates)
            label, scope_id = _ORIGIN.get()
            record = {
                "invocation": invocation or str(token),
                "site_id": self.locator.current(),
                "origin": label,
                "scope_id": scope_id,
                "adapter": adapter,
                "backend": backend,
                "driver": driver,
                "mode": mode,
                "lane": _lane(),
                "operation": op,
                "many": many,
                "template": template,
                "fingerprint": digest(("v1:" + template).encode()) if template else None,
            }
            with self._lock:
                if self._closed:
                    return None
                self._pending[token] = perf_counter_ns(), record
            return token
        except Exception:  # noqa: BLE001
            # A tracing failure must never replace the application's DB result.
            with self._lock:
                if token in self._pending:
                    del self._pending[token]
                    self.dropped += 1
            return None

    def finish(self, token, error=None, *, incomplete=False):
        if token is None:
            return
        ended = perf_counter_ns()
        with self._lock:
            pending = self._pending.pop(token, None)
            if pending is None:
                return
            started, record = pending
            outcome = "ok" if error is None else "error"
            if isinstance(error, asyncio.CancelledError):
                outcome = "cancelled"
            if incomplete:
                outcome = "incomplete"
            try:
                record["duration_ns"] = ended - started
                record["outcome"] = outcome
                item = Execution.model_validate(record)
                if self.writer is None:
                    self._events.append(item)
                elif not self.writer.offer(item):
                    self.dropped += 1
                    return
                self.recorded += 1
            except ValidationError:
                self.dropped += 1

    @contextmanager
    def observe(self, adapter, statement, *, asynchronous=False, many=False):
        """Explicit instrumentation for calls made directly through a driver."""
        backend = "postgresql" if adapter == "psycopg" else "sqlite"
        token = self.begin(
            adapter, backend, adapter, "async" if asynchronous else "sync", statement, many
        )
        try:
            yield
        except BaseException as exc:
            self.finish(token, exc)
            raise
        else:
            self.finish(token)

    def write(self, path: str | Path):
        if self.writer:
            raise ValueError("Trace is already being written to disk")
        with self._lock:
            if self._pending:
                raise RuntimeError("Cannot save an in-flight capture")
            with exclusive(path) as stream:
                stream.writelines(map(encode, self._events))
                stream.write(encode(Summary(recorded=len(self._events), dropped=self.dropped)))

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for token in tuple(self._pending):
                if self._pending[token] is None:
                    del self._pending[token]
                    self.dropped += 1
                else:
                    self.finish(token, incomplete=True)
            if self.writer:
                self.writer.close(Summary(recorded=self.recorded, dropped=self.dropped))


# Share one listener set. SQLAlchemy forbids altering listeners during their dispatch.
_sessions = ()
_guard = threading.RLock()


def _after_fork():
    # A child has neither the parent's writer thread nor its active worker tasks.
    global _sessions, _guard
    _sessions = ()
    _guard = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _before(conn, cursor, statement, parameters, context, executemany):
    if not _sessions:
        return
    dialect = conn.dialect
    state = context.__dict__.setdefault("_segretrace", {})
    for session in _sessions:
        prior = state.get(session.key, (None, None))[0]
        token = session.begin(
            "sqlalchemy",
            dialect.name,
            dialect.driver,
            "async" if dialect.is_async else "sync",
            statement,
            executemany,
            prior,
        )
        if token is not None:
            state[session.key] = (prior or str(token), token)


def _complete(context, error=None):
    if not _sessions:
        return
    state = getattr(context, "_segretrace", {})
    for session in _sessions:
        # SQLAlchemy may reuse the same context on subsequent pages.
        pending = state.get(session.key)
        if pending:
            session.finish(pending[1], error)


def _after(conn, cursor, statement, parameters, context, executemany):
    _complete(context)


def _error(exception_context):
    _complete(exception_context.execution_context, exception_context.original_exception)


_LISTENERS = (
    ("before_cursor_execute", _before),
    ("after_cursor_execute", _after),
    ("handle_error", _error),
)


@contextmanager
def capture(root: str | Path = ".", *, limit=None, templates=False, output=None, queue_size=4096):
    """Observe SQLAlchemy engines process-wide for the lifetime of this context."""
    global _sessions
    pid = os.getpid()
    session = Capture(root, scan(root), limit, templates, output, queue_size)
    with _guard:
        for name, listener in _LISTENERS:
            if not event.contains(Engine, name, listener):
                event.listen(Engine, name, listener)
        _sessions += (session,)
    body_error = None
    try:
        yield session
    except BaseException as error:
        body_error = error
        raise
    finally:
        with _guard:
            _sessions = tuple(current for current in _sessions if current is not session)
        if os.getpid() == pid:
            try:
                session.close()
            except Exception as close_error:
                if body_error is None:
                    raise
                body_error.add_note(
                    f"Segretrace could not finish the trace ({type(close_error).__name__})"
                )
