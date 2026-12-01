from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient


def _hammer(a, n, fn):
    # one TestClient per thread: independent connections, real lock contention on the DB file
    def run(i):
        return fn(TestClient(a.app), i)

    with ThreadPoolExecutor(max_workers=n) as ex:
        return list(ex.map(run, range(n)))


def test_concurrent_withdrawals_cannot_overdraw(env):
    a, _ = env
    a.tx(amount="100.00")

    def withdraw(c, i):
        return c.post("/transactions", headers=a.h(), json={
            "client_ref": "c1", "type": "withdrawal", "amount": "10.00", "currency": "USD",
            "effective_date": "2026-01-16", "external_id": f"w{i}"}).status_code

    codes = _hammer(a, 25, withdraw)
    assert codes.count(201) == 10 and codes.count(409) == 15
    assert a.get("/clients/c1/balance").json()["balances"]["USD"]["balance"] == "0.00"


def test_concurrent_same_external_id_records_once(env):
    a, _ = env

    def dep(c, i):
        return c.post("/transactions", headers=a.h(), json={
            "client_ref": "c1", "type": "deposit", "amount": "5.00", "currency": "USD",
            "effective_date": "2026-01-16", "external_id": "same"}).status_code

    codes = _hammer(a, 15, dep)
    assert sorted(set(codes)) == [200, 201] and codes.count(201) == 1
    assert len(a.get("/transactions").json()["items"]) == 1


def test_concurrent_reversals_apply_once(env):
    a, _ = env
    tx = a.tx(amount="100.00").json()["transaction"]

    def rev(c, i):
        return c.post(f"/transactions/{tx['id']}/reverse", headers=a.h(), json={"reason": "dup click"}).status_code

    codes = _hammer(a, 10, rev)
    assert codes.count(201) == 1 and codes.count(409) == 9
    assert a.get("/clients/c1/balance").json()["balances"]["USD"]["balance"] == "0.00"


def test_concurrent_transfers_conserve_money(env):
    a, _ = env
    a.tx(amount="100.00")

    def xfer(c, i):
        return c.post("/transfers", headers=a.h(), json={
            "from_client_ref": "c1", "to_client_ref": "c2", "amount": "30.00", "currency": "USD",
            "effective_date": "2026-01-16", "external_id": f"t{i}"}).status_code

    codes = _hammer(a, 8, xfer)
    assert codes.count(201) == 3
    b = {r: a.get(f"/clients/{r}/balance").json()["balances"]["USD"]["balance"] for r in ("c1", "c2")}
    assert b == {"c1": "10.00", "c2": "90.00"}
