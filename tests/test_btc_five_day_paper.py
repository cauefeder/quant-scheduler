from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lib.btc_five_day_paper import Journal, Quote, Setup, daily_setup, decide, funding_per_btc

T = datetime(2026, 12, 15, tzinfo=timezone.utc)
SETUP = Setup(50_500, 50_000, True, True, True, False)


class FiveDayPaperTests(unittest.TestCase):
    def test_incomplete_candle_cannot_change_signal(self):
        day = 86_400_000
        end = int(T.timestamp()*1000)
        bars = []
        for i in range(320):
            opened = end-(319-i)*day
            close = 40_000+i*10
            bars.append([opened, close, close+5, close-5, close, 100, opened+day-1])
        expected = daily_setup(bars[:-1], T)
        bars[-1][4] = 1_000_000
        self.assertEqual(expected, daily_setup(bars, T))
        with self.assertRaises(ValueError):
            daily_setup(bars[:-2], T)

    def test_missed_window_does_not_book_an_entry(self):
        now = T + timedelta(hours=3)
        event = decide(None, SETUP, Quote(50_000, 50_001, now), now)
        self.assertEqual(event["action"], "MISSED WINDOW")
        self.assertIsNone(event["position"])

    def test_already_persistent_breakout_waits_for_reset(self):
        setup = Setup(50_500, 50_000, True, True, True, True)
        event = decide(None, setup, Quote(50_000,50_001,T), T)
        self.assertEqual(event["action"],"WAIT FOR RESET")

    def test_entry_holds_then_exits_at_first_quote_on_fifth_day(self):
        then = T+timedelta(minutes=5)
        entry = decide(None,SETUP,Quote(50_000,50_001,then),then)
        self.assertEqual(entry["action"],"PAPER LONG")
        self.assertEqual(entry["position"]["ask"],50_001)
        self.assertEqual(entry["position"]["exit_day"],"2026-12-20")
        held = decide(entry,SETUP,None,then+timedelta(days=4))
        self.assertEqual(held["action"],"PAPER HOLD")
        expiry = T + timedelta(days=5, minutes=3)
        overdue = decide(held,SETUP,None,expiry)
        self.assertEqual(overdue["action"],"EXIT QUOTE PENDING")
        closed = decide(overdue,SETUP,Quote(51_100,51_101,expiry),expiry,funding=25.)
        self.assertEqual(closed["action"],"PAPER EXIT")
        self.assertIsNone(closed["position"])
        self.assertAlmostEqual(closed["outcome"]["funding_per_btc"],25.)

    def test_same_day_keeps_one_claim_and_one_state_transition(self):
        with TemporaryDirectory() as temp:
            journal=Journal(Path(temp)/"paper.sqlite3")
            event=decide(None,SETUP,Quote(50_000,50_001,T),T)
            first=journal.claim(event,"report",expected_previous=None)
            second=journal.claim(event,"different report",expected_previous=None)
            self.assertTrue(first)
            self.assertFalse(second)
            journal.acknowledge(event["day"],123)
            self.assertEqual(journal.delivery(event["day"]),("acknowledged",123))

    def test_funding_uses_only_complete_in_position_settlements(self):
        entry=T+timedelta(minutes=5)
        end=T+timedelta(days=1,minutes=5)
        events=[dict(symbol="BTCUSDT",fundingTime=int((T+timedelta(hours=h)).timestamp()*1000),
                     fundingRate="0.0001",markPrice="50000") for h in (8,16,24)]
        self.assertEqual(funding_per_btc(events,entry,end),15.)
        with self.assertRaises(ValueError):
            funding_per_btc(events[:-1],entry,end)


if __name__=="__main__":
    unittest.main()
