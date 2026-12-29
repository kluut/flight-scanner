"""Runs the scanner against a simulated SerpApi: python3 -m unittest discover tests"""
import json, sys, tempfile, unittest, io, contextlib
from datetime import date, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import scan

NOW, DAY = 1_798_500_000, 86400
SEARCH = {"id": "t", "name": "T", "from": "ICN", "to": ["AMS", "BRU", "DUS"], "main": ["AMS"],
          "depart_from": "2027-02-01", "return_by": "2027-06-10", "days_min": 4, "days_max": 8,
          "max_stops": 1, "max_hours": 20, "target_price": None}


def option(price, minutes, stops=0, **extra):
    hop = lambda a, b: {"departure_airport": {"id": a, "time": "2027-03-01 10:00"},
                        "arrival_airport": {"id": b, "time": "2027-03-01 16:00"},
                        "airline": "Test Air", "flight_number": "TA 1"}
    return {"price": price, "total_duration": minutes, "flights": [hop("A", "B")] * (stops + 1),
            "layovers": [{"id": "HEL", "duration": 90}] * stops, **extra}


class Fake(scan.SerpApi):
    """Overrides only the network call, so billing and error handling are really exercised."""
    def __init__(self, left=250, renews="2027-01-28"):
        super().__init__("secret", "EUR", "nl")
        self.left, self.renews, self.calls, self.shift, self.slow, self.down = left, renews, [], 0, set(), False

    def fare(self, airport, n, day):
        i = (date.fromisoformat(day) - date(2027, 2, 1)).days
        return 700 + {"AMS": 0, "BRU": 15, "DUS": 25}[airport] + (i * 37 + n * 53) % 211 + self.shift

    def _get(self, path, p):
        if path == "account.json":
            return {"total_searches_left": self.left - self.used, "plan_renewal_date": self.renews,
                    "account_rate_limit_per_hour": 50}
        self.calls.append(p)
        if self.down:
            raise scan.ApiError("HTTP 503")
        if p["engine"] == "google_flights_calendar":
            assert (p["date_range_end"] - p["date_range_start"]).days < 200 and p["stops"] == 2
            d, out = p["date_range_start"], []
            while d <= p["date_range_end"]:
                back = d + timedelta(days=p["round_trip_days"])
                assert back <= date(2027, 6, 10)
                out.append({"outbound_date": str(d), "return_date": str(back),
                            "price": self.fare(p["arrival_id"], p["round_trip_days"], str(d))})
                d += timedelta(days=1)
            return {"prices": out}
        n = (date.fromisoformat(p["return_date"]) - date.fromisoformat(p["outbound_date"])).days
        price = self.fare(p["arrival_id"], n, p["outbound_date"])
        if "booking_token" in p:
            return {"booking_options": [{"together": {"book_with": "Shop", "price": price + 40}},
                                        {"separate_tickets": True, "together": None,
                                         "departing": {"book_with": "X", "price": 300}, "returning": {"book_with": "Y", "price": 350}}]}
        if "departure_token" in p:
            return {"best_flights": [option(price, 1700, 1), option(price + 30, 1000, 1, booking_token="b")]}
        if p["outbound_date"] in self.slow:
            return {"error": "Google Flights hasn't returned any results for this query."}
        return {"other_flights": [option(price, 1800, 1), option(price + 20, 1000, 1, departure_token="d"),
                                  option(price - 50, 900, 2)], "price_insights": {"typical_price_range": [800, 1100]}}


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.dir = Path(self.tmp.name) / "data"; self.sent = []
        self.cfg = {"currency": "EUR", "country": "nl", "alerts": {"drop_percent": 5}, "searches": [dict(SEARCH)]}

    def tearDown(self): self.tmp.cleanup()

    def run_day(self, api, n=0):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = scan.run(self.cfg, api, self.dir, date(2026, 12, 29) + timedelta(days=n), NOW + n * DAY,
                            send=lambda *a: self.sent.append(a))
        self.assertNotIn("secret", out.getvalue())
        return code

    def store(self): return json.loads((self.dir / "t.json").read_text())

    def test_first_run_covers_everything_cheaply(self):
        api = Fake(); self.assertEqual(self.run_day(api), 0)
        self.assertEqual(sum(c["engine"].endswith("calendar") for c in api.calls), 15)
        self.assertLessEqual(api.used, 24)
        fares = self.store()["routes"]["AMS"]["fares"]
        self.assertEqual({n: len(d) for n, d in fares.items()}, {str(n): 130 - n for n in range(4, 9)})
        self.assertEqual(self.sent, [])

    def test_check_enforces_rules_and_reads_sellers(self):
        api = Fake(); self.run_day(api)
        done = [c for c in self.store()["checks"].values() if scan.is_confirmed(c)]
        self.assertTrue(done)
        for c in done:
            self.assertEqual(c["price"], c["calendar"] + 30)
            self.assertLessEqual(max(c["out"]["minutes"], c["back"]["minutes"]), 1200)
        self.assertEqual(done[0]["sellers"][0], {"name": "X + Y", "price": 650})

    def test_never_overspends_a_month_and_main_airport_leads(self):
        api, start = Fake(), date(2026, 12, 29)
        for n in range(30): self.assertEqual(self.run_day(api, n), 0); self.used = api.used
        print(f"\n30 days: {api.used} of 250 searches", end=" ")
        self.assertLessEqual(api.used, 250); self.assertGreater(api.used, 150)
        log = [l["airport"] for l in self.store()["log"]]
        self.assertGreaterEqual(sum(c["engine"] == "google_flights" for c in api.calls), 25)
        self.assertGreater(log.count("AMS"), log.count("BRU") * 1.5); self.assertGreaterEqual(log.count("DUS"), 5)

    def test_history_only_grows_on_change(self):
        api = Fake(); self.run_day(api); self.run_day(api, 1)
        self.assertTrue(all(len(s) == 2 for d in self.store()["routes"]["AMS"]["fares"].values() for s in d.values()))
        api.shift = -10; self.run_day(api, 5)
        self.assertTrue(any(len(s) == 4 for r in self.store()["routes"].values() for d in r["fares"].values() for s in d.values()))

    def test_drop_alerts_once(self):
        api = Fake(); self.run_day(api); api.shift = -120
        for n in range(1, 6): self.run_day(api, n)
        self.assertEqual(len(self.sent), 1); self.assertIn("New low", self.sent[0][1]); self.assertIn("tfs=", self.sent[0][2])

    def test_target_alert(self):
        self.cfg["searches"][0]["target_price"] = 900; self.run_day(Fake()); self.assertEqual(len(self.sent), 1)

    def test_dates_with_no_fitting_flight_are_skipped(self):
        api = Fake(); api.slow = {str(date(2027, 2, 1) + timedelta(days=i)) for i in range(0, 130, 2)}
        self.run_day(api); s = self.store()
        self.assertTrue(any(c["price"] is None for c in s["checks"].values()))
        self.assertLessEqual(len(api.calls), 24)

    def test_outage_keeps_history(self):
        api = Fake(); self.run_day(api); before = self.store()["routes"]; api.down = True
        self.assertEqual(self.run_day(api, 2), 1); self.assertEqual(self.store()["routes"], before)

    def test_empty_budget_and_past_window(self):
        api = Fake(left=0); self.run_day(api); self.assertEqual(api.calls, [])
        api = Fake(); self.run_day(api, 200); self.assertEqual(api.calls, [])

    def test_google_link_matches_a_real_one(self):
        # Copied from the address bar of Google Flights for this exact trip.
        self.assertIn("tfs=CBwQAhoeEgoyMDI3LTAzLTAyagcIARIDSUNOcgcIARIDQU1TGh4SCjIwMjctMDMtMDlqBwgBEgNBTVNyBwgBEgNJQ05AAUgBcAGCAQsI____________AZgBAQ&",
                      scan.google_link("ICN", "AMS", "2027-03-02", "2027-03-09", "EUR"))

if __name__ == "__main__": unittest.main()
