"""
smart_money.py — Smart Money Scanner for Polymarket.

Tracks the top Polymarket traders (by weekly PnL on the public leaderboard)
and aggregates their open positions into per-market directional signals.

Used by reporting.py to cross-reference with calibration-based BetIdeas,
surfacing markets where both the crowd wisdom (calibration) and informed
capital (smart money) agree on the same side.

Public API
----------
build_smart_money_signals(...)  → list[SmartMoneySignal]
aggregate_signals(...)          → list[SmartMoneySignal]   (pure, testable)
SmartMoneySignal                → dataclass
TraderPosition                  → dataclass
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import math
from time import monotonic

import httpx

_LEADERBOARD_URL = "https://data-api.polymarket.com/v2/leaderboard"
_POSITIONS_URL = "https://data-api.polymarket.com/v2/positions"

# Module-level defaults (can be overridden per call)
_TOP_N_TRADERS = 25
_MIN_POSITION_VALUE = 200.0  # USD current market value
_MIN_TRADER_AGREEMENT = 2    # at least N distinct top-traders on the same market
_MAX_WORKERS = 5             # concurrent position fetches (stay below rate limit)
_POSITION_PAGE_SIZE = 250
_MAX_POSITION_PAGES = 8


# ── Data structures ───────────────────────────────────────────────────────────

@dataclass
class TraderPosition:
    """One trader's open position in a single Polymarket market."""
    market_slug: str
    question: str
    outcome: str          # "Yes" or "No" (raw string from API)
    avg_price: float      # 0.0–1.0 entry price
    current_value: float  # USD value at current price
    condition_id: str = ""
    outcome_id: str = ""


@dataclass
class SmartMoneySignal:
    """
    Aggregated smart money signal for one market.

    Produced by combining positions from multiple top-ranked traders.
    ``side`` is the majority direction by USD value.
    """
    market_slug: str
    question: str
    side: str          # "YES" or "NO"
    yes_value: float   # total USD held in YES positions
    no_value: float    # total USD held in NO positions
    trader_count: int  # distinct top-traders with any position here
    url: str

    @property
    def total_value(self) -> float:
        return self.yes_value + self.no_value

    @property
    def confidence(self) -> float:
        """
        Fraction of total smart-money value on the majority side.

        0.5 = perfectly split, 1.0 = unanimous.
        Returns 0.5 when there is no value (degenerate case).
        """
        total = self.yes_value + self.no_value
        if total <= 0:
            return 0.5
        majority_value = self.yes_value if self.side == "YES" else self.no_value
        return majority_value / total

    @property
    def is_yes(self) -> bool:
        return self.side == "YES"


# ── Network helpers (isolated for easy mocking in tests) ─────────────────────

def _validated_page(data, name, *, limit=50, first=True):
    if not isinstance(data,dict) or not isinstance(data.get('data'),list):
        raise RuntimeError('Invalid v2 '+name+' envelope')
    pagination=data.get('pagination')
    if (not isinstance(pagination,dict)
            or type(pagination.get('limit')) is not int or not 0<pagination['limit']<=limit
            or type(pagination.get('offset')) is not int or pagination['offset']<0
            or (first and pagination['offset']!=0)
            or type(pagination.get('has_more')) is not bool
            or len(data['data'])>pagination['limit']):
        raise RuntimeError('Invalid v2 '+name+' pagination')
    return pagination


