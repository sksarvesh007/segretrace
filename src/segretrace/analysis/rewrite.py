"""One deliberately narrow ownership and query grammar for Core reads."""

import ast
import unicodedata
from dataclasses import dataclass

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

from ..models import Span
from .scan import imported, span


@dataclass(frozen=True)
class Recipe:
    create: Span
    connect: Span
    execute: Span
    dispose: Span


def _method(call, receiver, method, count=0):
    return (
        isinstance(call, ast.Call)
        and not call.keywords
        and len(call.args) == count
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == method
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == receiver
    )


def _assignment(node):
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Call)
    ):
        return node.targets[0].id, node.value
    return None, None


def _symbols(module):
    """Trust only unique, unconditional module imports and assignments."""
    symbols = {}
    invalid = set()
    for node in ast.walk(module):
        if isinstance(node, ast.ImportFrom) and any(item.name == "*" for item in node.names):
            return {}
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.ExceptHandler,
                ast.MatchAs,
                ast.MatchStar,
            ),
        ):
            invalid.add(node.name)
        if isinstance(node, ast.MatchMapping):
            invalid.add(node.rest)
        if isinstance(node, ast.NamedExpr):
            invalid.add(node.target.id)
        if isinstance(node, ast.Global):
            invalid.update(node.names)
    for statement in module.body:
        bindings = {}
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            bindings = dict(imported(statement))
        elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        else:
            name, call = _assignment(statement)
            for sub in ast.walk(statement):
                if (
                    isinstance(sub, ast.Name)
                    and isinstance(sub.ctx, (ast.Store, ast.Del))
                    and (not name or sub is not statement.targets[0])
                ):
                    invalid.add(sub.id)
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    invalid.update(dict(imported(sub)))
            if name:
                bindings[name] = call
        invalid.update(symbols.keys() & bindings.keys())
        symbols.update(bindings)
    return {name: value for name, value in symbols.items() if name not in invalid}


def _is_read(query, symbols):
    def known(node, name):
        return isinstance(node, ast.Name) and symbols.get(node.id) == f"sqlalchemy.{name}"

    order = None
    if (
        isinstance(query, ast.Call)
        and isinstance(query.func, ast.Attribute)
        and query.func.attr == "order_by"
        and len(query.args) == 1
        and not query.keywords
    ):
        order, query = query.args[0], query.func.value
    if not (
        isinstance(query, ast.Call)
        and known(query.func, "select")
        and len(query.args) == 1
        and isinstance(query.args[0], ast.Name)
        and not query.keywords
    ):
        return False
    name = query.args[0].id
    table = symbols.get(name)
    if not (
        isinstance(table, ast.Call)
        and known(table.func, "Table")
        and not table.keywords
        and len(table.args) >= 3
        and isinstance(table.args[0], ast.Constant)
        and isinstance(table.args[0].value, str)
    ):
        return False
    metadata = table.args[1]
    if isinstance(metadata, ast.Name):
        metadata = symbols.get(metadata.id)
    if not (
        isinstance(metadata, ast.Call)
        and known(metadata.func, "MetaData")
        and not metadata.args
        and not metadata.keywords
    ):
        return False
    columns = set()
    for column in table.args[2:]:
        if not (
            isinstance(column, ast.Call)
            and known(column.func, "Column")
            and len(column.args) == 2
            and isinstance(column.args[0], ast.Constant)
            and isinstance(column.args[0].value, str)
            and any(known(column.args[1], t) for t in ("Integer", "String", "Boolean", "Text"))
            and all(
                k.arg in {"primary_key", "nullable"}
                and isinstance(k.value, ast.Constant)
                and isinstance(k.value.value, bool)
                for k in column.keywords
            )
        ):
            return False
        columns.add(column.args[0].value)
    if order is None:
        return True
    return (
        isinstance(order, ast.Attribute)
        and order.attr in columns
        and isinstance(order.value, ast.Attribute)
        and order.value.attr == "c"
        and isinstance(order.value.value, ast.Name)
        and order.value.value.id == name
    )


