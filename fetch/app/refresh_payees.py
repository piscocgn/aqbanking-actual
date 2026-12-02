#!/usr/bin/env python3
"""Apply the current payees.py to transactions that are already in Actual.

Run it after improving payees.py. Only rows whose payee is still the one the import set (payee name equal
to the imported payee) are changed, so payees renamed by hand in Actual stay as they are. The imported payee
is updated too, because the category rules match on it and new rows get the new name. Rows that are still
uncategorized afterwards go through the rules stored in Actual.

Usage: refresh_payees.py [--dry-run]   (a full export of the budget is written to /data/backups first)
"""
import argparse, collections, datetime as dt, os, sys
sys.path.insert(0, "/app")
import fetch, payees


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    args = ap.parse_args()
    os.umask(0o077)   # the budget export holds every transaction
    from actual import Actual
    from actual.queries import get_transactions, get_or_create_payee
    con = fetch.db_connect()
    source = {k: (rn, p) for k, rn, p in con.execute("SELECT key, remote_name, purpose FROM transactions")}
    sec = fetch.actual_settings()
    with Actual(sec["url"], password=sec["password"], file=sec["budget"], encryption_password=sec["encryption_password"]) as a:
        s = a.session
        if not args.dry_run:
            (fetch.DATA / "backups").mkdir(mode=0o700, exist_ok=True)
            (fetch.DATA / "backups" / f"actual-before-payees-{dt.datetime.now():%Y%m%d-%H%M%S}.zip").write_bytes(a.export_data())
        changes, skipped_manual, examples = [], 0, collections.Counter()
        for t in get_transactions(s):
            if t.financial_id not in source or t.transferred_id:
                continue
            remote, purpose = source[t.financial_id]
            name, prefix = payees.display_payee(remote, purpose)
            name = (name or "")[:200]
            current = t.payee.name if t.payee else ""
            if not prefix or not name or current == name:
                continue
            if current != (t.imported_description or ""):
                skipped_manual += 1   # renamed by hand in Actual
                continue
            changes.append((t, name, prefix))
            examples[(current[:45], name)] += 1
        print(f"payees to change: {len(changes)}; left alone because renamed in Actual: {skipped_manual}")
        for (old, new), n in examples.most_common(25):
            print(f"  {old!r:48} -> {new!r}  x{n}")
        if args.dry_run or not changes:
            print("DRY RUN, nothing written" if args.dry_run else "nothing to do")
            return
        for t, name, prefix in changes:
            t.payee_id = get_or_create_payee(s, name).id
            t.imported_description = name
            if not (t.notes or "").startswith(prefix):
                t.notes = f"{prefix} | {t.notes}" if t.notes else prefix
        s.flush()
        uncategorized = [t for t, _, _ in changes if not t.category_id]
        a.run_rules(uncategorized, strict=False)
        categorized = sum(1 for t in uncategorized if t.category_id)
        a.commit()
        print(f"RESULT {len(changes)} payees changed; {categorized} of {len(uncategorized)} uncategorized rows got a category from the rules")


if __name__ == "__main__":
    main()
