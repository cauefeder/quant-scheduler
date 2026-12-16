"""Rank wallet-consensus research, preserving the Opportunity consumer fields.

The bounded probability is an unvalidated heuristic, not a forecast. Wallet
exposure contributes no automatic alpha; all Kelly fields remain zero.
Only five candidates receive bounded public metadata/book verification.
No research candidate is written into the actionable signal ledger.
"""
from __future__ import annotations

import sys
from pathlib import Path

_MONOREPO_ROOT = Path(__file__).resolve().parents[1]
if str(_MONOREPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_MONOREPO_ROOT))

try:
    from signal_tracker import log_signal as _log_signal
    from cost_model import estimate_cost as _estimate_cost
except ImportError:
    def _log_signal(*args, **kwargs):  # type: ignore[no-redef]
        raise RuntimeError("signal_tracker or cost_model is unavailable")
    def _estimate_cost(*args, **kwargs):  # type: ignore[no-redef]
        return 0.0

import logging
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from market_context import classify_prediction_market
from PolyTraders.market_eligibility import future_days, FactFetcher, economics

log = logging.getLogger("kelly")

# ── Configurable knobs ────────────────────────────────────────────────────────

# How many top traders must share a position to qualify
MIN_SIGNAL_TRADERS: int = 2

# Minimum current_value (USDC) each smart trader must have in the position
MIN_INDIVIDUAL_EXPOSURE: float = 10.0

# Edge added per smart trader as a fraction of total traders checked.
# E.g. 5/20 traders hold a position → signal = 0.25 → edge = 0.25 * 0.15 = 3.75%
SIGNAL_MULTIPLIER: float = 0.15

# Count-based research only; wallet-size contribution disabled.
COUNT_WEIGHT: float = 0.60
SIZE_WEIGHT: float = 0.0  # Unvalidated exposure alpha disabled

# Mean per-trader exposure that maps to size_signal = 1.0.
# $500 mean exposure → full size weight; below → linear scale.
SIZE_ANCHOR: float = 500.0

# Cap estimated edge at this level (prevents overconfidence)
MAX_EDGE: float = 0.20

# Minimum edge required to even consider a bet
MIN_NET_EDGE: float = 0.025   # 2.5 percentage points

# Kelly fraction: use quarter-Kelly for safety with a small bankroll
KELLY_FRACTION: float = 0.25

# Hard cap: never bet more than this fraction of bankroll on one position
MAX_BET_PCT: float = 0.10

# Skip bets smaller than this (not worth the transaction cost)
MIN_BET_USDC: float = 0.50

# ── Accuracy improvements ─────────────────────────────────────────────────────

# Rank weighting: top traders get more weight in count_signal.
# rank_weight(rank) = RANK_DECAY ^ (rank - 1)
# rank 1 → 1.0, rank 5 → ~0.66, rank 10 → ~0.39, rank 25 → ~0.08
RANK_DECAY: float = 0.90

# Entry-price discount: if the current price is already above smart money's
# average entry, we discount the edge linearly.
# 0% discount when cur_price == wav_entry
# 100% discount when cur_price >= wav_entry + ENTRY_DISCOUNT_CAP
ENTRY_DISCOUNT_CAP: float = 0.10   # 10pp overshoot → edge fully discounted

# Skip markets resolving in fewer than this many days (near-certain / dead alpha)
MIN_DAYS_TO_RESOLVE: float = 1.0


# ── Output dataclass ──────────────────────────────────────────────────────────

@dataclass
class Opportunity:
    condition_id: str
    title: str
    outcome: str
    slug: str                   # market slug for URL construction
    cur_price: float            # current market-implied probability
    n_smart_traders: int        # how many top traders hold this
    total_traders_checked: int
    smart_trader_names: list[str]
    signal_strength: float      # blended count+size signal
    count_signal: float         # n_smart / total_traders
    size_signal: float          # mean_exposure / SIZE_ANCHOR (capped at 1)
    estimated_edge: float       # probability edge above market price (context-adjusted)
    raw_edge: float             # edge before context adjustment
    p_est: float                # p_market + edge
    kelly_full: float           # full Kelly fraction (of bankroll)
    kelly_bet: float            # recommended bet in USDC (fractioned + capped)
    weighted_avg_entry: float   # weighted avg entry price (by position value)
    total_exposure: float       # total USDC all smart traders have in this
    market_structure: str = "Unknown"    # price action context label
    context_quality:  str = "acceptable" # "ideal" | "acceptable" | "avoid"
    context_note:     str = ""           # plain-English structure explanation
    positions: list = field(default_factory=list, repr=False)
    outcome_id: str | None = None  # CLOB token/asset ID for selected outcome

    eligible: bool = False
    blocked_reason: str = "unvalidated_wallet_heuristic"
    missing_fields: tuple = ("validated_event_probability",)
    market_facts: dict = field(default_factory=dict)
    net_ev_per_share: float | None = None
    net_return: float | None = None

    @property
    def url(self) -> str:
        return f"https://polymarket.com/event/{self.slug}" if self.slug else "https://polymarket.com"


