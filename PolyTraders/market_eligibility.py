"""Fail-closed public market facts; share-unit settlement economics.

Contracts: docs.polymarket.com/market-data/market-details,
/market-data/prices-order-books and /trading/fees (verified 2026-09-25).
Only the documented exponent=1 taker fee curve is supported.
"""
from __future__ import annotations
import json
import math
import time
from datetime import datetime, timezone
from decimal import Decimal
import requests

MAX_AGE = 60
_CACHE = {}


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and not isinstance(value, bool) else None
    except (ValueError, TypeError):
        return None


def array(value):
    try:
        result = json.loads(value) if isinstance(value, str) else value
        return result if isinstance(result, list) else []
    except ValueError:
        return []


def future_days(value, now=None):
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            return None
        days = (dt.timestamp() - (time.time() if now is None else now)) / 86400
        return days if days > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def cents(value):
    s = format((Decimal(str(value)) * 100).quantize(Decimal('0.000001')), 'f')
    return (s.rstrip('0').rstrip('.') if '.' in s else s) + 'c'


def assess_market(market, book, token, outcome, *, now=None, notional=10.0):
    """Validate a $10 depth probe, not a trade approval. VWAP includes spread/impact."""
    now = time.time() if now is None else now
    market = market if isinstance(market, dict) else {}
    book = book if isinstance(book, dict) else {}
    missing = []
    def require(ok, name):
        if not ok:
            missing.append(name)
    require(future_days(market.get('endDate'), now) is not None, 'expiry')
    for key, expected in [('active', True), ('closed', False), ('acceptingOrders', True)]:
        require(market.get(key) is expected, key)
    require(market.get('archived') is not True and market.get('enableOrderBook') is not False, 'orderbook_enabled')
    require(bool(str(market.get('description') or '').strip()), 'settlement_rules')
    tokens, labels = array(market.get('clobTokenIds')), array(market.get('outcomes'))
    require(bool(token) and len(tokens) == len(labels) and any(
        str(t) == str(token) and str(o).casefold() == str(outcome).casefold()
        for t, o in zip(tokens, labels)) and str(book.get('asset_id')) == str(token), 'token_identity')
    require(bool(market.get('conditionId')) and book.get('market') == market.get('conditionId'), 'condition_identity')
    stamp = number(book.get('timestamp'))
    require(stamp is not None and 0 <= now - stamp/1000 <= MAX_AGE, 'book_freshness')
    source_stamp = number(market.get('source_as_of'))
    require(source_stamp is not None and 0 <= now-source_stamp <= MAX_AGE, 'metadata_freshness')
    tick = number(book.get('tick_size'))
    require(tick is not None and 0 < tick < 1, 'tick_size')
    minimum = number(book.get('min_order_size'))
    require(minimum is not None and minimum > 0, 'minimum_order_size')
    asks, bids = [], []
    for key, levels in [('asks', asks), ('bids', bids)]:
        rows = book.get(key)
        if not isinstance(rows, list):
            missing.append('orderbook')
            continue
        for row in rows:
            if not isinstance(row, dict):
                missing.append('orderbook')
                continue
            p, size = number(row.get('price')), number(row.get('size'))
            if p is None or size is None or not 0 < p < 1 or size <= 0:
                missing.append('orderbook')
                continue
            if tick and tick > 0 and Decimal(str(p)) % Decimal(str(tick)) != 0:
                missing.append('tick_alignment')
            levels.append((p, size))
    asks.sort(); bids.sort(reverse=True)
    require(bool(asks and bids) and (bids[0][0] < asks[0][0] if asks and bids else False), 'orderbook')
    rate = None
    if market.get('feesEnabled') is False:
        rate = 0.0
    elif market.get('feesEnabled') is True:
        schedule = market.get('feeSchedule')
        if isinstance(schedule, dict):
            r = number(schedule.get('rate'))
            if r is not None and 0 <= r <= 1 and number(schedule.get('exponent')) == 1:
                rate = r
    require(rate is not None, 'fee_metadata')
    notional = number(notional)
    require(notional is not None and notional > 0, 'probe_notional')
    remaining, shares, spent, fee = max(notional or 0, 0), 0., 0., 0.
    for p, size in asks:
        take = min(size, remaining/p)
        shares += take; spent += take*p; remaining -= take*p
        if rate is not None:
            fee += take * rate * p * (1-p)
        if remaining < 1e-8:
            break
    require(remaining < 1e-8 and minimum is not None and shares >= minimum, 'executable_depth')
    result = dict(eligible=not missing, missing_fields=sorted(set(missing)),
        condition_id=market.get('conditionId'), outcome_id=token, selected_outcome=outcome,
        expiry=market.get('endDate'), settlement_rules=market.get('description'),
        active=market.get('active'), closed=market.get('closed'), acceptingOrders=market.get('acceptingOrders'),
        source_as_of=datetime.fromtimestamp(source_stamp, timezone.utc).isoformat() if source_stamp and 0 < source_stamp < 32503680000 else None,
        book_timestamp=book.get('timestamp'), provenance='Gamma metadata + CLOB book; public endpoints',
        tick_size=tick, fee_rate=rate, fee_schedule=market.get('feeSchedule'),
        probe_notional=notional, probe_shares=shares, minimum_order_size=minimum,
        ask=asks[0][0] if asks else None, bid=bids[0][0] if bids else None,
        entry_price=spent/shares if shares else None,
        fee_per_share=fee/shares if shares and rate is not None else None)
    result['blocked_reason'] = ', '.join(result['missing_fields'])
    return result


