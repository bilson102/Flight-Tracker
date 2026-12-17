"""Offline tests: fake API responses, real alert logic. Run: python -m unittest -v"""
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tracker  # noqa: E402

CFG = tracker.load_config(Path(tracker.ROOT / "config.yaml"))


def fare(origin, dest, price, dep="2027-03-04", ret="2027-03-15", airline="UA", city=None):
    return {"origin": origin, "origin_airport": origin, "destination": city or dest,
            "destination_airport": dest, "price": price, "airline": airline,
            "departure_at": dep + "T10:00:00-05:00", "return_at": ret + "T12:00:00+01:00",
            "transfers": 1, "return_transfers": 1, "link": "/search/x"}


def make_fetch(table):
    """table: function(params) -> list of rows."""
    def fetch(params, token):
        return table(params)
    return fetch


def seed(hist, key, prices, days_ago_start=20):
    t0 = tracker.now() - timedelta(days=days_ago_start)
    for i, p in enumerate(prices):
        hist["series"].setdefault(key, []).append([(t0 + timedelta(days=i)).isoformat(), p])


class T(unittest.TestCase):
    def setUp(self):
        CFG["scan"]["request_delay_seconds"] = 0

    def run_scan(self, table):
        return tracker.scan(CFG, "tok", fetch=make_fetch(table))

    def test_filters_trip_length_and_window(self):
        def table(p):
            if p.get("destination") == "KEF" and p["origin"] == "CLE" and p["departure_at"] == "2027-03":
                return [fare("CLE", "KEF", 300, ret="2027-03-30"),   # 26 days: too long
                        fare("CLE", "KEF", 350, ret="2027-03-06"),   # 2 days: too short
                        fare("CLE", "KEF", 420),                     # 11 days: ok
                        fare("CLE", "KEF", 100, dep="2028-01-05", ret="2028-01-10")]  # outside 2027
            return []
        watched, _ = self.run_scan(table)
        self.assertEqual(watched["w|Iceland|2027-03"].price, 420)

    def test_watched_10pct_drop_alerts_and_9pct_does_not(self):
        hist = {"series": {}, "alerts": {}}
        seed(hist, "w|Japan|2027-03", [1200, 1190, 1210, 1200])
        for price, expect in [(1090, False), (1060, True)]:
            def table(p, price=price):
                if p.get("destination") == "TYO" and p["origin"] == "CMH" and p["departure_at"] == "2027-03":
                    return [fare("CMH", "HND", price, city="TYO")]
                return []
            watched, anywhere = self.run_scan(table)
            alerts = tracker.evaluate(CFG, hist, watched, anywhere)
            self.assertEqual(bool(alerts), expect, f"price {price}")
        self.assertEqual(alerts[0].kind, "drop")

    def test_first_run_has_no_false_alerts(self):
        hist = {"series": {}, "alerts": {}}
        watched, anywhere = self.run_scan(lambda p: [fare(p["origin"], p.get("destination", "LIS"), 900)])
        self.assertEqual(tracker.evaluate(CFG, hist, watched, anywhere), [])

    def test_anywhere_35pct_deal(self):
        hist = {"series": {}, "alerts": {}}
        for m in ["2027-02", "2027-03", "2027-04"]:
            seed(hist, f"a|LIS|{m}", [800, 820, 790])
        def table(p):
            if "destination" not in p and p["origin"] == "PIT" and p["departure_at"] == "2027-03":
                return [fare("PIT", "LIS", 499, airline="TP"),
                        fare("PIT", "NRT", 300, city="TYO"),   # watched dest: skipped here
                        fare("PIT", "ORD", 60)]                # no baseline: ignored
            return []
        watched, anywhere = self.run_scan(table)
        self.assertNotIn("a|TYO|2027-03", anywhere)
        alerts = tracker.evaluate(CFG, hist, watched, anywhere)
        self.assertEqual([a.key for a in alerts], ["a|LIS|2027-03"])
        self.assertGreaterEqual(alerts[0].pct, 35)
        title, body = tracker.build_message(alerts, CFG)
        self.assertIn("Star Alliance", body)  # TAP
        self.assertIn("Chase points", body)
        print("\n" + title + "\n" + body)

    def test_anywhere_34pct_not_deal(self):
        hist = {"series": {}, "alerts": {}}
        seed(hist, "a|LIS|2027-03", [800] * 8)
        table = lambda p: [fare("PIT", "LIS", 535)] if "destination" not in p else []
        watched, anywhere = self.run_scan(table)
        self.assertEqual(tracker.evaluate(CFG, hist, watched, anywhere), [])

    def test_cooldown_suppresses_repeat_then_allows_deeper_drop(self):
        hist = {"series": {}, "alerts": {}}
        seed(hist, "w|Iceland|2027-05", [600, 610, 600, 605])
        def run(price):
            table = lambda p: ([fare("CLE", "KEF", price, dep="2027-05-02", ret="2027-05-10")]
                               if p.get("destination") == "KEF" else [])
            w, a = self.run_scan(table)
            al = tracker.evaluate(CFG, hist, w, a)
            tracker.record(hist, w, a, al)
            return al
        self.assertTrue(run(500))
        self.assertFalse(run(500))   # same price again: suppressed
        self.assertTrue(run(440))    # dropped another 12%: alert

    def test_save_and_reload_history(self):
        hist = {"series": {}, "alerts": {}}
        seed(hist, "w|Iceland|2027-05", [600])
        seed(hist, "w|old|2027-01", [1], days_ago_start=400)  # pruned
        orig = tracker.HISTORY_PATH
        tracker.HISTORY_PATH = Path(__file__).parent / "_tmp_history.json"
        try:
            tracker.save_history(hist)
            h2 = tracker.load_history()
            self.assertIn("w|Iceland|2027-05", h2["series"])
            self.assertNotIn("w|old|2027-01", h2["series"])
        finally:
            tracker.HISTORY_PATH.unlink(missing_ok=True)
            tracker.HISTORY_PATH = orig

    # ── live price check ──
    def _alert(self, kind="deal", cached=450, ref=800, key="a|LIS|2027-03"):
        o = tracker.to_offer(fare("PIT", "LIS", cached, airline="TP"), "PIT")
        return tracker.Alert(kind, key, "✈️ LIS", o, ref, (ref - cached) / ref * 100, "normal price")

    def _hist(self):
        return {"series": {}, "alerts": {}, "live_rejected": {}, "serpapi_used": {}}

    def test_parse_serpapi(self):
        body = {"best_flights": [{"price": 610, "flights": [{"airline": "Icelandair"}]}],
                "other_flights": [{"price": 599, "flights": [{"airline": "United"}, {"airline": "Icelandair"}]},
                                  {"flights": []}],
                "price_insights": {"price_level": "low", "typical_price_range": [650, 900]},
                "search_metadata": {"google_flights_url": "https://g/x"}}
        q = tracker.parse_serpapi(body)
        self.assertEqual((q.price, q.airlines, q.stops, q.level, q.url),
                         (599.0, "United, Icelandair", 1, "low", "https://g/x"))
        self.assertIsNone(tracker.parse_serpapi(
            {"error": "Google Flights hasn't returned any results for this query."}).price)

    def test_live_check_keeps_real_deal_and_uses_live_price(self):
        hist = self._hist()
        live = lambda o, k: tracker.LiveQuote(price=480, airlines="TAP Air Portugal", stops=1, url="https://g/live")
        out = tracker.live_check(CFG, hist, [self._alert()], "key", live_fn=live)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].checked)
        self.assertAlmostEqual(out[0].pct, 40.0)
        title, body = tracker.build_message(out, CFG)
        self.assertIn("$480", title)
        self.assertIn("✅ live price", body)
        self.assertIn("https://g/live", body)
        self.assertEqual(hist["serpapi_used"][tracker.now().strftime("%Y-%m")], 1)

    def test_live_check_drops_stale_fare_and_does_not_recheck(self):
        hist = self._hist()
        calls = []
        live = lambda o, k: calls.append(1) or tracker.LiveQuote(price=760, level="typical")
        self.assertEqual(tracker.live_check(CFG, hist, [self._alert()], "key", live_fn=live), [])
        self.assertIn("a|LIS|2027-03", hist["live_rejected"])
        # Next run, same stale cached fare: skipped without spending a search.
        self.assertEqual(tracker.live_check(CFG, hist, [self._alert()], "key", live_fn=live), [])
        self.assertEqual(len(calls), 1)
        # Cached fare drops another 10%: checked again.
        tracker.live_check(CFG, hist, [self._alert(cached=400)], "key", live_fn=live)
        self.assertEqual(len(calls), 2)

    def test_live_check_google_low_passes(self):
        live = lambda o, k: tracker.LiveQuote(price=700, level="low", typical=[800, 1100])
        out = tracker.live_check(CFG, self._hist(), [self._alert()], "key", live_fn=live)
        self.assertEqual(out[0].kind, "google-low")
        _, body = tracker.build_message(out, CFG)
        self.assertIn("rates this price LOW (typical $800–$1,100)", body)

    def test_live_check_errors_and_budget_send_unchecked(self):
        def boom(o, k):
            raise RuntimeError("timeout")
        out = tracker.live_check(CFG, self._hist(), [self._alert()], "key", live_fn=boom)
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0].checked)
        self.assertIn("not live-checked", tracker.build_message(out, CFG)[1])
        hist = self._hist()
        hist["serpapi_used"][tracker.now().strftime("%Y-%m")] = 230
        out = tracker.live_check(CFG, hist, [self._alert()], "key",
                                 live_fn=lambda o, k: self.fail("over budget"))
        self.assertFalse(out[0].checked)

    def test_no_key_means_no_check(self):
        al = [self._alert()]
        self.assertIs(tracker.live_check(CFG, self._hist(), al, None), al)


if __name__ == "__main__":
    unittest.main()
