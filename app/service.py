"""Ledger business logic. Every function takes a connection that is already
inside a write transaction (see db.write_tx) and a firm_id taken from the
authenticated key. Every SQL statement filters on firm_id."""
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .money import CURRENCIES, format_amount, parse_amount

REF_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
INPUT_TYPES = {"deposit": ("inflow", 1), "withdrawal": ("outflow", -1), "fee": ("fee", -1)}
LARGE_MAJOR = 100_000  # flag (not block) amounts at or above this many major units
BACKDATED_DAYS = 90


class LedgerError(Exception):
    def __init__(self, code: str, message: str, status: int = 422, errors: list | None = None):
        self.code, self.message, self.status, self.errors = code, message, status, errors or []


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def today() -> date:
    return datetime.now(timezone.utc).date()


@dataclass
class Entry:
    client_ref: str
    type: str
    amount_minor: int
    currency: str
    effective_date: str
    external_id: str | None = None
    description: str | None = None


# ---------- validation (collects every problem in a row, not just the first) ----------

def _common(raw: dict, errs: list):
    cur = raw.get("currency")
    cur = cur.upper().strip() if isinstance(cur, str) else None
    if cur not in CURRENCIES:
        errs.append("currency is missing or unsupported")
        cur = None
    amount = None
    if cur:
        try:
            amount = parse_amount(raw.get("amount"), cur)
        except ValueError as e:
            errs.append(str(e))
    elif raw.get("amount") is None:
        errs.append("amount is required")
    d = raw.get("effective_date")
    eff = None
    if not isinstance(d, str):
        errs.append("effective_date is required (YYYY-MM-DD)")
    else:
        try:
            eff_d = date.fromisoformat(d)
            if eff_d > today():
                errs.append("effective_date cannot be in the future")
            else:
                eff = eff_d.isoformat()
        except ValueError:
            errs.append("effective_date must be YYYY-MM-DD")
    ext = raw.get("external_id")
    if ext is not None and (not isinstance(ext, str) or not 1 <= len(ext) <= 128):
        errs.append("external_id must be a string of 1-128 chars")
    desc = raw.get("description")
    if desc is not None and (not isinstance(desc, str) or len(desc) > 500):
        errs.append("description must be a string of at most 500 chars")
    return cur, amount, eff, ext, desc


def _ref(raw: dict, key: str, errs: list):
    v = raw.get(key)
    if not isinstance(v, str) or not REF_RE.fullmatch(v):
        errs.append(f"{key} is required (1-64 chars of A-Z a-z 0-9 _ -)")
        return None
    return v


def validate_row(raw, *, require_external_id: bool = False) -> tuple[Entry | None, list[str]]:
    if not isinstance(raw, dict):
        return None, ["row must be an object"]
    errs: list[str] = []
    ref = _ref(raw, "client_ref", errs)
    typ = raw.get("type")
    if typ not in INPUT_TYPES:
        errs.append(f"type must be one of {sorted(INPUT_TYPES)}")
    cur, amount, eff, ext, desc = _common(raw, errs)
    if require_external_id and not ext:
        errs.append("external_id is required for bulk rows (it makes re-sends safe)")
    if errs:
        return None, errs
    return Entry(ref, typ, amount, cur, eff, ext, desc), []


# ---------- reads ----------

def _row_dict(r) -> dict:
    d = dict(r)
    d["amount"] = format_amount(d["amount_minor"], d["currency"])
    d["flags"] = json.loads(d["flags"])
    d.pop("firm_id", None)
    return d


def get_tx(conn, firm_id: str, tx_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND id=?", (firm_id, tx_id)).fetchone()
    return _row_dict(r) if r else None


def balances(conn, firm_id: str, client_ref: str, as_of: str | None = None) -> dict:
    sql = ("SELECT currency, SUM(direction*amount_minor) AS bal FROM transactions "
           "WHERE firm_id=? AND client_ref=?")
    args = [firm_id, client_ref]
    if as_of:
        sql += " AND effective_date<=?"
        args.append(as_of)
    rows = conn.execute(sql + " GROUP BY currency ORDER BY currency", args).fetchall()
    return {r["currency"]: {"balance_minor": r["bal"], "balance": format_amount(r["bal"], r["currency"])} for r in rows}


def _balance_minor(conn, firm_id, client_ref, currency) -> int:
    r = conn.execute(
        "SELECT COALESCE(SUM(direction*amount_minor),0) b FROM transactions WHERE firm_id=? AND client_ref=? AND currency=?",
        (firm_id, client_ref, currency)).fetchone()
    return r["b"]


# ---------- writes ----------

def audit(conn, firm_id, actor, action, entity_id=None, client_ref=None, detail=None):
    conn.execute(
        "INSERT INTO audit_log(firm_id,actor,action,entity_id,client_ref,detail,at) VALUES(?,?,?,?,?,?,?)",
        (firm_id, actor, action, entity_id, client_ref, json.dumps(detail or {}, sort_keys=True), now_iso()))


def _insert(conn, firm_id, actor, *, client_ref, type_, category, direction, amount_minor, currency,
            effective_date, external_id=None, reverses_id=None, group_id=None, description=None, flags=()):
    tx_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO transactions(id,firm_id,client_ref,type,category,direction,amount_minor,currency,"
        "effective_date,external_id,reverses_id,group_id,description,flags,created_by,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tx_id, firm_id, client_ref, type_, category, direction, amount_minor, currency, effective_date,
         external_id, reverses_id, group_id, description, json.dumps(list(flags)), actor, now_iso()))
    return tx_id


