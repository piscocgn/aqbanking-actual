#!/usr/bin/env python3
"""Import the history of bank accounts from a GnuCash XML book (gzip or plain) into transactions.sqlite.

Meant for books whose bank accounts were set up for online banking in GnuCash (AqBanking), because
accounts are matched through the online banking slots (hbci/account-id, hbci/bank-code) that GnuCash
stores, compared with the account number in the AqBanking config. Only splits dated before the first
day delivered by FinTS are imported, so the two sources never overlap. Prints a validation summary
without amounts except the difference checks.

Run the first FinTS fetch before this import. Usage (inside the fetch container, the book in data/):
  import_gnucash.py /data/book.gnucash <account key> [...] [--dry-run]
Then push the rows with: fetch.py --push-only"""
import argparse, datetime as dt, decimal, gzip, json, re, sqlite3, sys, xml.etree.ElementTree as ET
from pathlib import Path
sys.path.insert(0, "/app")
import fetch

NS = {"gnc": "http://www.gnucash.org/XML/gnc", "act": "http://www.gnucash.org/XML/act", "trn": "http://www.gnucash.org/XML/trn",
      "split": "http://www.gnucash.org/XML/split", "ts": "http://www.gnucash.org/XML/ts", "slot": "http://www.gnucash.org/XML/slot"}


def account_number(aid):
    for f in (Path(fetch.CONF) / "settings6" / "accounts").glob("*.conf"):
        t = f.read_text(errors="replace")
        if re.search(rf'^\s*int\s+uniqueId="{aid}"', t, re.M):
            return (re.search(r'^\s*char\s+accountNumber="(\d+)"', t, re.M).group(1),
                    re.search(r'^\s*char\s+bankCode="(\d+)"', t, re.M).group(1))
    raise SystemExit(f"AqBanking account {aid} not found")


def slots(node):
    out = {}
    def walk(n, prefix=""):
        for s in n.findall("{http://www.gnucash.org/XML/act}slots/slot") + n.findall("slot"):
            k = s.findtext("slot:key", namespaces=NS); v = s.find("slot:value", NS)
            if v is None:
                continue
            if v.get("type") == "frame":
                walk(v, prefix + k + "/")
            else:
                out[prefix + k] = (v.text or "").strip()
    walk(node)
    return out


def split_description(desc):
    """GnuCash's AqBanking import writes "<booking text / purpose>; <remote name>" (heuristic)."""
    if "; " in desc:
        text_, _, payee = desc.rpartition("; ")
        return payee.strip(), text_.strip()
    return desc, ""


