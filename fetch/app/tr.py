"""Trade Republic via pytr (unofficial API, experimental): timeline + portfolio into the SQLite rows
that fetch.py pushes to Actual.

Accounts: "tr-cash" (settlement account, on budget) and "tr-depot" (off budget).
Mapping rules (checked against a real account: they reproduce the TR cash balance to the cent):
- only EXECUTED events with an EUR amount != 0
- saveback and the private-markets "1 % Bonus" are paid by TR, so they go to the depot only
- buys/sells (savings plans, round-ups, orders) are cash <-> depot transfers, category "Sparen/Investieren"
- the ATM fee is only in the details ("Gebühr"), so it becomes an extra cash row
- bank transfers are linked to the matching row of a FinTS account (same amount, opposite sign, +-5 days)
- the depot gets one value-adjustment row per run so that its balance equals the portfolio value

Only the session cookies are stored (/data/tr/cookies.txt); the PIN is asked for on login only.
"""
import asyncio, datetime as dt, decimal, json, os, sys, time
from pathlib import Path
import config

TR_DIR = Path(os.environ.get("FINANCE_DATA", "/data")) / "tr"
COOKIES = TR_DIR / "cookies.txt"
PHONE = TR_DIR / "phone"
INVEST = {"TRADING_SAVINGSPLAN_EXECUTED", "SAVINGS_PLAN_EXECUTED", "SAVINGS_PLAN_INVOICE_CREATED",
          "SPARE_CHANGE_AGGREGATE", "ORDER_EXECUTED", "TRADE_INVOICE", "PRIVATE_MARKET_FUND_TRADE_EXECUTED"}
BANK_TRANSFER = {"BANK_TRANSACTION_INCOMING", "BANK_TRANSACTION_OUTGOING", "PAYMENT_INBOUND", "PAYMENT_OUTBOUND",
                 "PAYMENT_INBOUND_SEPA_DIRECT_DEBIT"}
# category by event type; card payments are left to the payee rules in Actual.
# The names come from [traderepublic.categories] in config.toml.
EVENT_KIND = {
    "INTEREST_PAYOUT": "income", "INTEREST_PAYOUT_CREATED": "income",
    "SSP_CORPORATE_ACTION_CASH": "income", "CREDIT": "income",
    "CARD_ATM_WITHDRAWAL": "cash", "CARD_ORDER_FEE": "fees",
    "PRE_DETERMINED_TAX_BASE": "tax", "TAX_REFUND": "tax",
}
DEFAULT_CATEGORIES = {"invest": "Investments", "income": "Interest & Dividends", "cash": "Cash",
                      "fees": "Bank fees", "tax": "Taxes"}
D = decimal.Decimal


def categories():
    tr = config.load()["traderepublic"] or {}
    return {**DEFAULT_CATEGORIES, **tr.get("categories", {})}


def _api(pin="unused"):
    from pytr.api import TradeRepublicApi
    return TradeRepublicApi(phone_no=PHONE.read_text().strip(), pin=pin, save_cookies=True,
                            cookies_file=str(COOKIES), waf_token=None, use_v2_login=True)


def login():
    """Interactive login: PIN (not stored), authenticator code if needed, then confirm in the TR app."""
    from getpass import getpass
    TR_DIR.mkdir(mode=0o700, exist_ok=True)
    if not PHONE.exists():
        PHONE.write_text(input("TR phone number (+49..., without the leading 0): ").strip() + "\n")
    tr = _api()
    if tr.resume_websession():
        print("TR session still valid.")
        return tr
    pin = getpass("TR PIN (hidden, not stored): ")
    if not (pin.isdigit() and len(pin) == 4):
        sys.exit("PIN must be 4 digits; nothing sent")
    tr = _api(pin)
    tr.initiate_weblogin()
    if tr.weblogin_needs_authenticator:
        tr.complete_weblogin(input("Authenticator code: ").strip())
        # pytr 0.4.10 does not wait on this path (pytr issue #393): TR also wants the popup accepted in the app
        print(">>> Accept the login popup in the Trade Republic app <<<")
        tr._await_weblogin_confirmation()
    else:
        print("Confirm the login in the Trade Republic app ...")
        tr.complete_weblogin(None)
    tr.save_websession()
    return tr


def _session(interactive, save):
    if interactive:
        return login()
    if not (PHONE.exists() and COOKIES.exists()):
        return None
    tr = _api()
    if not tr.resume_websession():
        return None
    if save:
        tr.save_websession()   # keep cookies TR refreshed
    return tr


def _detail(e, title):
    for s in (e.get("details") or {}).get("sections") or []:
        for it in s.get("data") or [] if isinstance(s.get("data"), list) else []:
            if isinstance(it, dict) and it.get("title") == title:
                d = it.get("detail") or {}
                return d.get("text") if isinstance(d, dict) else str(d)
    return None


