# aqbanking-actual

Fetch the transactions of German bank accounts through FinTS/HBCI with [AqBanking](https://www.aquamaniac.de/rdm/projects/aqbanking)
and push them into a self-hosted [Actual Budget](https://actualbudget.org). The tool includes a one-time import of
your history from a GnuCash book, and optional (experimental) support for Trade Republic via [pytr](https://github.com/pytr-org/pytr).

It is meant for people who already use AqBanking (for example through GnuCash) and want their bank data in Actual
without a third-party aggregator. Everything runs locally in Docker. Bank credentials stay on your machine.

## How it works

```
bank (FinTS) --aqbanking-cli--> data/transactions.sqlite --actualpy--> Actual Budget
GnuCash book --import_gnucash.py-^          ^-- tr.py (pytr, optional)
```

- `fetch.py` calls `aqbanking-cli request` for each configured account and parses the context file. New rows go
  into a local SQLite file, which is the raw archive. Rows not yet in Actual are then pushed with
  [actualpy](https://github.com/bvanelli/actualpy). Every row has a stable key (`imported_id` in Actual), so
  re-running never creates duplicates.
- **The unattended run never asks for a TAN.** If the bank wants a strong customer authentication, the run reports
  `approval_needed` and you start a manual run (`--interactive`) that approves in your banking app.
- **A rejected login writes a lock file**, so cron cannot collect the three failed attempts that lock your access.
  `set-pin.sh` stores a new PIN and removes the lock.
- Pending ("vorgemerkt") rows are skipped. They come again once booked.
- An "Opening balance" transaction per account makes Actual show the bank's booked balance.
- New rows are categorized by the rules stored in Actual, so you can edit them there.
- PayPal debits get the merchant from the purpose text as their payee ("via PayPal" in the notes). The patterns
  tolerate the spaces that wrapped statement lines leave inside words. After changing `payees.py`,
  `refresh_payees.py [--dry-run]` applies it to rows already in Actual (payees renamed by hand stay).

## Requirements

- Docker with the compose plugin, Python 3.11+ on the host (for the helper scripts)
- An online banking access with FinTS (PIN/TAN). There are positive reports from use with ING and Deutsche Bank,
  and with Trade Republic through pytr. Other banks with FinTS should work, but each bank has its quirks.
- Actual Budget 26.11 or newer. The compose file pins the server version that was tested.

## Setup

1. Copy `config.example.toml` to `config.toml` and fill in your banks and accounts. Create `config.toml` before the
   first `docker compose` command; otherwise Docker creates a directory with that name.
2. Copy `docker-compose.override.example.yml` to `docker-compose.override.yml`. Either publish the port or attach
   Actual to your reverse proxy network.
3. `./setup-secrets.sh` asks for the login and PIN of each bank and the two Actual passwords and writes them into
   `secrets/` (mode 600). The PIN is stored in plain text there, because an unattended run needs it. Protect the host
   accordingly.
4. Build the image and set up the FinTS access of each bank with `add-bank.sh`. It creates the AqBanking user (config
   in `aqbanking/`), lets you choose the TAN method (pick an app approval / decoupled method), fetches the system ID
   and the accounts, and prints the `aqbanking_id` of each account for `config.toml`. It needs `server` for the bank
   in `config.toml`. **It creates a new FinTS user.** Do not copy the AqBanking config of another machine (system ID
   and sequence counters).
   ```sh
   docker compose build fetch
   ./add-bank.sh mybank
   ```
   It also adds the bank's BIC to the accounts when the bank does not send one (`bic` in `config.toml`; some banks
   answer 9160 otherwise) and sets `preferCamtDownload`, because several banks offer CAMT only. Run it in a terminal:
   the bank may ask for an approval in its app. Its output is not scrubbed, so do not paste it anywhere.
   To add a bank later, put it into `config.toml` and run `./add-bank.sh <key>`: it asks for the PIN itself.
5. Start Actual, then create the encrypted budget with the accounts from `config.toml`:
   ```sh
   docker compose up -d actual
   docker compose --profile job run --rm fetch python3 /app/init_actual.py
   ```
6. First fetch, interactive in case the bank wants an approval: `./fetch.sh --interactive --bank mybank`
7. Cron, for example daily: `15 6 * * * /path/to/aqbanking-actual/fetch.sh >/dev/null 2>&1`.
   Copy `notify.example` to `notify` to be told when a run needs attention.

## Usage

```sh
./fetch.sh                                  # all banks (and Trade Republic if enabled)
./fetch.sh --interactive --bank mybank      # manual run that may ask for an approval
./fetch.sh --dry-run                        # works on a copy of the SQLite file and never syncs to Actual
./fetch.sh --push-only                      # only push rows that are not in Actual yet
./fetch.sh --days 60 --account giro         # one account, 60 days back
./set-pin.sh mybank                         # new PIN, removes the lock file
```

`data/status.json` holds the result of the last run, and `data/logs/` holds the scrubbed aqbanking logs.
The aqbanking logs can contain buffer dumps with the parsed PIN file. `fetch.py` drops them before writing the logs.
Still, do not share raw aqbanking output.

## Accounts without transactions, and former accounts

- `balance_only = true`: some accounts (e.g. a savings account at some banks) offer only the balance over FinTS.
  Transfers from your other accounts to its IBAN become transfers to it, and one adjustment row per change covers
  the rest (interest).
- An account with `iban` and no `bank` is a former account without online access. It is rebuilt from the transfers
  of the other accounts (counter IBAN in the FinTS data, in the purpose text of GnuCash rows, or in the Trade
  Republic event details). A single "Not traced" row brings it to 0, and it is closed in Actual. That row holds
  interest and anything that went through accounts we do not see.

- An account with `isin` and `shares` and no `bank` is a position held elsewhere, for example in an employee share
  plan without online access. You keep the share count in `config.toml`. Every Trade Republic run values it with the
  last Lang & Schwarz price and adds one value adjustment per day. The account is off budget.

Linked rows become transfers between on-budget accounts, so they lose their category.

## Importing the history from GnuCash

If GnuCash was your online banking client, `import_gnucash.py` takes the history of these accounts from the GnuCash
book (XML, gzip or plain; the SQL backends are not supported). Accounts are matched by the online banking data
GnuCash stores (bank code and account number). Only rows before the first FinTS day are imported, and rows near
that day are matched by amount, so nothing is counted twice. The output ends with a check per account:
`bank balance minus (history + FinTS)`, where 0 means the history is complete.

```sh
cp ~/finances.gnucash data/
docker compose --profile job run --rm fetch python3 /app/import_gnucash.py /data/finances.gnucash giro savings --dry-run
docker compose --profile job run --rm fetch python3 /app/import_gnucash.py /data/finances.gnucash giro savings
./fetch.sh --push-only
```

GnuCash's AqBanking import writes `<purpose>; <payee>` into the description. The importer splits that again,
which is a heuristic. Only the bank accounts are imported, not GnuCash's account tree or categories.

## Categories

New rows get their category from the rules in Actual. `add_rules.py` creates many "payee contains" rules
at once from a JSON file and applies them to uncategorized rows. It first exports a backup of the budget to `data/backups/`:

```sh
docker compose --profile job run --rm fetch python3 /app/add_rules.py /data/rules.json
```

## Trade Republic (experimental)

With a `[traderepublic]` section in `config.toml`, `tr.py` reads the timeline and the portfolio through pytr, an
unofficial API that can break at any time.

- Two accounts: the settlement account (on budget) and the depot (off budget). Each run adds a value adjustment,
  so that the depot balance in Actual equals the portfolio value.
- Savings plans, round-ups and orders become transfers between the two accounts. Saveback goes to the depot only.
- Transfers from and to your FinTS accounts are linked to the matching bank row (same amount, within 5 days).
- After a run, the status shows a cash check: the TR cash balance minus the sum of the rows. 0 means complete.
- Only the session cookies are stored (`data/tr/`), never the PIN. When the session expires, the unattended run
  reports `login_needed`. Then log in with `./fetch.sh --interactive --bank tr`.
- pytr 0.4.10 does not wait for the app confirmation after an authenticator code (pytr issue #393). `tr.py` calls
  the confirmation itself, which uses a private method of pytr. Keep the pinned version until a release includes the fix.
- There is no depot history from before the first run.

## Files

| Path | Content | In git |
|---|---|---|
| `config.toml` | banks, accounts, names | no |
| `secrets/` | PIN file, Actual passwords | no |
| `aqbanking/` | AqBanking config (users, accounts, keys) | no |
| `data/` | `transactions.sqlite`, logs, status, TR session | no |
| `actual-data/` | Actual server data | no |

Back up `data/`, `aqbanking/` and `actual-data/`. `transactions.sqlite` holds every fetched row, so you can rebuild
the Actual budget from it if you have to.

## Development

```sh
python3 -m unittest discover -s tests     # offline tests with synthetic data
```

## Security notes

Read these before you give the tool your banking credentials.

- **PINs are stored in plain text** in `secrets/pinfile` (mode 600), because an unattended run needs them. Anyone
  who can read that file, or who has root or `docker` group rights on the host, can read your banking access. Run it
  on a host you control, under a dedicated user, ideally with disk encryption. With most banks the PIN alone allows
  reading account data. Transfers still need an approval in the banking app.
- **Wrong PINs can lock your access.** After a rejected login the fetch writes `data/lock-<bank>` and skips that bank
  until `set-pin.sh` removes the lock, so cron cannot use up the attempts.
- **The Trade Republic session can trade.** The cookies in `data/tr/` are a logged-in web session. As far as known,
  the TR web app can place orders with such a session. Payouts need an additional code. Treat the directory like a
  password and remove the `[traderepublic]` section if you do not need it.
- **AqBanking output can contain secrets.** Its buffer dumps can include the parsed PIN file. `fetch.py` drops those
  dumps, lines that look like PIN file entries and the PINs themselves before it writes `data/logs/`. The output of
  `add-bank.sh` and of interactive runs on your terminal is not filtered. Do not paste it into issues or chats.
- **Exports are not encrypted.** `add_rules.py` and `refresh_payees.py` write a full budget export to
  `data/backups/` first. Like `data/transactions.sqlite`, it holds every transaction in clear text, even when the
  Actual budget is end-to-end encrypted. Delete old exports you no longer need, and keep host backups encrypted.
- Actual is reached over plain HTTP inside the Docker network. Publish it only through a reverse proxy with TLS,
  or on `127.0.0.1` as in the example override.

## How this was made

This project was written largely with an AI coding assistant (Claude), directed and reviewed by the maintainer.
It is in daily use, and balances were checked against the banks to the cent. It has not had an independent
security review. Read the code before you give it your
banking credentials.

## License

MIT, see `LICENSE`.
