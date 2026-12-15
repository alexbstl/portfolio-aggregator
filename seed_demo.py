"""
Demo data for a public, hosted copy of the dashboard (DEMO_MODE=true).

The *holdings* are a made-up model portfolio: invented accounts, share counts
and trading rules. Everything *priced* is real: each trade executes at that
day's actual Yahoo Finance close, dividends are the real per-share payouts on
their ex-dates, and the equity curve is built by the app's own reconstruction
engine (db.reconstruct_account_history) replaying the trade log against real
price history, the same path real accounts take when backfilled.

The window is always the last ~2 years ending today, so the demo never goes
stale: demo_sync() (run by the scheduler in DEMO_MODE) rebuilds it once a day
and refreshes live quotes in between.

Run by hand (point DATABASE_PATH somewhere other than your real DB; the
script refuses to touch a database holding non-demo accounts anyway):

    DATABASE_PATH=./data/demo.db python seed_demo.py
"""
import math
import time
from datetime import date, datetime, timedelta, timezone

import yfinance as yf

from db import (
    db,
    init_db,
    now_iso,
    replace_positions,
    reconstruct_account_history,
    add_benchmark,
    refresh_prices,
    recompute_account_total,
    insert_account_value_snapshot,
)

ID_PREFIX = "demo-"
HISTORY_DAYS = 730          # length of the simulated trading window
LOOKBACK_DAYS = 150         # extra history before the window, for momentum ranking
RESEED_AFTER_UTC_HOUR = 9   # daily rebuild once US closes are final (~4-5am ET)
DEFAULT_BENCHMARKS = ["SPY", "QQQ"]

BROKERAGES = [
    ("demo-brk-a", "DEMO-A", "Demo Brokerage A"),
    ("demo-brk-b", "DEMO-B", "Demo Brokerage B"),
    ("demo-brk-paper", "DEMO-PAPER", "Demo Paper Trading"),
]

ACCOUNTS = {
    "demo-taxable": dict(brokerage="demo-brk-a", name="Individual (Taxable)",
                         number="****4821", is_paper=0),
    "demo-roth": dict(brokerage="demo-brk-b", name="Roth IRA",
                      number="****7310", is_paper=0),
    "demo-paper": dict(brokerage="demo-brk-paper", name="Momentum Strategy",
                       number="****0042", is_paper=1),
}

# Core-and-satellite taxable account: index core plus large-cap picks.
TAXABLE_TARGETS = {
    "VTI": 0.36, "AAPL": 0.09, "MSFT": 0.09, "NVDA": 0.08, "GOOGL": 0.07,
    "AMZN": 0.07, "JPM": 0.06, "COST": 0.05, "V": 0.05, "XOM": 0.04,
}
# Three-fund-ish retirement account, annual contributions.
ROTH_TARGETS = {"VOO": 0.40, "QQQ": 0.20, "SCHD": 0.15, "VXUS": 0.15, "BND": 0.10}
# Paper account: monthly top-3 momentum among these, with a short SPY hedge.
MOMENTUM_UNIVERSE = ["TSLA", "META", "AMD", "PLTR", "AVGO", "NFLX", "UBER", "CRWD"]
HEDGE = "SPY"
CALENDAR = "SPY"            # trading-day calendar for the simulation

DESCRIPTIONS = {
    "VTI": "Vanguard Total Stock Market ETF", "AAPL": "Apple Inc.",
    "MSFT": "Microsoft Corporation", "NVDA": "NVIDIA Corporation",
    "GOOGL": "Alphabet Inc. Class A", "AMZN": "Amazon.com, Inc.",
    "JPM": "JPMorgan Chase & Co.", "COST": "Costco Wholesale Corporation",
    "V": "Visa Inc.", "XOM": "Exxon Mobil Corporation",
    "VOO": "Vanguard S&P 500 ETF", "QQQ": "Invesco QQQ Trust",
    "SCHD": "Schwab U.S. Dividend Equity ETF",
    "VXUS": "Vanguard Total International Stock ETF",
    "BND": "Vanguard Total Bond Market ETF", "TSLA": "Tesla, Inc.",
    "META": "Meta Platforms, Inc.", "AMD": "Advanced Micro Devices, Inc.",
    "PLTR": "Palantir Technologies Inc.", "AVGO": "Broadcom Inc.",
    "NFLX": "Netflix, Inc.", "UBER": "Uber Technologies, Inc.",
    "CRWD": "CrowdStrike Holdings, Inc.", "SPY": "SPDR S&P 500 ETF Trust",
}
ETFS = {"VTI", "VOO", "QQQ", "SCHD", "VXUS", "BND", "SPY"}


