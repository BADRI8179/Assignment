"""Bootstrap CLI:  python -m app.admin bootstrap "Firm name"  (prints keys once)."""
import os
import secrets
import sys
import uuid
from datetime import datetime, timezone

from .db import connect, init_db
from .security import hash_key


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_firm(conn, name: str) -> str:
    fid = uuid.uuid4().hex
    conn.execute("INSERT INTO firms(id,name,created_at) VALUES(?,?,?)", (fid, name, _now()))
    return fid


def create_key(conn, firm_id: str, role: str, label: str = "") -> str:
    key = "lk_" + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO api_keys(id,firm_id,key_hash,role,label,created_at) VALUES(?,?,?,?,?,?)",
        (uuid.uuid4().hex, firm_id, hash_key(key), role, label, _now()),
    )
    return key


def main(argv):
    if len(argv) < 3 or argv[1] != "bootstrap":
        print(__doc__)
        return 1
    path = os.environ.get("LEDGER_DB", "ledger.db")
    init_db(path)
    conn = connect(path)
    fid = create_firm(conn, argv[2])
    print(f"firm_id={fid}")
    for role in ("write", "read", "support"):
        print(f"{role}_key={create_key(conn, fid, role, role)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
