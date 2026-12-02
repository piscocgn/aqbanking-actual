#!/usr/bin/env python3
"""Fetch transactions via FinTS (aqbanking-cli), store them in SQLite and push new ones to Actual.

The scheduled run never asks for a TAN: it runs aqbanking non-interactive and reports
"approval_needed" instead. A rejected login writes a lock file so that cron can never
collect the three failed attempts that lock the bank access.
"""
import argparse, datetime as dt, decimal, hashlib, json, os, re, sqlite3, subprocess, sys, urllib.parse
from pathlib import Path
import config

DATA = Path(os.environ.get("FINANCE_DATA", "/data"))
CONF = "/conf"                      # AqBanking config directory
PINFILE = "/secrets/pinfile"
ACTUAL_SECRETS = Path("/secrets/actual.json")
CFG = config.load()
BANKS = CFG["banks"]
ACCOUNTS = CFG["accounts"]
FINTS_ACCOUNTS = [a for a, c in ACCOUNTS.items() if c["bank"] in BANKS]


def log_path(bank):
    d = DATA / "logs"
    d.mkdir(mode=0o700, exist_ok=True)
    logs = sorted(d.glob(f"{bank}-*.log"))
    for old in logs[:-150]:   # about three weeks at 7 runs a day
        old.unlink()
    return d / f"{bank}-{dt.datetime.now():%Y%m%d-%H%M%S}.log"


