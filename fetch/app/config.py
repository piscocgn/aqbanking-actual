"""Load config.toml (path from $FINANCE_CONFIG, default /config/config.toml).

ACCOUNTS maps an account key to a dict with the keys used by fetch.py and tr.py:
bank, aid (AqBanking account id, FinTS only), actual (account name in Actual), key_ns (prefix of the
row keys), off_budget, no_opening, balance_only (the bank offers no transactions for the account, e.g. a
fixed-term deposit: only the balance is fetched and changes become adjustment rows).
history (an account without online access, given by its IBAN: rebuilt from the transfers of the other
accounts and closed), position (shares held elsewhere, e.g. an employee share plan: isin + shares, valued
once a day with the Trade Republic quote, off budget). The Trade Republic accounts are always "tr-cash" and "tr-depot".
"""
import os, re, tomllib
from pathlib import Path

PATH = Path(os.environ.get("FINANCE_CONFIG", "/config/config.toml"))


def load(path=PATH):
    cfg = tomllib.loads(Path(path).read_text())
    for section in ("banks", "accounts"):
        for key in cfg.get(section, {}):
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", key):   # keys are used in file names
                raise SystemExit(f"config: invalid key [{section}.{key}], use a-z, 0-9, - and _")
    banks = {k: {"blz": str(v["blz"]), "max_days_unattended": int(v.get("max_days_unattended", 85))}
             for k, v in cfg.get("banks", {}).items()}
    if "tr" in banks:
        raise SystemExit("config: the bank key 'tr' is reserved for Trade Republic")
    accounts = {}
    for key, a in cfg.get("accounts", {}).items():
        if "bank" not in a and "isin" in a:   # shares held elsewhere, valued with the Trade Republic quote
            accounts[key] = {"bank": "position", "position": True, "isin": a["isin"].strip().upper(),
                             "shares": str(a["shares"]), "actual": a["actual"], "key_ns": a.get("key_prefix", key),
                             "off_budget": True, "no_opening": True}
            continue
        if "bank" not in a and "iban" in a:   # former account without online access, rebuilt from transfers
            accounts[key] = {"bank": "history", "history": True, "iban": a["iban"].replace(" ", "").upper(),
                             "actual": a["actual"], "key_ns": a.get("key_prefix", key),
                             "off_budget": bool(a.get("off_budget", False)), "no_opening": True}
            continue
        if a.get("bank") not in banks:
            raise SystemExit(f"config: account {key} refers to unknown bank {a['bank']}")
        if key.startswith("tr-"):
            raise SystemExit(f"config: account keys starting with 'tr-' are reserved ({key})")
        balance_only = bool(a.get("balance_only", False))
        accounts[key] = {"bank": a["bank"], "aid": int(a["aqbanking_id"]), "actual": a["actual"],
                         "key_ns": a.get("key_prefix", key), "off_budget": bool(a.get("off_budget", False)),
                         "balance_only": balance_only, "no_opening": balance_only}
    tr = cfg.get("traderepublic")
    if tr:
        accounts["tr-cash"] = {"bank": "tr", "actual": tr.get("cash_account", "Trade Republic")}
        accounts["tr-depot"] = {"bank": "tr", "actual": tr.get("depot_account", "Trade Republic Depot"),
                                "off_budget": True, "no_opening": True}
    actual = {"category_group": "Imported", **cfg.get("actual", {})}
    return {"banks": banks, "accounts": accounts, "actual": actual, "traderepublic": tr}
