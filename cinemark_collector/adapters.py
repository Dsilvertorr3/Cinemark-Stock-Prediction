"""Adaptadores das cinco famílias de fontes descritas na documentação."""
import base64
from collections import deque
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

from .http import FetchError
from .util import as_int, as_money, as_utc, items, value

BR = "https://br-www-frontend-ext-prod.cinemark.com.br/bff-api"
CA = "https://api.cinemarkca.com/api/vista/data"
CO = "https://www.cinemark.com.co/api/vista/country/co"
COMPANY_ID = "5db771be04daec00076df3f5"
SOUTH = {
    "AR": ("https://bff.cinemark.com.ar/api", "America/Argentina/Buenos_Aires"),
    "BO": ("https://bff.cinemark.com.bo/api", "America/La_Paz"),
    "CL": ("https://bff.cinemark.cl/api", "America/Santiago"),
    "PY": ("https://bff.cinemark.com.py/api", "America/Asuncion"),
    "PE": ("https://bff.cinemark-peru.com/api", "America/Lima"),
}
CA_COUNTRIES = {"CR", "SV", "GT", "HN", "NI", "PA"}
CA_TIMEZONES = {"CR": "America/Costa_Rica", "SV": "America/El_Salvador",
                "GT": "America/Guatemala", "HN": "America/Tegucigalpa",
                "NI": "America/Managua", "PA": "America/Panama"}


class UsSeatParser(HTMLParser):
    def __init__(self, session_id):
        super().__init__()
        self.session_id = str(session_id)
        self.available = 0
        self.unavailable = 0

    def handle_starttag(self, tag, attrs):
        if tag != "button":
            return
        attrs = dict(attrs)
        if not re.fullmatch(r"row\d+col\d+", attrs.get("id", "")):
            return
        if attrs.get("showtimeid") != self.session_id:
            return
        if attrs.get("available", "").lower() == "true":
            self.available += 1
        elif attrs.get("available", "").lower() == "false":
            self.unavailable += 1


def safe_get(http, country, url, params=None, headers=None, json_body=True, allow_not_found=False):
    try:
        return http.get(country, url, params, headers, json_body=json_body,
                        allow_not_found=allow_not_found)
    except FetchError as exc:
        logging.error("Fonte %s falhou em %s: %s", country, url, exc)
        return None, None


def wanted(starts, timezone_name, days_ahead):
    if not starts:
        return False
    try:
        local = datetime.fromisoformat(str(starts).replace("Z", "+00:00"))
        if local.tzinfo and timezone_name:
            local = local.astimezone(ZoneInfo(timezone_name))
        today = datetime.now(ZoneInfo(timezone_name or "UTC")).date()
        return today <= local.date() <= today + timedelta(days=days_ahead)
    except (ValueError, KeyError):
        return False


def brasil(http, db, days_ahead, include_seatmaps=True):
    theaters = {tid: None for tid in db.theater_ids("BR")}
    if not theaters:
        states, _ = safe_get(http, "BR", BR + "/v1/states")
        if states is None:
            return
        for state in items(states):
            cities, _ = safe_get(http, "BR", BR + "/v1/cities", {"stateId": value(state, "id"), "hasCinemark": "true"})
            for city in items(cities):
                found, _ = safe_get(http, "BR", BR + "/v1/theaters", {"cityId": value(city, "id")})
                for theater in items(found):
                    tid = value(theater, "code", "id")
                    if tid is not None:
                        theaters[str(tid)] = theater
    for tid, theater in theaters.items():
        price_cache = {}
        if theater is not None:
            db.theater("BR", tid, value(theater, "name"), value(theater, "city"), "America/Sao_Paulo", raw=theater)
        payload, req_id = safe_get(http, "BR", BR + "/v1/sessions/movie", {"theaterId": tid})
        if payload is None:
            continue
        result = value(payload, "dataResult") or {}
        groups = value(result, "movies") or items(result)
        for movie in groups:
            movie_info = value(movie, "movie") or movie
            movie_id = value(movie_info, "id", "movieId")
            movie_title = value(movie_info, "name", "title")
            for date_group in value(movie, "dates") or []:
                for room in value(date_group, "rooms") or []:
                    for session in value(room, "sessions") or []:
                        sid = value(session, "id", "sessionId")
                        start = value(session, "date", "sessionDateTime")
                        if sid is None or not wanted(start, "America/Sao_Paulo", days_ahead):
                            continue
                        db.session("BR", tid, sid, request_id=req_id, movie_id=str(movie_id) if movie_id else None,
                                   movie_title=movie_title, starts_at=as_utc(start, "America/Sao_Paulo"),
                                   room=str(value(room, "number") or ""), format=str(value(room, "features") or ""),
                                   audio=str(value(room, "audio") or ""), source_json=session)
                        if include_seatmaps:
                            seatmap, map_req = safe_get(http, "BR", BR + "/v1/seatmaps",
                                                        {"theaterId": tid, "sessionId": sid, "sessionType": 0})
                            elements = value(seatmap, "dataResult") or {}
                            elements = value(elements, "elements") or []
                            counts = {1: 0, 2: 0, 3: 0}
                            for seat in elements:
                                if str(value(seat, "typeName") or "").upper() in ("TELA", "TEXTO LIVRE"):
                                    continue
                                status = as_int(value(seat, "status"))
                                if status in counts:
                                    counts[status] += 1
                            if elements:
                                db.session("BR", tid, sid, request_id=map_req, available=counts[1],
                                           blocked=counts[2], occupied=counts[3],
                                           capacity=sum(counts.values()), availability_source="seatmap")
                        if movie_id:
                            day = str(start)[:10]
                            cache_key = (str(movie_id), day)
                            if cache_key not in price_cache:
                                price_cache[cache_key] = safe_get(http, "BR", BR + "/v1/ticketTypes/priceTable",
                                    {"movieId": movie_id, "theaterId": tid, "sessionDate": day})[0]
                            prices = price_cache[cache_key]
                            result = value(prices, "dataResult") or {}
                            for priced_session in value(result, "sessions") or []:
                                if str(value(priced_session, "id")) != str(sid):
                                    continue
                                for ticket in value(priced_session, "tickets") or []:
                                    db.price("BR", tid, sid, value(ticket, "name") or "sem categoria", "BRL",
                                             base=as_money(value(ticket, "unitPrice")), fee=as_money(value(ticket, "service")),
                                             total=as_money(value(ticket, "total")), raw=ticket)


