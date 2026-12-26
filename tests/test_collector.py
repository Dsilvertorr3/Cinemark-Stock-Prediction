import tempfile
import unittest
from io import BytesIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from cinemark_collector.adapters import brasil, central_america, south_america, colombia, usa, wanted
from cinemark_collector.storage import Storage
from cinemark_collector.__main__ import run_once
from cinemark_collector.combine import combine
from cinemark_collector.export import price_columns
from cinemark_collector.refresh import refresh_brazil, refresh_usa, today_sessions
from cinemark_collector.http import FetchError, HttpClient
from cinemark_collector.databricks_job import volume_location, copy_persistent, merge_table


class FakeHttp:
    def __init__(self, responses, db):
        self.responses = responses
        self.db = db
        self.calls = []
        self.requests = 0
        self.errors = 0
        self.blocked_hosts = set()

    def get(self, country, url, params=None, headers=None, json_body=True, allow_not_found=False):
        self.calls.append((country, url, params or {}))
        self.requests += 1
        key = url.rsplit("/", 1)[-1]
        if key not in self.responses:
            raise AssertionError(key)
        request_id = self.db.request(country, url + f"?test={len(self.calls)}", 200, None, "application/json", b"{}")
        return self.responses[key], request_id


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Storage(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.db.db.close()
        self.tmp.cleanup()

    def test_updates_current_session_and_keeps_observations(self):
        date = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
        self.db.session("BR", "662", "s1", movie_title="Filme", starts_at=date,
                        available=10, blocked=2, occupied=4, availability_source="seatmap",
                        observed_at="2026-01-01T10:00:00+00:00")
        self.db.session("BR", "662", "s1", available=8, blocked=2, occupied=6,
                        availability_source="seatmap", observed_at="2026-01-01T10:30:00+00:00")
        current = self.db.db.execute("SELECT movie_title,available,occupied FROM sessions").fetchone()
        self.assertEqual(current, ("Filme", 8, 6))
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM session_observations").fetchone()[0], 2)

    def test_brazil_price_page_is_fetched_once_for_two_sessions(self):
        date = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
        responses = {
            "states": {"dataResult": [{"id": 25}]},
            "cities": {"dataResult": [{"id": 9668}]},
            "theaters": {"dataResult": [{"code": 662, "name": "Raposo", "city": "São Paulo"}]},
            "movie": {"dataResult": {"theaterId": 662, "movies": [{"movie": {"id": 9128, "name": "Filme"}, "dates": [{"rooms": [{"number": 2, "sessions": [{"id": "s1", "date": date}, {"id": "s2", "date": date}]}]}]}]}},
            "seatmaps": {"dataResult": {"elements": [{"status": 1}, {"status": 2}, {"status": 3}, {"status": 1}]}},
            "priceTable": {"dataResult": {"sessions": [
                {"id": "s1", "tickets": [{"name": "Inteira", "unitPrice": 37, "service": 5, "total": 42}]},
                {"id": "s2", "tickets": [{"name": "Meia", "unitPrice": 18.5, "service": 2.5, "total": 21}]}
            ]}},
        }
        http = FakeHttp(responses, self.db)
        brasil(http, self.db, 0)
        self.assertEqual(sum(x[1].endswith("priceTable") for x in http.calls), 1)
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM sessions").fetchone()[0], 2)
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM prices").fetchone()[0], 2)

    def test_central_america_and_south_america(self):
        date = datetime.now(ZoneInfo("America/Lima")).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
        ca = FakeHttp({
            "theatres": [{"country": "Panama", "cinemas": [{"ID": 795, "Name": "Albrook"}]}],
            "billboard": [{"movies": [{"corporate_film_id": 1, "title": "Filme", "movie_versions": [
                {"title": "2D DOB", "sessions": [{"id": 15, "showtime": date, "seats_available": 25}]}]}]}],
        }, self.db)
        central_america(ca, self.db, 0)
        south = FakeHttp({
            "theaters": {"data": [{"id": 740, "name": "Jockey"}]},
            "movies": {"data": [{"corporateId": 123, "title": "Filme"}]},
            "showtimes": {"data": [{"sessionId": 6, "sessionDateTime": date,
                                     "occupation": {"availableSeats": 30, "capacity": 100}}]},
        }, self.db)
        south_america(south, self.db, "PE", 0)
        rows = self.db.db.execute("SELECT country,available FROM sessions ORDER BY country").fetchall()
        self.assertEqual(rows, [("PA", 25), ("PE", 30)])

    def test_colombia_keeps_unvalidated_seat_codes_raw(self):
        date = datetime.now(ZoneInfo("America/Bogota")).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
        http = FakeHttp({
            "cities-theaters": [{"Name": "Pasto", "Theaters": [{"ID": 2400, "Name": "Unicentro"}]}],
            "movies-billboard": {"PremieresBillboard": [{"ID": "film1", "CinemaId": "2400", "Title": "Filme",
                "Sessions": [{"SessionId": "s1", "CinemaId": "2400", "Showtime": date, "SeatsAvailable": 218}]}]},
            "seat-plan": {"ResponseCode": 0, "SeatLayoutData": {"Areas": [{"Rows": [{"Seats": [{"Status": 2}]}]}]}},
        }, self.db)
        colombia(http, self.db, 0)
        row = self.db.db.execute("SELECT available,blocked,occupied FROM sessions WHERE country='CO'").fetchone()
        self.assertEqual(row, (218, None, None))

    def test_us_discovers_sessions_without_movie_ids(self):
        start = datetime.now(ZoneInfo("America/Chicago")).replace(
            hour=15, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
        self.db.theater("US", "31", "San Antonio", timezone_name="America/Chicago")
        http = FakeHttp({
            "showtimes": [{"cinemarkMovieId": 110907, "movieTitle": "Filme",
                           "showtimesByPrintType": [{"printTypeName": "Standard", "showtimes": [
                               {"id": 559258, "startTime": start, "seatsAvailable": 30, "totalSeats": 60}]}]}],
        }, self.db)
        usa(http, self.db, 0)
        self.assertEqual(self.db.db.execute(
            "SELECT movie_id,capacity,available,unavailable FROM sessions WHERE country='US'").fetchone(),
            ("110907", 60, 30, 30))
        self.assertEqual(len(http.calls), 1)
        self.assertIn("/papi/theaters/31/showtimes", http.calls[0][1])

    def test_one_country_error_does_not_stop_next_country(self):
        class Counters:
            requests = 0
            errors = 0
        http = Counters()
        with patch("cinemark_collector.__main__.brasil", side_effect=RuntimeError("falha simulada")), \
             patch("cinemark_collector.__main__.south_america") as next_country:
            with self.assertLogs(level="ERROR") as logs:
                run_once(self.db, http, ["BR", "AR"], 0, 4,
                         at=datetime(2026, 1, 1, 7, tzinfo=timezone.utc))
        next_country.assert_called_once()
        self.assertIn("falha simulada", " ".join(logs.output))
        self.assertEqual(self.db.db.execute("SELECT errors FROM runs").fetchone()[0], 1)

    def test_combine_creates_country_and_consolidated_csv(self):
        source = Path(self.tmp.name) / "sources"
        source.mkdir()
        other = Storage(source / "AR.db")
        other.theater("AR", "748", "San Justo")
        other.session("AR", "748", "s1", movie_title="Filme", available=12,
                      availability_source="showtimes")
        other.db.close()
        dest = Path(self.tmp.name) / "consolidado.db"
        out = Path(self.tmp.name) / "export"
        coverage = combine(source, dest, out)
        self.assertEqual(next(r for r in coverage if r["country"] == "AR")["sessions"], 1)
        self.assertIn("s1", (out / "AR.csv").read_text(encoding="utf-8-sig"))
        self.assertIn("s1", (out / "consolidado.csv").read_text(encoding="utf-8-sig"))

    def test_brazil_price_columns_keep_ticket_categories_distinct(self):
        tariffs = [
            {"category": "Inteira", "currency": "BRL", "total": 42.46},
            {"category": "Meia", "currency": "BRL", "total": 21.23},
            {"category": "Cinemark Club Fan", "currency": "BRL", "total": 17.21},
        ]
        cols = price_columns(tariffs, "BR")
        self.assertEqual((cols["preco_inteira_total"], cols["preco_meia_total"]), (42.46, 21.23))
        self.assertNotIn("preco_club_total", cols)

    def test_us_general_or_matinee_and_child_prices(self):
        tariffs = [
            {"category": "3D Matinee", "currency": "USD", "total": 13.5},
            {"category": "3D Child", "currency": "USD", "total": 13.0},
            {"category": "3D Senior", "currency": "USD", "total": 13.0},
        ]
        self.assertEqual((price_columns(tariffs, "US")["preco_inteira_total"],
                          price_columns(tariffs, "US")["preco_meia_total"]), (13.5, 13.0))
        tariffs.append({"category": "3D General Admission", "currency": "USD", "total": 17.0})
        self.assertEqual(price_columns(tariffs, "US")["preco_inteira_total"], 17.0)

    def test_refresh_changes_only_free_seats(self):
        date = datetime.now(ZoneInfo("America/Sao_Paulo")).replace(hour=23, minute=0, second=0, microsecond=0).isoformat()
        self.db.theater("BR", "662", "Raposo", timezone_name="America/Sao_Paulo")
        self.db.session("BR", "662", "s1", starts_at=date, movie_title="Filme", room="2",
                        available=10, blocked=2, occupied=4, capacity=16,
                        availability_source="seatmap")
        http = FakeHttp({"seatmaps": {"dataResult": {"elements": [
            {"status": 1}, {"status": 1}, {"status": 2}, {"status": 3}
        ]}}}, self.db)
        refresh_brazil(http, self.db)
        self.assertEqual(self.db.db.execute("""SELECT available,blocked,occupied,capacity,movie_title,room
            FROM sessions WHERE country='BR'""").fetchone(), (2, 2, 4, 16, "Filme", "2"))
        self.assertEqual(len(http.calls), 1)

    def test_refresh_keeps_earlier_sessions_of_local_day(self):
        local_now = datetime.now(ZoneInfo("America/Sao_Paulo"))
        self.db.theater("BR", "662", timezone_name="America/Sao_Paulo")
        for sid, start in (("early", local_now.replace(hour=0, minute=0, second=0, microsecond=0)),
                           ("yesterday", local_now - timedelta(days=1))):
            self.db.session("BR", "662", sid, starts_at=start.astimezone(timezone.utc).isoformat())
        self.db.db.execute("UPDATE sessions SET status='ended' WHERE session_id='early'")
        self.db.db.commit()
        self.assertEqual([row[1] for row in today_sessions(self.db, "BR", "America/Sao_Paulo")], ["early"])


    def test_auto_discovers_once_then_refreshes(self):
        class Counters:
            requests = 0
            errors = 0
        http = Counters()
        def discovered(*args, **kwargs):
            http.requests += 1
            self.db.session("BR", "662", "s1", starts_at="2026-01-01T15:00:00+00:00")
        at = datetime(2026, 1, 1, 6, tzinfo=timezone.utc)
        with patch("cinemark_collector.__main__.brasil", side_effect=discovered) as discover, \
             patch("cinemark_collector.__main__.refresh_brazil") as refresh:
            run_once(self.db, http, ["BR"], 0, 4, at=at)
            run_once(self.db, http, ["BR"], 0, 4, at=at)
        discover.assert_called_once()
        refresh.assert_called_once()

    def test_auto_uses_sessions_of_local_day_for_each_country(self):
        class Counters:
            requests = 0
            errors = 0
        http = Counters()
        def discovered(*args, **kwargs):
            http.requests += 1
            country = args[2] if isinstance(args[2], str) else "BR"
            self.db.session(country, "1", "s1", starts_at="2026-01-01T16:00:00+00:00")
        with patch("cinemark_collector.__main__.brasil", side_effect=discovered) as br, \
             patch("cinemark_collector.__main__.south_america", side_effect=discovered) as bo, \
             patch("cinemark_collector.__main__.refresh_brazil"), \
             patch("cinemark_collector.__main__.refresh_south"):
            run_once(self.db, http, ["BR"], 0, 4,
                     at=datetime(2026, 1, 1, 6, 59, tzinfo=timezone.utc))
            self.assertTrue(self.db.daily_collected("BR", "2026-01-01"))
            run_once(self.db, http, ["BR", "BO"], 0, 4,
                     at=datetime(2026, 1, 1, 7, tzinfo=timezone.utc))
            self.assertTrue(self.db.daily_collected("BR", "2026-01-01"))
            self.assertTrue(self.db.daily_collected("BO", "2026-01-01"))
            run_once(self.db, http, ["BO"], 0, 4,
                     at=datetime(2026, 1, 1, 8, tzinfo=timezone.utc))
        self.assertTrue(self.db.daily_collected("BO", "2026-01-01"))
        br.assert_called_once()
        bo.assert_called_once()

    def test_central_america_timezones_collect_separately(self):
        class Counters:
            requests = 0
            errors = 0
        http = Counters()
        def discovered(*args, **kwargs):
            http.requests += 1
            for country in args[3]:
                self.db.session(country, "1", "s1", starts_at="2026-01-01T16:00:00+00:00")
        with patch("cinemark_collector.__main__.central_america", side_effect=discovered) as discover:
            run_once(self.db, http, ["CR", "PA"], 0, 4,
                     at=datetime(2026, 1, 1, 9, tzinfo=timezone.utc))
        self.assertEqual({next(iter(call.args[3])) for call in discover.call_args_list}, {"CR", "PA"})
        self.assertTrue(self.db.daily_collected("CR", "2026-01-01"))
        self.assertTrue(self.db.daily_collected("PA", "2026-01-01"))

    def test_brazil_registers_new_day_without_waiting_for_four_am(self):
        self.db.theater("BR", "662", timezone_name="America/Sao_Paulo")
        self.db.mark_daily_collected("BR", "2026-12-25")
        previous = {"id": "previous", "date": "2026-12-25T21:00:00-03:00"}
        current = {"id": "current", "date": "2026-12-26T21:00:00-03:00"}
        http = FakeHttp({
            "movie": {"dataResult": {"movies": [{"movie": {"id": 9128}, "dates": [
                {"rooms": [{"sessions": [previous, current]}]}]}]}},
            "seatmaps": {"dataResult": {"elements": [{"status": 1}, {"status": 2}]}},
            "priceTable": {"dataResult": {"sessions": [
                {"id": "current", "tickets": [{"name": "Inteira", "total": 42}]}]}},
        }, self.db)
        before_daily = datetime(2026, 12, 26, 6, tzinfo=timezone.utc)
        run_once(self.db, http, ["BR"], 0, 4, at=before_daily)
        self.assertEqual([url.rsplit("/", 1)[-1] for _, url, _ in http.calls],
                         ["movie", "seatmaps", "priceTable"])
        self.assertEqual(self.db.db.execute("SELECT session_id,available FROM sessions").fetchall(),
                         [("current", 1)])
        self.assertTrue(self.db.daily_collected("BR", "2026-12-26"))

        http.calls.clear()
        run_once(self.db, http, ["BR"], 0, 4, at=before_daily + timedelta(hours=1))
        self.assertEqual([url.rsplit("/", 1)[-1] for _, url, _ in http.calls], ["seatmaps"])
        self.assertTrue(self.db.daily_collected("BR", "2026-12-26"))
        self.assertEqual(self.db.db.execute("SELECT total FROM prices").fetchall(), [(42.0,)])

    def test_us_daily_discovers_each_theaters_local_day(self):
        self.db.theater("US", "31", timezone_name="America/Chicago", status="Open")
        self.db.theater("US", "32", timezone_name="America/Los_Angeles", status="Open")
        self.db.mark_daily_collected("US", "2026-12-25")
        http = FakeHttp({"showtimes": [{"showtimesByPrintType": [{"showtimes": [
            {"id": "previous", "startTime": "2026-12-26T02:00:00+00:00", "seatsAvailable": 9},
            {"id": "current", "startTime": "2026-12-26T19:00:00+00:00", "seatsAvailable": 20},
        ]}]}]}, self.db)
        run_once(self.db, http, ["US"], 0, 4, mode="auto",
                 at=datetime(2026, 12, 26, 6, tzinfo=timezone.utc))
        self.assertEqual({url.split("/")[-2]: params["date"] for _, url, params in http.calls},
                         {"31": "2026-12-26", "32": "2026-12-25"})
        self.assertEqual(self.db.db.execute(
            "SELECT theater_id,session_id,available FROM sessions ORDER BY theater_id").fetchall(),
            [("31", "current", 20), ("32", "previous", 9)])
        self.assertTrue(self.db.daily_collected("US", "2026-12-26"))

    def test_auto_registers_missing_theater_even_when_country_has_sessions(self):
        self.db.theater("BR", "1", timezone_name="America/Sao_Paulo")
        self.db.theater("BR", "2", timezone_name="America/Sao_Paulo")
        self.db.session("BR", "1", "s1", starts_at="2026-12-26T18:00:00+00:00")
        self.db.mark_daily_collected("BR", "2026-12-26")
        class Counters:
            requests = 0
            errors = 0
        http = Counters()
        def discovered(*args, **kwargs):
            http.requests += 1
            self.db.session("BR", "2", "s2", starts_at="2026-12-26T19:00:00+00:00")
        with patch("cinemark_collector.__main__.brasil", side_effect=discovered) as discover:
            run_once(self.db, http, ["BR"], 0, 4,
                     at=datetime(2026, 12, 26, 6, tzinfo=timezone.utc))
        discover.assert_called_once()

    def test_us_refresh_uses_one_showtimes_request_for_two_sessions(self):
        date = datetime.now(ZoneInfo("America/New_York")).replace(hour=23, minute=0, second=0, microsecond=0).isoformat()
        self.db.theater("US", "31", "San Antonio", timezone_name="America/New_York")
        for sid, movie in (("s1", "110907"), ("s2", "110908")):
            self.db.session("US", "31", sid, movie_id=movie, starts_at=date,
                            movie_title="Filme", available=10, capacity=20,
                            availability_source="showtimes")
        http = FakeHttp({"showtimes": [
            {"cinemarkMovieId": 110907, "showtimesByPrintType": [{"showtimes": [
                {"id": "s1", "seatsAvailable": 8, "totalSeats": 21}]}]},
            {"cinemarkMovieId": 110908, "showtimesByPrintType": [{"showtimes": [
                {"id": "s2", "seatsAvailable": 7}]}]},
        ]}, self.db)
        refresh_usa(http, self.db)
        self.assertEqual(len(http.calls), 1)
        self.assertIn("/papi/theaters/31/showtimes", http.calls[0][1])
        rows = self.db.db.execute(
            "SELECT capacity,available,unavailable FROM sessions ORDER BY session_id").fetchall()
        self.assertEqual(rows, [(21, 8, 13), (None, 7, None)])

    def test_default_date_window_is_local_today(self):
        local = datetime.now(ZoneInfo("America/Sao_Paulo"))
        self.assertTrue(wanted(local.isoformat(), "America/Sao_Paulo", 0))
        self.assertFalse(wanted((local + timedelta(days=1)).isoformat(), "America/Sao_Paulo", 0))

    def test_central_america_includes_cinema_2209(self):
        date = datetime.now(ZoneInfo("America/Panama")).replace(hour=15, minute=0, second=0, microsecond=0).isoformat()
        http = FakeHttp({
            "theatres": [{"city": "Ciudad de Panamá", "cinemas": [{"ID": "2209", "Name": "Pacific Center"}]}],
            "billboard": [{"date": date[:10], "movies": [{"title": "Filme", "movie_versions": [
                {"title": "2D DOB", "sessions": [{"id": "p1", "showtime": date, "seats_available": 20}]}]}]}],
        }, self.db)
        central_america(http, self.db, 0, {"PA"})
        self.assertEqual(self.db.db.execute("SELECT country,theater_id FROM sessions").fetchone(), ("PA", "2209"))

    def test_brazil_requests_use_headers_validated_on_github_runner(self):
        class Response:
            status = 200
            headers = {"Content-Type": "application/json"}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{}'
        with patch("cinemark_collector.http.urlopen", return_value=Response()) as urlopen:
            HttpClient(self.db).get("BR", "https://br-www-frontend-ext-prod.cinemark.com.br/bff-api/v1/states")
        headers = {key.lower(): value for key, value in urlopen.call_args.args[0].header_items()}
        self.assertEqual(headers["origin"], "https://www.cinemark.com.br")
        self.assertEqual(headers["referer"], "https://www.cinemark.com.br/")
        self.assertIn("Mozilla/5.0", headers["user-agent"])

    def test_http_client_uses_sixty_per_minute_and_retries_429(self):
        class Response:
            status = 200
            headers = {"Content-Type": "application/json"}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{}'
        throttled = HTTPError("https://example.com/data", 429, "Too Many Requests",
                              {"Content-Type": "application/json", "Retry-After": "1"}, BytesIO(b'{}'))
        client = HttpClient(self.db)
        self.assertEqual(client.interval, 1.0)
        with patch("cinemark_collector.http.urlopen", side_effect=[throttled, Response()]) as urlopen, \
             patch("cinemark_collector.http.time.sleep") as sleep:
            result, _ = client.get("AR", "https://example.com/data")
        self.assertEqual(result, {})
        self.assertEqual((client.requests, client.errors, urlopen.call_count), (2, 0, 2))
        self.assertEqual(client.host_intervals["example.com"], 2.0)
        sleep.assert_called()

    def test_us_missing_map_is_recorded_without_failing_schedule(self):
        class MissingMap(HTTPError):
            pass
        missing = MissingMap("https://www.cinemark.com/TicketSeatMap/", 404, "Not Found",
                             {"Content-Type": "text/html"}, BytesIO(b""))
        client = HttpClient(self.db, host_limits={"www.cinemark.com": 20})
        self.assertEqual(client.host_intervals["www.cinemark.com"], 3.0)
        with patch("cinemark_collector.http.urlopen", side_effect=missing):
            result, request_id = client.get("US", "https://www.cinemark.com/TicketSeatMap/",
                                            json_body=False, allow_not_found=True)
        self.assertIsNone(result)
        self.assertIsNotNone(request_id)
        self.assertEqual((client.requests, client.errors), (1, 0))

    def test_us_404_after_429_does_not_hide_other_theaters(self):
        class Response:
            status = 200
            headers = {"Content-Type": "application/json"}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{}'

        url = "https://www.cinemark.com/TicketSeatMap/"
        throttled = HTTPError(url, 429, "Too Many Requests", {"Retry-After": "1"}, BytesIO(b""))
        missing = lambda: HTTPError(url, 404, "Not Found", {}, BytesIO(b""))
        client = HttpClient(self.db, host_limits={"www.cinemark.com": 20})
        with patch("cinemark_collector.http.urlopen",
                   side_effect=[throttled, Response(), missing(), missing(), missing()]), \
             patch("cinemark_collector.http.time.sleep"):
            client.get("US", url)
            client.get("US", url, allow_not_found=True)
            client.get("US", url, allow_not_found=True)
            client.get("US", url, allow_not_found=True)
        self.assertNotIn("www.cinemark.com", client.blocked_hosts)
        self.assertEqual(client.errors, 0)

    def test_databricks_volume_path_and_snapshot_copy(self):
        path, catalog, schema = volume_location("/Volumes/main/default/cinemark")
        self.assertEqual((str(path), catalog, schema),
                         ("/Volumes/main/default/cinemark", "main", "default"))
        with self.assertRaises(ValueError):
            volume_location("/tmp/cinemark")
        source = Path(self.tmp.name) / "source.db"
        target = Path(self.tmp.name) / "volume" / "cinemark.db"
        source.write_bytes(b"sqlite snapshot")
        copy_persistent(source, target)
        self.assertEqual(target.read_bytes(), b"sqlite snapshot")
        self.assertFalse(target.with_name("cinemark.db.pending").exists())

    def test_databricks_creates_delta_table_with_supported_append_mode(self):
        spark = Mock()
        spark.catalog.tableExists.return_value = False
        frame = Mock()
        merge_table(spark, "`workspace`.`default`.`cinemark_prices`", frame, ("country",), 1)
        frame.write.format.assert_called_once_with("delta")
        frame.write.format.return_value.mode.assert_called_once_with("append")


if __name__ == "__main__":
    unittest.main()