def _flags(conn, firm_id, client_ref, type_, amount_minor, currency, effective_date, external_id) -> list[str]:
    flags = []
    if amount_minor >= LARGE_MAJOR * 10 ** CURRENCIES[currency]:
        flags.append("large_amount")
    if date.fromisoformat(effective_date) < today() - timedelta(days=BACKDATED_DAYS):
        flags.append("backdated")
    # Same client/type/amount/currency/date under a *different* reference (or none): likely a double entry.
    dup = conn.execute(
        "SELECT 1 FROM transactions WHERE firm_id=? AND client_ref=? AND currency=? AND effective_date=? "
        "AND type=? AND amount_minor=? AND (external_id IS NULL OR external_id IS NOT ?) LIMIT 1",
        (firm_id, client_ref, currency, effective_date, type_, amount_minor, external_id)).fetchone()
    if dup:
        flags.append("possible_duplicate")
    return flags


def _same_payload(row, e: Entry) -> bool:
    return (row["client_ref"], row["type"], row["amount_minor"], row["currency"], row["effective_date"]) == \
           (e.client_ref, e.type, e.amount_minor, e.currency, e.effective_date)


def post_entry(conn, firm_id, actor, e: Entry) -> tuple[dict, bool]:
    """Returns (transaction, created). created=False means an idempotent replay."""
    if e.external_id:
        ex = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND external_id=?",
                          (firm_id, e.external_id)).fetchone()
        if ex:
            if not _same_payload(ex, e):
                raise LedgerError("idempotency_conflict",
                                  "external_id already used with different details", 409)
            return _row_dict(ex), False
    category, direction = INPUT_TYPES[e.type]
    if direction < 0 and _balance_minor(conn, firm_id, e.client_ref, e.currency) < e.amount_minor:
        raise LedgerError("insufficient_funds", "balance would go negative", 409)
    flags = _flags(conn, firm_id, e.client_ref, e.type, e.amount_minor, e.currency, e.effective_date, e.external_id)
    tx_id = _insert(conn, firm_id, actor, client_ref=e.client_ref, type_=e.type, category=category,
                    direction=direction, amount_minor=e.amount_minor, currency=e.currency,
                    effective_date=e.effective_date, external_id=e.external_id, description=e.description,
                    flags=flags)
    audit(conn, firm_id, actor, "transaction.create", tx_id, e.client_ref,
          {"type": e.type, "amount_minor": e.amount_minor, "currency": e.currency, "flags": flags})
    return get_tx(conn, firm_id, tx_id), True


def post_transfer(conn, firm_id, actor, raw) -> tuple[list[dict], bool]:
    errs: list[str] = []
    if not isinstance(raw, dict):
        raise LedgerError("validation_error", "invalid transfer", errors=["body must be an object"])
    src = _ref(raw, "from_client_ref", errs)
    dst = _ref(raw, "to_client_ref", errs)
    cur, amount, eff, ext, desc = _common(raw, errs)
    if src and src == dst:
        errs.append("cannot transfer to the same client")
    if not ext:
        errs.append("external_id is required for transfers")
    if errs:
        raise LedgerError("validation_error", "invalid transfer", errors=errs)

    ex = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND external_id=?",
                      (firm_id, ext + "#out")).fetchone()
    if ex:
        legs = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND group_id=? ORDER BY seq",
                            (firm_id, ex["group_id"])).fetchall()
        peer = legs[1]["client_ref"] if len(legs) > 1 else None
        if (ex["client_ref"], peer, ex["amount_minor"], ex["currency"], ex["effective_date"]) != (src, dst, amount, cur, eff):
            raise LedgerError("idempotency_conflict", "external_id already used with different details", 409)
        return [_row_dict(r) for r in legs], False

    if _balance_minor(conn, firm_id, src, cur) < amount:
        raise LedgerError("insufficient_funds", "balance would go negative", 409)
    group = uuid.uuid4().hex
    flags = ["large_amount"] if amount >= LARGE_MAJOR * 10 ** CURRENCIES[cur] else []
    out_id = _insert(conn, firm_id, actor, client_ref=src, type_="transfer_out", category="outflow", direction=-1,
                     amount_minor=amount, currency=cur, effective_date=eff, external_id=ext + "#out",
                     group_id=group, description=desc, flags=flags)
    in_id = _insert(conn, firm_id, actor, client_ref=dst, type_="transfer_in", category="inflow", direction=1,
                    amount_minor=amount, currency=cur, effective_date=eff, external_id=ext + "#in",
                    group_id=group, description=desc, flags=flags)
    audit(conn, firm_id, actor, "transfer.create", group, src,
          {"to": dst, "amount_minor": amount, "currency": cur, "legs": [out_id, in_id]})
    return [get_tx(conn, firm_id, out_id), get_tx(conn, firm_id, in_id)], True