def _recipe(function, symbols):
    body = function.body
    if ast.get_docstring(function) is not None:
        body = body[1:]
    if function.decorator_list or len(body) != 2 or not isinstance(body[1], ast.Try):
        return None
    args = function.args
    params = {arg.arg for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    if args.vararg or args.kwarg:
        return None
    engine, create = _assignment(body[0])
    block = body[1]
    if (
        not engine
        or not isinstance(create.func, ast.Name)
        or symbols.get(create.func.id) != "sqlalchemy.create_engine"
        or len(create.args) != 1
        or create.keywords
        or not isinstance(create.args[0], ast.Name)
        or create.args[0].id not in params
        or block.handlers
        or block.orelse
        or len(block.body) != 1
        or len(block.finalbody) != 1
    ):
        return None
    final = block.finalbody[0]
    if not isinstance(final, ast.Expr) or not _method(final.value, engine, "dispose"):
        return None
    scope = block.body[0]
    if not isinstance(scope, ast.With) or len(scope.items) != 1 or len(scope.body) != 2:
        return None
    item = scope.items[0]
    if not (
        _method(item.context_expr, engine, "connect") and isinstance(item.optional_vars, ast.Name)
    ):
        return None
    connection = item.optional_vars.id
    result, execute = _assignment(scope.body[0])
    local = {engine, connection, result}
    if (
        not result
        or len(local) != 3
        or local & params
        or (local | params) & symbols.keys()
        or not _method(execute, connection, "execute", 1)
        or not _is_read(execute.args[0], symbols)
    ):
        return None
    returned = scope.body[1]
    if not (isinstance(returned, ast.Return) and _method(returned.value, result, "all")):
        return None
    return Recipe(span(create), span(scope), span(execute), span(final.value))


def recipes(data):
    module = ast.parse(data)
    symbols = _symbols(module)
    return {
        recipe.execute: recipe
        for function in module.body
        if isinstance(function, ast.AsyncFunctionDef) and (recipe := _recipe(function, symbols))
    }


class _Convert(cst.CSTTransformer):
    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, selected, source):
        self.create = {r.create for r in selected}
        self.scopes = {r.connect for r in selected}
        self.awaits = {p for r in selected for p in (r.execute, r.dispose)}
        self.lines = source.splitlines()
        self.alias = "_segretrace_async_engine"
        normalized = unicodedata.normalize("NFKC", source)
        while self.alias in normalized:
            self.alias += "_"
        self.count = 0

    def position(self, node):
        pos = self.get_metadata(PositionProvider, node)

        def column(point):
            return len(self.lines[point.line - 1][: point.column].encode())

        return pos.start.line, column(pos.start), pos.end.line, column(pos.end)

    def leave_Call(self, original_node, updated_node):
        position = self.position(original_node)
        if position in self.create:
            self.count += 1
            return updated_node.with_changes(func=updated_node.func.with_changes(value=self.alias))
        if position in self.awaits:
            self.count += 1
            return cst.Await(updated_node)
        return updated_node

    def leave_With(self, original_node, updated_node):
        if self.position(original_node) in self.scopes:
            self.count += 1
            return updated_node.with_changes(asynchronous=cst.Asynchronous())
        return updated_node

    def leave_SimpleStatementLine(self, original_node, updated_node):
        for statement in original_node.body:
            if isinstance(statement, cst.Assign) and self.position(statement.value) in self.create:
                if len(original_node.body) != 1:
                    raise ValueError("Shared assignment line")
                self.count += 1
                local_import = cst.parse_statement(
                    f"from sqlalchemy.ext.asyncio import create_async_engine as {self.alias}\n"
                )
                return cst.FlattenSentinel([local_import, updated_node])
        return updated_node


def render(data: bytes, selected: list[Recipe]) -> bytes:
    try:
        module = cst.parse_module(data)
    except cst.ParserSyntaxError as exc:
        raise ValueError("Unsupported syntax") from exc
    converter = _Convert(selected, module.code)
    result = MetadataWrapper(module, unsafe_skip_copy=True).visit(converter).bytes
    if converter.count != 5 * len(selected):
        raise ValueError("Ambiguous source positions")
    compile(result, "<segretrace>", "exec", dont_inherit=True)
    return result