# ---------- market data ----------

class Market:
    """Daily closes + dividends from Yahoo for a set of symbols.

    Yahoo's Close (and Dividends) are split-adjusted even with
    auto_adjust=False, so the simulation works in today's share terms. Trades
    are written to the activity log in trade-time terms instead, as SnapTrade
    reports them (see Book.trade), so a split inside the window exercises the
    reconstruction engine's split handling just like a real account would.
    """

    def __init__(self, symbols: set[str], fetch_start: date):
        self.close: dict[str, dict[str, float]] = {}
        self.divs: dict[str, dict[str, float]] = {}
        self.splits: dict[str, list[tuple[str, float]]] = {}
        for sym in sorted(symbols):
            hist = self._history(sym, fetch_start)
            closes, divs, splits = {}, {}, []
            for idx, row in hist.iterrows():
                d = idx.strftime("%Y-%m-%d")
                c = float(row["Close"])
                if c == c:  # skip NaN bars
                    closes[d] = c
                dv = float(row.get("Dividends", 0) or 0)
                if dv > 0:
                    divs[d] = dv
                ratio = float(row.get("Stock Splits", 0) or 0)
                if ratio > 0:
                    splits.append((d, ratio))
            if not closes:
                raise RuntimeError(f"no Yahoo price data for {sym}")
            self.close[sym] = closes
            self.divs[sym] = divs
            self.splits[sym] = splits

    def split_factor(self, sym: str, d: str) -> float:
        """Shares today per share held on `d` (product of later splits)."""
        f = 1.0
        for sd, ratio in self.splits.get(sym, []):
            if sd > d:
                f *= ratio
        return f

    @staticmethod
    def _history(sym: str, start: date, retries: int = 3):
        for attempt in range(retries + 1):
            try:
                return yf.Ticker(sym).history(start=start.isoformat(),
                                              auto_adjust=False, actions=True)
            except Exception:
                if attempt == retries:
                    raise
                time.sleep(1.5 * (attempt + 1))

    def price(self, sym: str, d: str) -> float:
        """Close on `d`, or the most recent prior close."""
        closes = self.close[sym]
        if d in closes:
            return closes[d]
        prior = [x for x in closes if x <= d]
        if not prior:
            raise KeyError(f"no price for {sym} on or before {d}")
        return closes[max(prior)]

    def trailing_return(self, sym: str, d: str, days: int) -> float | None:
        ds = sorted(x for x in self.close[sym] if x <= d)
        if len(ds) <= days:
            return None
        return self.close[sym][ds[-1]] / self.close[sym][ds[-1 - days]] - 1


# ---------- simulated account ----------

