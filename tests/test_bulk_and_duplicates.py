def row(i, **kw):
    r = {"external_id": f"ext-{i}", "client_ref": "c1", "type": "deposit", "amount": "10.00",
         "currency": "USD", "effective_date": "2026-01-15"}
    r.update(kw)
    return r


def test_bulk_partial_success_and_safe_resend(env):
    a, _ = env
    rows = [row(1), row(2, amount="-1"), row(3, currency="ZZZ"), row(4, effective_date="2999-01-01"),
            {"external_id": "x", "client_ref": "c1"}, row(6), "not an object"]
    body = a.post("/transactions/bulk", {"rows": rows}).json()
    assert body["summary"] == {"received": 7, "created": 2, "duplicate": 0, "rejected": 5}
    assert [r["status"] for r in body["results"]][:3] == ["created", "rejected", "rejected"]
    assert a.get("/clients/c1/balance").json()["balances"]["USD"]["balance"] == "20.00"

    # the custodian re-sends the exact same file after a failure: nothing is double counted
    again = a.post("/transactions/bulk", {"rows": rows}).json()["summary"]
    assert (again["created"], again["duplicate"], again["rejected"]) == (0, 2, 5)
    assert a.get("/clients/c1/balance").json()["balances"]["USD"]["balance"] == "20.00"


def test_bulk_requires_external_id_and_limits_size(env):
    a, _ = env
    r = row(1)
    del r["external_id"]
    out = a.post("/transactions/bulk", {"rows": [r]}).json()
    assert out["results"][0]["status"] == "rejected"
    assert a.post("/transactions/bulk", {"rows": []}).status_code == 422
    assert a.post("/transactions/bulk", {"rows": [row(i) for i in range(1001)]}).status_code == 422


def test_bulk_row_hitting_insufficient_funds_does_not_poison_the_batch(env):
    a, _ = env
    rows = [row(1), row(2, type="withdrawal", amount="50.00"), row(3)]
    s = a.post("/transactions/bulk", {"rows": rows}).json()
    assert [r["status"] for r in s["results"]] == ["created", "rejected", "created"]


def test_idempotent_replay_and_conflict(env):
    a, _ = env
    first = a.tx(external_id="e1")
    assert first.status_code == 201
    replay = a.tx(external_id="e1")
    assert replay.status_code == 200 and replay.json()["created"] is False
    assert replay.json()["transaction"]["id"] == first.json()["transaction"]["id"]
    assert a.tx(external_id="e1", amount="999.00").status_code == 409
    assert len(a.get("/transactions").json()["items"]) == 1


def test_possible_duplicate_flagged_not_blocked(env):
    a, _ = env
    first = a.tx(external_id="e1")
    assert "possible_duplicate" not in first.json()["transaction"]["flags"]
    r = a.tx(external_id="e2")  # same client/amount/date, different reference
    assert r.status_code == 201 and "possible_duplicate" in r.json()["transaction"]["flags"]


def test_large_and_backdated_flags(env):
    a, _ = env
    r = a.tx(amount="250000.00", effective_date="2020-01-01")
    assert set(r.json()["transaction"]["flags"]) == {"large_amount", "backdated"}


def test_withdrawal_cannot_overdraw(env):
    a, _ = env
    a.tx(amount="50.00")
    r = a.tx(type="withdrawal", amount="50.01")
    assert r.status_code == 409 and r.json()["error"]["code"] == "insufficient_funds"
    assert a.tx(type="fee", amount="50.00").status_code == 201