def economics(probability, facts):
    p = number(probability)
    if p is None or not 0 <= p <= 1 or not facts.get('eligible'):
        return {}
    entry, fee = facts['entry_price'], facts['fee_per_share']
    gross = p-entry
    return dict(probability=p, gross_edge=gross, fee_per_share=fee,
        spread_per_share=facts['ask']-facts['bid'], impact_per_share=entry-facts['ask'],
        net_ev_per_share=gross-fee, net_return=(gross-fee)/(entry+fee))


class FactFetcher:
    """Ten public requests maximum, 25s work budget, 30s reusable cache; no retries."""
    def __init__(self, budget=25., max_requests=10):
        self.deadline = time.monotonic()+budget
        self.remaining = max_requests

    def get(self, url, params):
        key = (url, tuple(sorted(params.items())))
        cached = _CACHE.get(key)
        if cached and 0 <= time.time()-cached[0] < 30:
            return cached[1], cached[0]
        left = self.deadline-time.monotonic()
        if self.remaining <= 0 or left <= 0:
            raise TimeoutError('source_budget')
        self.remaining -= 1
        with requests.get(url, params=params, timeout=min(2., left), stream=True,
                          headers={'Accept':'application/json', 'User-Agent':'QuantResearch/1.0'}) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_content(16384):
                size += len(chunk)
                if size > 2_000_000 or time.monotonic() > self.deadline:
                    raise TimeoutError('source_budget')
                chunks.append(chunk)
            value = json.loads(b''.join(chunks))
        stamp = time.time()
        if len(_CACHE) >= 128:
            _CACHE.clear()
        _CACHE[key] = (stamp, value)
        return value, stamp

    def fetch(self, condition_id, token, outcome):
        base = dict(eligible=False, condition_id=condition_id, outcome_id=token, selected_outcome=outcome)
        if not condition_id or not token:
            return dict(base, missing_fields=['condition_token_identity'], blocked_reason='condition_token_identity missing')
        try:
            rows, stamp = self.get('https://gamma-api.polymarket.com/markets', {'condition_ids':condition_id})
            market = next(dict(m) for m in rows if m.get('conditionId') == condition_id)
            market['source_as_of'] = stamp
        except Exception:
            return dict(base, missing_fields=['fresh_market_metadata'],
                        blocked_reason='fresh_market_metadata unavailable or source budget exhausted')
        try:
            book, _ = self.get('https://clob.polymarket.com/book', {'token_id':token})
        except Exception:
            book = {}
        return assess_market(market, book, token, outcome)


def review_context(records, source):
    """Review descriptive evidence independently of the permanent zero-size gate."""
    from lib.jev_review import Target
    targets = []
    for record in records[:5]:
        row = dict(record)
        row['forecast_ready'] = False
        row['actionable_size'] = 0
        row['risk_input'] = {'instrument':'defined_loss', 'source_allowed':False,
                             'source_reason':'Unvalidated event probability; research allocation remains zero',
                             'existing_method':'Bought outcome shares: full stake at risk; Kelly sizing disabled.'}
        # Model validation affects allocation, not a narrow description of facts.
        missing = [m for m in row.get('missing_fields', []) if m != 'validated_event_probability']
        if not row.get('eligible') and not missing:
            missing.append('fresh_market_facts')
        if row.get('eligible'):
            try:
                stamp = datetime.fromisoformat(str(row.get('source_as_of')).replace('Z', '+00:00'))
                if stamp.tzinfo is None or not 0 <= time.time()-stamp.timestamp() <= MAX_AGE:
                    raise ValueError('stale')
            except (ValueError, TypeError, OverflowError):
                missing.append('market_facts_freshness')
        if not row.get('observations'):
            missing.append('research_observations')
        if not str(row.get('thesis') or '').strip():
            missing.append('thesis')
        missing = tuple(dict.fromkeys(missing))
        targets.append(Target(label=f"{row.get('title', 'Market')} / {row.get('selected_outcome', '?')}",
            success='', kind='analysis', blocked=bool(missing), evidence=row,
            missing_fields=missing, blocked_reason=', '.join(missing)))
    return targets, dict(source=source, markets=[t.evidence for t in targets],
                         actionable_size=0, forecast_validation_status='unvalidated', research_only=True)