class Book:
    """Cash + holdings for one account, emitting SnapTrade-shaped activities."""

    def __init__(self, account_id: str, mkt: "Market"):
        self.account_id = account_id
        self.mkt = mkt
        self.cash = 0.0
        self.units: dict[str, float] = {}
        self.cost: dict[str, float] = {}   # signed cost basis, for avg price
        self.acts: list[dict] = []

    def _act(self, d, type_, amount, symbol=None, units=None, price=None, desc=""):
        self.acts.append({
            "id": f"{self.account_id}-{len(self.acts):05d}",
            "type": type_, "symbol": symbol, "trade_date": d,
            "settlement_date": d, "units": units, "price": price,
            "amount": round(amount, 2), "fee": 0.0, "description": desc,
        })

    def flow(self, d: str, amount: float, desc: str):
        self.cash += amount
        self._act(d, "CONTRIBUTION" if amount > 0 else "WITHDRAWAL", amount, desc=desc)

    def trade(self, d: str, sym: str, units: float, px: float):
        if abs(units) < 1e-9:
            return
        old = self.units.get(sym, 0.0)
        new = old + units
        cost = self.cost.get(sym, 0.0)
        if old == 0 or (old > 0) == (units > 0):        # opening / adding
            cost += units * px
        elif (new > 0) == (old > 0) and abs(new) > 1e-9:  # partial close
            cost *= new / old
        else:                                           # closed or flipped
            cost = new * px
        self.units[sym] = new
        self.cost[sym] = cost
        if abs(new) < 1e-9:
            del self.units[sym]
            self.cost.pop(sym, None)
        amount = -units * px
        self.cash += amount
        # Log it the way the broker would have on that day: pre-split shares
        # at the pre-split price (same cash amount).
        f = self.mkt.split_factor(sym, d)
        t_units, t_px = units / f, px * f
        if units > 0:
            type_ = "BUY"
            desc = f"{'Cover' if old < 0 else 'Buy'} {t_units:g} {sym} @ {t_px:.2f}"
        else:
            type_ = "SELL"
            desc = f"{'Short' if new < 0 and old <= 0 else 'Sell'} {-t_units:g} {sym} @ {t_px:.2f}"
        self._act(d, type_, amount, symbol=sym, units=t_units, price=round(t_px, 4), desc=desc)

    def pay_dividends(self, d: str, mkt: Market):
        for sym, u in list(self.units.items()):
            dv = mkt.divs.get(sym, {}).get(d)
            if dv:
                amt = u * dv            # a short owes the dividend (negative)
                self.cash += amt
                t_dv = dv * mkt.split_factor(sym, d)   # per share as paid that day
                self._act(d, "DIVIDEND", amt, symbol=sym, units=0.0, price=t_dv,
                          desc=f"{sym} dividend ${t_dv:.4f}/sh")

    def equity(self, d: str, mkt: Market) -> float:
        return self.cash + sum(u * mkt.price(s, d) for s, u in self.units.items())

    def avg_price(self, sym: str) -> float | None:
        u = self.units.get(sym)
        return self.cost[sym] / u if u else None


# ---------- trading rules ----------

def _buy_targets(book: Book, d: str, mkt: Market, targets: dict[str, float],
                 keep_cash: float):
    """Spend cash on the most underweight targets, whole shares only."""
    for _ in range(len(targets)):
        avail = book.cash - keep_cash
        if avail <= 0:
            return
        eq = book.equity(d, mkt)
        gaps = sorted(
            ((w * eq - book.units.get(s, 0.0) * mkt.price(s, d), s)
             for s, w in targets.items()),
            reverse=True,
        )
        bought = False
        for gap, sym in gaps:
            px = mkt.price(sym, d)
            n = math.floor(min(gap, avail) / px)
            if n >= 1:
                book.trade(d, sym, n, px)
                bought = True
                break
        if not bought:
            return


def _trim_winners(book: Book, d: str, mkt: Market, targets: dict[str, float]):
    eq = book.equity(d, mkt)
    for sym, w in targets.items():
        px = mkt.price(sym, d)
        held = book.units.get(sym, 0.0) * px
        if held > 1.5 * w * eq:
            n = math.floor((held - 1.2 * w * eq) / px)
            if n >= 1:
                book.trade(d, sym, -n, px)


def _momentum_rebalance(book: Book, d: str, mkt: Market, universe: list[str]):
    ranked = sorted(
        (r, s) for s in universe
        if (r := mkt.trailing_return(s, d, 63)) is not None
    )
    picks = [s for _, s in ranked[-3:]]
    eq = book.equity(d, mkt)
    targets = {s: 0.30 * eq for s in picks}
    targets[HEDGE] = -0.25 * eq
    # Exits and reductions first so the buys are funded.
    syms = set(book.units) | set(targets)
    orders = []
    for s in syms:
        px = mkt.price(s, d)
        want = targets.get(s, 0.0) / px
        want = math.floor(want) if want >= 0 else -math.floor(-want)
        delta = want - book.units.get(s, 0.0)
        if delta:
            orders.append((delta, s, px))
    for delta, s, px in sorted(orders):    # sells (negative) before buys
        book.trade(d, s, delta, px)


