from datetime import date


def balance(f, ref="c1", **kw):
    return f.get(f"/clients/{ref}/balance", **kw).json()["balances"].get("USD", {}).get("balance")


def test_reversal_restores_balance_keeps_history_and_audits(env):
    a, _ = env
    tx = a.tx(amount="100.00").json()["transaction"]
    r = a.post(f"/transactions/{tx['id']}/reverse", {"reason": "entered on wrong client"})
    assert r.status_code == 201
    assert balance(a) == "0.00"
    assert len(a.get("/transactions").json()["items"]) == 2  # nothing deleted or edited
    assert a.get(f"/transactions/{tx['id']}").json()["amount"] == "100.00"

    # a second reversal (even concurrently) is refused; a reversal cannot be reversed
    assert a.post(f"/transactions/{tx['id']}/reverse", {"reason": "again"}).status_code == 409
    rev_id = r.json()["reversals"][0]["id"]
    assert a.post(f"/transactions/{rev_id}/reverse", {"reason": "undo undo"}).status_code == 409
    assert a.post(f"/transactions/{tx['id']}/reverse", {}).status_code == 422  # reason required

    audit = a.get("/audit", entity_id=rev_id).json()["items"]
    assert audit[0]["action"] == "transaction.reverse" and "wrong client" in audit[0]["detail"]


def test_balance_as_of_quarter_end_is_stable_after_later_correction(env):
    a, _ = env
    a.tx(amount="100.00", effective_date="2026-02-10")
    d2 = a.tx(amount="40.00", effective_date="2026-05-10", external_id="late").json()["transaction"]
    a.tx(type="withdrawal", amount="30.00", effective_date="2026-02-20", external_id="w")
    assert balance(a, as_of="2026-03-31") == "70.00"
    assert balance(a, as_of="2026-06-30") == "110.00"
    a.post(f"/transactions/{d2['id']}/reverse", {"reason": "bounced"})
    # the reversal is posted today, so the closed Q1/Q2 figures that were reported do not move
    assert balance(a, as_of="2026-06-30") == "110.00"
    assert balance(a) == "70.00"


def test_transfer_is_atomic_and_reversible_as_a_unit(env):
    a, _ = env
    a.tx(amount="100.00")
    body = {"from_client_ref": "c1", "to_client_ref": "c2", "amount": "60.00", "currency": "USD",
            "effective_date": "2026-01-16", "external_id": "t1"}
    r = a.post("/transfers", body)
    assert r.status_code == 201
    assert (balance(a, "c1"), balance(a, "c2")) == ("40.00", "60.00")
    assert a.post("/transfers", body).status_code == 200  # replay
    assert (balance(a, "c1"), balance(a, "c2")) == ("40.00", "60.00")

    bad = dict(body, external_id="t2", amount="41.00")  # more than c1 has
    assert a.post("/transfers", bad).status_code == 409
    assert a.post("/transfers", dict(body, external_id="t3", to_client_ref="c1")).status_code == 422
    assert balance(a, "c2") == "60.00"  # no half-transfer left behind

    g = r.json()["group_id"]
    leg = r.json()["legs"][0]["id"]
    assert a.post(f"/transactions/{leg}/reverse", {"reason": "one leg"}).status_code == 409  # single leg refused
    assert a.post(f"/transfers/{g}/reverse", {"reason": "mistake"}).status_code == 201
    assert (balance(a, "c1"), balance(a, "c2")) == ("100.00", "0.00")
    assert a.post(f"/transfers/{g}/reverse", {"reason": "again"}).status_code == 409


def test_monthly_summary_reconciles_and_nets_reversals(env):
    a, _ = env
    a.tx(amount="1000.00", effective_date="2026-02-28", external_id="open")
    dep = a.tx(amount="500.00", effective_date="2026-03-05", external_id="d").json()["transaction"]
    a.tx(type="withdrawal", amount="200.00", effective_date="2026-03-10", external_id="w")
    a.tx(type="fee", amount="12.50", effective_date="2026-03-31", external_id="f")
    a.tx(amount="1.00", effective_date="2026-04-01", external_id="next-month")
    s = a.get("/summary", month="2026-03", client_ref="c1").json()["currencies"]["USD"]
    assert (s["inflows"], s["outflows"], s["fees"], s["net_change"]) == ("500.00", "200.00", "12.50", "287.50")
    assert (s["opening"], s["closing"]) == ("1000.00", "1287.50")

    # reversal posts today (outside March) so March stays as reported; the current month nets it out
    a.post(f"/transactions/{dep['id']}/reverse", {"reason": "bounced"})
    assert a.get("/summary", month="2026-03").json()["currencies"]["USD"]["net_change"] == "287.50"
    now = date.today().strftime("%Y-%m")
    cur = a.get("/summary", month=now).json()["currencies"]["USD"]
    assert cur["inflows"] == "-500.00" and cur["net_change"] == "-500.00"
    assert a.get("/summary", month="garbage").status_code == 422


def test_multi_currency_balances_do_not_mix(env):
    a, _ = env
    a.tx(amount="10.00", currency="USD")
    a.tx(amount="500", currency="JPY", effective_date="2026-01-16")
    bal = a.get("/clients/c1/balance").json()["balances"]
    assert bal["USD"]["balance"] == "10.00" and bal["JPY"]["balance"] == "500"
    assert a.tx(type="withdrawal", amount="11.00").status_code == 409  # USD only


def test_csv_export_neutralises_formula_injection(env):
    a, _ = env
    a.tx(description="=HYPERLINK(\"http://evil\")")
    r = a.get("/transactions", format="csv")
    assert r.headers["content-type"].startswith("text/csv")
    assert "'=HYPERLINK" in r.text


def test_pagination_cursor(env):
    a, _ = env
    for i in range(5):
        a.tx(external_id=f"e{i}", amount=f"{i + 1}.00")
    p1 = a.get("/transactions", limit=3).json()
    assert len(p1["items"]) == 3 and p1["next_after"]
    p2 = a.get("/transactions", limit=3, after=p1["next_after"]).json()
    assert len(p2["items"]) == 2 and p2["next_after"] is None