def central_america(http, db, days_ahead, selected_countries=None):
    payload, _ = safe_get(http, "CA", CA + "/theatres")
    if payload is None:
        return
    groups = value(payload, "data") or payload
    if not isinstance(groups, list):
        groups = items(groups)
    country_from = {"costa rica": "CR", "el salvador": "SV", "guatemala": "GT", "honduras": "HN", "nicaragua": "NI", "nicarágua": "NI", "panama": "PA", "panamá": "PA"}
    sample_ids = {"2204":"CR","2210":"CR","770":"CR","773":"CR", "784":"SV","782":"SV","780":"SV", "2208":"GT","2206":"GT", "2201":"HN","2200":"HN","2207":"HN","771":"HN","774":"HN", "772":"NI","795":"PA","2209":"PA"}
    for group in groups:
        for theater in value(group, "cinemas") or []:
            tid = value(theater, "ID", "id")
            place = str(value(theater, "Country") or value(group, "country", "Country", "city") or "").lower()
            country = value(theater, "countryCode") or country_from.get(place) or next((code for name, code in country_from.items() if name in place), None) or sample_ids.get(str(tid))
            if country not in CA_COUNTRIES or (selected_countries is not None and country not in selected_countries):
                continue
            if tid is None:
                continue
            db.theater(country, tid, value(theater, "Name"), value(theater, "City"), status=value(theater, "status"), raw=theater)
            billboard, req_id = safe_get(http, country, CA + "/billboard", {"cinema_id": tid})
            days = value(billboard, "data", "dataResult") or billboard
            if isinstance(days, dict):
                days = value(days, "billboard", "days", "dates") or []
            for day in days if isinstance(days, list) else []:
                for movie in value(day, "movies") or []:
                    for version in value(movie, "movie_versions") or []:
                        for session in value(version, "sessions") or []:
                            sid = value(session, "id")
                            start = value(session, "showtime")
                            if sid is None or not wanted(start, CA_TIMEZONES[country], days_ahead):
                                continue
                            db.session(country, tid, sid, request_id=req_id, movie_id=str(value(movie, "corporate_film_id") or ""),
                                       movie_title=value(movie, "title"), starts_at=as_utc(start, CA_TIMEZONES[country]),
                                       format=value(version, "title"), available=as_int(value(session, "seats_available")),
                                       availability_source="billboard", source_json=session)