# ── Main scoring function ─────────────────────────────────────────────────────

def score_opportunities(
    positions,
    total_traders_checked: int,
    bankroll: float = 100.0,
    kelly_fraction: float = KELLY_FRACTION,
    min_signal_traders: int = MIN_SIGNAL_TRADERS,
    min_net_edge: float = MIN_NET_EDGE,
    *,
    diagnostics: dict | None = None,
) -> list[Opportunity]:
    """
    Aggregate positions by market+outcome, apply smart-money scoring,
    and return research candidates with zero actionable sizing.

    Parameters
    ----------
    positions : list[Position]
        All open positions across all traders (from positions.py).
    total_traders_checked : int
        Total number of traders fetched from leaderboard.
    bankroll : float
        Your total bankroll in USDC.
    kelly_fraction : float
        Fraction of full Kelly to bet (0.25 = quarter-Kelly).
    min_signal_traders : int
        Minimum distinct top traders required to generate a signal.
    min_net_edge : float
        Minimum estimated edge to include an opportunity.
    diagnostics : dict | None
        Optional output with position counts and first-failed group gates.
        Market fact eligibility never validates the wallet heuristic.

    Returns
    -------
    list[Opportunity]
        At most five research candidates ranked by heuristic edge.
    """
    # Positions here already passed positions.py parsing/filtering, not raw API rows.
    # Each rejected group contributes to its first failed gate only.
    stats = dict(positionsReceived=0, positionsBelowMinExposure=0,
        duplicateWalletPositions=0, outcomeGroups=0, contextErrors=0,
        rejections=dict(insufficientExposure=0, insufficientDistinctWallets=0,
            invalidPrice=0, invalidExpiry=0, tooSoon=0, nonpositiveExposure=0,
            insufficientContextEdge=0), candidatesBeforeLimit=0, limitDropped=0,
        factChecks=0, candidatesReturned=0, marketFactsEligible=0, tradeEligible=0)
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update(stats)
        stats = diagnostics
    rejected = stats["rejections"]
    # Group positions by (condition_id, outcome) — unique market side
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for p in positions:
        stats["positionsReceived"] += 1
        # Prefer stable token identity; old binary Position callers remain valid.
        key = (p.condition_id, getattr(p, "outcome_id", None) or p.outcome)
        groups[key].append(p)

    stats["outcomeGroups"] = len(groups)
    opportunities: list[Opportunity] = []

    for (condition_id, _outcome_key), pos_list in groups.items():
        # Filter: each trader must have meaningful exposure
        sig = [p for p in pos_list if p.current_value >= MIN_INDIVIDUAL_EXPOSURE]

        stats["positionsBelowMinExposure"] += len(pos_list) - len(sig)
        if len(sig) < min_signal_traders:
            rejected["insufficientExposure"] += 1
            continue

        # Deduplicate: one entry per trader (take the largest position if duplicated)
        seen_wallets: dict[str, object] = {}
        for p in sig:
            if p.proxy_wallet not in seen_wallets or p.current_value > seen_wallets[p.proxy_wallet].current_value:
                seen_wallets[p.proxy_wallet] = p
        stats["duplicateWalletPositions"] += len(sig) - len(seen_wallets)
        sig = list(seen_wallets.values())

        if len(sig) < min_signal_traders:
            rejected["insufficientDistinctWallets"] += 1
            continue

        # Market data from the position with the largest exposure
        sig_sorted = sorted(sig, key=lambda p: p.current_value, reverse=True)
        representative = sig_sorted[0]
        outcome = representative.outcome
        outcome_id = getattr(representative, "outcome_id", None)
        cur_price = representative.cur_price
        title = representative.title

        # Sanity check price
        if not math.isfinite(cur_price) or not 0.01 < cur_price < 0.99:
            rejected["invalidPrice"] += 1
            continue

        days_left = future_days(representative.end_date)
        if days_left is None:
            rejected["invalidExpiry"] += 1
            continue
        if days_left < MIN_DAYS_TO_RESOLVE:
            rejected["tooSoon"] += 1
            continue

        # Weighted average entry price (weighted by current position value)
        total_val = sum(p.current_value for p in sig)
        if total_val <= 0:
            rejected["nonpositiveExposure"] += 1
            continue
        wav_entry = sum(p.avg_price * p.current_value for p in sig) / total_val

        # ── Signal & edge ────────────────────────────────────────────────────
        n = len(sig)
        mean_exposure = total_val / n

        # Improvement 1: rank-weighted count signal
        # Higher-ranked traders (lower rank number) contribute more weight
        total_possible_weight = sum(
            RANK_DECAY ** (r - 1) for r in range(1, total_traders_checked + 1)
        )
        smart_weight = sum(RANK_DECAY ** max(int(p.trader_rank or 1) - 1, 0) for p in sig)
        count_signal = min(1.0, smart_weight / max(total_possible_weight, 1e-9))

        size_signal = min(mean_exposure / SIZE_ANCHOR, 1.0)
        signal_strength = COUNT_WEIGHT * count_signal + SIZE_WEIGHT * size_signal
        raw_edge = min(signal_strength * SIGNAL_MULTIPLIER, MAX_EDGE)

        # Improvement 2: discount edge if current price already above smart money entry
        overshoot = max(0.0, cur_price - wav_entry)
        entry_discount = max(0.0, 1.0 - overshoot / ENTRY_DISCOUNT_CAP)
        estimated_edge = raw_edge * entry_discount

        # ── Market structure context (Phase 1) ───────────────────────────────
        try:
            ctx = classify_prediction_market(
                condition_id=condition_id,
                cur_price=cur_price,
                wav_entry=wav_entry,
                total_exposure=total_val,
                token_id=outcome_id, fetch_history=False,
            )
            estimated_edge *= ctx.edge_mult
            market_structure = ctx.structure.value if hasattr(ctx.structure, "value") else str(ctx.structure)
            context_quality = ctx.quality
            context_note = ctx.note
        except Exception as exc:
            stats["contextErrors"] += 1
            log.debug("market_context classify failed for %s: %s", condition_id, exc)
            market_structure = "Unknown"
            context_quality = "acceptable"
            context_note = ""

        if estimated_edge < min_net_edge:
            rejected["insufficientContextEdge"] += 1
            continue

        # Research probability only: preserve fields, never size or log a trade.
        p_est = min(0.99, max(0.0, cur_price + estimated_edge))
        estimated_edge = p_est - cur_price
        kelly_full = kelly_bet = 0.0

        slug = representative.slug or ""
        opportunities.append(Opportunity(
            condition_id=condition_id,
            title=title,
            outcome=outcome,
            slug=slug,
            cur_price=cur_price,
            n_smart_traders=n,
            total_traders_checked=total_traders_checked,
            smart_trader_names=[p.username for p in sig_sorted],
            signal_strength=signal_strength,
            count_signal=count_signal,
            size_signal=size_signal,
            estimated_edge=estimated_edge,
            raw_edge=raw_edge,
            p_est=p_est,
            kelly_full=kelly_full,
            kelly_bet=kelly_bet,
            weighted_avg_entry=wav_entry,
            total_exposure=total_val,
            market_structure=market_structure,
            context_quality=context_quality,
            context_note=context_note,
            positions=sig_sorted,
            outcome_id=outcome_id,
        ))

    opportunities.sort(key=lambda o: o.estimated_edge, reverse=True)
    stats["candidatesBeforeLimit"] = len(opportunities)
    stats["limitDropped"] = max(0, len(opportunities) - 5)
    stats["candidatesReturned"] = min(5, len(opportunities))
    fetcher = FactFetcher()
    for opp in opportunities[:5]:
        stats["factChecks"] += 1
        facts = fetcher.fetch(opp.condition_id, opp.outcome_id, opp.outcome)
        opp.market_facts = facts
        opp.eligible = facts.get("eligible", False)
        stats["marketFactsEligible"] += bool(opp.eligible)
        opp.missing_fields = tuple(facts.get("missing_fields", [])) + ("validated_event_probability",)
        opp.blocked_reason = facts.get("blocked_reason") or "unvalidated_wallet_heuristic"
        e = economics(opp.p_est, facts)
        if e:
            opp.cur_price = facts["entry_price"]
            opp.estimated_edge = e["gross_edge"]
            opp.net_ev_per_share = e["net_ev_per_share"]
            opp.net_return = e["net_return"]
    return opportunities[:5]
