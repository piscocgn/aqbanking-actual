#!/usr/bin/env python3
"""One-time setup: set the Actual server password, create the encrypted budget and the accounts from config.toml.

Run it once after the first "docker compose up -d actual". Afterwards open the budget once in the web UI."""
import sys
sys.path.insert(0, "/app")
import fetch
from actual import Actual
from actual.queries import create_account, get_accounts

sec = fetch.actual_settings()
WANTED = {c["actual"]: c.get("off_budget", False) for c in fetch.ACCOUNTS.values()}

with Actual(sec["url"], password=sec["password"], bootstrap=True) as a:
    files = [f.name for f in a.list_user_files().data]
    if sec["budget"] not in files:
        a.create_budget(sec["budget"])
        for name, off in WANTED.items():
            create_account(a.session, name, off_budget=off)
        a.commit()
        a.upload_budget()
        a.encrypt(sec["encryption_password"])
        print(f"budget '{sec['budget']}' created with accounts and encryption")
    else:
        print(f"budget '{sec['budget']}' already exists")

with Actual(sec["url"], password=sec["password"], file=sec["budget"], encryption_password=sec["encryption_password"]) as a:
    have = {acc.name for acc in get_accounts(a.session)}
    missing = [n for n in WANTED if n not in have]
    for name in missing:
        create_account(a.session, name, off_budget=WANTED[name])
    if missing:
        a.commit()
    print("accounts:", ", ".join(sorted(have | set(missing))))