def south_america(http, db, country, days_ahead):
    base, timezone_name = SOUTH[country]
    headers = {"country": country}
    theater_ids = db.theater_ids(country)
    if not theater_ids:
        theaters, _ = safe_get(http, country, base + "/cinema/theaters", headers=headers)
        for theater in items(theaters):
            tid = value(theater, "id")
            if tid is not None:
                db.theater(country, tid, value(theater, "name"), value(theater, "city"), timezone_name, raw=theater)
        theater_ids = db.theater_ids(country)
    for tid in theater_ids:
        movies = db.theater_movies(country, tid)
        if not movies:
            payload, _ = safe_get(http, country, base + "/cinema/movies", {"theater": tid}, headers)
            for movie in items(payload):
                mid = value(movie, "corporateId")
                if mid is not None:
                    db.theater_movie(country, tid, mid, value(movie, "title"))
            movies = db.theater_movies(country, tid)
        for mid, movie_title in movies:
            showtimes, req_id = safe_get(http, country, base + "/cinema/showtimes",
                                         {"movieCorporateId": mid, "theater": tid}, headers)
            for session in items(showtimes):
                sid = value(session, "sessionId")
                start = value(session, "sessionDisplayDate", "sessionDateTime")
                if sid is None or not wanted(start, timezone_name, days_ahead):
                    continue
                occupation = value(session, "occupation") or {}
                language = value(session, "language")
                if isinstance(language, dict):
                    language = value(language, "name", "shortName")
                raw_start = value(session, "sessionDateTime")
                # BO/CL/PY/PE exibem os dígitos do relógio como hora local,
                # apesar do sufixo de fuso presente no campo original.
                normalized_start = str(raw_start).replace("Z", "").split("+")[0] if country != "AR" and raw_start else raw_start
                db.session(country, tid, sid, request_id=req_id, movie_id=str(value(session, "movieId") or mid),
                           movie_title=value(session, "movieName") or movie_title,
                           starts_at=as_utc(normalized_start, timezone_name),
                           room=str(value(session, "theaterRoom") or ""),
                           format=str(value(session, "sessionFormat", "formats") or ""),
                           audio=language,
                           available=as_int(value(occupation, "availableSeats")),
                           capacity=as_int(value(occupation, "capacity")),
                           availability_source="showtimes", source_json=session)


def colombia(http, db, days_ahead):
    if not db.theater_ids("CO"):
        cities, _ = safe_get(http, "CO", CO + "/cities-theaters", {"$format": "json"})
        for city in items(cities) or value(cities, "Cities") or []:
            for theater in value(city, "Theaters") or []:
                tid = value(theater, "CinemaId", "Id", "ID")
                if tid is not None:
                    db.theater("CO", tid, value(theater, "Name"), value(city, "Name"), "America/Bogota", raw=theater)
    payload, req_id = safe_get(http, "CO", CO + "/movies-billboard", {"companyId": COMPANY_ID, "$format": "json"})
    result = value(payload, "data", "Data") or payload or {}
    for section in ("PremieresBillboard", "Presales"):
        for movie in value(result, section) or []:
            for session in value(movie, "Sessions") or []:
                tid = value(session, "CinemaId") or value(movie, "CinemaId")
                sid = value(session, "SessionId")
                start = value(session, "Showtime")
                if tid is None or sid is None or not wanted(start, "America/Bogota", days_ahead):
                    continue
                db.session("CO", tid, sid, request_id=req_id,
                           movie_id=str(value(movie, "MovieId", "Id") or ""),
                           movie_title=value(movie, "Title", "Name"),
                           starts_at=as_utc(start, "America/Bogota"), room=value(session, "ScreenName"),
                           available=as_int(value(session, "SeatsAvailable")),
                           availability_source="billboard", source_json=session)
                seatmap, map_req = safe_get(http, "CO", CO + f"/cinemas/{tid}/sessions/{sid}/seat-plan")
                # Os códigos Status/OriginalStatus ainda não têm legenda comercial validada.
                if seatmap is not None:
                    db.session("CO", tid, sid, request_id=map_req, source_json=session)


