"""SQLite schema and connection helpers.

Money rows live in an append-only table: triggers reject UPDATE and DELETE, so
history cannot be rewritten even by buggy application code. Corrections are
new rows that point at the row they reverse.
"""
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS api_keys(
  id TEXT PRIMARY KEY,
  firm_id TEXT NOT NULL REFERENCES firms(id),
  key_hash TEXT NOT NULL UNIQUE,              -- sha256 of the key; plaintext never stored
  role TEXT NOT NULL CHECK(role IN ('read','write','support')),
  label TEXT, revoked INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS transactions(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,      -- stable pagination cursor
  id TEXT NOT NULL UNIQUE,
  firm_id TEXT NOT NULL REFERENCES firms(id),
  client_ref TEXT NOT NULL,
  type TEXT NOT NULL CHECK(type IN ('deposit','withdrawal','fee','transfer_in','transfer_out','reversal')),
  category TEXT NOT NULL CHECK(category IN ('inflow','outflow','fee')),
  direction INTEGER NOT NULL CHECK(direction IN (1,-1)),
  amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),   -- integer minor units, never floats
  currency TEXT NOT NULL,
  effective_date TEXT NOT NULL,               -- ISO date the money moved
  external_id TEXT,                           -- caller's reference, the idempotency key per firm
  reverses_id TEXT,
  group_id TEXT,                              -- ties the two legs of a transfer together
  description TEXT,
  flags TEXT NOT NULL DEFAULT '[]',
  created_by TEXT NOT NULL,                   -- api key id
  created_at TEXT NOT NULL);

CREATE UNIQUE INDEX IF NOT EXISTS ux_tx_external ON transactions(firm_id, external_id) WHERE external_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_tx_reverses ON transactions(reverses_id) WHERE reverses_id IS NOT NULL;
-- covering index: balances and summaries are answered from the index alone
CREATE INDEX IF NOT EXISTS ix_tx_client ON transactions(firm_id, client_ref, currency, effective_date, category, direction, amount_minor);
CREATE INDEX IF NOT EXISTS ix_tx_firm_date ON transactions(firm_id, effective_date, currency, category, direction, amount_minor);
CREATE INDEX IF NOT EXISTS ix_tx_group ON transactions(group_id) WHERE group_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS audit_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  firm_id TEXT NOT NULL,
  actor TEXT NOT NULL,                        -- api key id
  action TEXT NOT NULL,
  entity_id TEXT,
  client_ref TEXT,
  detail TEXT NOT NULL DEFAULT '{}',
  at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_audit_firm ON audit_log(firm_id, seq);

CREATE TRIGGER IF NOT EXISTS tx_no_update BEFORE UPDATE ON transactions
  BEGIN SELECT RAISE(ABORT, 'transactions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS tx_no_delete BEFORE DELETE ON transactions
  BEGIN SELECT RAISE(ABORT, 'transactions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log
  BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""


def connect(path: str) -> sqlite3.Connection:
    # isolation_level=None: we issue BEGIN ourselves so we control lock mode.
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """BEGIN IMMEDIATE takes the write lock up front, so check-then-insert
    sequences (balance checks, idempotency lookups) cannot interleave."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