def _euro(text):
    """'1,00 €' -> Decimal('1.00'); None for 'Kostenlos' or anything else."""
    if not text:
        return None
    t = text.replace("€", "").replace("EUR", "").replace("\xa0", "").strip().replace(".", "").replace(",", ".")
    try:
        return D(t)
    except decimal.InvalidOperation:
        return None


def map_events(events, cats=None):
    """TR timeline events -> row dicts (account, key, date, amount, payee, purpose, category, transfer_account)."""
    cats = cats or DEFAULT_CATEGORIES
    rows = []
    for e in events:
        a = e.get("amount") or {}
        if e.get("status") != "EXECUTED" or e.get("deleted") or a.get("value") is None or a.get("currency") != "EUR":
            continue
        amount = D(str(a["value"]))
        if amount == 0:
            continue
        t, title, sub = e.get("eventType"), (e.get("title") or "").strip(), (e.get("subtitle") or "").strip()
        day = e["timestamp"][:10].replace("-", "")
        base = dict(key=f"tr-{e['id']}", date=day, payee=title or t, purpose=sub, event_type=t, category=None,
                    transfer_account=None, raw=json.dumps(e, ensure_ascii=False))
        if t == "SAVEBACK_AGGREGATE" or (t == "PRIVATE_MARKET_FUND_TRADE_EXECUTED" and sub == "1 % Bonus"):
            rows.append({**base, "account": "tr-depot", "amount": abs(amount),
                         "payee": "Saveback" if t == "SAVEBACK_AGGREGATE" else "Trade Republic Bonus",
                         "purpose": f"{title} ({sub})"})
        elif t in INVEST:
            rows.append({**base, "account": "tr-cash", "amount": amount, "transfer_account": "tr-depot",
                         "category": cats["invest"], "purpose": f"{title} ({sub})" if sub else title})
        else:
            rows.append({**base, "account": "tr-cash", "amount": amount, "category": cats.get(EVENT_KIND.get(t))})
            if t == "CARD_ATM_WITHDRAWAL":
                fee = _euro(_detail(e, "Gebühr"))
                if fee:
                    rows.append({**base, "key": f"tr-{e['id']}-fee", "account": "tr-cash", "amount": -fee,
                                 "payee": "Trade Republic", "purpose": f"Gebühr Geldautomat ({title})",
                                 "category": cats["fees"]})
    return rows


def match_bank(con, rows):
    """Link TR bank transfers to the FinTS row with the opposite amount within 5 days (each bank row once)."""
    bank = [(k, acc, dt.datetime.strptime(d, "%Y%m%d").date(), D(m), (rn or "") + " " + (p or ""))
            for k, acc, d, m, rn, p in con.execute(
                "SELECT key, account, booking_date, amount, remote_name, purpose FROM transactions "
                "WHERE account NOT LIKE 'tr-%' AND source NOT IN ('balance', 'valuation')")]
    used = {r[0] for r in con.execute("SELECT transfer_key FROM transactions WHERE transfer_key IS NOT NULL")}
    stats = {"linked": 0, "ambiguous_resolved": 0, "unmatched": 0}
    for r in rows:
        if r["event_type"] not in BANK_TRANSFER or r.get("transfer_key"):
            continue
        d = dt.datetime.strptime(r["date"], "%Y%m%d").date()
        cand = [b for b in bank if b[3] == -r["amount"] and abs((b[2] - d).days) <= 5 and b[0] not in used]
        if not cand:
            stats["unmatched"] += 1
            continue
        if len(cand) > 1:
            stats["ambiguous_resolved"] += 1
            cand.sort(key=lambda b: ("trade republic" not in b[4].lower(), abs((b[2] - d).days)))
        r["transfer_key"] = cand[0][0]
        used.add(cand[0][0])
        stats["linked"] += 1
    return stats


def _portfolio(tr):
    from pytr.portfolio import Portfolio
    p = Portfolio(tr)
    asyncio.run(p.portfolio_loop())
    value = sum(D(str(pos["netValue"])) for pos in p.positions)
    return value, D(str(p.cash[0]["amount"]))


def _timeline(tr, days):
    from pytr.timeline import Timeline
    not_before = 0 if days is None else time.time() - days * 86400
    tl = Timeline(tr, TR_DIR, not_before=not_before, store_event_database=False)
    asyncio.run(tl.tl_loop())
    return tl.events


def store(con, rows):
    now = dt.datetime.now().isoformat(timespec="seconds")
    new = 0
    for r in rows:
        cur = con.execute(
            "INSERT OR IGNORE INTO transactions (key, bank, source, booking_date, amount, currency, remote_name, purpose,"
            " transaction_text, raw, fetched_at, account, category, transfer_account, transfer_key)"
            " VALUES (?, 'tr', 'pytr', ?, ?, 'EUR', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (r["key"], r["date"], str(r["amount"]), r["payee"], r["purpose"], r["event_type"], r["raw"], now,
             r["account"], r["category"], r["transfer_account"], r.get("transfer_key")))
        new += cur.rowcount
    return new


