"""Send the daily five-day BTC paper signal to the configured Telegram chat."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lib.btc_five_day_paper import (
    FEE_PER_SIDE, PAPER_MULTIPLE, Journal, Quote, daily_setup, decide, funding_per_btc, midnight,
)

PUBLIC_API = "https://fapi.binance.com/fapi/v1/"
TELEGRAM_KEYS = ("TELEGRAM_BOT_TOKEN","TELEGRAM_CHAT_ID")


def public_json(endpoint, **params):
    query = urlencode({"symbol":"BTCUSDT",**params})
    with urlopen(PUBLIC_API+endpoint+"?"+query,timeout=15) as reply:
        return json.load(reply)


def observe(previous):
    errors=(OSError,ValueError,TypeError,KeyError,IndexError,AttributeError)
    try:
        rows=public_json("klines",interval="1d",limit=1000)
        setup_at=datetime.now(timezone.utc)
        setup=daily_setup(rows,setup_at)
    except errors:
        setup_at=None
        setup=None
    try:
        raw=public_json("ticker/bookTicker")
        if raw["symbol"]!="BTCUSDT":
            raise ValueError("Wrong quote symbol")
        quote=Quote(float(raw["bidPrice"]),float(raw["askPrice"]),
                    datetime.fromtimestamp(int(raw["time"])/1000,timezone.utc))
    except errors:
        quote=None
    now=datetime.now(timezone.utc)
    if setup_at and midnight(setup_at)!=midnight(now):
        setup=None
    position=previous.get("position") if previous else None
    funding=None
    if position and quote and quote.is_fresh(now) and midnight(now).date().isoformat()>=position["exit_day"]:
        try:
            entry=datetime.fromisoformat(position["entry_at"])
            events=public_json("fundingRate",startTime=int(entry.timestamp()*1000)+1,
                               endTime=int(quote.at.timestamp()*1000),limit=1000)
            funding=funding_per_btc(events,entry,quote.at)
        except errors:
            # Preserve the actual exit quote even if funding has not settled.
            pass
    return decide(previous,setup,quote,now,funding=funding)


def render(event):
    setup=event["setup"]
    quote=event["quote"]
    lines=[
        f"BTC PAPER SWING · 5 DAILY SESSIONS · {PAPER_MULTIPLE:g}×",
        event["action"],
        f"BTCUSDT perpetual · {event['day']} UTC decision",
    ]
    if setup:
        def passed(key):
            return "pass" if setup[key] else "fail"

        lines.extend((
            f"Closed price {setup['close']:,.2f} USDT · prior 20-close high {setup['channel']:,.2f}",
            f"EMA 16/64 {passed('trend')} · Breakout {passed('breakout')} · Volatility {passed('volatility_ok')}",
        ))
    if event["action"]=="PAPER LONG":
        spread=(quote["ask"]-quote["bid"])/quote["ask"]*10000
        lines.append(f"Entry observed at {quote['ask']:,.2f} USDT ask · spread {spread:.2f} bps")
    if event["position"]:
        lines.append(f"Paper time exit {event['position']['exit_day']} UTC · first observed bid")
    if event["outcome"]:
        out=event["outcome"]
        returns=out["sleeve_returns"]
        funding_label="funding included" if out["funding_per_btc"] is not None else "funding pending"
        lines.append(f"Exit observed at {out['exit_bid']:,.2f} USDT bid")
        lines.append(f"Paper return at {FEE_PER_SIDE*10000:g} bps/side, {funding_label} · "
                     f"1× {returns['1.0']:+.2%} | 1.5× {returns['1.5']:+.2%}")
    lines.append("Paper research · multiple applies to the research sleeve")
    return "\n".join(lines)


def credentials(path):
    values={}
    if path and path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key,sep,value=line.strip().partition("=")
            if sep and key.strip() in TELEGRAM_KEYS:
                values[key.strip()]=value.strip().strip("'\"")
    token,chat=(os.environ.get(key) or values.get(key,"") for key in TELEGRAM_KEYS)
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+",token) or not re.fullmatch(r"-?\d+",chat):
        raise ValueError("Configured Telegram bot and numeric chat are required")
    return token,int(chat)


def send_message(message, token, chat):
    request=Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps(dict(chat_id=chat,text=message)).encode(),
        headers={"Content-Type":"application/json"},
    )
    with urlopen(request,timeout=15) as reply:
        response=json.load(reply)
    if response.get("ok") is not True or response["result"]["chat"]["id"]!=chat:
        raise ValueError("Telegram acknowledgement mismatch")
    return response["result"]["message_id"]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal",type=Path,required=True)
    parser.add_argument("--env-file",type=Path)
    parser.add_argument("--send",action="store_true",help="Claim and send one report for the current UTC decision day")
    args=parser.parse_args()
    try:
        journal=Journal(args.journal)
        previous=journal.latest()
        now_day=midnight(datetime.now(timezone.utc)).date().isoformat()
        if args.send and previous and previous["day"]==now_day:
            status,message_id=journal.delivery(now_day)
            print(json.dumps(dict(day=now_day,delivery=status,message_id=message_id,duplicate_suppressed=True)))
            return 0 if status=="acknowledged" else 2
        event=observe(previous)
        message=render(event)
        if not args.send:
            print(message)
            return 0
        token,chat=credentials(args.env_file)
        if not journal.claim(event,message,expected_previous=previous["day"] if previous else None):
            print(json.dumps(dict(day=event["day"],duplicate_suppressed=True)))
            return 0
        message_id=send_message(message,token,chat)
        journal.acknowledge(event["day"],message_id)
        print(json.dumps(dict(day=event["day"],action=event["action"],delivery="acknowledged",message_id=message_id)))
        return 0
    except (OSError,ValueError,TypeError,KeyError,AttributeError,sqlite3.DatabaseError) as exc:
        # HTTP exception details can include the Telegram token in its URL.
        print(json.dumps(dict(status="unverified",error_type=type(exc).__name__)),file=sys.stderr)
        return 1


if __name__=="__main__":
    sys.exit(main())
