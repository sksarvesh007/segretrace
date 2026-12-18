"""Opt-in adapters for application-owned DB-API connections and cursors."""

import sqlite3


class _Sync:
    def __init__(self, capture, target, adapter):
        self.capture = capture
        self.target = target
        self.adapter = adapter

    def execute(self, statement, *args, **kwargs):
        with self.capture.observe(self.adapter, statement):
            return self.target.execute(statement, *args, **kwargs)

    def executemany(self, statement, *args, **kwargs):
        with self.capture.observe(self.adapter, statement, many=True):
            return self.target.executemany(statement, *args, **kwargs)


class _Async(_Sync):
    async def execute(self, statement, *args, **kwargs):
        with self.capture.observe(self.adapter, statement, asynchronous=True):
            return await self.target.execute(statement, *args, **kwargs)

    async def executemany(self, statement, *args, **kwargs):
        with self.capture.observe(self.adapter, statement, asynchronous=True, many=True):
            return await self.target.executemany(statement, *args, **kwargs)


def driver(capture, target):
    """Wrap execute/executemany only. The caller owns the original handle and transaction."""
    if isinstance(target, (sqlite3.Connection, sqlite3.Cursor)):
        return _Sync(capture, target, "sqlite3")
    module = type(target).__module__.split(".")[0]
    if module == "aiosqlite":
        return _Async(capture, target, "aiosqlite")
    if module == "psycopg":
        from psycopg import AsyncConnection, AsyncCursor, Connection, Cursor

        if isinstance(target, (AsyncConnection, AsyncCursor)):
            return _Async(capture, target, "psycopg")
        if isinstance(target, (Connection, Cursor)):
            return _Sync(capture, target, "psycopg")
    raise TypeError("Expected a SQLite, aiosqlite or Psycopg 3 connection or cursor")


def django(capture, connection):
    """Install the synchronous Django execution hook on this thread's connection."""
    backend = connection.vendor
    if backend not in {"sqlite", "postgresql", "mysql", "oracle"}:
        backend = "unknown"
    module = getattr(connection.Database, "__name__", "").split(".")[0]
    if module not in {"sqlite3", "psycopg", "psycopg2", "MySQLdb", "oracledb", "cx_Oracle"}:
        module = "unknown"

    def wrapper(execute, sql, params, many, context):
        token = capture.begin("django", backend, module, "sync", sql, many)
        try:
            result = execute(sql, params, many, context)
        except BaseException as exc:
            capture.finish(token, exc)
            raise
        capture.finish(token)
        return result

    return connection.execute_wrapper(wrapper)
