"""Atualização de assentos livres para sessões já cadastradas do dia local."""
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .adapters import BR, CA, CO, COMPANY_ID, SOUTH, CA_TIMEZONES, safe_get
from .util import as_int, value


def today_sessions(db, country, default_tz, end_grace_hours=4):
    now = datetime.now(ZoneInfo(default_tz))
    # O limite UTC reduz a leitura do histórico; a data local de cada cinema
    # é verificada abaixo. Uma sessão de hoje pode continuar consultável após o início.
    earliest_utc = (now.astimezone(timezone.utc) - timedelta(days=1)).isoformat()
    rows = db.db.execute("""SELECT s.theater_id,s.session_id,s.movie_id,s.starts_at,s.source_json,
        COALESCE(t.timezone,?) FROM sessions s LEFT JOIN theaters t
        ON s.country=t.country AND s.theater_id=t.theater_id
        WHERE s.country=? AND s.starts_at>=?""", (default_tz, country, earliest_utc))
    selected = []
    for theater_id, sid, mid, starts_at, raw, tz in rows:
        if not starts_at:
            continue
        try:
            start = datetime.fromisoformat(starts_at.replace("Z", "+00:00")).astimezone(ZoneInfo(tz))
            local_now = now.astimezone(ZoneInfo(tz))
        except (ValueError, KeyError):
            continue
        if start.date() == local_now.date():
            selected.append((theater_id, sid, mid, raw))
    return selected


def refresh_brazil(http, db, end_grace_hours=4):
    for tid, sid, _, _ in today_sessions(db, "BR", "America/Sao_Paulo", end_grace_hours):
        payload, req_id = safe_get(http, "BR", BR + "/v1/seatmaps",
                                   {"theaterId": tid, "sessionId": sid, "sessionType": 0})
        elements = value(value(payload, "dataResult") or {}, "elements") or []
        if elements:
            available = sum(as_int(value(seat, "status")) == 1
                            for seat in elements if str(value(seat, "typeName") or "").upper() not in ("TELA", "TEXTO LIVRE"))
            db.update_available("BR", tid, sid, available, request_id=req_id)


def refresh_central(http, db, countries, end_grace_hours=4):
    for country in countries:
        sessions = today_sessions(db, country, CA_TIMEZONES[country], end_grace_hours)
        by_theater = defaultdict(set)
        for tid, sid, _, _ in sessions:
            by_theater[tid].add(str(sid))
        for tid, wanted_ids in by_theater.items():
            days, req_id = safe_get(http, country, CA + "/billboard", {"cinema_id": tid})
            for day in days if isinstance(days, list) else []:
                for movie in value(day, "movies") or []:
                    for version in value(movie, "movie_versions") or []:
                        for session in value(version, "sessions") or []:
                            sid = str(value(session, "id"))
                            if sid in wanted_ids:
                                db.update_available(country, tid, sid, as_int(value(session, "seats_available")), request_id=req_id)


def refresh_south(http, db, country, end_grace_hours=4):
    base, tz = SOUTH[country]
    sessions = today_sessions(db, country, tz, end_grace_hours)
    by_pair = defaultdict(set)
    for tid, sid, _, raw in sessions:
        try:
            corporate_id = value(json.loads(raw), "corporateId") if raw else None
        except ValueError:
            corporate_id = None
        if corporate_id is not None:
            by_pair[(tid, str(corporate_id))].add(str(sid))
    for (tid, corporate_id), wanted_ids in by_pair.items():
        payload, req_id = safe_get(http, country, base + "/cinema/showtimes",
                                   {"movieCorporateId": corporate_id, "theater": tid}, {"country": country})
        for session in value(payload, "data") or []:
            sid = str(value(session, "sessionId"))
            if sid in wanted_ids:
                db.update_available(country, tid, sid,
                                    as_int(value(value(session, "occupation") or {}, "availableSeats")), request_id=req_id)


def refresh_colombia(http, db, end_grace_hours=4):
    wanted_ids = {(tid, sid) for tid, sid, _, _ in today_sessions(db, "CO", "America/Bogota", end_grace_hours)}
    if not wanted_ids:
        return
    payload, req_id = safe_get(http, "CO", CO + "/movies-billboard",
                               {"companyId": COMPANY_ID, "$format": "json"})
    result = value(payload, "data", "Data") or payload or {}
    for section in ("PremieresBillboard", "Presales"):
        for movie in value(result, section) or []:
            for session in value(movie, "Sessions") or []:
                tid = str(value(session, "CinemaId") or value(movie, "CinemaId"))
                sid = str(value(session, "SessionId"))
                if (tid, sid) in wanted_ids:
                    db.update_available("CO", tid, sid, as_int(value(session, "SeatsAvailable")), request_id=req_id)


def refresh_usa(http, db, end_grace_hours=4):
    sessions = today_sessions(db, "US", "America/New_York", end_grace_hours)
    by_query = defaultdict(set)
    for tid, sid, mid, _ in sessions:
        if mid:
            date = db.db.execute("SELECT starts_at FROM sessions WHERE country='US' AND theater_id=? AND session_id=?",
                                 (tid, sid)).fetchone()[0]
            tz_row = db.db.execute("SELECT timezone FROM theaters WHERE country='US' AND theater_id=?", (tid,)).fetchone()
            tz = tz_row[0] if tz_row and tz_row[0] else "America/New_York"
            local_date = datetime.fromisoformat(date).astimezone(ZoneInfo(tz)).date().isoformat()
            by_query[(tid, mid, local_date)].add(str(sid))
    for (tid, mid, date), wanted_ids in by_query.items():
        payload, req_id = safe_get(http, "US", f"https://www.cinemark.com/papi/movies/{mid}/showtimes",
                                   {"theaterId": tid, "date": date})
        for theater in value(payload, "theaters") or []:
            for print_type in value(theater, "showtimesByPrintType") or []:
                for session in value(print_type, "showtimes") or []:
                    sid = str(value(session, "id"))
                    if sid in wanted_ids:
                        db.update_available("US", tid, sid, as_int(value(session, "seatsAvailable")), request_id=req_id)
