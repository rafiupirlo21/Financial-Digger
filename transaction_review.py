#!/usr/bin/env python3
"""Local-first desktop transaction review and shared-expense tracker.

Requires Python 3.10+ with Tkinter. No third-party dependencies or bank connections.
"""
from __future__ import annotations

import csv
import json
import sys
import urllib.request
import webbrowser
import threading
import hashlib
import io
import os
import re
import sqlite3
import tkinter as tk
from collections import Counter
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

VERSION = "1.2.0"
APP_DIR = Path.home() / ".transaction_review"
DB_PATH = APP_DIR / "ledger.sqlite3"
CATEGORIES = [
    "Uncategorized", "Groceries", "Restaurants & coffee", "Transport", "Shopping",
    "Bills & utilities", "Rent & housing", "Entertainment", "Travel", "Health",
    "Subscriptions", "Income", "Transfer / card payment", "Refund", "Other",
]
DATE_FIELDS = ["date", "transactiondate", "posteddate", "postingdate", "transdate", "completeddate"]
DESC_FIELDS = ["description", "transactiondescription", "transactiondetails", "details", "merchant", "payee", "name", "memo", "transaction"]
AMOUNT_FIELDS = ["amount", "transactionamount", "value", "amountcad", "cadamount"]
DEBIT_FIELDS = ["debit", "withdrawal", "withdrawals", "moneyout", "paidout", "debitamount"]
CREDIT_FIELDS = ["credit", "deposit", "deposits", "moneyin", "paidin", "creditamount"]


def cents(value: str) -> int:
    text = str(value).strip().replace("\u2212", "-").replace("\u00a0", "")
    if not text:
        raise ValueError("Amount is empty")
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()").replace(",", "").replace("$", "")
    text = re.sub(r"\b(?:CAD|USD)\b", "", text, flags=re.IGNORECASE).strip()
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount: {value!r}") from exc
    if negative:
        amount = -amount
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def money(value: int) -> str:
    return f"${abs(value) / 100:,.2f}"


def signed_money(value: int) -> str:
    return ("Spent " if value > 0 else "Received " if value < 0 else "Zero ") + money(value)


def normal_date(value: str, day_first: bool = False) -> str:
    value = value.strip()
    patterns = ["%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"]
    if day_first:
        patterns += ["%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y"]
    else:
        patterns += ["%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"]
    for pattern in patterns:
        try:
            return datetime.strptime(value[:10], pattern).date().isoformat()
        except ValueError:
            continue
    return value  # Preserve original data if bank uses an unfamiliar date format.


def key_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().strip())


def first_field(field_names: dict[str, str], possible: list[str]) -> str | None:
    return next((field_names[x] for x in possible if x in field_names), None)


def read_csv_rows(path: str, account: str, negative_is_spent: bool, day_first: bool) -> list[dict]:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        raise ValueError("CSV has no header row")
    fields = {key_name(x): x for x in reader.fieldnames if x is not None}
    date_col = first_field(fields, DATE_FIELDS)
    desc_col = first_field(fields, DESC_FIELDS)
    amount_col = first_field(fields, AMOUNT_FIELDS)
    debit_col = first_field(fields, DEBIT_FIELDS)
    credit_col = first_field(fields, CREDIT_FIELDS)
    if not date_col or not desc_col or not (amount_col or debit_col or credit_col):
        raise ValueError(
            "Could not recognize the CSV columns. It needs a date, description, and "
            "either Amount or Debit/Credit headers.\n\nDetected headers: "
            + ", ".join(reader.fieldnames)
        )

    occurrences: Counter[tuple] = Counter()
    results: list[dict] = []
    issues = []
    for line_no, row in enumerate(reader, start=2):
        try:
            date_raw = str(row.get(date_col) or "").strip()
            description = re.sub(r"\s+", " ", str(row.get(desc_col) or "")).strip()
            if not date_raw or not description:
                if not any(str(v or "").strip() for v in row.values()):
                    continue
                raise ValueError("missing date or description")
            if amount_col:
                raw_amount = str(row.get(amount_col) or "").strip()
                amount = cents(raw_amount) * (-1 if negative_is_spent else 1)
            else:
                raw_debit = str(row.get(debit_col) or "").strip() if debit_col else ""
                raw_credit = str(row.get(credit_col) or "").strip() if credit_col else ""
                amount = (abs(cents(raw_debit)) if raw_debit else 0) - (abs(cents(raw_credit)) if raw_credit else 0)
            date = normal_date(date_raw, day_first)
            base = (account.casefold(), date, description.casefold(), amount)
            occurrence = occurrences[base]
            occurrences[base] += 1
            fingerprint = hashlib.sha256(repr((*base, occurrence)).encode("utf-8")).hexdigest()
            results.append(dict(account=account, trans_date=date, description=description,
                                amount_cents=amount, signature=fingerprint))
        except ValueError as exc:
            issues.append(f"Row {line_no}: {exc}")
    if issues:
        raise ValueError("Some rows couldn't be parsed; nothing was imported.\n" + "\n".join(issues[:8]))
    return results