def frac(v):
    a, _, b = v.partition("/")
    return decimal.Decimal(a) / decimal.Decimal(b or "1")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("book")
    ap.add_argument("accounts", nargs="+", help="account keys from config.toml, e.g. giro savings")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    raw = Path(args.book).read_bytes()
    root = ET.fromstring(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    book = root.find("gnc:book", NS)
    con = fetch.db_connect()
    now = dt.datetime.now().isoformat(timespec="seconds")
    for key in args.accounts:
        if key not in fetch.FINTS_ACCOUNTS:
            raise SystemExit(f"{key}: not a FinTS account in config.toml")
        cfg = fetch.ACCOUNTS[key]
        number, blz = account_number(cfg["aid"])
        guids = [a.findtext("act:id", namespaces=NS) for a in book.findall("gnc:account", NS)
                 if (s := slots(a)).get("hbci/bank-code") == blz and s.get("hbci/account-id", "").lstrip("0") == number.lstrip("0")]
        if len(guids) != 1:
            print(f"{key}: expected one GnuCash account, found {len(guids)}"); continue
        cutover = con.execute("SELECT min(booking_date) FROM transactions WHERE account=? AND source='fints'", (key,)).fetchone()[0]
        if not cutover:
            print(f"{key}: no FinTS data yet, fetch first"); continue
        rows, overlap = [], []
        for t in book.findall("gnc:transaction", NS):
            date = (t.findtext("trn:date-posted/ts:date", namespaces=NS) or "")[:10].replace("-", "")
            desc = (t.findtext("trn:description", namespaces=NS) or "").strip()
            tslots = slots(t)
            for sp in t.findall("trn:splits/trn:split", NS):
                if sp.findtext("split:account", namespaces=NS) != guids[0]:
                    continue
                amount = frac(sp.findtext("split:value", namespaces=NS) or "0")
                memo = (sp.findtext("split:memo", namespaces=NS) or "").strip()
                payee, text_ = split_description(desc)
                rec = {"key": "gnc-" + sp.findtext("split:id", namespaces=NS), "date": date, "amount": amount,
                       "payee": payee, "purpose": " | ".join(x for x in (text_, memo, tslots.get("notes", "")) if x),
                       "description": desc, "memo": memo}
                (rows if date < cutover else overlap).append(rec)
        fints = [(d, decimal.Decimal(a)) for d, a in con.execute(
            "SELECT booking_date, amount FROM transactions WHERE account=? AND source='fints'", (key,))]
        last_gnc = max((r["date"] for r in overlap), default=cutover)
        # Rows near the cutover can carry a different date than the bank's booking date. Match GnuCash and
        # FinTS rows in a window by amount (date within 5 days): matched rows before the cutover would be
        # counted twice, unmatched rows after it would be lost.
        D = lambda x: dt.datetime.strptime(x, "%Y%m%d").date()
        lo = (D(cutover) - dt.timedelta(days=10)).strftime("%Y%m%d")
        window = sorted([r for r in rows + overlap if lo <= r["date"] <= last_gnc], key=lambda r: r["date"])
        fw = [x for x in fints if x[0] <= last_gnc]
        used = [False] * len(fw)
        dup, lost = set(), []
        for r in window:
            best = None
            for i, (fd, fa) in enumerate(fw):
                if not used[i] and fa == r["amount"] and abs((D(fd) - D(r["date"])).days) <= 5:
                    if best is None or abs((D(fd) - D(r["date"])).days) < abs((D(fw[best][0]) - D(r["date"])).days):
                        best = i
            if best is not None:
                used[best] = True
                if r["date"] < cutover:
                    dup.add(r["key"])
            elif r["date"] >= cutover:
                lost.append(r)
        rows = [r for r in rows if r["key"] not in dup] + lost
        print(f"{key}: GnuCash rows to import: {len(rows)}; skipped as already fetched: {len(dup)}; "
              f"taken from after the cutover (not delivered by FinTS): {len(lost)}; FinTS rows without GnuCash match: {used.count(False)}")
        bal = con.execute("SELECT date, amount FROM account_balances WHERE account=? AND type='booked' ORDER BY date DESC LIMIT 1", (key,)).fetchone()
        if bal:
            hist = sum(r["amount"] for r in rows) + sum(a for d, a in fints if d <= bal[0])
            print(f"{key}: bank balance minus (history + FinTS) = {decimal.Decimal(bal[1]) - hist} (0 means the history is complete)")
        if args.dry_run:
            continue
        n = 0
        for r in rows:
            cur = con.execute("INSERT OR IGNORE INTO transactions (key, bank, account, source, booking_date, value_date, amount, currency, "
                              "remote_name, remote_iban, purpose, bank_reference, end_to_end_reference, transaction_text, raw, fetched_at) "
                              "VALUES (?, ?, ?, 'gnucash', ?, '', ?, 'EUR', ?, '', ?, '', '', '', ?, ?)",
                              (r["key"], cfg["bank"], key, r["date"], str(r["amount"]), r["payee"], r["purpose"],
                               json.dumps({"description": r["description"], "memo": r["memo"]}, ensure_ascii=False), now))
            n += cur.rowcount
        con.commit()
        print(f"{key}: {n} rows imported")


if __name__ == "__main__":
    main()
