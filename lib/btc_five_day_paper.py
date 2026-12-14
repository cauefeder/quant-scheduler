"""Five-day BTC paper signals, observed quotes, and a per-session delivery claim."""
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
from pathlib import Path
import sqlite3
from statistics import quantiles, stdev

DAY = timedelta(days=1)
STEP_MS = 86_400_000
ENTRY_WINDOW = timedelta(minutes=30)
FUNDING_HOURS = 8
FEE_PER_SIDE = .003
PAPER_MULTIPLE = 1.5


def midnight(now):
    if now.utcoffset() is None:
        raise ValueError("Timezone-aware observation required")
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    at: datetime

    def is_fresh(self, now):
        return (
            isfinite(self.bid) and isfinite(self.ask) and 0 < self.bid <= self.ask
            and self.at.utcoffset() is not None
            and timedelta(seconds=-5) <= now-self.at <= timedelta(seconds=90)
        )


@dataclass(frozen=True)
class Setup:
    close: float
    channel: float
    trend: bool
    breakout: bool
    volatility_ok: bool
    previous_trigger: bool

    @property
    def qualifies(self):
        return self.trend and self.breakout and self.volatility_ok


def daily_setup(raw, now):
    """Evaluate the last two closed bars using the research rule."""
    cutoff = int(midnight(now).timestamp()*1000)
    closed = [row for row in raw if int(row[0]) < cutoff]
    if len(closed) < 300 or len(closed)>1000:
        raise ValueError("Incomplete daily history")
    expected = list(range(cutoff-len(closed)*STEP_MS, cutoff, STEP_MS))
    if any(int(row[0])!=stamp or int(row[6])!=stamp+STEP_MS-1 for stamp,row in zip(expected,closed)):
        raise ValueError("Wrong candle coverage")
    prices = [float(row[4]) for row in closed]
    if not all(isfinite(p) and p>0 for p in prices):
        raise ValueError("Invalid close")

    returns = [b/a-1 for a,b in zip(prices,prices[1:])]
    risk = [stdev(returns[i-19:i+1]) for i in range(19,len(returns))]
    fast = slow = prices[0]
    trends = [False]
    for p in prices[1:]:
        fast += (p-fast)*2/17
        slow += (p-slow)*2/65
        trends.append(fast>slow)

    def checks(index):
        channel = max(prices[index-20:index])
        # The cutoff uses the 252 volatility observations before the signal day.
        risk_index = index-20
        ceiling = quantiles(risk[risk_index-252:risk_index],n=4,method="inclusive")[2]
        return channel, trends[index], prices[index]>channel, risk[risk_index]<=ceiling

    last = len(prices)-1
    previous = all(checks(last-1)[1:])
    return Setup(prices[last],*checks(last),previous)


