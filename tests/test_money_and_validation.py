import pytest

from app.money import parse_amount


@pytest.mark.parametrize("val,cur,minor", [("10.05", "USD", 1005), (10, "USD", 1000), (0.1, "USD", 10),
                                           ("500", "JPY", 500), (" 1.5 ", "EUR", 150)])
def test_parse_ok(val, cur, minor):
    assert parse_amount(val, cur) == minor


@pytest.mark.parametrize("val,cur", [("0", "USD"), ("-5", "USD"), ("1.005", "USD"), ("1.5", "JPY"),
                                     ("NaN", "USD"), ("Infinity", "USD"), ("abc", "USD"), (True, "USD"),
                                     (None, "USD"), ("1e15", "USD"), ([1], "USD")])
def test_parse_rejects(val, cur):
    with pytest.raises(ValueError):
        parse_amount(val, cur)


def test_single_row_validation_reports_every_problem(env):
    a, _ = env
    r = a.tx(amount="-5", currency="XXX", effective_date="2999-01-01", client_ref="bad ref!")
    assert r.status_code == 422
    assert len(r.json()["error"]["details"]) >= 3
    assert a.get("/transactions").json()["items"] == []  # nothing stored


def test_missing_fields_rejected(env):
    a, _ = env
    assert a.post("/transactions", {}).status_code == 422
