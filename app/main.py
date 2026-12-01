import csv
import io
import os
from contextlib import asynccontextmanager
from datetime import date

from fastapi import Body, Depends, FastAPI, Query, Response
from fastapi.responses import JSONResponse

from . import service as svc
from .db import init_db, write_tx
from .security import Principal, RateLimiter, can_read, can_write, get_conn, is_support

MAX_BULK = 1000


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or os.environ.get("LEDGER_DB", "ledger.db")

    @asynccontextmanager
    async def lifespan(app):
        init_db(path)
        yield

    app = FastAPI(title="Tenant Ledger", lifespan=lifespan)
    app.state.db_path = path
    app.state.limiter = RateLimiter()
    init_db(path)  # also at construction so TestClient without lifespan works

    @app.exception_handler(svc.LedgerError)
    async def ledger_error(_, e: svc.LedgerError):
        body = {"error": {"code": e.code, "message": e.message}}
        if e.errors:
            body["error"]["details"] = e.errors
        return JSONResponse(body, status_code=e.status)

    # ---------- writes ----------

    @app.post("/transactions")
    def create_transaction(response: Response, raw: dict = Body(...), p: Principal = Depends(can_write),
                           conn=Depends(get_conn)):
        entry, errs = svc.validate_row(raw)
        if errs:
            raise svc.LedgerError("validation_error", "invalid transaction", errors=errs)
        with write_tx(conn):
            tx, created = svc.post_entry(conn, p.firm_id, p.key_id, entry)
        response.status_code = 201 if created else 200  # 200 = idempotent replay of an earlier request
        return {"created": created, "transaction": tx}

    @app.post("/transactions/bulk")
    def bulk(payload: dict = Body(...), p: Principal = Depends(can_write), conn=Depends(get_conn)):
        """Row-by-row: bad rows are reported, good rows are kept. The batch commits atomically,
        so a crash never leaves half a file; a retry of the same file is a no-op (external_id)."""
        rows = payload.get("rows")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BULK:
            raise svc.LedgerError("validation_error", f"'rows' must be a list of 1-{MAX_BULK} items")
        results, counts = [], {"created": 0, "duplicate": 0, "rejected": 0}
        with write_tx(conn):
            for i, raw in enumerate(rows):
                entry, errs = svc.validate_row(raw, require_external_id=True)
                if not errs:
                    conn.execute("SAVEPOINT row")
                    try:
                        tx, created = svc.post_entry(conn, p.firm_id, p.key_id, entry)
                        conn.execute("RELEASE row")
                        status = "created" if created else "duplicate"
                        counts[status] += 1
                        results.append({"index": i, "status": status, "id": tx["id"], "flags": tx["flags"]})
                        continue
                    except svc.LedgerError as e:
                        conn.execute("ROLLBACK TO row")
                        conn.execute("RELEASE row")
                        errs = [e.message]
                counts["rejected"] += 1
                results.append({"index": i, "status": "rejected", "errors": errs})
            svc.audit(conn, p.firm_id, p.key_id, "bulk.import", None, None, {"received": len(rows), **counts})
        return {"summary": {"received": len(rows), **counts}, "results": results}

    @app.post("/transfers")
    def transfer(response: Response, raw: dict = Body(...), p: Principal = Depends(can_write),
                 conn=Depends(get_conn)):
        with write_tx(conn):
            legs, created = svc.post_transfer(conn, p.firm_id, p.key_id, raw)
        response.status_code = 201 if created else 200
        return {"created": created, "group_id": legs[0]["group_id"], "legs": legs}

    @app.post("/transactions/{tx_id}/reverse", status_code=201)
    def reverse(tx_id: str, payload: dict = Body(...), p: Principal = Depends(can_write), conn=Depends(get_conn)):
        reason = _reason(payload)
        with write_tx(conn):
            return {"reversals": svc.reverse_transaction(conn, p.firm_id, p.key_id, tx_id, reason)}

    @app.post("/transfers/{group_id}/reverse", status_code=201)
    def reverse_transfer(group_id: str, payload: dict = Body(...), p: Principal = Depends(can_write),
                         conn=Depends(get_conn)):
        reason = _reason(payload)
        with write_tx(conn):
            return {"reversals": svc.reverse_transfer(conn, p.firm_id, p.key_id, group_id, reason)}

    # ---------- reads ----------

    @app.get("/transactions/{tx_id}")
    def get_transaction(tx_id: str, p: Principal = Depends(can_read), conn=Depends(get_conn)):
        tx = svc.get_tx(conn, p.firm_id, tx_id)
        if not tx:  # 404 for other firms' ids too: existence is not leaked
            raise svc.LedgerError("not_found", "transaction not found", 404)
        return tx

    @app.get("/transactions")
    def list_transactions(client_ref: str | None = None, type: str | None = None,
                          date_from: date | None = None, date_to: date | None = None,
                          flagged: bool | None = None, after: int = 0, limit: int = Query(100, ge=1, le=1000),
                          format: str = Query("json", pattern="^(json|csv)$"),
                          p: Principal = Depends(can_read), conn=Depends(get_conn)):
        sql, args = "SELECT * FROM transactions WHERE firm_id=? AND seq>?", [p.firm_id, after]
        for col, val in (("client_ref", client_ref), ("type", type)):
            if val:
                sql += f" AND {col}=?"
                args.append(val)
        if date_from:
            sql += " AND effective_date>=?"
            args.append(date_from.isoformat())
        if date_to:
            sql += " AND effective_date<=?"
            args.append(date_to.isoformat())
        if flagged is not None:
            sql += " AND flags" + ("!=" if flagged else "=") + "'[]'"
        rows = [svc._row_dict(r) for r in conn.execute(sql + " ORDER BY seq LIMIT ?", args + [limit])]
        if format == "csv":
            return _csv(rows)
        return {"items": rows, "next_after": rows[-1]["seq"] if len(rows) == limit else None}

    @app.get("/clients/{client_ref}/balance")
    def balance(client_ref: str, as_of: date | None = None, p: Principal = Depends(can_read),
                conn=Depends(get_conn)):
        return {"client_ref": client_ref, "as_of": as_of.isoformat() if as_of else None,
                "balances": svc.balances(conn, p.firm_id, client_ref, as_of.isoformat() if as_of else None)}

    @app.get("/summary")
    def summary(month: str, client_ref: str | None = None, p: Principal = Depends(can_read),
                conn=Depends(get_conn)):
        return svc.summary(conn, p.firm_id, month, client_ref)

    @app.get("/audit")
    def audit_log(entity_id: str | None = None, client_ref: str | None = None, after: int = 0,
                  limit: int = Query(100, ge=1, le=1000), p: Principal = Depends(can_read), conn=Depends(get_conn)):
        sql, args = "SELECT * FROM audit_log WHERE firm_id=? AND seq>?", [p.firm_id, after]
        for col, val in (("entity_id", entity_id), ("client_ref", client_ref)):
            if val:
                sql += f" AND {col}=?"
                args.append(val)
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY seq LIMIT ?", args + [limit])]
        return {"items": rows, "next_after": rows[-1]["seq"] if len(rows) == limit else None}

    @app.get("/support/clients/{client_ref}")
    def support_lookup(client_ref: str, p: Principal = Depends(is_support), conn=Depends(get_conn)):
        """Minimum needed to help a client: balances and activity dates. No descriptions,
        references, counterparties or individual amounts. Every lookup is audited."""
        with write_tx(conn):
            svc.audit(conn, p.firm_id, p.key_id, "support.lookup", None, client_ref)
        stats = conn.execute("SELECT COUNT(*) n, MAX(effective_date) last FROM transactions WHERE firm_id=? AND client_ref=?",
                             (p.firm_id, client_ref)).fetchone()
        if not stats["n"]:
            raise svc.LedgerError("not_found", "client not found", 404)
        return {"client_ref": client_ref, "balances": svc.balances(conn, p.firm_id, client_ref),
                "transaction_count": stats["n"], "last_activity": stats["last"]}

    return app


def _reason(payload: dict) -> str:
    r = payload.get("reason")
    if not isinstance(r, str) or not 3 <= len(r.strip()) <= 300:
        raise svc.LedgerError("validation_error", "reason (3-300 chars) is required for a correction")
    return r.strip()


def _csv(rows: list[dict]) -> Response:
    cols = ["id", "client_ref", "type", "amount", "currency", "effective_date", "external_id",
            "reverses_id", "group_id", "description", "flags", "created_at"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        # neutralise spreadsheet formula injection in free-text fields
        vals = [", ".join(r[c]) if c == "flags" else r[c] for c in cols]
        vals = ["'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else v for v in vals]
        w.writerow(vals)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=transactions.csv"})
