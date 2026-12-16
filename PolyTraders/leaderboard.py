"""
leaderboard.py — Fetch top traders from Polymarket leaderboard.

API: GET https://data-api.polymarket.com/v2/leaderboard
One first page only, capped at 50; never send offset or follow cursors.
Finite-window PnL is marked equity change net of flows (USDC), including
unrealized marks and combos. ALL is realized-only lifetime PnL.
Volume is both-sides SHARES, never a dollar amount.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math

import requests

LEADERBOARD_URL = "https://data-api.polymarket.com/v2/leaderboard"
log = logging.getLogger("leaderboard")

HEADERS = {
    "User-Agent": "PolyTraders/1.0",
    "Accept": "application/json",
}


@dataclass
class Trader:
    rank: int
    proxy_wallet: str
    username: str
    pnl: float       # USDC; see pnl_basis (finite periods include marked moves)
    vol: float       # v2 both-sides SHARES, NOT USDC; retained consumer field
    verified: bool
    x_username: str = ""
    vol_unit: str = "shares"
    pnl_basis: str = "unspecified"


def fetch_top_traders(
    time_period: str = "WEEK",
    order_by: str = "PNL",
    limit: int = 30,
    category: str = "OVERALL",
) -> list[Trader]:
    """Read at most 50 ranked rows, preserving competition ranks and API order.

    Legacy call arguments remain DAY/WEEK/MONTH/ALL and PNL/VOL. Results
    are a bounded sample even when pagination.has_more is true. Network,
    schema and unavailable economics errors propagate; no v1 fallback.
    """
    limit = max(0, min(limit, 50))
    if not limit:
        return []
    period = time_period.lower()
    sort = {"PNL": "PNL", "VOL": "VOLUME", "VOLUME": "VOLUME"}.get(order_by.upper())
    if period not in {"day", "week", "month", "all"} or sort is None:
        raise ValueError("Unsupported leaderboard period or order")
    params = dict(time_period=period, sort_by=sort, limit=limit, category=category.lower())
    resp = requests.get(LEADERBOARD_URL, params=params, headers=HEADERS, timeout=3,
                        allow_redirects=False)
    resp.raise_for_status()
    page = resp.json()
    if (not isinstance(page, dict) or not isinstance(page.get("data"), list)
            or not isinstance(page.get("pagination"), dict)):
        raise ValueError("Invalid v2 leaderboard data/pagination envelope")
    basis = "realized_lifetime" if period == "all" else "marked_equity_change_net_of_flows"
    log.info("v2 leaderboard: period=%s pnl_basis=%s (USDC); volume unit=shares; first page only",
             period, basis)
    traders: list[Trader] = []
    for item in page["data"][:limit]:
        try:
            rank = item["rank"]
            wallet = item["user_id"]
            pnl = item["pnl"]
            volume = item["volume"]
            if (type(rank) is not int or rank < 1 or not isinstance(wallet, str) or not wallet.strip()
                    or isinstance(pnl, bool) or isinstance(volume, bool)
                    or pnl is None or volume is None):
                raise ValueError("Unavailable rank, wallet, PnL or shares volume")
            pnl, volume = float(pnl), float(volume)
            if not math.isfinite(pnl) or not math.isfinite(volume) or volume < 0:
                raise ValueError("Invalid PnL or shares volume")
            verified = item["verified"]
            if type(verified) is not bool:
                raise ValueError("Invalid verification flag")
            traders.append(Trader(rank=rank, proxy_wallet=wallet,
                username=item.get("user_name") or (wallet[:8] + "..."), pnl=pnl,
                vol=volume, verified=verified, x_username=item.get("x_username") or "",
                pnl_basis=basis))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Invalid v2 leaderboard row; no economic defaults substituted") from exc
    return traders
