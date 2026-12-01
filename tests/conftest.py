import pytest
from fastapi.testclient import TestClient

from app.admin import create_firm, create_key
from app.db import connect
from app.main import create_app


class Firm:
    def __init__(self, app, conn, name):
        self.id = create_firm(conn, name)
        self.keys = {r: create_key(conn, self.id, r) for r in ("write", "read", "support")}
        self.app = app
        self.client = TestClient(app)

    def h(self, role="write"):
        return {"X-API-Key": self.keys[role]}

    def post(self, path, body, role="write"):
        return self.client.post(path, json=body, headers=self.h(role))

    def get(self, path, role="write", **params):
        return self.client.get(path, params=params, headers=self.h(role))

    def tx(self, **kw):
        body = {"client_ref": "c1", "type": "deposit", "amount": "100.00", "currency": "USD",
                "effective_date": "2026-01-15"}
        body.update(kw)
        return self.post("/transactions", body)


@pytest.fixture
def env(tmp_path):
    path = str(tmp_path / "t.db")
    app = create_app(path)
    conn = connect(path)
    a, b = Firm(app, conn, "A"), Firm(app, conn, "B")
    a.db_path = path
    yield a, b
    conn.close()