def _fetch_leaderboard(
    window: str = "week",
    limit: int = 50,
    timeout: float = 15.0,
) -> list[str]:
    """
    Fetch top-trader proxy wallet addresses from the Polymarket leaderboard.

    One first page, capped at 50. Unavailable/schema failures raise; a
    successfully decoded empty page alone means an empty sample.
    """
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(
                _LEADERBOARD_URL,
                params={
                    "time_period": window.lower(),
                    "sort_by": "PNL",
                    "limit": max(0,min(limit,50)),
                    "category": "overall",
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        raise RuntimeError('Smart-money leaderboard unavailable') from exc

    _validated_page(data,'leaderboard')

    addresses: list[str] = []
    for item in data['data'][:max(0,min(limit,50))]:
        addr=item.get('user_id') if isinstance(item,dict) else None
        if not isinstance(addr,str) or not addr.strip():
            raise RuntimeError('Invalid v2 wallet identity')
        addr=addr.strip().lower()
        if addr not in addresses:addresses.append(addr)
    return addresses


def _fetch_position_rows(address: str, min_value: float, timeout: float) -> list[dict]:
    # CASH uses the same mark-to-market threshold as the local filter. Below
    # the provider's token dust floor, preserve the original token query.
    use_value_filter = min_value >= .1
    params = dict(
        user=address, limit=_POSITION_PAGE_SIZE, status='OPEN',
        filter_type='CASH' if use_value_filter else 'TOKENS',
        filter_amount=min_value if use_value_filter else .01,
        sort_by='CURRENT_VALUE', sort_direction='DESC',
    )
    deadline = monotonic() + 2 * timeout
    cursors: set[str] = set()
    rows: list[dict] = []
    with httpx.Client(timeout=timeout) as client:
        for page_number in range(_MAX_POSITION_PAGES):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise RuntimeError('Smart-money wallet coverage incomplete at time limit')
            try:
                response = client.get(_POSITIONS_URL, params=params, timeout=min(timeout, remaining))
                response.raise_for_status()
                payload = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise RuntimeError('Smart-money wallet positions unavailable') from exc

            page = _validated_page(payload, 'positions', limit=_POSITION_PAGE_SIZE, first=page_number==0)
            rows.extend(payload['data'])
            cursor = page.get('next_cursor')
            if not page['has_more']:
                if cursor is not None:
                    raise RuntimeError('Invalid v2 positions terminal cursor')
                return rows
            if not isinstance(cursor, str) or not cursor.strip():
                raise RuntimeError('Smart-money wallet coverage incomplete: missing cursor')
            if cursor in cursors:
                raise RuntimeError('Smart-money wallet coverage incomplete: repeated cursor')
            cursors.add(cursor)
            params = dict(params, cursor=cursor)
    raise RuntimeError('Smart-money wallet coverage incomplete at page limit')


def _fetch_trader_positions(
    address: str,
    min_value: float = _MIN_POSITION_VALUE,
    timeout: float = 10.0,
) -> list[TraderPosition]:
    """
    Fetch open positions for a single trader.

    Filters out positions whose current USD value is below *min_value*.
    Unsupported/unidentified outcome rows are excluded. HTTP/schema failures
    raise before an exporter can publish a false zero-wallet success.
    """
    if not math.isfinite(min_value) or min_value < 0 or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Position filter and timeout must be finite with a positive timeout')
    rows = _fetch_position_rows(address, min_value, timeout)

    out: list[TraderPosition] = []
    seen_tokens: set[str] = set()
    for item in rows:
        if not isinstance(item,dict):continue
        slug=item.get('slug');question=item.get('title','');outcome=item.get('outcome')
        condition=item.get('condition_id');token=item.get('token_id');index=item.get('outcome_index')
        opposite=item.get('opposite_outcome');other_token=item.get('opposite_token_id')
        if any(not isinstance(v,str) or not v.strip() for v in (slug,condition,token,outcome,opposite,other_token)):
            continue
        slug,condition,token,outcome,opposite,other_token=(v.strip() for v in (slug,condition,token,outcome,opposite,other_token))
        if ({outcome.upper(),opposite.upper()}!={'YES','NO'} or token==other_token
                or item.get('status')!='OPEN' or str(item.get('proxy_wallet','')).lower()!=address.lower()
                or type(index) is not int or index not in (0,1)):continue
        try:
            numbers=[item.get(k) for k in ('avg_price','current_value','current_price','current_size')]
            if any(v is None or isinstance(v,bool) for v in numbers):continue
            avg_price,current_value,price,size=map(float,numbers)
        except (TypeError, ValueError):
            continue
        if (not isinstance(slug,str) or not slug or current_value<min_value or size<=0
                or not all(math.isfinite(v) for v in (avg_price,current_value,price,size))
                or not 0<=avg_price<=1 or not 0<=price<=1
                or not math.isclose(current_value,price*size,rel_tol=1e-4,abs_tol=.02)):
            continue
        if token in seen_tokens:
            raise RuntimeError('Smart-money wallet coverage inconsistent: duplicate position')
        seen_tokens.add(token)
        out.append(TraderPosition(
            market_slug=slug,
            question=question,
            outcome=outcome.capitalize(),
            avg_price=avg_price,
            current_value=current_value,
            condition_id=condition,
            outcome_id=token,
        ))
    return out


# ── Core aggregation (pure function — no I/O) ─────────────────────────────────

def aggregate_signals(
    positions_by_trader: list[list[TraderPosition]],
    min_traders: int = _MIN_TRADER_AGREEMENT,
) -> list[SmartMoneySignal]:
    """
    Aggregate positions from multiple traders into per-market signals.

    Parameters
    ----------
    positions_by_trader:
        One inner list per trader, each containing that trader's positions.
    min_traders:
        Minimum number of distinct top-traders required for a market signal
        to be emitted.  Filters out thin, single-trader signals.

    Returns
    -------
    list[SmartMoneySignal] sorted by total_value descending.
    """
    yes_val: dict[str, float] = defaultdict(float)
    no_val: dict[str, float] = defaultdict(float)
    questions: dict[str, str] = {}
    trader_sets: dict[str, set[int]] = defaultdict(set)

    for idx, positions in enumerate(positions_by_trader):
        for pos in positions:
            if not isinstance(pos.outcome,str) or pos.outcome.upper() not in {'YES','NO'}:
                continue
            if not math.isfinite(pos.current_value) or pos.current_value<=0:
                continue
            slug = pos.market_slug
            questions[slug] = pos.question
            trader_sets[slug].add(idx)
            if pos.outcome.lower().startswith("y"):
                yes_val[slug] += pos.current_value
            else:
                no_val[slug] += pos.current_value

    signals: list[SmartMoneySignal] = []
    for slug, question in questions.items():
        n_traders = len(trader_sets[slug])
        if n_traders < min_traders:
            continue
        yes = yes_val[slug]
        no = no_val[slug]
        if yes + no <= 0:
            continue
        side = "YES" if yes >= no else "NO"
        signals.append(SmartMoneySignal(
            market_slug=slug,
            question=question,
            side=side,
            yes_value=yes,
            no_value=no,
            trader_count=n_traders,
            url=f"https://polymarket.com/event/{slug}",
        ))

    signals.sort(key=lambda s: s.total_value, reverse=True)
    return signals


# ── Public entry point ────────────────────────────────────────────────────────

def build_smart_money_signals(
    top_n_traders: int = _TOP_N_TRADERS,
    min_position_value: float = _MIN_POSITION_VALUE,
    min_traders: int = _MIN_TRADER_AGREEMENT,
    leaderboard_window: str = "week",
) -> list[SmartMoneySignal]:
    """
    Full smart-money pipeline: leaderboard → positions → aggregate.

    1. Fetch top *top_n_traders* addresses from the Polymarket leaderboard.
    2. For each address, fetch open positions (filtered by *min_position_value*).
    3. Aggregate into per-market signals requiring at least *min_traders*.

    A network failure aborts this sample; callers must report unavailable data.
    """
    addresses = _fetch_leaderboard(window=leaderboard_window, limit=top_n_traders * 2)
    addresses = addresses[:top_n_traders]
    if not addresses:
        return []

    # Fetch positions concurrently — ~5x faster than sequential
    positions_by_trader: list[list[TraderPosition]] = [[] for _ in addresses]
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        futures = {
            pool.submit(_fetch_trader_positions, addr, min_value=min_position_value): idx
            for idx, addr in enumerate(addresses)
        }
        for future in as_completed(futures):
            positions_by_trader[futures[future]] = future.result()

    return aggregate_signals(positions_by_trader, min_traders=min_traders)