class Ledger:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL,
                trans_date TEXT NOT NULL,
                description TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                signature TEXT NOT NULL UNIQUE,
                category TEXT NOT NULL DEFAULT 'Uncategorized',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','done')),
                reviewed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS shares (
                id INTEGER PRIMARY KEY,
                transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
                person TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents >= 0 AND paid_cents <= amount_cents)
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_status ON transactions(status, id);
            CREATE INDEX IF NOT EXISTS idx_shares_transaction ON shares(transaction_id);
        """)
        if "recorded_location" not in {r[1] for r in self.connection.execute("PRAGMA table_info(transactions)")}:
            self.connection.execute("ALTER TABLE transactions ADD COLUMN recorded_location TEXT NOT NULL DEFAULT 'Not recorded yet'")
        self.connection.commit()

    def import_rows(self, rows: list[dict]) -> tuple[int, int]:
        inserted = 0
        with self.connection:
            for row in rows:
                cur = self.connection.execute("""
                    INSERT OR IGNORE INTO transactions
                    (account, trans_date, description, amount_cents, signature)
                    VALUES (:account, :trans_date, :description, :amount_cents, :signature)
                """, row)
                inserted += cur.rowcount
        return inserted, len(rows) - inserted

    def create_manual(self, account: str, trans_date: str, description: str, amount: int):
        signature = "manual:" + os.urandom(16).hex()
        self.import_rows([dict(account=account, trans_date=trans_date,
                               description=description, amount_cents=amount, signature=signature)])

    def query(self, sql: str, args: tuple = ()): 
        return self.connection.execute(sql, args).fetchall()

    def filtered(self, filters=None, status=None):
        f = filters or {}
        sql = """SELECT t.*, COALESCE(s.total,0) AS shared,
                 COALESCE(s.remaining,0) AS remaining FROM transactions t
                 LEFT JOIN (SELECT transaction_id, SUM(amount_cents) total,
                 SUM(amount_cents-paid_cents) remaining FROM shares GROUP BY transaction_id) s
                 ON s.transaction_id=t.id WHERE 1=1"""
        args = []
        for key, column, op in (("from","trans_date",">="),("to","trans_date","<="),
                                ("account","account","="),("category","category","="),
                                ("location","recorded_location","=")):
            if f.get(key) and f[key] != "All":
                sql += f" AND t.{column} {op} ?"
                args.append(f[key])
        if status:
            sql += " AND t.status=?"
            args.append(status)
        if f.get("search"):
            sql += " AND instr(lower(t.description || ' ' || t.notes), lower(?)) > 0"
            args.append(f["search"])
        for key, op in (("min",">="),("max","<=")):
            if f.get(key):
                sql += f" AND abs(t.amount_cents) {op} ?"
                args.append(abs(cents(f[key])))
        sql += {"Personal only":" AND COALESCE(s.total,0)=0",
                "Shared only":" AND COALESCE(s.total,0)>0",
                "Awaiting repayment":" AND COALESCE(s.remaining,0)>0",
                "Fully reimbursed":" AND COALESCE(s.total,0)>0 AND COALESCE(s.remaining,0)=0"}.get(f.get("split"),"")
        sql += " ORDER BY " + {"Newest first":"t.trans_date DESC,t.id DESC",
                "Largest amount first":"abs(t.amount_cents) DESC,t.id",
                "Smallest amount first":"abs(t.amount_cents),t.id",
                "Merchant A-Z":"t.description COLLATE NOCASE,t.id"}.get(f.get("sort"),"t.trans_date,t.id")
        return self.query(sql, tuple(args))

    def pending(self):
        return self.query("SELECT * FROM transactions WHERE status='pending' ORDER BY id")

    def shares_for(self, trans_id: int):
        return self.query("SELECT * FROM shares WHERE transaction_id=? ORDER BY id", (trans_id,))

    def counts(self):
        pending = self.connection.execute("SELECT COUNT(*) FROM transactions WHERE status='pending'").fetchone()[0]
        done = self.connection.execute("SELECT COUNT(*) FROM transactions WHERE status='done'").fetchone()[0]
        owed = self.connection.execute("SELECT COALESCE(SUM(amount_cents-paid_cents), 0) FROM shares").fetchone()[0]
        return pending, done, owed

    def save_review(self, trans_id: int, category: str, notes: str, items: list[dict], recorded_location: str | None = None):
        if recorded_location is not None and recorded_location not in ("iPad Notes", "Splitwise", "Both", "Not recorded yet"):
            raise ValueError("Invalid recorded location")
        with self.connection:
            trans = self.connection.execute("SELECT amount_cents FROM transactions WHERE id=?", (trans_id,)).fetchone()
            if trans is None:
                raise ValueError("Transaction not found")
            total = sum(item["amount_cents"] for item in items)
            if total > max(0, trans["amount_cents"]):
                raise ValueError("Amounts owed by others exceed this transaction's spending amount")
            saved_ids = {row[0] for row in self.connection.execute("SELECT id FROM shares WHERE transaction_id=?", (trans_id,))}
            retained_ids = set()
            for item in items:
                person = item["person"].strip()
                amount = item["amount_cents"]
                paid = item.get("paid_cents", 0)
                if not person or amount <= 0 or paid < 0 or paid > amount:
                    raise ValueError("Each split needs a person and a valid amount/repayment")
                if item.get("id"):
                    item_id = item["id"]
                    if item_id not in saved_ids:
                        raise ValueError("Unknown shared expense entry")
                    retained_ids.add(item_id)
                    self.connection.execute(
                        "UPDATE shares SET person=?, amount_cents=?, paid_cents=? WHERE id=?",
                        (person, amount, paid, item_id))
                else:
                    self.connection.execute(
                        "INSERT INTO shares (transaction_id, person, amount_cents, paid_cents) VALUES (?,?,?,?)",
                        (trans_id, person, amount, paid))
            for deleted_id in saved_ids - retained_ids:
                self.connection.execute("DELETE FROM shares WHERE id=?", (deleted_id,))
            self.connection.execute(
                "UPDATE transactions SET category=?, notes=?, status='done', reviewed_at=CURRENT_TIMESTAMP WHERE id=?",
                (category, notes, trans_id))
            if recorded_location is not None:
                self.connection.execute("UPDATE transactions SET recorded_location=? WHERE id=?", (recorded_location, trans_id))

    def reopen(self, trans_id: int):
        with self.connection:
            self.connection.execute("UPDATE transactions SET status='pending' WHERE id=?", (trans_id,))

    def record_repayment(self, share_id: int, amount_cents: int):
        with self.connection:
            row = self.connection.execute(
                "SELECT amount_cents, paid_cents FROM shares WHERE id=?", (share_id,)).fetchone()
            if row is None or amount_cents <= 0 or amount_cents > row["amount_cents"] - row["paid_cents"]:
                raise ValueError("Repayment must be positive and no more than the outstanding balance")
            self.connection.execute("UPDATE shares SET paid_cents=paid_cents+? WHERE id=?", (amount_cents, share_id))


class TransactionReviewApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Financial Digger {VERSION}")
        menu = tk.Menu(self)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="Check for updates", command=self.check_updates)
        menu.add_cascade(label="Help", menu=help_menu)
        self.config(menu=menu)
        self.geometry("1050x760")
        self.minsize(760, 520)
        self.configure(bg="#f4f6fa")
        self.ledger = Ledger()
        self.current_id: int | None = None
        self.queue_cursor = 0
        self.draft_shares: list[dict] = []
        self.show_settled = tk.BooleanVar(value=False)
        self.filters = {"sort":"Oldest first","status":"Pending"}
        self.filter_path = APP_DIR / "filters.json"
        try:
            self.filters.update(json.loads(self.filter_path.read_text()))
        except (OSError, ValueError, TypeError):
            pass
        self._style()
        self._build()
        self.refresh_everything()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(1500, lambda: self.check_updates(silent=True))

    def check_updates(self, silent=False):
        config = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "release_repo.txt"
        repo = config.read_text().strip() if config.exists() else ""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            if not silent:
                messagebox.showinfo("Updates", "No release repository configured. Build using the GitHub release workflow.")
            return
        def worker():
            try:
                req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest", headers={"User-Agent": "FinancialDigger"})
                with urllib.request.urlopen(req, timeout=15) as response:
                    release = json.load(response)
                tag = release["tag_name"].lstrip("v")
                if not re.fullmatch(r"\d+\.\d+\.\d+", tag):
                    raise ValueError("Unsupported release version")
                newer = tuple(map(int, tag.split("."))) > tuple(map(int, VERSION.split(".")))
                def show():
                    if newer:
                        if messagebox.askyesno("Update available", f"Version {tag} is available. Open the release page to download the installer?"):
                            webbrowser.open(f"https://github.com/{repo}/releases/tag/v{tag}")
                    elif not silent:
                        messagebox.showinfo("Updates", "You are up to date.")
                self.after(0, show)
            except Exception as exc:
                error = str(exc)
                if not silent:
                    self.after(0, lambda: messagebox.showerror("Update check failed", error))
        threading.Thread(target=worker, daemon=True).start()

    def _close(self):
        self.ledger.connection.close()
        self.destroy()

    def _style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background="#f4f6fa")
        style.configure("TLabel", background="#f4f6fa", foreground="#17243b", font=("Arial", 11))
        style.configure("Title.TLabel", font=("Arial", 21, "bold"))
        style.configure("Hero.TLabel", font=("Arial", 22, "bold"))
        style.configure("Money.TLabel", font=("Arial", 24, "bold"), foreground="#1757ad")
        style.configure("Secondary.TLabel", foreground="#62718a", font=("Arial", 10))
        style.configure("TButton", font=("Arial", 10), padding=(10, 5))
        style.configure("Primary.TButton", background="#1761ca", foreground="white", font=("Arial", 11, "bold"))
        style.map("Primary.TButton", background=[("active", "#0c4da8")], foreground=[("active", "white")])
        style.configure("TNotebook", background="#f4f6fa", borderwidth=0)
        style.configure("TNotebook.Tab", font=("Arial", 11), padding=(12, 6))
        style.configure("Treeview", font=("Arial", 10), rowheight=29)
        style.configure("Treeview.Heading", font=("Arial", 10, "bold"), padding=8)
        style.configure("TEntry", padding=6)
        style.configure("TCombobox", padding=6)

    def _build(self):
        outer = ttk.Frame(self, padding=12)
        outer.pack(fill="both", expand=True)
        heading = ttk.Frame(outer)
        heading.pack(fill="x", pady=(0, 9))
        ttk.Label(heading, text="Transaction Review", style="Title.TLabel").pack(side="left")
        ttk.Button(heading, text="+ Add manually", command=self.add_manual).pack(side="right", padx=(8, 0))
        ttk.Button(heading, text="Import bank CSV", style="Primary.TButton", command=self.import_csv).pack(side="right")
        self.summary_label = ttk.Label(outer, style="Secondary.TLabel")
        self.summary_label.pack(anchor="w", pady=(0, 6))
        self._build_filters(outer)
        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True)
        self.review_tab = ttk.Frame(self.tabs, padding=(10, 8))
        self.owed_tab = ttk.Frame(self.tabs, padding=(12, 20))
        self.done_tab = ttk.Frame(self.tabs, padding=(12, 20))
        self.tabs.add(self.review_tab, text="Review inbox")
        self.tabs.add(self.owed_tab, text="Money owed to me")
        self.tabs.add(self.done_tab, text="Completed")
        self.tabs.bind("<<NotebookTabChanged>>", lambda _: self.refresh_everything())
        self._build_review()
        self._build_owed()
        self._build_done()

    def _build_filters(self, outer):
        bar = ttk.Frame(outer)
        bar.pack(fill="x")
        ttk.Button(bar, text="Filters & sorting", command=self.toggle_filters).pack(side="left")
        self.filter_summary = ttk.Label(bar, style="Secondary.TLabel")
        self.filter_summary.pack(side="left", padx=8)
        self.filter_panel = ttk.Frame(outer, padding=4)
        self.filter_vars = {}
        accounts = ["All"] + [r[0] for r in self.ledger.query("SELECT DISTINCT account FROM transactions ORDER BY account")]
        fields = [
            ("search","Search",None), ("from","From (YYYY-MM-DD)",None),
            ("to","To (YYYY-MM-DD)",None), ("sort","Order",["Oldest first","Newest first","Largest amount first","Smallest amount first","Merchant A-Z"]),
            ("status","Status",["Pending","Completed","All"]), ("account","Account",accounts),
            ("category","Category",["All"]+CATEGORIES), ("location","Recorded in",["All","Not recorded yet","iPad Notes","Splitwise","Both"]),
            ("split","Shared expenses",["All","Personal only","Shared only","Awaiting repayment","Fully reimbursed"]),
            ("min","Min amount",None), ("max","Max amount",None)]
        for i,(key,label,choices) in enumerate(fields):
            cell = ttk.Frame(self.filter_panel)
            cell.grid(row=i//4,column=i%4,sticky="ew",padx=3,pady=2)
            self.filter_panel.columnconfigure(i%4,weight=1)
            ttk.Label(cell,text=label).pack(anchor="w")
            var = tk.StringVar(value=self.filters.get(key, choices[0] if choices else ""))
            self.filter_vars[key] = var
            if choices:
                widget = ttk.Combobox(cell,textvariable=var,values=choices,state="readonly",width=18)
                if key == "account":
                    self.filter_account = widget
            else:
                widget = ttk.Entry(cell,textvariable=var,width=18)
            widget.pack(fill="x")
        controls = ttk.Frame(self.filter_panel)
        controls.grid(row=3,column=0,columnspan=4,sticky="ew")
        ttk.Button(controls,text="Apply",command=self.apply_filters).pack(side="left")
        ttk.Button(controls,text="Reset",command=self.reset_filters).pack(side="left")
        ttk.Button(controls,text="This month",command=lambda:self.quick_filter("month")).pack(side="left")
        ttk.Button(controls,text="Not recorded",command=lambda:self.quick_filter("record")).pack(side="left")
        ttk.Button(controls,text="Outstanding",command=lambda:self.quick_filter("owed")).pack(side="left")

    def toggle_filters(self):
        if self.filter_panel.winfo_manager():
            self.filter_panel.pack_forget()
        else:
            self.filter_account.configure(values=["All"]+[r[0] for r in self.ledger.query("SELECT DISTINCT account FROM transactions ORDER BY account")])
            self.filter_panel.pack(fill="x",before=self.tabs)

    def apply_filters(self):
        f = {k:v.get().strip() for k,v in self.filter_vars.items()}
        try:
            for key in ("from","to"):
                if f[key]:
                    f[key] = date.fromisoformat(f[key]).isoformat()
            if f["from"] and f["to"] and f["from"] > f["to"]:
                raise ValueError("Start date must precede end date")
            for key in ("min","max"):
                if f[key] and cents(f[key]) < 0:
                    raise ValueError("Amount limits must be nonnegative")
            if f["min"] and f["max"] and cents(f["min"]) > cents(f["max"]):
                raise ValueError("Minimum exceeds maximum")
        except ValueError as exc:
            messagebox.showerror("Invalid filter",str(exc))
            return
        if self.current_id is not None and not messagebox.askyesno("Apply filters","Unsaved review edits will be discarded. Continue?"):
            return
        self.filters = f
        try:
            self.filter_path.write_text(json.dumps(f))
        except OSError:
            pass
        self.current_id = None
        self.queue_cursor = 0
        self.filter_panel.pack_forget()
        self.refresh_everything()
        if f["status"] == "Completed":
            self.tabs.select(self.done_tab)
        else:
            self.tabs.select(self.review_tab)

    def reset_filters(self):
        for k,v in self.filter_vars.items():
            v.set({"sort":"Oldest first","status":"Pending","account":"All","category":"All","location":"All","split":"All"}.get(k,""))
        self.apply_filters()

    def quick_filter(self, kind):
        if kind == "month":
            today = date.today()
            self.filter_vars["from"].set(today.replace(day=1).isoformat())
            self.filter_vars["to"].set(((today.replace(day=28)+timedelta(days=4)).replace(day=1)-timedelta(days=1)).isoformat())
        elif kind == "record":
            self.filter_vars["location"].set("Not recorded yet")
        else:
            self.filter_vars["split"].set("Awaiting repayment")
            self.filter_vars["status"].set("All")
        self.apply_filters()

    def review_rows(self):
        return self.ledger.filtered(self.filters,"pending") if self.filters.get("status") != "Completed" else []

    def previous(self):
        rows = self.review_rows()
        if len(rows)>1 and messagebox.askyesno("Previous","Discard unsaved edits and move back?"):
            self.queue_cursor = (self.queue_cursor-1)%len(rows)
            self.current_id = None
            self.refresh_review()

    def _build_review(self):
        self.progress_label = ttk.Label(self.review_tab, style="Secondary.TLabel")
        self.progress_label.pack(anchor="w", pady=(0, 10))
        self.review_footer = ttk.Frame(self.review_tab)
        self.review_footer.pack(side="bottom",fill="x",pady=(6,0))
        ttk.Button(self.review_footer,text="Previous",command=self.previous).pack(side="left")
        ttk.Button(self.review_footer,text="Next / skip",command=self.skip).pack(side="left",padx=5)
        ttk.Button(self.review_footer,text="Mark Complete",style="Primary.TButton",command=self.complete).pack(side="right")
        self.review_scroll = ttk.Frame(self.review_tab)
        self.review_scroll.pack(fill="both",expand=True)
        canvas = tk.Canvas(self.review_scroll,bg="#f4f6fa",highlightthickness=0)
        scrollbar = ttk.Scrollbar(self.review_scroll,orient="vertical",command=canvas.yview)
        scrollbar.pack(side="right",fill="y")
        canvas.pack(side="left",fill="both",expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        self.review_body = ttk.Frame(canvas)
        window = canvas.create_window((0,0),window=self.review_body,anchor="nw")
        self.review_body.bind("<Configure>",lambda e:canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",lambda e:canvas.itemconfigure(window,width=e.width))
        self.review_canvas = canvas
        def wheel(event):
            if self.tabs.select()==str(self.review_tab) and self.review_scroll.winfo_ismapped():
                canvas.yview_scroll(-int(event.delta/120),"units")
        self.bind_all("<MouseWheel>",wheel,add="+")
        self.date_label = ttk.Label(self.review_body, style="Secondary.TLabel")
        self.date_label.pack(anchor="w", pady=(0, 7))
        self.desc_label = ttk.Label(self.review_body, style="Hero.TLabel", wraplength=760)
        self.desc_label.pack(anchor="w", pady=(0, 6))
        self.amount_label = ttk.Label(self.review_body, style="Money.TLabel")
        self.amount_label.pack(anchor="w", pady=(0, 15))
        form_line = ttk.Frame(self.review_body)
        form_line.pack(fill="x", pady=(0, 12))
        ttk.Label(form_line, text="Category").pack(side="left", padx=(0, 10))
        self.category_var = tk.StringVar(value=CATEGORIES[0])
        self.category_box = ttk.Combobox(form_line, textvariable=self.category_var, values=CATEGORIES, state="readonly", width=26)
        self.category_box.pack(side="left")
        location_line = ttk.Frame(self.review_body)
        location_line.pack(fill="x", pady=(0, 12))
        ttk.Label(location_line, text="Recorded location").pack(side="left", padx=(0, 10))
        self.location_var = tk.StringVar(value="Not recorded yet")
        ttk.Combobox(location_line, textvariable=self.location_var, values=("Not recorded yet", "iPad Notes", "Splitwise", "Both"), state="readonly", width=26).pack(side="left")
        ttk.Label(self.review_body, text="Notes (optional)").pack(anchor="w")
        self.note_box = tk.Text(self.review_body, height=3, wrap="word", relief="solid", bd=1, font=("Arial", 11))
        self.note_box.pack(fill="x", pady=(5, 12))
        self.split_panel = ttk.Frame(self.review_body)
        self.split_toggle = ttk.Button(self.review_body,text="+ Shared expense",command=self.toggle_split)
        self.split_toggle.pack(anchor="w",pady=4)
        split_form = ttk.Frame(self.split_panel)
        split_form.pack(fill="x", pady=(7, 7))
        self.person_var = tk.StringVar()
        self.share_amount_var = tk.StringVar()
        self.person_entry = ttk.Entry(split_form, textvariable=self.person_var, width=25)
        self.person_entry.pack(side="left", padx=(0, 8))
        self.person_entry.insert(0, "")
        self.amount_entry = ttk.Entry(split_form, textvariable=self.share_amount_var, width=16)
        self.amount_entry.pack(side="left", padx=(0, 8))
        ttk.Button(split_form, text="Add person", command=self.add_split).pack(side="left", padx=(0, 8))
        ttk.Button(split_form, text="Remove selected", command=self.remove_split).pack(side="left")
        ttk.Label(self.split_panel, text="Enter the person's name and the exact amount they owe (e.g., Alex / 12.50).", style="Secondary.TLabel").pack(anchor="w", pady=(0, 6))
        self.split_tree = ttk.Treeview(self.split_panel, columns=("person", "owed", "paid", "remaining"), show="headings", height=3, selectmode="browse")
        for key, title, width in [("person", "Person", 230), ("owed", "Owes", 110), ("paid", "Repaid", 110), ("remaining", "Remaining", 130)]:
            self.split_tree.heading(key, text=title)
            self.split_tree.column(key, width=width, stretch=True)
        self.split_tree.pack(fill="both", expand=True)
    def toggle_split(self):
        if self.split_panel.winfo_manager():
            self.split_panel.pack_forget()
            self.split_toggle.configure(text="+ Shared expense")
        else:
            self.split_panel.pack(fill="x")
            self.split_toggle.configure(text="− Shared expense")

    def _build_owed(self):
        ttk.Label(self.owed_tab, text="Track repayments separately from the review inbox.", style="Secondary.TLabel").pack(anchor="w", pady=(0, 10))
        ttk.Checkbutton(self.owed_tab, text="Show fully repaid too", variable=self.show_settled, command=self.refresh_owed).pack(anchor="w", pady=(0, 10))
        self.owed_tree = ttk.Treeview(self.owed_tab, columns=("person", "description", "date", "total", "paid", "left"), show="headings", selectmode="browse")
        for key, title, width in [("person", "Person", 150), ("description", "Charge", 270), ("date", "Date", 105), ("total", "Original", 110), ("paid", "Repaid", 100), ("left", "Still owed", 115)]:
            self.owed_tree.heading(key, text=title)
            self.owed_tree.column(key, width=width, minwidth=80)
        self.owed_tree.pack(fill="both", expand=True)
        ttk.Button(self.owed_tab, text="Record repayment on selected item", style="Primary.TButton", command=self.repay).pack(anchor="e", pady=(15, 0))

    def _build_done(self):
        ttk.Label(self.done_tab, text="Reviewed transactions stay here. You can reopen one to change its category, notes, or split.", style="Secondary.TLabel").pack(anchor="w", pady=(0, 12))
        self.done_tree = ttk.Treeview(self.done_tab, columns=("date", "description", "account", "amount", "category", "location"), show="headings", selectmode="browse")
        for key, title, width in [("date", "Date", 100), ("description", "Transaction", 300), ("account", "Account", 160), ("amount", "Amount", 140), ("category", "Category", 130), ("location", "Recorded location", 140)]:
            self.done_tree.heading(key, text=title)
            self.done_tree.column(key, width=width, minwidth=75)
        self.done_tree.pack(fill="both", expand=True)
        ttk.Button(self.done_tab, text="Reopen selected transaction", command=self.reopen).pack(anchor="e", pady=(15, 0))

    def refresh_everything(self):
        pending, done, owed = self.ledger.counts()
        self.summary_label.configure(text=f"{pending} to review    •    {done} completed    •    {money(owed)} still owed to you    •    Stored only on this computer")
        selected = self.ledger.filtered(self.filters, {"Pending":"pending","Completed":"done"}.get(self.filters.get("status")))
        spent = sum(max(0,r["amount_cents"]) for r in selected)
        received = sum(max(0,-r["amount_cents"]) for r in selected)
        self.filter_summary.configure(text=f"{len(selected)} matches | Spent {money(spent)} | Received {money(received)} | Owed {money(sum(r['remaining'] for r in selected))}")
        self.refresh_review()
        self.refresh_owed()
        self.refresh_done()

    def refresh_review(self):
        rows = self.review_rows()
        if not rows:
            self.current_id = None
            self.progress_label.configure(text="No matching pending transactions")
            self.review_scroll.pack_forget()
            self.review_footer.pack_forget()
            if not hasattr(self, "empty_review_label"):
                self.empty_review_label = ttk.Label(self.review_tab, text="No matching transactions. Adjust filters or import a statement.", style="Hero.TLabel")
            self.empty_review_label.pack(anchor="center", pady=70)
            return
        if hasattr(self, "empty_review_label"):
            self.empty_review_label.pack_forget()
        if not self.review_footer.winfo_manager():
            self.review_footer.pack(side="bottom",fill="x",pady=(6,0))
        if not self.review_scroll.winfo_manager():
            self.review_scroll.pack(fill="both",expand=True)
        if self.current_id is not None:
            match = next((i for i, row in enumerate(rows) if row["id"] == self.current_id), None)
            if match is not None:
                self.queue_cursor = match
        self.queue_cursor %= len(rows)
        row = rows[self.queue_cursor]
        if row["id"] != self.current_id:
            self._load_transaction(row)
        self.current_id = row["id"]
        self.progress_label.configure(text=f"Item {self.queue_cursor + 1} of {len(rows)} pending  •  Mark done to remove it from this inbox")

    def _load_transaction(self, row):
        self.date_label.configure(text=f"{row['trans_date']}   •   {row['account']}")
        self.desc_label.configure(text=row["description"])
        self.amount_label.configure(text=signed_money(row["amount_cents"]))
        self.category_var.set(row["category"] if row["category"] in CATEGORIES else "Other")
        self.location_var.set(row["recorded_location"])
        self.note_box.delete("1.0", "end")
        self.note_box.insert("1.0", row["notes"])
        self.draft_shares = [dict(s) for s in self.ledger.shares_for(row["id"])]
        self.person_var.set("")
        self.share_amount_var.set("")
        self.refresh_splits()
        self.review_canvas.yview_moveto(0)
        if self.draft_shares and not self.split_panel.winfo_manager():
            self.toggle_split()
        elif not self.draft_shares and self.split_panel.winfo_manager():
            self.toggle_split()

    def refresh_splits(self):
        self.split_tree.delete(*self.split_tree.get_children())
        for i, item in enumerate(self.draft_shares):
            self.split_tree.insert("", "end", iid=str(i), values=(
                item["person"], money(item["amount_cents"]), money(item.get("paid_cents", 0)),
                money(item["amount_cents"] - item.get("paid_cents", 0))))

    def add_split(self):
        if self.current_id is None:
            return
        person = self.person_var.get().strip()
        try:
            amount = cents(self.share_amount_var.get())
        except ValueError as exc:
            messagebox.showerror("Invalid amount", str(exc))
            return
        if not person or amount <= 0:
            messagebox.showwarning("Missing information", "Provide a name and a positive amount owed.")
            return
        row = self.ledger.connection.execute("SELECT amount_cents FROM transactions WHERE id=?", (self.current_id,)).fetchone()
        if sum(x["amount_cents"] for x in self.draft_shares) + amount > max(row["amount_cents"], 0):
            messagebox.showerror("Split exceeds charge", "The total owed by friends cannot exceed the spending amount.")
            return
        self.draft_shares.append(dict(person=person, amount_cents=amount, paid_cents=0))
        self.person_var.set("")
        self.share_amount_var.set("")
        self.refresh_splits()

    def remove_split(self):
        selection = self.split_tree.selection()
        if not selection:
            return
        item = self.draft_shares[int(selection[0])]
        if item.get("paid_cents", 0) > 0 and not messagebox.askyesno("Remove repayment record?", "This share includes recorded repayments. Remove it anyway?"):
            return
        self.draft_shares.pop(int(selection[0]))
        self.refresh_splits()

    def complete(self):
        if self.current_id is None:
            return
        try:
            self.ledger.save_review(self.current_id, self.category_var.get(),
                                    self.note_box.get("1.0", "end-1c").strip(), self.draft_shares, self.location_var.get())
        except ValueError as exc:
            messagebox.showerror("Cannot finish review", str(exc))
            return
        self.current_id = None
        self.refresh_everything()

    def skip(self):
        rows = self.review_rows()
        if len(rows) > 1:
            if not messagebox.askyesno("Next","Discard unsaved edits and move forward?"):
                return
            self.queue_cursor = (self.queue_cursor + 1) % len(rows)
            self.current_id = None
            self.refresh_review()
        elif rows:
            messagebox.showinfo("One item remaining", "This is the only unreviewed transaction.")

    def refresh_owed(self):
        rows = self.ledger.query("""
            SELECT s.id, s.person, s.amount_cents, s.paid_cents, t.description, t.trans_date
            FROM shares s JOIN transactions t ON t.id=s.transaction_id
            ORDER BY (s.amount_cents-s.paid_cents) DESC, s.id DESC
        """)
        self.owed_tree.delete(*self.owed_tree.get_children())
        for row in rows:
            remainder = row["amount_cents"] - row["paid_cents"]
            if remainder == 0 and not self.show_settled.get():
                continue
            self.owed_tree.insert("", "end", iid=str(row["id"]), values=(
                row["person"], row["description"], row["trans_date"], money(row["amount_cents"]),
                money(row["paid_cents"]), money(remainder)))

    def repay(self):
        selection = self.owed_tree.selection()
        if not selection:
            messagebox.showinfo("Choose an item", "Select a person's unpaid share first.")
            return
        share_id = int(selection[0])
        record = self.ledger.connection.execute(
            "SELECT person, amount_cents-paid_cents AS remaining FROM shares WHERE id=?", (share_id,)).fetchone()
        if record["remaining"] <= 0:
            messagebox.showinfo("Already paid", "This share is fully repaid.")
            return
        response = simpledialog.askstring("Record repayment", f"Amount received from {record['person']}?\nOutstanding: {money(record['remaining'])}", parent=self)
        if response is None:
            return
        try:
            self.ledger.record_repayment(share_id, cents(response))
        except ValueError as exc:
            messagebox.showerror("Invalid repayment", str(exc))
            return
        self.refresh_everything()

    def refresh_done(self):
        rows = self.ledger.filtered(self.filters,"done") if self.filters.get("status") != "Pending" else self.ledger.filtered(self.filters,"done")
        self.done_tree.delete(*self.done_tree.get_children())
        for row in rows:
            self.done_tree.insert("", "end", iid=str(row["id"]), values=(
                row["trans_date"], row["description"], row["account"],
                ("−" if row["amount_cents"] < 0 else "") + money(row["amount_cents"]), row["category"], row["recorded_location"]))

    def reopen(self):
        selection = self.done_tree.selection()
        if not selection:
            messagebox.showinfo("Choose an item", "Select a completed transaction first.")
            return
        self.ledger.reopen(int(selection[0]))
        self.current_id = int(selection[0])
        self.refresh_everything()
        self.tabs.select(self.review_tab)

    def add_manual(self):
        win = tk.Toplevel(self)
        win.title("Add transaction")
        win.geometry("425x325")
        win.transient(self)
        win.grab_set()
        pane = ttk.Frame(win, padding=22)
        pane.pack(fill="both", expand=True)
        fields = [
            ("Account / card name", "account", "Personal Visa"),
            ("Date (YYYY-MM-DD)", "date", datetime.now().date().isoformat()),
            ("Description", "description", ""),
            ("Spent amount (+), or money received (−)", "amount", ""),
        ]
        vars_by_key = {}
        for title, key, default in fields:
            ttk.Label(pane, text=title).pack(anchor="w")
            var = tk.StringVar(value=default)
            vars_by_key[key] = var
            ttk.Entry(pane, textvariable=var).pack(fill="x", pady=(2, 8))

        def save():
            v = {k: obj.get().strip() for k, obj in vars_by_key.items()}
            if not v["account"] or not v["date"] or not v["description"]:
                messagebox.showerror("Missing fields", "Enter account, date, and description.", parent=win)
                return
            try:
                datetime.strptime(v["date"], "%Y-%m-%d")
                amount = cents(v["amount"])
            except ValueError as exc:
                messagebox.showerror("Invalid input", str(exc), parent=win)
                return
            self.ledger.create_manual(v["account"], v["date"], v["description"], amount)
            win.destroy()
            self.refresh_everything()
            self.tabs.select(self.review_tab)

        ttk.Button(pane, text="Add to review inbox", style="Primary.TButton", command=save).pack(anchor="e", pady=(4, 0))

    def import_csv(self):
        path = filedialog.askopenfilename(parent=self, title="Choose a bank or card CSV export", filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        win = tk.Toplevel(self)
        win.title("Import transactions")
        win.geometry("670x540")
        win.transient(self)
        win.grab_set()
        frame = ttk.Frame(win, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"File: {Path(path).name}", style="Title.TLabel").pack(anchor="w", pady=(0, 16))
        ttk.Label(frame, text="Account/card label (use the same label for future exports from this account)").pack(anchor="w")
        account_var = tk.StringVar(value="My card")
        ttk.Entry(frame, textvariable=account_var).pack(fill="x", pady=(4, 12))
        ttk.Label(frame, text="For a single signed Amount column, how does your bank show spending?").pack(anchor="w")
        sign_var = tk.StringVar(value="negative")
        ttk.Radiobutton(frame, text="Negative = spending (common for checking accounts)", variable=sign_var, value="negative").pack(anchor="w")
        ttk.Radiobutton(frame, text="Positive = spending (common for credit card exports)", variable=sign_var, value="positive").pack(anchor="w")
        ttk.Label(frame, text="Ambiguous dates such as 02/03/2026 should mean:").pack(anchor="w", pady=(12, 0))
        date_var = tk.StringVar(value="month")
        ttk.Radiobutton(frame, text="February 3 (MM/DD/YYYY)", variable=date_var, value="month").pack(anchor="w")
        ttk.Radiobutton(frame, text="March 2 (DD/MM/YYYY)", variable=date_var, value="day").pack(anchor="w")
        ttk.Label(frame, text="CSV preview", style="Secondary.TLabel").pack(anchor="w", pady=(14, 4))
        preview = tk.Text(frame, height=6, font=("Courier", 9), wrap="none", relief="solid", bd=1)
        preview.pack(fill="both", expand=True)
        try:
            content = Path(path).read_bytes()
            try:
                snippet = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                snippet = content.decode("cp1252")
            preview.insert("1.0", "\n".join(snippet.splitlines()[:5]))
        except OSError as exc:
            preview.insert("1.0", f"Could not preview file: {exc}")
        preview.configure(state="disabled")

        def do_import():
            account = account_var.get().strip()
            if not account:
                messagebox.showerror("Account required", "Enter the bank account or card label.", parent=win)
                return
            try:
                rows = read_csv_rows(path, account, sign_var.get() == "negative", date_var.get() == "day")
                inserted, duplicates = self.ledger.import_rows(rows)
            except (ValueError, OSError, csv.Error) as exc:
                messagebox.showerror("Import unsuccessful", str(exc), parent=win)
                return
            win.destroy()
            self.current_id = None
            self.refresh_everything()
            self.tabs.select(self.review_tab)
            messagebox.showinfo("Import finished", f"Added {inserted} transactions.\nSkipped {duplicates} already-imported transactions.", parent=self)

        ttk.Button(frame, text="Import into review inbox", style="Primary.TButton", command=do_import).pack(anchor="e", pady=(12, 0))


if __name__ == "__main__":
    TransactionReviewApp().mainloop()
