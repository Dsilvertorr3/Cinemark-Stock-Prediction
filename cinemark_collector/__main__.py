import argparse
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .adapters import brasil, central_america, colombia, south_america, usa, SOUTH
from .adapters import CA_TIMEZONES
from .http import HttpClient
from .refresh import refresh_brazil, refresh_central, refresh_south, refresh_colombia, refresh_usa, today_sessions
from .storage import Storage, now_utc
from zoneinfo import ZoneInfo


def run_once(db, http, countries, days_ahead, end_grace_hours, skip_seatmaps=False,
             mode="auto", at=None):
    at = at or datetime.now(timezone.utc)
    if mode == "refresh":
        days_ahead = 0
    started = now_utc()
    before_requests, before_errors = http.requests, http.errors
    run_id = db.db.execute("INSERT INTO runs(started_at) VALUES(?)", (started,)).lastrowid
    db.db.commit()
    tasks = []
    if "BR" in countries:
        tasks.append(("BR", ["BR"], "America/Sao_Paulo",
                      lambda **options: brasil(http, db, days_ahead, include_seatmaps=not skip_seatmaps,
                                               **options),
                      lambda: refresh_brazil(http, db, end_grace_hours, at=at)))
    central = sorted(set(countries) & {"CR", "SV", "GT", "HN", "NI", "PA"})
    for timezone_name in sorted({CA_TIMEZONES[m] for m in central}):
        markets = [m for m in central if CA_TIMEZONES[m] == timezone_name]
        tasks.append(("CA", markets, timezone_name,
                      lambda ms=markets, **options: central_america(http, db, days_ahead, set(ms), **options),
                      lambda ms=markets: refresh_central(http, db, ms, end_grace_hours, at=at)))
    for country in SOUTH:
        if country in countries:
            tasks.append((country, [country], SOUTH[country][1],
                          lambda c=country, **options: south_america(http, db, c, days_ahead, **options),
                          lambda c=country: refresh_south(http, db, c, end_grace_hours, at=at)))
    if "CO" in countries:
        tasks.append(("CO", ["CO"], "America/Bogota",
                      lambda **options: colombia(http, db, days_ahead, **options),
                      lambda: refresh_colombia(http, db, end_grace_hours, at=at)))
    if "US" in countries:
        tasks.append(("US", ["US"], "America/New_York",
                      lambda **options: usa(http, db, days_ahead, **options),
                      lambda: refresh_usa(http, db, end_grace_hours, at=at)))
    for country, markets, timezone_name, collect, refresh in tasks:
        local_time = at.astimezone(ZoneInfo(timezone_name))
        day = local_time.date().isoformat()
        missing = []
        for market in markets:
            sessions = today_sessions(db, market, CA_TIMEZONES.get(market, timezone_name),
                                      end_grace_hours, at=at)
            covered = {theater_id for theater_id, *_ in sessions}
            known = {row[0] for row in db.db.execute(
                "SELECT theater_id FROM theaters WHERE country=? AND COALESCE(status,'Open')='Open'",
                (market,))}
            if not covered or known - covered:
                missing.append(market)
        daily = mode == "full" or (mode == "auto" and bool(missing))
        errors_before = http.errors
        requests_before = http.requests
        try:
            if daily:
                logging.info("Cadastro diário %s (%s)", ",".join(markets), day)
                collect(at=at)
            else:
                logging.info("Disponibilidade %s (%s): atualizando sessões cadastradas",
                             ",".join(markets), day)
                refresh()
            if (daily and mode == "auto" and http.errors == errors_before
                    and http.requests > requests_before):
                for market in markets:
                    db.mark_daily_collected(market, day)
            if daily:
                cutoff = (datetime.now(timezone.utc) - timedelta(hours=end_grace_hours)).isoformat()
                for market in markets:
                    db.finish_past(market, cutoff)
        except Exception:
            http.errors += 1
            logging.exception("Falha inesperada em %s", country)
    session_count = db.db.execute("SELECT count(*) FROM sessions WHERE last_seen_at>=?", (started,)).fetchone()[0]
    db.db.execute("UPDATE runs SET ended_at=?, requests=?, errors=?, sessions=? WHERE id=?",
                  (now_utc(), http.requests - before_requests, http.errors - before_errors, session_count, run_id))
    db.db.commit()
    logging.info("Ciclo %s: %s requisições, %s erros, %s sessões atualizadas", run_id,
                 http.requests - before_requests, http.errors - before_errors, session_count)


def main():
    parser = argparse.ArgumentParser(description="Coleta de sessões públicas da Cinemark")
    parser.add_argument("--db", default="data/cinemark.db")
    parser.add_argument("--log", default="data/cinemark.log", help="Arquivo de log persistente")
    parser.add_argument("--countries", default="BR,US,CR,SV,GT,HN,NI,PA,AR,BO,CL,PY,PE,CO")
    parser.add_argument("--days-ahead", type=int, default=0, help="0 = somente sessões de hoje")
    parser.add_argument("--mode", choices=("auto", "full", "refresh"), default="auto",
                        help="auto = cadastro quando faltar sessão de hoje; refresh = disponibilidade")
    parser.add_argument("--skip-seatmaps", action="store_true", help="No Brasil, prioriza sessões e preços sem consultar mapas")
    parser.add_argument("--per-host-per-minute", type=float, default=60)
    parser.add_argument("--us-per-minute", type=float, default=20,
                        help="Limite inicial por minuto para www.cinemark.com")
    parser.add_argument("--us-seatmap-max", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--global-per-minute", type=float, default=80)
    parser.add_argument("--end-grace-hours", type=float, default=4)
    parser.add_argument("--us-movie-ids", help=argparse.SUPPRESS)
    parser.add_argument("--loop", action="store_true", help="Repetir a cada 60 minutos")
    parser.add_argument("--interval-minutes", type=int, default=60)
    args = parser.parse_args()
    if (args.days_ahead < 0 or args.per_host_per_minute <= 0 or args.us_per_minute <= 0
            or args.global_per_minute <= 0 or args.interval_minutes <= 0):
        parser.error("Dias, intervalo e limite de requisições devem ser válidos")
    if args.mode == "auto" and args.days_ahead:
        parser.error("O modo auto consulta somente hoje; use --mode full para uma coleta futura pontual")
    countries = [x.strip().upper() for x in args.countries.split(",") if x.strip()]
    unknown = set(countries) - {"BR", "US", "CR", "SV", "GT", "HN", "NI", "PA", *SOUTH, "CO"}
    if unknown:
        parser.error(f"Países desconhecidos: {', '.join(sorted(unknown))}")
    Path(args.log).parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = RotatingFileHandler(args.log, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[file_handler, console_handler], force=True)
    db = Storage(args.db)
    http = HttpClient(db, args.per_host_per_minute, args.global_per_minute,
                      host_limits={"www.cinemark.com": args.us_per_minute})
    while True:
        started = time.monotonic()
        run_once(db, http, countries, args.days_ahead, args.end_grace_hours,
                 args.skip_seatmaps, args.mode)
        if not args.loop:
            break
        sleep_for = max(0, args.interval_minutes * 60 - (time.monotonic() - started))
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
