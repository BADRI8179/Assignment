import sqlite3

import pytest

from app.db import connect


def test_firms_cannot_see_or_touch_each_others_data(env):
    a, b = env
    tx = a.tx(external_id="shared-ref").json()["transaction"]
    assert a.tx(client_ref="c2", external_id="a-only").status_code == 201

    assert b.get(f"/transactions/{tx['id']}").status_code == 404
    assert b.post(f"/transactions/{tx['id']}/reverse", {"reason": "attack"}).status_code == 404
    assert b.get("/transactions").json()["items"] == []
    assert b.get("/clients/c1/balance").json()["balances"] == {}
    assert b.get("/audit").json()["items"] == []
    assert b.get("/summary", month="2026-01").json()["currencies"] == {}
    assert b.get("/support/clients/c1", role="support").status_code == 404
    # nothing of A's changed
    assert a.get("/clients/c1/balance").json()["balances"]["USD"]["balance"] == "100.00"

    # the same external_id and client_ref in firm B are independent, not a collision
    assert b.tx(external_id="shared-ref", amount="5.00").status_code == 201
    assert b.get("/clients/c1/balance").json()["balances"]["USD"]["balance"] == "5.00"


def test_transfer_group_cannot_be_reversed_cross_tenant(env):
    a, b = env
    a.tx()
    g = a.post("/transfers", {"from_client_ref": "c1", "to_client_ref": "c2", "amount": "10", "currency": "USD",
                              "effective_date": "2026-01-16", "external_id": "t1"}).json()["group_id"]
    assert b.post(f"/transfers/{g}/reverse", {"reason": "attack"}).status_code == 404


def test_auth_required_and_revoked_key_rejected(env):
    a, _ = env
    assert a.client.get("/transactions").status_code == 401
    assert a.client.get("/transactions", headers={"X-API-Key": "nope"}).status_code == 401
    conn = connect(a.db_path)
    conn.execute("UPDATE api_keys SET revoked=1")
    assert a.get("/transactions").status_code == 401


def test_read_key_is_read_only(env):
    a, _ = env
    body = {"client_ref": "c1", "type": "deposit", "amount": "1", "currency": "USD", "effective_date": "2026-01-15"}
    assert a.post("/transactions", body, role="read").status_code == 403
    assert a.post("/transactions/bulk", {"rows": [body]}, role="read").status_code == 403
    assert a.get("/transactions", role="read").status_code == 200


def test_support_sees_minimum_and_is_audited(env):
    a, _ = env
    a.tx(description="secret note", external_id="ext-secret")
    assert a.get("/transactions", role="support").status_code == 403
    assert a.get("/audit", role="support").status_code == 403
    assert a.post("/transactions", {}, role="support").status_code == 403
    r = a.get("/support/clients/c1", role="support")
    assert r.status_code == 200
    text = r.text
    assert "secret note" not in text and "ext-secret" not in text
    assert r.json()["balances"]["USD"]["balance"] == "100.00"
    assert a.get("/support/clients/c1", role="write").status_code == 403
    actions = [x["action"] for x in a.get("/audit").json()["items"]]
    assert "support.lookup" in actions


def test_rate_limit_is_per_firm(env, monkeypatch):
    a, b = env
    monkeypatch.setenv("LEDGER_RATE_LIMIT_PER_MIN", "3")
    codes = [a.get("/transactions").status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert b.get("/transactions").status_code == 200  # other firm unaffected


@pytest.mark.parametrize("sql", ["UPDATE transactions SET amount_minor=1", "DELETE FROM transactions",
                                 "UPDATE audit_log SET action='x'", "DELETE FROM audit_log"])
def test_history_is_append_only_at_the_database_level(env, sql):
    a, _ = env
    a.tx()
    conn = connect(a.db_path)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute(sql)