def value_adjustment(con, account, value, today, purpose, prefix=None, source="pytr"):
    """One value-adjustment row per day so that the account balance in Actual equals `value`.
    Once today's row is in Actual, later runs of the same day leave it (None); the next day catches up."""
    prefix = prefix or f"{account}-value"
    if con.execute("SELECT 1 FROM transactions WHERE key LIKE ? AND pushed_at IS NOT NULL",
                   (f"{prefix}-{today}%",)).fetchone():
        return None
    key = f"{prefix}-{today}"
    con.execute("DELETE FROM transactions WHERE key=? AND pushed_at IS NULL", (key,))   # before summing: replaced below
    cur = sum(D(a) for (a,) in con.execute("SELECT amount FROM transactions WHERE account=?", (account,)))
    cur += sum(D(a) for (a,) in con.execute(
        "SELECT amount FROM transactions WHERE transfer_account=?", (account,))) * -1
    diff = value - cur
    if diff == 0:
        return D(0)
    con.execute("INSERT INTO transactions (key, bank, source, booking_date, amount, currency, remote_name, purpose,"
                " transaction_text, raw, fetched_at, account) VALUES (?, ?, ?, ?, ?, 'EUR', 'Wertänderung', ?,"
                " 'DEPOT_VALUE', '{}', ?, ?)",
                (key, "tr" if account.startswith("tr-") else "position", source, today, str(diff), purpose,
                 dt.datetime.now().isoformat(timespec="seconds"), account))
    return diff


def depot_adjustment(con, value, today):
    return value_adjustment(con, "tr-depot", value, today, "Depotwert laut Trade Republic", prefix="tr-depot-value")


def quote(tr, isin, exchange="LSX"):
    """Last price of a security (Lang & Schwarz by default) through the logged-in TR session."""
    async def run():
        sub_id = await tr.ticker(isin, exchange=exchange)
        while True:
            sid, _, resp = await tr.recv()
            if sid == sub_id:
                await tr.unsubscribe(sub_id)
                return resp
    resp = asyncio.run(asyncio.wait_for(run(), 30))
    return D(str((resp.get("last") or {}).get("price")))


def position_adjustments(con, tr, today):
    """Position accounts (config: isin + shares): value = shares x last price, adjusted once a day."""
    out = []
    for account, c in config.load()["accounts"].items():
        if not c.get("position"):
            continue
        try:
            price = quote(tr, c["isin"])
            shares = D(c["shares"])
            adj = value_adjustment(con, account, (shares * price).quantize(D("0.01")), today,
                                   f"{c['shares']} x {price} EUR ({c['isin']}, Lang & Schwarz via Trade Republic)",
                                   source="valuation")
            out.append(f"{account} {'done today' if adj is None else format(adj, '+')}")
        except Exception as e:   # a missing quote must not break the TR fetch
            out.append(f"{account} no quote ({type(e).__name__})")
    return out


def fetch(con, interactive=False, days=None, dry_run=False):
    """Returns the status dict for status.json. days=None: since the last TR fetch minus 30 days (all on the first run)."""
    tr = _session(interactive, save=not dry_run)
    if tr is None:
        return {"result": "login_needed", "message": "TR session expired, run: ./fetch.sh --interactive --bank tr"}
    if days is None:
        last = con.execute("SELECT max(started_at) FROM runs WHERE bank='tr' AND result='ok'").fetchone()[0]
        days = None if last is None else (dt.datetime.now() - dt.datetime.fromisoformat(last)).days + 30
    events = _timeline(tr, days)
    value, cash = _portfolio(tr)
    rows = map_events(events, categories())
    links = match_bank(con, rows)
    new = store(con, rows)
    today = dt.date.today().strftime("%Y%m%d")
    con.execute("INSERT OR REPLACE INTO account_balances VALUES ('tr-cash', ?, 'booked', ?, 'EUR', ?)",
                (today, str(cash), dt.datetime.now().isoformat(timespec="seconds")))
    adj = depot_adjustment(con, value, today)
    cash_rows = sum(D(a) for (a,) in con.execute("SELECT amount FROM transactions WHERE account='tr-cash'"))
    status = {"result": "ok", "new": new, "events": len(events), "links": links,
              "message": f"{new} new, cash check {cash - cash_rows:+} (0 = complete history), depot adjustment {'done today' if adj is None else format(adj, '+')}"}
    positions = position_adjustments(con, tr, today)
    if positions:
        status["message"] += ", positions: " + ", ".join(positions)
    con.execute("INSERT INTO runs (bank, started_at, from_date, result, new_count, message, account) VALUES "
                "('tr', ?, ?, 'ok', ?, ?, 'tr-cash')",
                (dt.datetime.now().isoformat(timespec="seconds"), str(days), new, status["message"]))
    return status
