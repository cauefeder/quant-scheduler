"""
positions.py — Fetch open positions for a list of Polymarket traders.

API: GET https://data-api.polymarket.com/v2/positions
Required: user (proxy wallet address)
One OPEN first page only, at most 50 rows; no offset/cursor walk.
v2 OPEN includes REDEEMABLE; only rows actually OPEN are research holdings.
current_size is shares (not total_size, which is lifetime bought shares).
Prices are USDC/share; current_value and unrealized_pnl are USDC.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import logging
import math

import requests

log = logging.getLogger("positions")

POSITIONS_URL = "https://data-api.polymarket.com/v2/positions"

HEADERS = {
    "User-Agent": "PolyTraders/1.0",
    "Accept": "application/json",
}

# Skip near-resolved markets (price ≤ 1c or ≥ 99c)
MIN_PRICE = 0.02
MAX_PRICE = 0.98

# Minimum current value to keep a position (USDC)
MIN_POSITION_VALUE = 10.0


@dataclass
class Position:
    proxy_wallet: str
    username: str
    trader_rank: int
    trader_pnl: float

    condition_id: str
    title: str
    outcome: str        # YES/NO or provider display label; never infer a missing label
    outcome_index: int

    cur_price: float    # current market price for this outcome
    avg_price: float    # trader's average entry price
    size: float         # shares held
    current_value: float  # current_value = size * cur_price (approx)
    cash_pnl: float     # v2 unrealized_pnl = current_value - entry_cost_usdc, USDC
    percent_pnl: float  # v2 percent_pnl, percentage points; fee-exclusive entry basis

    end_date: str = ""
    slug: str = ""
    outcome_id: str | None = None  # Stable CLOB token ID (v2 token_id)


def fetch_positions(
    proxy_wallet: str,
    limit: int = 50,
) -> list[Position]:
    """Read one bounded OPEN page; reject unknown identity/economics visibly.

    Network/schema failures raise RuntimeError, including through the cohort
    fetcher; callers must not publish failed wallets as zero holdings. [] means
    a successful page with no qualifying rows (or an explicitly zero limit).
    No missing/null economics are replaced with zero or a market price.
    """
    limit = max(0, min(limit, 50))
    if not limit:
        return []
    params = {
        "user": proxy_wallet,
        "limit": limit,
        "status": "OPEN",
        "filter_type": "TOKENS",
        "filter_amount": 0.01,
        "sort_by": "CURRENT_VALUE",
        "sort_direction": "DESC",
    }
    try:
        resp = requests.get(POSITIONS_URL, params=params, headers=HEADERS, timeout=3,
                            allow_redirects=False)
        resp.raise_for_status()
        page = resp.json()
        if (not isinstance(page, dict) or not isinstance(page.get("data"), list)
                or not isinstance(page.get("pagination"), dict)):
            raise ValueError("Invalid v2 positions data/pagination envelope")
        data = page["data"][:limit]
    except Exception as exc:
        log.warning("positions fetch failed for %s: %s", proxy_wallet, exc)
        raise RuntimeError(f"v2 positions unavailable for {proxy_wallet}") from exc

    positions: list[Position] = []
    for item in data:
        if isinstance(item, dict) and item.get("status") in (
            "CLOSED", "REDEEMABLE", "REDEEMABLE_LOST", "MERGEABLE",
        ):
            continue
        try:
            outcome = item["outcome"]
            outcome_id = item["token_id"]
            condition_id = item["condition_id"]
            if any(not isinstance(v, str) or not v.strip() for v in (outcome, outcome_id, condition_id)):
                raise ValueError("Missing outcome/condition/token identity")
            outcome, outcome_id, condition_id = outcome.strip(), outcome_id.strip(), condition_id.strip()
            index = item["outcome_index"]
            if type(index) is not int or index < 0 or index == 999:
                raise ValueError("Unavailable outcome index")
            if item["proxy_wallet"].lower() != proxy_wallet.lower() or item["status"] != "OPEN":
                raise ValueError("Wrong wallet or non-OPEN lifecycle")
            values = []
            for name in ("current_price", "current_value", "avg_price", "current_size",
                         "unrealized_pnl", "percent_pnl", "entry_cost_usdc"):
                value = item[name]
                if value is None or isinstance(value, bool):
                    raise ValueError("Unavailable " + name)
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError("Non-finite " + name)
                values.append(value)
            cur_price, current_val, avg_price, size, cash_pnl, percent_pnl, basis = values
            if not (0 <= cur_price <= 1 and 0 < avg_price <= 1 and size > 0 and current_val >= 0 and basis > 0):
                raise ValueError("Invalid price/holding/basis economics")
            if not math.isclose(current_val, size * cur_price, rel_tol=1e-4, abs_tol=.02):
                raise ValueError("Inconsistent current holding/value")
            if not math.isclose(cash_pnl, current_val - basis, rel_tol=1e-4, abs_tol=.02):
                raise ValueError("Inconsistent unrealized PnL/basis")
            if not math.isclose(percent_pnl, 100 * cash_pnl / basis, rel_tol=1e-4, abs_tol=.02):
                raise ValueError("Inconsistent percent PnL/basis")
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            log.warning("Rejected position outcome/identity/economics for %s: %s", proxy_wallet, exc)
            continue
        if not MIN_PRICE <= cur_price <= MAX_PRICE or current_val < MIN_POSITION_VALUE:
            log.debug("Rejected position outside research price/value bounds for %s", proxy_wallet)
            continue
        if outcome.upper() in {"YES", "NO"}:
            outcome = outcome.upper()

        positions.append(Position(
            proxy_wallet=proxy_wallet,
            username="",         # filled in by caller
            trader_rank=0,       # filled in by caller
            trader_pnl=0.0,      # filled in by caller
            condition_id=condition_id,
            title=item.get("title", "Unknown market"),
            outcome=outcome,
            outcome_id=outcome_id,
            outcome_index=index,
            cur_price=cur_price,
            avg_price=avg_price,
            size=size,
            current_value=current_val,
            cash_pnl=cash_pnl,
            percent_pnl=percent_pnl,
            end_date=item.get("end_date", "") or "",
            slug=item.get("slug", "") or "",
        ))

    return positions


def fetch_all_positions(
    traders,
    max_traders: int = 25,
    max_workers: int = 5,
) -> list[Position]:
    """
    Fetch open positions for up to max_traders concurrently.

    Parameters
    ----------
    traders : list[Trader]
        Trader objects from leaderboard.py
    max_traders : int
        Maximum number of traders to query.
    max_workers : int
        Thread pool size (keep ≤ 5 to stay within API rate limits).

    Returns
    -------
    list[Position]
        All positions across all traders, with username/rank/pnl filled in,
        sorted by trader rank (ascending).
    """
    cohort = [t for t in traders[:max(0, min(max_traders, 50))] if t.proxy_wallet]

    def _fetch_one(trader):
        positions = fetch_positions(trader.proxy_wallet)
        for p in positions:
            p.username = trader.username
            p.trader_rank = trader.rank
            p.trader_pnl = trader.pnl
        return trader, positions

    results: dict[str, list[Position]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 5))) as pool:
        futures = {pool.submit(_fetch_one, t): t for t in cohort}
        for future in as_completed(futures):
            trader, positions = future.result()
            results[trader.proxy_wallet] = positions
            print(
                f"  [{trader.rank}] {trader.username[:20]:<20}"
                f"  pnl=${trader.pnl:,.0f}  positions={len(positions)}"
            )

    # Reconstruct in rank order so logging/report is deterministic
    all_positions: list[Position] = []
    for trader in cohort:
        all_positions.extend(results.get(trader.proxy_wallet, []))

    return all_positions