def simulate(today: date) -> tuple[dict[str, Book], Market]:
    window_start = today - timedelta(days=HISTORY_DAYS)
    fetch_start = window_start - timedelta(days=LOOKBACK_DAYS)
    universe = set(TAXABLE_TARGETS) | set(ROTH_TARGETS) | set(MOMENTUM_UNIVERSE) | {HEDGE}
    mkt = Market(universe, fetch_start)
    taxable_t, roth_t, momentum_u = TAXABLE_TARGETS, ROTH_TARGETS, MOMENTUM_UNIVERSE
    ws_ = window_start.isoformat()
    split_syms = sorted(s for s in universe if any(d >= ws_ for d, _ in mkt.splits[s]))
    if split_syms:
        print(f"  splits inside the window (logged in trade-time shares): {split_syms}")

    ws = window_start.isoformat()
    days = sorted(d for d in mkt.close[CALENDAR] if d >= ws)
    books = {aid: Book(aid, mkt) for aid in ACCOUNTS}
    tax, roth, paper = books["demo-taxable"], books["demo-roth"], books["demo-paper"]

    withdrawal_month = 14
    month_index = -1
    prev_month = None
    for i, d in enumerate(days):
        new_month = d[:7] != prev_month
        prev_month = d[:7]
        if new_month:
            month_index += 1
        for b in books.values():
            b.pay_dividends(d, mkt)

        if i == 0:
            tax.flow(d, 50_000.0, "Initial deposit")
            _buy_targets(tax, d, mkt, taxable_t, keep_cash=1_000)
            roth.flow(d, 42_000.0, "Rollover contribution")
            _buy_targets(roth, d, mkt, roth_t, keep_cash=100)
            paper.flow(d, 100_000.0, "Paper account funding")
            _momentum_rebalance(paper, d, mkt, momentum_u)
            continue

        if new_month:
            # Taxable: monthly auto-deposit, invested into the gaps; trim
            # runaway winners twice a year; one withdrawal along the way.
            tax.flow(d, 1_500.0, "Monthly auto-deposit")
            if month_index % 6 == 0:
                _trim_winners(tax, d, mkt, taxable_t)
            if month_index == withdrawal_month:
                tax.flow(d, -8_000.0, "Withdrawal")
            _buy_targets(tax, d, mkt, taxable_t, keep_cash=1_000)
            if tax.cash < 0:   # withdrawal larger than cash: sell index core
                core = max(taxable_t, key=taxable_t.get)
                px = mkt.price(core, d)
                tax.trade(d, core, -math.ceil(-tax.cash / px), px)

            # Roth: annual contribution each January, plus quarterly sweep of
            # accumulated dividends.
            if d[5:7] == "01":
                roth.flow(d, 7_000.0, f"{d[:4]} annual contribution")
            if d[5:7] in ("01", "04", "07", "10"):
                _buy_targets(roth, d, mkt, roth_t, keep_cash=100)

            # Paper: monthly momentum rotation.
            _momentum_rebalance(paper, d, mkt, momentum_u)

    return books, mkt


# ---------- writing to the DB ----------

_TABLES_IN_DELETE_ORDER = [
    "position_snapshots", "positions", "account_value_snapshots", "activities",
    "accounts", "connections", "brokerages", "prices", "price_history",
    "benchmark_prices", "benchmarks",
]


def _assert_demo_db(conn):
    foreign = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE id NOT LIKE ?", (ID_PREFIX + "%",)
    ).fetchone()[0]
    if foreign:
        raise RuntimeError(
            f"refusing to seed: this database holds {foreign} non-demo account(s). "
            "Point DATABASE_PATH at a separate demo database."
        )


def _position_payload(sym: str, units: float, px: float, avg: float | None) -> dict:
    """Shape a position like SnapTrade's API so replace_positions can store it."""
    return {
        "symbol": {"symbol": {
            "symbol": sym,
            "description": DESCRIPTIONS.get(sym, sym),
            "exchange": {"code": "ARCX" if sym in ETFS else "XNAS"},
            "type": {"code": "et" if sym in ETFS else "cs"},
        }},
        "units": units,
        "price": px,
        "average_purchase_price": avg,
        "open_pnl": (px - avg) * units if avg is not None else None,
    }