def _reverse_one(conn, firm_id, actor, orig, reason, group_id=None) -> str:
    if conn.execute("SELECT 1 FROM transactions WHERE reverses_id=?", (orig["id"],)).fetchone():
        raise LedgerError("already_reversed", "transaction was already reversed", 409)
    flags = []
    # A reversal is always allowed (corrections must be possible) but we surface a resulting overdraft.
    if orig["direction"] == 1 and _balance_minor(conn, firm_id, orig["client_ref"], orig["currency"]) < orig["amount_minor"]:
        flags.append("negative_balance")
    # Reversals post on today's date: closed periods are not silently restated.
    return _insert(conn, firm_id, actor, client_ref=orig["client_ref"], type_="reversal", category=orig["category"],
                   direction=-orig["direction"], amount_minor=orig["amount_minor"], currency=orig["currency"],
                   effective_date=today().isoformat(), reverses_id=orig["id"], group_id=group_id,
                   description=f"reversal: {reason}", flags=flags)


def reverse_transaction(conn, firm_id, actor, tx_id, reason) -> list[dict]:
    orig = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND id=?", (firm_id, tx_id)).fetchone()
    if not orig:
        raise LedgerError("not_found", "transaction not found", 404)
    if orig["type"] == "reversal":
        raise LedgerError("not_reversible", "a reversal cannot be reversed; post a new entry instead", 409)
    if orig["group_id"]:
        raise LedgerError("not_reversible", "transfer legs must be reversed together via /transfers/{group_id}/reverse", 409)
    new_id = _reverse_one(conn, firm_id, actor, orig, reason)
    audit(conn, firm_id, actor, "transaction.reverse", new_id, orig["client_ref"], {"reverses": tx_id, "reason": reason})
    return [get_tx(conn, firm_id, new_id)]


def reverse_transfer(conn, firm_id, actor, group_id, reason) -> list[dict]:
    legs = conn.execute("SELECT * FROM transactions WHERE firm_id=? AND group_id=? AND type IN ('transfer_in','transfer_out') ORDER BY seq",
                        (firm_id, group_id)).fetchall()
    if not legs:
        raise LedgerError("not_found", "transfer not found", 404)
    rev_group = uuid.uuid4().hex
    # if the recipient already spent the money the reversal is still posted, flagged negative_balance
    ids = [_reverse_one(conn, firm_id, actor, leg, reason, rev_group) for leg in legs]
    audit(conn, firm_id, actor, "transfer.reverse", group_id, None, {"reversals": ids, "reason": reason})
    return [get_tx(conn, firm_id, i) for i in ids]


# ---------- reporting ----------

def summary(conn, firm_id: str, month: str, client_ref: str | None = None) -> dict:
    try:
        start = date.fromisoformat(month + "-01")
    except ValueError:
        raise LedgerError("validation_error", "month must be YYYY-MM")
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    where, args = "firm_id=?", [firm_id]
    if client_ref:
        where += " AND client_ref=?"
        args.append(client_ref)
    out: dict = {}

    def slot(c):
        return out.setdefault(c, {"inflows_minor": 0, "outflows_minor": 0, "fees_minor": 0,
                                  "opening_minor": 0, "closing_minor": 0})

    for r in conn.execute(f"SELECT currency, category, SUM(direction*amount_minor) s FROM transactions "
                          f"WHERE {where} AND effective_date BETWEEN ? AND ? GROUP BY currency, category",
                          args + [start.isoformat(), end.isoformat()]):
        s = slot(r["currency"])
        if r["category"] == "inflow":
            s["inflows_minor"] = r["s"]
        elif r["category"] == "outflow":
            s["outflows_minor"] = -r["s"]
        else:
            s["fees_minor"] = -r["s"]
    for r in conn.execute(f"SELECT currency, SUM(direction*amount_minor) s FROM transactions WHERE {where} "
                          f"AND effective_date<? GROUP BY currency", args + [start.isoformat()]):
        slot(r["currency"])["opening_minor"] = r["s"]
    for cur, s in out.items():
        s["net_change_minor"] = s["inflows_minor"] - s["outflows_minor"] - s["fees_minor"]
        s["closing_minor"] = s["opening_minor"] + s["net_change_minor"]
        for k in [k for k in s if k.endswith("_minor")]:
            s[k[:-6]] = format_amount(s[k], cur)
    return {"month": month, "client_ref": client_ref, "currencies": dict(sorted(out.items()))}
