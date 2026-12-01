# Tenant Ledger

1. `pip install -r requirements.txt`  (Python 3.11+)
2. `python -m app.admin bootstrap "Northbridge"`  → prints a firm id and one-time `write`/`read`/`support` API keys (DB: `ledger.db`, override with `LEDGER_DB`)
3. `uvicorn app.main:create_app --factory`  → interactive docs at http://127.0.0.1:8000/docs (send the key as `X-API-Key`)
4. `pytest -q`