def reseed(today: date | None = None, verbose: bool = True) -> dict:
    """Rebuild the whole demo database for a window ending `today`."""
    today = today or datetime.now(timezone.utc).date()
    log = print if verbose else (lambda *a, **k: None)

    init_db()
    with db() as conn:
        _assert_demo_db(conn)

    log("Fetching price history from Yahoo Finance...")
    books, mkt = simulate(today)          # network-heavy; done outside any write tx
    last_day = max(mkt.close[CALENDAR])
    now = now_iso()

    reports = {}
    with db() as conn:
        _assert_demo_db(conn)
        for t in _TABLES_IN_DELETE_ORDER:
            conn.execute(f"DELETE FROM {t}")

        for bid, slug, name in BROKERAGES:
            conn.execute(
                "INSERT INTO brokerages (id, slug, display_name, logo_url) VALUES (?, ?, ?, NULL)",
                (bid, slug, name),
            )
            conn.execute(
                "INSERT INTO connections (id, brokerage_id, created_date, disabled) "
                "VALUES (?, ?, ?, 0)",
                (f"{bid}-conn", bid, books["demo-taxable"].acts[0]["trade_date"]),
            )

        for aid, meta in ACCOUNTS.items():
            book = books[aid]
            conn.execute(
                """
                INSERT INTO accounts (id, connection_id, name, number, institution_name,
                    is_paper, total_value, cash, buying_power, last_holdings_sync)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (aid, f"{meta['brokerage']}-conn", meta["name"], meta["number"],
                 dict((b[0], b[2]) for b in BROKERAGES)[meta["brokerage"]],
                 meta["is_paper"], round(book.cash, 2), round(max(book.cash, 0), 2),
                 now),  # last_holdings_sync doubles as "seeded at" for demo_sync
            )
            for a in book.acts:
                conn.execute(
                    """
                    INSERT INTO activities (id, account_id, type, symbol, trade_date,
                        settlement_date, units, price, amount, fee, option_ticker, description)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (a["id"], aid, a["type"], a["symbol"], a["trade_date"],
                     a["settlement_date"], a["units"], a["price"], a["amount"],
                     a["fee"], a["description"]),
                )
            payload = [
                _position_payload(s, u, mkt.price(s, last_day), book.avg_price(s))
                for s, u in book.units.items()
            ]
            replace_positions(conn, aid, payload, now)

            # Same engine real accounts use for backfill: replays the trade log
            # against Yahoo history. Residuals ~0 mean the log is self-consistent.
            rep = reconstruct_account_history(conn, aid, end_date=last_day)
            reports[aid] = rep
            log(f"  {meta['name']}: {rep.get('days_written')} days, "
                f"{rep.get('activities')} activities, cash residual "
                f"{rep.get('cash_residual')}, opening lots {rep.get('seeded_opening')}")

        for sym in DEFAULT_BENCHMARKS:
            add_benchmark(conn, sym)

        # Live quotes (price + previous close) for the day-change columns,
        # then a live snapshot, exactly like a regular sync.
        symbols = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM positions")]
        refresh_prices(conn, symbols)
        for aid in ACCOUNTS:
            recompute_account_total(conn, aid)
            insert_account_value_snapshot(conn, aid, now)

    log(f"Demo database rebuilt through {last_day}.")
    return reports


def _needs_reseed(conn) -> bool:
    row = conn.execute(
        "SELECT MIN(last_holdings_sync) FROM accounts WHERE id LIKE ?", (ID_PREFIX + "%",)
    ).fetchone()
    if not row or not row[0]:
        return True
    now = datetime.now(timezone.utc)
    seeded = datetime.fromisoformat(row[0])
    return seeded.date() < now.date() and now.hour >= RESEED_AFTER_UTC_HOUR


def demo_sync(force: bool = False, snapshot_kind: str | None = None):
    """DEMO_MODE stand-in for sync_once.run_sync: no broker calls.

    Rebuilds the demo once a day (which also resets any benchmarks visitors
    added); otherwise refreshes live Yahoo quotes and appends a live snapshot,
    so 'Sync now' and the day-change columns behave like the real app.
    """
    init_db()
    with db() as conn:
        stale = _needs_reseed(conn)
    if stale:
        reseed(verbose=True)
        return

    now = now_iso()
    with db() as conn:
        symbols = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM positions")]
        refresh_prices(conn, symbols)
        conn.execute(
            """
            UPDATE positions SET
                market_price = COALESCE(
                    (SELECT price FROM prices pr WHERE pr.symbol = positions.symbol),
                    market_price),
                as_of = ?
            """,
            (now,),
        )
        conn.execute(
            """
            UPDATE positions SET
                market_value = units * market_price,
                computed_pnl = units * (market_price - avg_purchase_price)
            """
        )
        for aid in ACCOUNTS:
            conn.execute(
                "UPDATE accounts SET last_positions_sync = ? WHERE id = ?", (now, aid)
            )
            recompute_account_total(conn, aid)
            insert_account_value_snapshot(conn, aid, now)


if __name__ == "__main__":
    reseed()
