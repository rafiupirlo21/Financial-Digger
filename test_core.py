import tempfile
from pathlib import Path
from transaction_review import Ledger, read_csv_rows, cents, normal_date
assert cents("(12.55)") == -1255
assert cents("$1,234.56") == 123456
assert normal_date("02/03/2026", day_first=False) == "2026-02-03"
assert normal_date("02/03/2026", day_first=True) == "2026-03-02"
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    imported = read_csv_rows(str(Path(__file__).parent / "example_transactions.csv"), "Visa", negative_is_spent=True, day_first=False)
    assert len(imported) == 8
    db = Ledger(path / "ledger.sqlite3")
    assert db.import_rows(imported) == (8, 0)
    assert db.import_rows(imported) == (0, 8)
    assert db.counts() == (8, 0, 0)
    pizza_id = db.query("SELECT id FROM transactions WHERE description='Pizza with friends'")[0]["id"]
    db.save_review(pizza_id, "Restaurants & coffee", "Shared dinner", [{"person":"Alex","amount_cents":1950,"paid_cents":0},{"person":"Sam","amount_cents":1950,"paid_cents":0}])
    assert db.counts() == (7, 1, 3900)
    db.record_repayment(db.shares_for(pizza_id)[0]["id"], 1000)
    assert db.counts() == (7, 1, 2900)
    db.connection.close()
print("All core tests passed")
