#!/usr/bin/env python3
"""Add category rules (payee substring -> category) to Actual and apply them to uncategorized rows.
Usage: add_rules.py <json file with [[category, group, [substrings...]], ...]>
Example file: [["Groceries", "Living", ["REWE", "EDEKA"]], ["Fuel", "Car", ["ARAL", "SHELL"]]]
A full export of the budget is written to /data/backups first."""
import json, os, sys, datetime as dt
from pathlib import Path
sys.path.insert(0, "/app")
import fetch
from actual import Actual
from actual.queries import get_transactions, get_or_create_category, create_rule
from actual.rules import Rule, Condition, Action, ConditionType as C, ValueType as V

os.umask(0o077)   # the budget export holds every transaction
spec = json.loads(Path(sys.argv[1]).read_text())
sec = fetch.actual_settings()
with Actual(sec["url"], password=sec["password"], file=sec["budget"], encryption_password=sec["encryption_password"]) as a:
    s = a.session
    (fetch.DATA / "backups").mkdir(mode=0o700, exist_ok=True)
    (fetch.DATA / "backups" / f"actual-before-rules-{dt.datetime.now():%Y%m%d-%H%M%S}.zip").write_bytes(a.export_data())
    n = 0
    for cat, group, subs in spec:
        c = get_or_create_category(s, cat, group)
        for x in subs:
            create_rule(s, Rule(conditions=[Condition(field="imported_payee", op=C.CONTAINS, value=x, type=V.IMPORTED_PAYEE)],
                                operation="and", actions=[Action(field="category", value=c.id)]))
            n += 1
    s.flush()
    txs = get_transactions(s)
    before = sum(1 for t in txs if t.category_id)
    a.run_rules([t for t in txs if not t.category_id], strict=False)
    after = sum(1 for t in get_transactions(s) if t.category_id)
    a.commit()
    print(f"RESULT rules added: {n} | categorized: {before} -> {after} of {len(txs)}")