def usa(http, db, days_ahead, movie_ids, seatmap_max=1000):
    theaters = db.theaters_recent("US")
    if not theaters:
        payload, _ = safe_get(http, "US", "https://www.cinemark.com/papi/theaters", {"pageSize": 1000})
        for theater in items(payload):
            tid = value(theater, "theaterId")
            if tid is None or str(value(theater, "status") or "").lower() != "open":
                continue
            tz = value(theater, "timeZone")
            db.theater("US", tid, value(theater, "theaterName"), value(theater, "city"), tz, status="Open", raw=theater)
        theaters = db.theaters_recent("US")

    # Primeiro cadastra a programação inteira. Uma falha de mapa não impede
    # que os próximos cinemas sejam incluídos no consolidado.
    by_theater = {}
    scheduled_theaters = 0
    for tid, _, _, tz, _ in theaters:
        if "www.cinemark.com" in http.blocked_hosts:
            break
        candidates = []
        for offset in range(days_ahead + 1):
            day = (datetime.now(ZoneInfo(tz or "UTC")).date() + timedelta(days=offset)).isoformat()
            schedule, req_id = safe_get(http, "US", f"https://www.cinemark.com/papi/theaters/{tid}/showtimes",
                                        {"date": day})
            if isinstance(schedule, list):
                movies = [(movie, req_id) for movie in schedule]
                scheduled_theaters += 1
            elif movie_ids:
                movies = []
                for mid in movie_ids:
                    payload, movie_req = safe_get(http, "US", f"https://www.cinemark.com/papi/movies/{mid}/showtimes",
                                                  {"theaterId": tid, "date": day})
                    for group in value(payload, "theaters") or []:
                        movies.append(({**group, "cinemarkMovieId": mid,
                                        "movieTitle": value(payload, "movieTitle")}, movie_req))
            else:
                movies = []
            for movie, movie_req in movies:
                mid = value(movie, "cinemarkMovieId", "movieId")
                if mid is None:
                    continue
                for print_type in value(movie, "showtimesByPrintType") or []:
                    for session in value(print_type, "showtimes") or []:
                        sid = value(session, "id")
                        start = value(session, "startTime")
                        if sid is None or not wanted(start, tz, days_ahead):
                            continue
                        starts_at = as_utc(start, tz)
                        db.session("US", tid, sid, request_id=movie_req, movie_id=str(mid),
                                   movie_title=value(movie, "movieTitle"), starts_at=starts_at,
                                   format=value(print_type, "printTypeName"),
                                   available=as_int(value(session, "seatsAvailable")),
                                   capacity=as_int(value(session, "totalSeats")),
                                   availability_source="showtimes", source_json=session)
                        local_start = str(start)
                        try:
                            dt = datetime.fromisoformat(local_start.replace("Z", "+00:00"))
                            if dt.tzinfo and tz:
                                local_start = dt.astimezone(ZoneInfo(tz)).replace(tzinfo=None).isoformat()
                        except ValueError:
                            pass
                        candidates.append((starts_at or "", str(mid), str(sid), local_start,
                                           value(session, "linkedShowtimeId") or ""))
        if candidates:
            now = datetime.now(timezone.utc).isoformat()
            candidates.sort(key=lambda row: (row[0] < now, row[0]))
            by_theater[str(tid)] = deque(candidates)
    logging.info("US: programação consultada em %s/%s cinemas; %s mapas candidatos",
                 scheduled_theaters, len(theaters), sum(map(len, by_theater.values())))

    # Distribui as chamadas de mapa entre os cinemas e limita o custo do ciclo.
    pending = deque(by_theater.items())
    map_attempts = map_successes = 0
    while pending and map_attempts < seatmap_max and "www.cinemark.com" not in http.blocked_hosts:
        tid, candidates = pending.popleft()
        _, mid, sid, local_start, linked_id = candidates.popleft()
        if candidates:
            pending.append((tid, candidates))
        map_attempts += 1
        html, map_req = safe_get(http, "US", "https://www.cinemark.com/TicketSeatMap/",
            {"cinemarkMovieId": mid, "linkedShowtimeId": linked_id, "showtime": local_start,
             "showtimeId": sid, "theaterId": tid}, json_body=False, allow_not_found=True)
        if html is None:
            continue
        parser = UsSeatParser(sid)
        parser.feed(html)
        if parser.available + parser.unavailable:
            map_successes += 1
            db.session("US", tid, sid, request_id=map_req,
                       available=parser.available, unavailable=parser.unavailable,
                       capacity=parser.available + parser.unavailable,
                       availability_source="seatmap_html")
        # Indisponível não é necessariamente vendido.
        for encoded in re.findall(r"rawExpressCheckoutBoxProducts\s*=\s*['\"]([A-Za-z0-9+/=]{40,})", html):
            try:
                products = json.loads(base64.b64decode(encoded))
            except (ValueError, UnicodeError):
                continue
            for ticket in products if isinstance(products, list) else []:
                if str(value(ticket, "showtimeId")) != str(sid):
                    continue
                db.price("US", tid, sid, value(ticket, "ticketTypeName") or "sem categoria", "USD",
                         base=as_money(value(ticket, "listPrice")),
                         fee=as_money(value(ticket, "ticketFee")),
                         total=as_money(value(ticket, "listPriceWithFee")), raw=ticket)
    logging.info("US: %s mapas com assentos de %s tentativas (limite %s)",
                 map_successes, map_attempts, seatmap_max)
    if map_attempts and not map_successes:
        http.errors += 1
        logging.error("US: nenhum mapa de assentos disponível; cadastro diário será repetido")