def funding_per_btc(rows, entry, exit_at):
    """Calculate held funding charges using complete eight-hour settlements."""
    if entry.utcoffset() is None or exit_at.utcoffset() is None or exit_at<=entry:
        raise ValueError("Invalid funding interval")
    step = FUNDING_HOURS*3_600_000
    start, stop = [int(stamp.timestamp()*1000) for stamp in (entry,exit_at)]
    expected = set(range((start//step+1)*step, stop+1, step))
    charges = {}
    for row in rows:
        stamp = int(row["fundingTime"])
        bucket = ((stamp+step//2)//step)*step
        if not start<stamp<=stop:
            continue
        mark, rate = float(row["markPrice"]),float(row["fundingRate"])
        if (bucket not in expected or bucket in charges or abs(stamp-bucket)>60_000
                or row["symbol"]!="BTCUSDT" or not isfinite(mark) or mark<=0
                or not isfinite(rate) or abs(rate)>=.05):
            raise ValueError("Invalid funding history")
        charges[bucket] = mark*rate
    if set(charges)!=expected:
        raise ValueError("Pending or incomplete funding history")
    return sum(charges.values())


def decide(previous, setup, quote, now, *, funding=None):
    boundary = midnight(now)
    day = boundary.date().isoformat()
    book = previous or {}
    position = book.get("position")
    armed = bool(book.get("armed", setup is not None and not setup.previous_trigger))
    fresh = quote is not None and quote.is_fresh(now)
    if fresh and quote.at<boundary:
        fresh=False
    event = dict(day=day, observed_at=now.isoformat(), setup=asdict(setup) if setup else None,
                 quote=dict(bid=quote.bid,ask=quote.ask,at=quote.at.isoformat()) if fresh else None,
                 action="DATA UNAVAILABLE", armed=armed, position=position, outcome=None,
                 last_signal_day=day if setup else book.get("last_signal_day"))

    if position:
        if day<position["exit_day"]:
            event["action"]="PAPER HOLD"
        elif not fresh:
            event["action"]="EXIT QUOTE PENDING"
        else:
            entry = position["ask"]
            # Exposure applies to a separate $1 paper account. Include fees on
            # each actually traded amount and preserve missing funding explicitly.
            per_btc = quote.bid-entry-FEE_PER_SIDE*(entry+quote.bid)-(funding or 0.)
            returns = {str(lev): lev*per_btc/(entry*(1+lev*FEE_PER_SIDE)) for lev in (1.,PAPER_MULTIPLE)}
            event.update(action="PAPER EXIT", position=None, armed=False,
                         outcome=dict(entry=position,exit_bid=quote.bid,exit_at=quote.at.isoformat(),
                                      funding_per_btc=funding,sleeve_returns=returns))
        return event

    if not setup:
        return event
    if not setup.qualifies:
        event.update(action="FLAT",armed=True)
    elif not armed or (previous and book.get("last_signal_day")!=(boundary-DAY).date().isoformat()):
        event.update(action="WAIT FOR RESET",armed=False)
    elif now-boundary>ENTRY_WINDOW:
        event.update(action="MISSED WINDOW",armed=False)
    elif not fresh:
        event.update(action="ENTRY QUOTE UNAVAILABLE",armed=False)
    else:
        event.update(action="PAPER LONG",armed=False,
                     position=dict(ask=quote.ask,entry_at=quote.at.isoformat(),
                                   exit_day=(boundary+5*DAY).date().isoformat()))
    return event


class Journal:
    """Keep the observed decision and claim before attempting Telegram transport."""

    def __init__(self, path):
        self.path=Path(path).resolve()

    @staticmethod
    def _tables(db):
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def latest(self):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True)) as db:
            if self._tables(db)!={"paper_daily"}:
                raise ValueError("Invalid paper journal")
            row=db.execute("SELECT event FROM paper_daily ORDER BY day DESC LIMIT 1").fetchone()
            return json.loads(row[0]) if row else None

    def claim(self,event,message,*,expected_previous):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tables=self._tables(db)
            if tables and tables!={"paper_daily"}:
                raise ValueError("Refusing an unrelated database")
            db.execute("""CREATE TABLE IF NOT EXISTS paper_daily
                (day TEXT PRIMARY KEY, event TEXT NOT NULL, message TEXT NOT NULL,
                 delivery TEXT NOT NULL, message_id INTEGER)""")
            last=db.execute("SELECT day FROM paper_daily ORDER BY day DESC LIMIT 1").fetchone()
            if last and last[0]==event["day"]:
                return False
            if (last[0] if last else None)!=expected_previous or (last and last[0]>event["day"]):
                raise ValueError("Paper journal moved during observation")
            db.execute("INSERT INTO paper_daily VALUES (?,?,?,'pending',NULL)",
                       (event["day"],json.dumps(event,allow_nan=False),message))
            return True

    def acknowledge(self, day, message_id):
        if type(message_id) is not int or message_id<=0:
            raise ValueError("Telegram acknowledgement required")
        with closing(sqlite3.connect(self.path)) as db, db:
            count=db.execute("""UPDATE paper_daily SET delivery='acknowledged',message_id=?
                                WHERE day=? AND delivery='pending'""",(message_id,day)).rowcount
            if count!=1:
                raise ValueError("No pending delivery claim")

    def delivery(self, day):
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True)) as db:
            return db.execute("SELECT delivery,message_id FROM paper_daily WHERE day=?",(day,)).fetchone()
