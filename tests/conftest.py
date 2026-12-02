"""SQLite-backed test fixture for the rain-rig service (Postgres is unavailable in this sandbox).

Production targets PostgreSQL; this fixture translates the small SQL surface the app uses onto
an in-memory SQLite database so the whole HTTP workflow can be exercised end to end.
"""
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
MIGRATIONS = BACKEND / "migrations"


def _translate_sql(sql: str) -> str:
    # SQLite's CLI-style comment parser trips on full-width punctuation; strip line comments.
    sql = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    out = sql
    # PostgreSQL identity columns become SQLite integer primary keys (rowid autoincrement).
    out = re.sub(
        r"id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        out,
    )
    out = out.replace("GENERATED ALWAYS AS IDENTITY", "")
    out = out.replace("timestamptz", "text")
    out = out.replace("double precision", "real")
    out = out.replace("'[]'::jsonb", "'[]'")
    out = out.replace("jsonb", "text")
    out = re.sub(r"\bnow\(\)", "(datetime('now'))", out)
    out = out.replace("FOR UPDATE SKIP LOCKED", "").replace("FOR UPDATE", "")
    out = re.sub(
        r"count\(\*\) FILTER \(WHERE ([^)]+)\)",
        r"sum(CASE WHEN \1 THEN 1 ELSE 0 END)",
        out,
    )
    out = out.replace("LATERAL ", "")
    out = re.sub(r"pg_advisory_xact_lock\(\d+\)", "1", out)
    return out


class FakeJsonb:
    def __init__(self, value):
        self.value = value


def _json_default(obj):
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


class FakeResult:
    JSON_COLUMNS = {"payload", "result", "model", "calibration_ids"}
    DATE_COLUMNS = {"measured_on"}

    def _as_dict(row):
        if isinstance(row, dict):
            return row
        if isinstance(row, sqlite3.Row):
            return dict(row)
        return dict(row)  # last-resort mapping

    def __init__(self, cursor_or_rows):
        if isinstance(cursor_or_rows, sqlite3.Cursor):
            rows = cursor_or_rows.fetchall()
        elif isinstance(cursor_or_rows, (sqlite3.Row, dict)):
            rows = [cursor_or_rows]
        else:
            rows = list(cursor_or_rows)
        self._rows = []
        for row in rows:
            item = FakeResult._as_dict(row)
            for key in FakeResult.JSON_COLUMNS:
                if key in item and isinstance(item[key], str):
                    try:
                        item[key] = json.loads(item[key])
                    except json.JSONDecodeError:
                        pass
            for key in FakeResult.DATE_COLUMNS:
                if key in item and isinstance(item[key], str):
                    item[key] = date.fromisoformat(item[key][:10])
            self._rows.append(item)
        self.rowcount = None

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)

class FakeConn:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=None):
        text = _translate_sql(sql)
        if isinstance(params, dict):
            text = re.sub(r"%\((\w+)\)s", r":\1", text)
            values = {
                key: (json.dumps(value.value, default=_json_default) if isinstance(value, FakeJsonb) else value)
                for key, value in params.items()
            }
        else:
            params = tuple(params or ())
            # SQLite requires LIMIT before OFFSET; swap both the placeholders and values.
            if re.search(r"OFFSET %s LIMIT %s", text):
                text = text.replace("OFFSET %s LIMIT %s", "LIMIT %s OFFSET %s")
                params = (params[1], params[0])
            text = text.replace("%s", "?")
            values = tuple(
                json.dumps(param.value, default=_json_default) if isinstance(param, FakeJsonb) else param
                for param in params
            )
        cursor = self.raw.execute(text, values)
        is_insert = text.lstrip().lower().startswith("insert")
        if is_insert and " returning " in text.lower():
            # This sqlite3 build reports rowcount=0 for any RETURNING insert; the reliable
            # success signal is whether RETURNING produced a row. Re-read via lastrowid so
            # the full row (not just the RETURNING projection) is available to the app.
            returned = cursor.fetchall()
            table = re.search(r"insert into (\w+)", text, re.IGNORECASE).group(1)
            if returned and cursor.lastrowid:
                result = FakeResult(
                    self.raw.execute(f"SELECT * FROM {table} WHERE rowid=?", (cursor.lastrowid,))
                )
                result.rowcount = 1
                return result
            # ON CONFLICT DO NOTHING skipped the insert: no RETURNING row.
            result = FakeResult([])
            result.rowcount = 0
            return result
        result = FakeResult(cursor)
        result.rowcount = cursor.rowcount
        return result

    @contextmanager
    def transaction(self):
        yield

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if exc[0] is None:
            self.raw.commit()
        else:
            self.raw.rollback()
        return False


def _build_schema(raw):
    raw.row_factory = None
    raw.execute("CREATE TABLE schema_migrations (name text PRIMARY KEY, applied_at text)")
    for path in sorted(MIGRATIONS.glob("*.sql")):
        for statement in _translate_sql(path.read_text()).split(";"):
            statement = statement.strip()
            if statement:
                raw.execute(statement)
        raw.execute("INSERT INTO schema_migrations(name) VALUES (?)", (path.name,))
    raw.row_factory = sqlite3.Row


@pytest.fixture()
def client(monkeypatch):
    import sys

    sys.path.insert(0, str(BACKEND))
    monkeypatch.setenv("DATABASE_URL", "sqlite://memory")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("PROJECT_ID", "wangxu-test")
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-0123456789abcdef")
    monkeypatch.setenv("SEED_DEMO", "false")

    raw = sqlite3.connect(":memory:", check_same_thread=False)
    raw.row_factory = sqlite3.Row
    _build_schema(raw)

    from core import db as db_module
    from core import readiness as readiness_module
    from core import jobs as jobs_module
    from domain import calibrations as calibrations_module
    from domain import blind_book as blind_book_module
    from psycopg.types import json as psycopg_json

    @contextmanager
    def fake_transaction():
        yield FakeConn(raw)

    # `from core.db import transaction` bound the name in every importing module;
    # patch every module that references it, plus the source module.
    import sys as _sys

    monkeypatch.setattr(db_module, "transaction", fake_transaction)
    for module in list(_sys.modules.values()):
        if getattr(module, "transaction", None) is fake_transaction:
            continue
        if hasattr(module, "transaction") and getattr(module, "__name__", "").startswith(
            ("core", "domain", "scripts")
        ):
            monkeypatch.setattr(module, "transaction", fake_transaction, raising=False)
    monkeypatch.setattr(readiness_module, "check_api", lambda: None)
    monkeypatch.setattr(readiness_module, "check_worker", lambda: None)
    monkeypatch.setattr(readiness_module, "heartbeat", lambda: None)
    monkeypatch.setattr(jobs_module, "Jsonb", FakeJsonb, raising=False)
    monkeypatch.setattr(calibrations_module, "Jsonb", FakeJsonb, raising=False)
    monkeypatch.setattr(blind_book_module, "Jsonb", FakeJsonb, raising=False)
    monkeypatch.setattr(psycopg_json, "Jsonb", FakeJsonb)

    # Queue worker is run in-process for tests, via the same translation layer.
    from core import queue_worker
    monkeypatch.setattr(queue_worker, "Jsonb", FakeJsonb, raising=False)

    from main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        test_client.raw = raw
        yield test_client
    raw.close()