def db_connect(base=DATA):
    con = sqlite3.connect(base / "transactions.sqlite")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS transactions (
        key TEXT PRIMARY KEY, bank TEXT NOT NULL, source TEXT NOT NULL,
        booking_date TEXT NOT NULL, value_date TEXT, amount TEXT NOT NULL, currency TEXT,
        remote_name TEXT, remote_iban TEXT, purpose TEXT, bank_reference TEXT,
        end_to_end_reference TEXT, transaction_text TEXT, raw TEXT NOT NULL,
        fetched_at TEXT NOT NULL, pushed_at TEXT, account TEXT,
        category TEXT, transfer_account TEXT, transfer_key TEXT);
    CREATE TABLE IF NOT EXISTS account_balances (
        account TEXT NOT NULL, date TEXT NOT NULL, type TEXT NOT NULL, amount TEXT NOT NULL,
        currency TEXT, fetched_at TEXT NOT NULL, PRIMARY KEY (account, date, type));
    CREATE TABLE IF NOT EXISTS runs (
        bank TEXT NOT NULL, started_at TEXT NOT NULL, from_date TEXT, result TEXT NOT NULL,
        new_count INTEGER, message TEXT, account TEXT);
    """)
    con.commit()
    return con


# --- AqBanking context file (GWEN DB text format) ---------------------------------------
LINE = re.compile(r'^\s*(char|int)\s+(\w+)=(.*)$')
VALS = re.compile(r'"((?:[^"\\]|\\.)*)"')


def parse_gwen(text):
    root = {"_children": []}
    stack = [root]
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("{"):
            node = {"_name": line[:-1].strip(), "_children": []}
            stack[-1]["_children"].append(node)
            stack.append(node)
        elif line.startswith("}"):
            stack.pop()
        else:
            m = LINE.match(line)
            if m:
                vals = [urllib.parse.unquote(v) for v in VALS.findall(m.group(3))]
                stack[-1][m.group(2)] = vals if len(vals) > 1 else (vals[0] if vals else "")
    return root


def walk(node, name):
    for c in node["_children"]:
        if c.get("_name") == name:
            yield c
        yield from walk(c, name)


def money(v):
    num, _, cur = v.partition(":")
    a, _, b = num.partition("/")
    return decimal.Decimal(a) / decimal.Decimal(b or "1"), cur


def text(v):
    return " ".join(v) if isinstance(v, list) else (v or "")


def ctx_transactions(path):
    tree = parse_gwen(Path(path).read_text(encoding="utf-8", errors="replace"))
    txs, balances = [], []
    for t in walk(tree, "transaction"):
        if "value" not in t or "date" not in t:
            continue
        if t.get("type") == "notedStatement":
            continue   # pending ("vorgemerkt"): booking date is provisional, it comes again once booked
        amount, cur = money(t["value"])
        txs.append({
            "booking_date": t["date"], "value_date": t.get("valutaDate", ""), "amount": amount, "currency": cur,
            "remote_name": text(t.get("remoteName")), "remote_iban": text(t.get("remoteIban")),
            "purpose": text(t.get("purpose")), "bank_reference": text(t.get("bankReference")),
            "end_to_end_reference": text(t.get("endToEndReference")),
            "transaction_text": text(t.get("transactionText")),
            "raw": json.dumps({k: v for k, v in t.items() if not k.startswith("_")}, ensure_ascii=False, sort_keys=True),
        })
    for b in walk(tree, "balance"):
        if "value" in b and "date" in b:
            amount, cur = money(b["value"])
            balances.append({"date": b["date"], "type": text(b.get("type")), "amount": amount, "currency": cur})
    return txs, balances


def with_keys(bank, txs):
    """Stable key per transaction: hash of all fields plus a counter for identical rows."""
    seen = {}
    for t in txs:
        base = "|".join(str(t[k]) for k in ("booking_date", "value_date", "amount", "currency", "remote_iban",
                                            "remote_name", "purpose", "bank_reference", "end_to_end_reference"))
        n = seen.get(base, 0)
        seen[base] = n + 1
        t["key"] = f"{bank}-" + hashlib.sha256(f"{bank}|{base}|{n}".encode()).hexdigest()[:32]
    return txs


# --- fetching ----------------------------------------------------------------------------
def classify(rc, out):
    if "Error reading pinfile" in out:
        return "pinfile_error", "the PIN file could not be parsed, run setup-secrets.sh again"
    if re.search(r"HBCI: 9942|PIN invalid|Bad PIN|9931", out):
        return "login_failed", "bank rejected the login (wrong password or PIN)"
    if re.search(r"[Ll]egitimierung abgelaufen|gesperrt", out):
        return "blocked", "bank requires a login on its website first"
    if re.search(r"HBCI: (3956|9075|9955)|[Ss]tarke Kundenauthentifizierung notwendig|TAN.*(required|needed|erforderlich)", out) \
            or (rc != 0 and re.search(r"noninteractive|non-interactive|Interaction not allowed", out)):
        return "approval_needed", "bank wants an approval in the app, run the manual fetch"
    m = re.search(r"HBCI: (9\d{3}) - ([^\n(]+)", out)
    if m:
        return "bank_error", f"bank error {m.group(1)}: {m.group(2).strip()}"
    if rc != 0:
        return "error", f"aqbanking-cli exit code {rc}"
    return "ok", ""


def fetch_account(con, account, days, interactive):
    acfg = ACCOUNTS[account]
    bank = acfg["bank"]
    cfg = BANKS[bank]
    now = dt.datetime.now().isoformat(timespec="seconds")
    lock = DATA / f"lock-{bank}"
    if lock.exists():
        return {"result": "locked", "message": f"{lock.name} exists after a rejected login; delete it once the password is fixed"}
    aid = acfg["aid"]
    if days is None:
        last = con.execute("SELECT max(booking_date) FROM transactions WHERE account=? AND source='fints'", (account,)).fetchone()[0]
        days = 30 if last is None else max(10, (dt.date.today() - dt.datetime.strptime(last, "%Y%m%d").date()).days + 10)
        days = min(days, cfg["max_days_unattended"])
    from_date = (dt.date.today() - dt.timedelta(days=days)).strftime("%Y%m%d")
    ctx = DATA / "ctx" / f"{account}.ctx"
    ctx.parent.mkdir(mode=0o700, exist_ok=True)
    ctx.unlink(missing_ok=True)
    cmd = ["aqbanking-cli", "-D", CONF, "-P", PINFILE, "-A"] + ([] if interactive else ["-n"]) + [
        "request", f"--aid={aid}"] + (["--balance"] if acfg.get("balance_only") else [
        "--transactions", "--balance", f"--fromdate={from_date}"]) + ["-c", str(ctx)]
    lp = log_path(account)
    if interactive:
        p = subprocess.run(["script", "-q", "-e", "-c", " ".join(map(sh_quote, cmd)), str(lp)])
        out = scrub(lp.read_text(errors="replace").replace("\r", ""))
        lp.write_text(out)
    else:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
        out = scrub(p.stdout + p.stderr)
        lp.write_text(out)
    lp.chmod(0o600)
    result, message = classify(p.returncode, out)
    new = 0
    if result == "ok":
        if not ctx.exists():
            result, message = "error", "no context file written"
        else:
            txs, balances = ctx_transactions(ctx)
            for t in with_keys(acfg["key_ns"], txs):
                cur = con.execute("INSERT OR IGNORE INTO transactions (key, bank, account, source, booking_date, value_date, amount, currency, "
                                  "remote_name, remote_iban, purpose, bank_reference, end_to_end_reference, transaction_text, raw, fetched_at) "
                                  "VALUES (?, ?, ?, 'fints', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                  (t["key"], bank, account, t["booking_date"], t["value_date"], str(t["amount"]), t["currency"], t["remote_name"],
                                   t["remote_iban"], t["purpose"], t["bank_reference"], t["end_to_end_reference"], t["transaction_text"],
                                   t["raw"], now))
                new += cur.rowcount
            for b in balances:
                con.execute("INSERT OR REPLACE INTO account_balances VALUES (?, ?, ?, ?, ?, ?)",
                            (account, b["date"], b["type"], str(b["amount"]), b["currency"], now))
            message = "balance only" if acfg.get("balance_only") else f"{len(txs)} received, {new} new"
    elif result == "login_failed":
        lock.write_text(f"{now} {message}\n")
    con.execute("INSERT INTO runs (bank, started_at, from_date, result, new_count, message, account) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (bank, now, from_date, result, new, message, account))
    con.commit()
    return {"result": result, "new": new, "message": message, "from": from_date}


def balance_adjustment(con, account, acfg, now):
    """balance_only accounts: one row per change, so that the account equals the bank's booked balance.
    Transfers from other accounts (see link_balance_only) count, so the rows cover interest and whatever
    else is not visible. Without any transfer, the first row is the opening balance."""
    bal = con.execute("SELECT date, amount FROM account_balances WHERE account=? AND type='booked' ORDER BY date DESC LIMIT 1",
                      (account,)).fetchone()
    if not bal:
        return None
    key = f"{acfg['key_ns']}-balance-{bal[0]}"
    con.execute("DELETE FROM transactions WHERE key=? AND pushed_at IS NULL", (key,))   # same day again: replace
    rows = [decimal.Decimal(a) for (a,) in con.execute("SELECT amount FROM transactions WHERE account=?", (account,))]
    rows += [-decimal.Decimal(a) for (a,) in con.execute("SELECT amount FROM transactions WHERE transfer_account=?", (account,))]
    diff = decimal.Decimal(bal[1]) - sum(rows)
    if diff == 0:
        return diff
    if con.execute("SELECT 1 FROM transactions WHERE key=?", (key,)).fetchone():
        key += "-" + re.sub(r"\D", "", now)
    con.execute("INSERT INTO transactions (key, bank, account, source, booking_date, amount, currency, remote_name, purpose, raw, "
                "fetched_at) VALUES (?, ?, ?, 'balance', ?, ?, 'EUR', ?, 'booked balance from the bank', '{}', ?)",
                (key, acfg["bank"], account, bal[0], str(diff), "Balance adjustment" if rows else "Opening balance", now))
    return diff


def account_ibans():
    """IBAN -> account key for the balance-only accounts (from the AqBanking account config) and the history
    accounts (from config.toml): transfers to these accounts are recognized by the counter IBAN."""
    out = {c["iban"]: key for key, c in ACCOUNTS.items() if c.get("history")}
    wanted = {c["aid"]: key for key, c in ACCOUNTS.items() if c.get("balance_only")}
    for f in (Path(CONF) / "settings6" / "accounts").glob("*.conf"):
        t = f.read_text(errors="replace")
        uid = re.search(r'^\s*int\s+uniqueId="(\d+)"', t, re.M)
        iban = re.search(r'^\s*char\s+iban="([A-Z0-9]+)"', t, re.M)
        if uid and iban and int(uid.group(1)) in wanted:
            out[iban.group(1)] = wanted[int(uid.group(1))]
    return out


def link_balance_only(con, ibans=None):
    """Rows of other accounts that send money to or receive it from a balance-only or history account become
    transfers to it (transfer_account). The counter IBAN is in remote_iban (FinTS), in the purpose text (rows
    imported from GnuCash) or in the event details (Trade Republic)."""
    ibans = account_ibans() if ibans is None else ibans
    if not ibans:
        return 0
    n = 0
    for key, account, iban, purpose, raw in con.execute(
            "SELECT key, account, remote_iban, purpose, raw FROM transactions WHERE transfer_account IS NULL "
            "AND transfer_key IS NULL AND account IS NOT NULL AND source NOT IN ('balance', 'valuation')").fetchall():
        acfg = ACCOUNTS.get(account, {})
        if acfg.get("balance_only") or acfg.get("history"):
            continue
        target = ibans.get((iban or "").replace(" ", "").upper())
        if not target:
            text = (purpose or "") + " " + (raw if account.startswith("tr-") else "")
            text = text.replace(" ", "").upper()
            target = next((ibans[i] for i in ibans if i in text), None)
        if target:
            con.execute("UPDATE transactions SET transfer_account=? WHERE key=?", (target, key))
            n += 1
    return n


def history_adjustment(con, account, acfg):
    """History accounts: one row that brings the account to 0 (interest and transfers we cannot see). When more
    left the account than went in, it is dated before the first transfer (money paid in before the records),
    otherwise after the last one."""
    key = f"{acfg['key_ns']}-untraced"
    pushed = con.execute("SELECT amount FROM transactions WHERE key=? AND pushed_at IS NOT NULL", (key,)).fetchone()
    con.execute("DELETE FROM transactions WHERE key=? AND pushed_at IS NULL", (key,))
    flows = [(d, decimal.Decimal(a)) for d, a in con.execute(
        "SELECT booking_date, amount FROM transactions WHERE account=? AND key != ?", (account, key))]
    flows += [(d, -decimal.Decimal(a)) for d, a in con.execute(
        "SELECT booking_date, amount FROM transactions WHERE transfer_account=?", (account,))]
    if not flows:
        return None
    total = sum(a for _, a in flows)
    if pushed:   # already in Actual; history does not change, so only report a difference
        return decimal.Decimal(pushed[0])
    rest = -total
    if rest == 0:
        return rest
    dates = sorted(d for d, _ in flows)
    day = ((dt.datetime.strptime(dates[0], "%Y%m%d") - dt.timedelta(days=1)).strftime("%Y%m%d") if rest > 0 else dates[-1])
    con.execute("INSERT INTO transactions (key, bank, account, source, booking_date, amount, currency, remote_name, purpose, raw, "
                "fetched_at) VALUES (?, 'history', ?, 'balance', ?, ?, 'EUR', 'Not traced', ?, '{}', ?)",
                (key, account, day, str(rest),
                 "paid in before the first known transfer" if rest > 0 else "interest or transfers via accounts we do not see",
                 dt.datetime.now().isoformat(timespec="seconds")))
    return rest


def pin_values():
    """The PINs from the PIN file, to redact them from logs (defense in depth next to dropping buffer dumps)."""
    try:
        text = Path(PINFILE).read_text(errors="replace")
    except OSError:
        return []
    vals = [m.group(1).replace('\\"', '"').replace("\\\\", "\\")
            for m in re.finditer(r'^\s*PIN_\S+\s*=\s*"((?:[^"\\]|\\.)*)"', text, re.M)]
    return sorted((v for v in vals if len(v) >= 4), key=len, reverse=True)


def scrub(out):
    """Drop GWEN buffer dumps (they can contain the parsed PIN file) and anything after them in a block,
    drop lines that look like PIN file entries, and replace the PINs themselves."""
    keep, skip = [], False
    for line in out.splitlines():
        if "Buffer" in line and ":" in line or line.strip().startswith(("Flags ", "Mode ", "Bookmarks", "Data:", "String size")):
            skip = True
        if skip and not line.startswith((" ", "\t")) and not line.strip().startswith(("Buffer", "Flags", "Mode", "Bookmarks", "Data:", "String size")):
            skip = False
        if not skip and not re.search(r"\bPIN_\d+_", line):
            keep.append(line)
    text = "\n".join(keep) + "\n"
    for v in pin_values():
        text = text.replace(v, "***")
    return text


def sh_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


# --- Actual ------------------------------------------------------------------------------
def actual_settings():
    """Passwords from secrets/actual.json; url and budget from config.toml (or, if missing there, the secrets file)."""
    sec = json.loads(ACTUAL_SECRETS.read_text())
    sec.update({k: CFG["actual"][k] for k in ("url", "budget") if k in CFG["actual"]})
    return sec


def push_to_actual(con, actual=None, dry_run=False):
    """Push unpushed rows. With `actual` given (an open Actual instance) it is used and left open.
    dry_run: build everything in the local copy of the budget but never sync it to the server."""
    from actual import Actual
    sec = actual_settings()
    if actual is not None:
        return _push(con, actual, dry_run)
    with Actual(sec["url"], password=sec["password"], file=sec["budget"], encryption_password=sec["encryption_password"]) as a:
        return _push(con, a, dry_run)


def _push(con, a, dry_run=False):
    from actual.queries import get_accounts, get_transactions, create_transaction
    rows = con.execute("SELECT key, account, booking_date, amount, remote_name, purpose, transaction_text, category, "
                       "transfer_account, transfer_key FROM transactions "
                       "WHERE pushed_at IS NULL ORDER BY booking_date, key").fetchall()
    accounts = {acc.name: acc for acc in get_accounts(a.session)}
    for cfg in ACCOUNTS.values():
        used = any(cfg["actual"] in (ACCOUNTS[r[1]]["actual"], ACCOUNTS.get(r[8], {}).get("actual")) for r in rows)
        if cfg["actual"] not in accounts and (used or cfg.get("balance_only")):
            from actual.queries import create_account
            accounts[cfg["actual"]] = create_account(a.session, cfg["actual"], off_budget=cfg.get("off_budget", False))
    by_fid = {t.financial_id: t for t in get_transactions(a.session) if t.financial_id}
    existing = set(by_fid)
    total, batch, links = 0, [], []

    def flush():
        if dry_run:
            batch.clear()
            return
        a.commit()
        now = dt.datetime.now().isoformat(timespec="seconds")
        con.executemany("UPDATE transactions SET pushed_at=? WHERE key=?", [(now, k) for k in batch])
        con.commit()
        batch.clear()

    def get_cat(name):
        if name not in categories:
            from actual.queries import get_or_create_category
            categories[name] = get_or_create_category(a.session, name, CFG["actual"]["category_group"])
        return categories[name]

    categories, created, transfers = {}, [], 0
    for key, account, bdate, amount, remote, purpose, ttext, category, t_account, t_key in rows:
        acc = accounts[ACCOUNTS[account]["actual"]]
        day = dt.datetime.strptime(bdate, "%Y%m%d").date()
        if key not in existing and t_account:
            # cash <-> depot: both sides at once; the on-budget side carries the category (money leaves the budget)
            from actual.queries import create_transfer
            dest = accounts[ACCOUNTS[t_account]["actual"]]
            amt = decimal.Decimal(amount)
            src_t, dst_t = (create_transfer(a.session, day, acc, dest, -amt, notes=purpose or "") if amt < 0
                            else create_transfer(a.session, day, dest, acc, amt, notes=purpose or ""))
            own, other = (src_t, dst_t) if amt < 0 else (dst_t, src_t)
            own.financial_id, other.financial_id = key, f"{key}-{t_account}"
            own.cleared = other.cleared = True
            if category:
                own.category_id = get_cat(category).id
            transfers += 1
        elif key not in existing:
            import payees
            name, prefix = payees.display_payee(remote, purpose)
            payee = (name or ttext or "Unknown")[:200]
            if prefix:
                purpose = f"{prefix} | {purpose}" if purpose else prefix
            cat = get_cat(category) if category else None
            t = create_transaction(a.session, day, acc, payee=payee,
                                   notes=purpose or "", category=cat, amount=decimal.Decimal(amount), imported_id=key,
                                   cleared=True, imported_payee=payee)
            by_fid[key] = t
            if t_key:
                links.append((t, t_key, acc))
            else:
                created.append(t)
        batch.append(key)
        total += 1
        if len(batch) >= 1000:
            flush()
    a.session.flush()
    linked, link_missing = 0, 0
    for t, other_key, acc in links:   # TR <-> FinTS account: turn both existing rows into one transfer
        other = by_fid.get(other_key)
        if other is None:
            link_missing += 1
            created.append(t)
            continue
        other_acc = next(x for x in accounts.values() if x.id == other.acct)
        t.payee_id, other.payee_id = other_acc.payee.id, acc.payee.id
        t.transferred_id, other.transferred_id = other.id, t.id
        t.category_id = other.category_id = None   # transfers between on-budget accounts have no category
        linked += 1
    late = 0
    for key, t_account, amount, bdate, purpose in con.execute(
            "SELECT key, transfer_account, amount, booking_date, purpose FROM transactions "
            "WHERE transfer_account IS NOT NULL AND pushed_at IS NOT NULL").fetchall():
        t = by_fid.get(key)
        if t is None or t.transferred_id or f"{key}-{t_account}" in by_fid:
            continue
        # pushed as a plain row before the target account was known: add the other side and link both
        dest = accounts[ACCOUNTS[t_account]["actual"]]
        own_acc = next(x for x in accounts.values() if x.id == t.acct)
        m = create_transaction(a.session, dt.datetime.strptime(bdate, "%Y%m%d").date(), dest, payee="",
                               notes=purpose or "", amount=-decimal.Decimal(amount), imported_id=f"{key}-{t_account}", cleared=True)
        t.payee_id, m.payee_id = dest.payee.id, own_acc.payee.id
        t.transferred_id, m.transferred_id = m.id, t.id
        if not ACCOUNTS[t_account].get("off_budget"):
            t.category_id = None   # transfers between on-budget accounts have no category
        by_fid[m.financial_id] = m
        late += 1
    opening = opening_balances(con, a.session, accounts, existing)
    if created:   # categorize new rows with the rules stored in Actual (editable there)
        a.session.flush()
        a.run_rules([t for t in created if not t.category_id], strict=False)
    a.session.flush()
    closed = 0
    for cfg in ACCOUNTS.values():   # history accounts end at 0: close them
        acc = accounts.get(cfg["actual"])
        if cfg.get("history") and acc is not None and not acc.closed:
            txs = get_transactions(a.session, account=acc)
            if txs and sum(t.get_amount() for t in txs) == 0:
                acc.closed = 1
                closed += 1
    flush()
    msg = f"{total} pushed, {transfers} account transfers, {linked} linked to bank rows"
    if late:
        msg += f", {late} pushed rows turned into transfers"
    if closed:
        msg += f", {closed} history accounts closed"
    if link_missing:
        msg += f" ({link_missing} link targets not in Actual)"
    msg += f", opening balances: {opening}"
    if dry_run:
        msg = "DRY RUN, nothing synced: " + msg
    return {"result": "ok", "message": msg, "pushed": total}


def opening_balances(con, session, accounts, existing):
    """One 'Opening balance' transaction per account so that Actual shows the bank's booked balance."""
    from actual.queries import get_transactions, create_transaction
    done = []
    for account, cfg in ACCOUNTS.items():
        if cfg.get("no_opening") or cfg["actual"] not in accounts:
            continue
        bal = con.execute("SELECT date, amount FROM account_balances WHERE account=? AND type='booked' ORDER BY date DESC LIMIT 1",
                          (account,)).fetchone()
        first = con.execute("SELECT min(booking_date) FROM transactions WHERE account=?", (account,)).fetchone()[0]
        if not bal or not first:
            continue
        total = sum(decimal.Decimal(r[0]) for r in con.execute(
            "SELECT amount FROM transactions WHERE account=? AND booking_date<=?", (account, bal[0])))
        amount = decimal.Decimal(bal[1]) - total
        day = dt.datetime.strptime(first, "%Y%m%d").date() - dt.timedelta(days=1)
        oid = f"opening-{account}"
        acc = accounts[cfg["actual"]]
        found = [t for t in get_transactions(session, account=acc) if t.financial_id == oid]
        if found:
            found[0].set_amount(amount)
            found[0].set_date(day)
        elif amount == 0:   # complete history (e.g. Trade Republic): no opening balance needed
            continue
        else:
            create_transaction(session, day, acc, payee="Opening balance", notes="calculated from the booked bank balance",
                               amount=amount, imported_id=oid, cleared=True)
        done.append(account)
    return ",".join(done) or "none"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bank", choices=["all", *BANKS, *(["tr"] if CFG["traderepublic"] else [])], default="all",
                    help="all = every FinTS bank, plus Trade Republic when [traderepublic] enabled = true")
    ap.add_argument("--account", choices=FINTS_ACCOUNTS)
    ap.add_argument("--dry-run", action="store_true",
                    help="work on a copy of the SQLite file and never sync to Actual (TR session cookies are not rewritten)")
    ap.add_argument("--days", type=int, help="fetch this many days back (default: since the last fetch)")
    ap.add_argument("--interactive", action="store_true", help="allow prompts (TAN approval, certificate)")
    ap.add_argument("--no-actual", action="store_true")
    ap.add_argument("--push-only", action="store_true", help="skip the banks, only push pending rows to Actual")
    args = ap.parse_args()
    os.umask(0o077)
    base = DATA
    if args.dry_run:   # never touch the real SQLite file: rows written here must not be pushed by the next cron run
        import shutil, tempfile
        base = Path(tempfile.mkdtemp())
        shutil.copy(DATA / "transactions.sqlite", base / "transactions.sqlite")
    con = db_connect(base)
    status = {"time": dt.datetime.now().isoformat(timespec="seconds"), "banks": {}}
    todo = [args.account] if args.account else [a for a in FINTS_ACCOUNTS if args.bank in ("all", ACCOUNTS[a]["bank"])]
    tr_cfg = CFG["traderepublic"] or {}
    with_tr = bool(tr_cfg) and not args.account and (args.bank == "tr" or (args.bank == "all" and tr_cfg.get("enabled", False)))
    if args.push_only:
        todo, with_tr = [], False
    failed_banks = set()
    for account in todo:
        bank = ACCOUNTS[account]["bank"]
        if bank in failed_banks:   # never try a rejected login again in this run; other banks go on
            status["banks"][account] = {"result": "locked", "message": f"skipped after the rejected {bank} login"}
            continue
        try:
            status["banks"][account] = fetch_account(con, account, args.days, args.interactive)
        except Exception as e:  # keep the other accounts going
            status["banks"][account] = {"result": "error", "message": f"{type(e).__name__}: {e}"}
        if status["banks"][account]["result"] in ("login_failed", "locked"):
            failed_banks.add(bank)
    if with_tr:
        try:
            import tr as trmod
            status["banks"]["tr"] = trmod.fetch(con, interactive=args.interactive, days=args.days, dry_run=args.dry_run)
            con.commit()
        except Exception as e:
            status["banks"]["tr"] = {"result": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    balance_accounts = [a for a in todo if ACCOUNTS[a].get("balance_only") and status["banks"].get(a, {}).get("result") == "ok"]
    linked = link_balance_only(con)
    for account, acfg in ACCOUNTS.items():
        if acfg.get("history"):
            history_adjustment(con, account, acfg)
    con.commit()
    if balance_accounts:
        now = dt.datetime.now().isoformat(timespec="seconds")
        for account in balance_accounts:
            adj = balance_adjustment(con, account, ACCOUNTS[account], now)
            status["banks"][account]["message"] = ("balance only, " + ("no booked balance received" if adj is None else f"adjustment {adj:+}")
                                                   + (f", {linked} transfers linked" if linked else ""))
        con.commit()
    if not args.no_actual:
        try:
            status["actual"] = push_to_actual(con, dry_run=args.dry_run)
        except Exception as e:
            status["actual"] = {"result": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    if not args.dry_run:
        if args.push_only:   # keep the result of the last bank run, so a manual push does not hide an error
            try:
                status["banks"] = json.loads((DATA / "status.json").read_text()).get("banks", {})
            except (OSError, ValueError):
                pass
        (DATA / "status.json").write_text(json.dumps(status, indent=1))
    for name, s in {**status["banks"], "actual": status.get("actual", {"result": "ok"})}.items():
        print(f"{name}: {s['result']} {s.get('message', '')}")
    sys.exit(0 if all(s["result"] == "ok" for s in [*status["banks"].values(), status.get("actual", {"result": "ok"})]) else 10)


if __name__ == "__main__":
    main()
