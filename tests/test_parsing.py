"""Offline tests with synthetic data. Run: python3 -m unittest discover -s tests"""
import decimal, os, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["FINANCE_CONFIG"] = str(ROOT / "config.example.toml")
os.environ["FINANCE_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(ROOT / "fetch" / "app"))

import config, fetch, payees, tr  # noqa: E402

D = decimal.Decimal

CTX = """
accountInfoList {
  accountInfo {
    transactionList {
      transaction {
        char date="20261120"
        char valutaDate="20261121"
        char value="-1234/100:EUR"
        char remoteName="REWE%20Markt"
        char remoteIban="DE00123456780000000000"
        char purpose="Einkauf" "Filiale 1"
      }
      transaction {
        char type="notedStatement"
        char date="20261125"
        char value="-5/1:EUR"
      }
      transaction {
        char date="20261122"
        char value="250000/100:EUR"
        char remoteName="Employer"
        char purpose="Salary"
      }
    }
    balanceList {
      balance {
        char date="20261125"
        char type="booked"
        char value="100000/100:EUR"
      }
    }
  }
}
"""


class ConfigTest(unittest.TestCase):
    def test_example_config(self):
        c = config.load(ROOT / "config.example.toml")
        self.assertEqual(c["banks"]["mybank"]["blz"], "12345678")
        self.assertEqual(c["accounts"]["giro"]["aid"], 1)
        self.assertEqual(c["accounts"]["giro"]["key_ns"], "giro")
        self.assertIsNone(c["traderepublic"])
        self.assertEqual(fetch.FINTS_ACCOUNTS, ["giro", "savings"])


class AqBankingTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "x.ctx"
        self.path.write_text(CTX)

    def test_context_file(self):
        txs, balances = fetch.ctx_transactions(self.path)
        self.assertEqual(len(txs), 2)   # the pending ("notedStatement") row is skipped
        self.assertEqual(txs[0]["amount"], D("-12.34"))
        self.assertEqual(txs[0]["remote_name"], "REWE Markt")
        self.assertEqual(txs[0]["purpose"], "Einkauf Filiale 1")
        self.assertEqual(balances, [{"date": "20261125", "type": "booked", "amount": D("1000"), "currency": "EUR"}])

    def test_keys_are_stable_and_unique(self):
        txs, _ = fetch.ctx_transactions(self.path)
        twin = dict(txs[0])
        k1 = [t["key"] for t in fetch.with_keys("giro", [dict(t) for t in txs] + [twin])]
        k2 = [t["key"] for t in fetch.with_keys("giro", [dict(t) for t in txs] + [dict(twin)])]
        self.assertEqual(k1, k2)
        self.assertEqual(len(set(k1)), 3)   # identical rows get a counter

    def test_classify(self):
        self.assertEqual(fetch.classify(1, "HBCI: 9942 - PIN falsch")[0], "login_failed")
        self.assertEqual(fetch.classify(1, "HBCI: 3956 - Starke Kundenauthentifizierung notwendig")[0], "approval_needed")
        self.assertEqual(fetch.classify(0, "")[0], "ok")

    def test_scrub_drops_buffer_dumps(self):
        out = fetch.scrub("line one\nBuffer: abc\n  PIN_1_2 = \"secret\"\nline two\n")
        self.assertNotIn("secret", out)
        self.assertIn("line two", out)

    def test_scrub_redacts_pins(self):
        pinfile = Path(tempfile.mkdtemp()) / "pinfile"
        pinfile.write_text('PIN_12345678_user = "s3cr\\"et"\n')
        saved, fetch.PINFILE = fetch.PINFILE, str(pinfile)
        try:
            out = fetch.scrub('error near s3cr"et\nPIN_12345678_user = "x"\nok\n')
        finally:
            fetch.PINFILE = saved
        self.assertNotIn('s3cr"et', out)
        self.assertNotIn("PIN_12345678", out)
        self.assertIn("***", out)
        self.assertIn("ok", out)

    def test_config_rejects_path_like_keys(self):
        bad = Path(tempfile.mkdtemp()) / "c.toml"
        bad.write_text('[banks."../x"]\nblz = "1"\n')
        with self.assertRaises(SystemExit):
            config.load(bad)

    def test_schema(self):
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        cols = {r[1] for r in con.execute("PRAGMA table_info(transactions)")}
        self.assertTrue({"account", "category", "transfer_account", "transfer_key"} <= cols)


class BalanceOnlyTest(unittest.TestCase):
    def test_adjustments(self):
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        acfg = {"bank": "mybank", "key_ns": "fixed", "balance_only": True}
        def balance(date, amount):
            con.execute("INSERT OR REPLACE INTO account_balances VALUES ('fixed', ?, 'booked', ?, 'EUR', 'now')", (date, amount))
        balance("20261201", "1000")
        self.assertEqual(fetch.balance_adjustment(con, "fixed", acfg, "2026-12-01T06:00:00"), D(1000))
        # again before the push: the unpushed row is replaced, not doubled
        self.assertEqual(fetch.balance_adjustment(con, "fixed", acfg, "2026-12-01T06:30:00"), D(1000))
        self.assertEqual(con.execute("SELECT count(*) FROM transactions").fetchone()[0], 1)
        con.execute("UPDATE transactions SET pushed_at='x'")
        self.assertEqual(fetch.balance_adjustment(con, "fixed", acfg, "2026-12-01T07:00:00"), D(0))   # unchanged
        balance("20261231", "1012.50")
        self.assertEqual(fetch.balance_adjustment(con, "fixed", acfg, "2026-12-31T06:00:00"), D("12.50"))
        rows = con.execute("SELECT remote_name, amount FROM transactions ORDER BY booking_date").fetchall()
        self.assertEqual(rows, [("Opening balance", "1000"), ("Balance adjustment", "12.50")])


class BalanceOnlyLinkTest(unittest.TestCase):
    def setUp(self):
        fetch.ACCOUNTS["fixed"] = {"bank": "mybank", "aid": 9, "actual": "Fixed", "key_ns": "fixed", "balance_only": True}
        fetch.ACCOUNTS["tr-cash"] = {"bank": "tr", "actual": "TR"}

    def tearDown(self):
        fetch.ACCOUNTS.pop("fixed"); fetch.ACCOUNTS.pop("tr-cash")

    def test_transfers_count_towards_the_balance(self):
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        ins = ("INSERT INTO transactions (key, bank, account, source, booking_date, amount, remote_iban, raw, fetched_at) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'now')")
        con.execute(ins, ("t1", "tr", "tr-cash", "pytr", "20300105", "-3000", None, '{"iban": "DE02 1203 0000 0000 2020 51"}'))
        con.execute(ins, ("t2", "tr", "tr-cash", "pytr", "20300105", "-2000", None, '{"iban": "DE02120300000000202051"}'))
        con.execute(ins, ("g1", "mybank", "giro", "fints", "20300201", "12.34", "DE02120300000000202051", "{}"))
        con.execute(ins, ("g2", "mybank", "giro", "fints", "20300201", "-5", "DE00999", "{}"))
        self.assertEqual(fetch.link_balance_only(con, {"DE02120300000000202051": "fixed"}), 3)
        con.execute("INSERT INTO account_balances VALUES ('fixed', '20300201', 'booked', '5000', 'EUR', 'now')")
        # 5000 in from TR, 12.34 out to giro: the adjustment is the interest
        self.assertEqual(fetch.balance_adjustment(con, "fixed", fetch.ACCOUNTS["fixed"], "now"), D("12.34"))
        self.assertEqual(con.execute("SELECT remote_name FROM transactions WHERE account='fixed'").fetchone()[0], "Balance adjustment")


class HistoryAccountTest(unittest.TestCase):
    def setUp(self):
        cfg = config.load(ROOT / "config.example.toml")
        self.saved = dict(fetch.ACCOUNTS)
        fetch.ACCOUNTS.update(cfg["accounts"])
        fetch.ACCOUNTS["old"] = {"bank": "history", "history": True, "iban": "DE89370400440532013000",
                                 "actual": "Old savings", "key_ns": "old", "no_opening": True}

    def tearDown(self):
        fetch.ACCOUNTS.clear(); fetch.ACCOUNTS.update(self.saved)

    def rows(self, con, *rows):
        for key, d, amount, iban, purpose in rows:
            con.execute("INSERT INTO transactions (key, bank, account, source, booking_date, amount, remote_iban, purpose, raw, fetched_at) "
                        "VALUES (?, 'mybank', 'giro', 'gnucash', ?, ?, ?, ?, '{}', 'now')", (key, d, amount, iban, purpose))

    def test_withdrawn_more_than_paid_in(self):
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        self.rows(con, ("a", "20300301", "-1000", None, "savings | Konto DE89 3704 0044 0532 0130 00 Bank COBADEFFXXX"),
                  ("b", "20310301", "1500.83", "DE89370400440532013000", "closing"),
                  ("c", "20150101", "-20", "DE00999", "other"))
        self.assertEqual(fetch.link_balance_only(con), 2)
        # 1000 in, 1500.83 out: 500.83 were paid in before the records, dated before the first transfer
        self.assertEqual(fetch.history_adjustment(con, "old", fetch.ACCOUNTS["old"]), D("500.83"))
        self.assertEqual(con.execute("SELECT booking_date FROM transactions WHERE key='old-untraced'").fetchone()[0], "20300228")
        self.assertEqual(fetch.history_adjustment(con, "old", fetch.ACCOUNTS["old"]), D("500.83"))   # stable on a re-run
        self.assertEqual(con.execute("SELECT count(*) FROM transactions WHERE account='old'").fetchone()[0], 1)

    def test_paid_in_more_than_withdrawn(self):
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        self.rows(con, ("a", "20300401", "-5000", "DE89370400440532013000", ""), ("b", "20300601", "100", "DE89370400440532013000", ""))
        fetch.link_balance_only(con)
        self.assertEqual(fetch.history_adjustment(con, "old", fetch.ACCOUNTS["old"]), D("-4900"))
        self.assertEqual(con.execute("SELECT booking_date FROM transactions WHERE key='old-untraced'").fetchone()[0], "20300601")


class PayeeTest(unittest.TestCase):
    def test_paypal_merchant(self):
        self.assertEqual(payees.display_payee("PayPal Europe", "PP.1234.PP . Shop GmbH, Ihr Einkauf bei Shop GmbH"),
                         ("Shop GmbH", "via PayPal"))
        self.assertEqual(payees.display_payee("REWE", "x"), ("REWE", ""))

    def test_paypal_wrapped_lines(self):
        cases = [
            ("PayPal Europe", "PP.1111.PP . SHOPA, I hr Einkauf bei SHOPA | Konto DE00 Bank X", "SHOPA"),
            ("PayPal Europe", ". SHOP B, Ihr Einkaufbei SHOP B | Konto DE00", "SHOP B"),
            ("PayPal Europe", "#/PP.2222.PP/. Example Payments B.V., Ihr Einkauf beiExample Payments B.V.", "Example Payments B.V"),
            ("PayPal Europe", "PP.1.PP . eBay S.a r.l., Ihr Einkauf bei eBay S.a r.l., Artikel-123456789012", "eBay S.a r.l"),
            ("PayPal Europe", "PP.1/Market, UAB, Ihr Einkauf bei Market, UAB/ABBUCHUNG VOM PAYPAL.KONTO", "Market, UAB"),
            ("PayPal Europe", "Ihr Einkauf bei Stiftung Deutsches Beispielmuseum gGmbH", "Stiftung Deutsches Beispielmuseum gGmbH"),
            ("ABCDEF1234567890 * SHOPC L TD, IHR EINKAUF B EI SHOPC LTD ABCDEF1234567890 PAYPAL X", "", "SHOPC LTD"),
            ("PAYPAL *SHOP D", "", "SHOP D"),
        ]
        for name, purpose, want in cases:
            self.assertEqual(payees.display_payee(name, purpose), (want, "via PayPal"), purpose or name)

    def test_paypal_without_merchant(self):
        for purpose in ("PP.1111.PP . , Ihr Einkauf bei , Artikel-123 | Konto DE00", "PP.1111.PP ABBUCHUNG VOM PAYPAL-KONTO"):
            self.assertEqual(payees.display_payee("PayPal Europe", purpose), ("PayPal Europe", ""))


class TradeRepublicTest(unittest.TestCase):
    def ev(self, i, kind, value, **kw):
        return {"id": str(i), "eventType": kind, "status": "EXECUTED", "timestamp": "2026-11-20T10:00:00.000+0000",
                "amount": {"value": value, "currency": "EUR"}, "title": kw.pop("title", "T"), "subtitle": kw.pop("subtitle", ""), **kw}

    def test_mapping(self):
        atm_details = {"sections": [{"data": [{"title": "Gebühr", "detail": {"text": "1,00 €"}}]}]}
        rows = tr.map_events([
            self.ev(1, "SAVINGS_PLAN_EXECUTED", -50, subtitle="Sparplan"),
            self.ev(2, "SAVEBACK_AGGREGATE", -3),
            self.ev(3, "CARD_ATM_WITHDRAWAL", -40, details=atm_details),
            self.ev(4, "INTEREST_PAYOUT", 2.5),
            {**self.ev(5, "CARD_TRANSACTION", -9), "status": "CANCELED"},
        ])
        by_key = {r["key"]: r for r in rows}
        self.assertEqual(by_key["tr-1"]["transfer_account"], "tr-depot")
        self.assertEqual(by_key["tr-1"]["category"], "Investments")
        self.assertEqual((by_key["tr-2"]["account"], by_key["tr-2"]["amount"]), ("tr-depot", D(3)))
        self.assertEqual(by_key["tr-3-fee"]["amount"], D("-1.00"))
        self.assertEqual(by_key["tr-4"]["category"], "Interest & Dividends")
        self.assertNotIn("tr-5", by_key)

    def test_depot_adjustment_once_a_day(self):
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        self.assertEqual(tr.depot_adjustment(con, D(100), "20261201"), D(100))
        self.assertEqual(tr.depot_adjustment(con, D(101), "20261201"), D(101))   # not pushed yet: replaced
        self.assertEqual(con.execute("SELECT count(*) FROM transactions").fetchone()[0], 1)
        con.execute("UPDATE transactions SET pushed_at='x'")
        self.assertIsNone(tr.depot_adjustment(con, D(105), "20261201"))          # pushed: wait for tomorrow
        self.assertEqual(tr.depot_adjustment(con, D(105), "20261202"), D(4))

    def test_position_config_and_value(self):
        c = Path(tempfile.mkdtemp()) / "c.toml"
        c.write_text('[accounts.plan]\nisin = "de0000000001"\nshares = 10.5\nactual = "Share plan"\n')
        acc = config.load(c)["accounts"]["plan"]
        self.assertEqual((acc["isin"], acc["shares"], acc["off_budget"], acc["position"]), ("DE0000000001", "10.5", True, True))
        con = fetch.db_connect(Path(tempfile.mkdtemp()))
        self.assertEqual(tr.value_adjustment(con, "plan", D("200.00"), "20300101", "10.5 x 19.05", source="valuation"), D(200))
        con.execute("UPDATE transactions SET pushed_at='x'")
        self.assertEqual(tr.value_adjustment(con, "plan", D("210.00"), "20300102", "10.5 x 20", source="valuation"), D(10))
        rows = con.execute("SELECT key, source, bank FROM transactions ORDER BY key").fetchall()
        self.assertEqual(rows, [("plan-value-20300101", "valuation", "position"), ("plan-value-20300102", "valuation", "position")])

    def test_custom_categories(self):
        rows = tr.map_events([self.ev(1, "INTEREST_PAYOUT", 1)], {**tr.DEFAULT_CATEGORIES, "income": "Zinsen"})
        self.assertEqual(rows[0]["category"], "Zinsen")


if __name__ == "__main__":
    unittest.main()
