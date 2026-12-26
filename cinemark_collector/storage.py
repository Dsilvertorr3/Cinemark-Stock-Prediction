import gzip
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def now_utc():
    return datetime.now(timezone.utc).isoformat()


class Storage:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY, fetched_at TEXT NOT NULL, country TEXT NOT NULL,
            url TEXT NOT NULL, status INTEGER, error TEXT, content_type TEXT,
            body_gzip BLOB, UNIQUE(country, url, fetched_at)
        );
        CREATE TABLE IF NOT EXISTS theaters (
            country TEXT NOT NULL, theater_id TEXT NOT NULL, name TEXT, city TEXT,
            timezone TEXT, status TEXT, source_json TEXT, updated_at TEXT NOT NULL,
            PRIMARY KEY(country, theater_id)
        );
        CREATE TABLE IF NOT EXISTS theater_movies (
            country TEXT NOT NULL, theater_id TEXT NOT NULL, movie_id TEXT NOT NULL,
            title TEXT, updated_at TEXT NOT NULL,
            PRIMARY KEY(country,theater_id,movie_id)
        );
        CREATE TABLE IF NOT EXISTS sessions (
            country TEXT NOT NULL, theater_id TEXT NOT NULL, session_id TEXT NOT NULL,
            movie_id TEXT, movie_title TEXT, starts_at TEXT, room TEXT,
            format TEXT, audio TEXT, available INTEGER, blocked INTEGER,
            occupied INTEGER, unavailable INTEGER, capacity INTEGER,
            availability_source TEXT, status TEXT NOT NULL DEFAULT 'active',
            source_json TEXT, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
            PRIMARY KEY(country, theater_id, session_id)
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(status, starts_at);
        CREATE INDEX IF NOT EXISTS idx_sessions_country_start ON sessions(country, starts_at);
        CREATE TABLE IF NOT EXISTS session_observations (
            id INTEGER PRIMARY KEY, country TEXT NOT NULL, theater_id TEXT NOT NULL,
            session_id TEXT NOT NULL, observed_at TEXT NOT NULL,
            available INTEGER, blocked INTEGER, occupied INTEGER,
            unavailable INTEGER, capacity INTEGER, availability_source TEXT,
            request_id INTEGER REFERENCES requests(id),
            UNIQUE(country, theater_id, session_id, observed_at, availability_source)
        );
        CREATE TABLE IF NOT EXISTS prices (
            country TEXT NOT NULL, theater_id TEXT NOT NULL, session_id TEXT NOT NULL,
            category TEXT NOT NULL, currency TEXT NOT NULL, base REAL, fee REAL,
            total REAL, scope TEXT NOT NULL, observed_at TEXT NOT NULL,
            source_json TEXT, PRIMARY KEY(country, theater_id, session_id, category, scope)
        );
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT,
            requests INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
            sessions INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS daily_collections (
            country TEXT NOT NULL, local_date TEXT NOT NULL, completed_at TEXT NOT NULL,
            PRIMARY KEY(country, local_date)
        );
        """)
        self.db.commit()

    def request(self, country, url, status, error, content_type, body, fetched_at=None):
        fetched_at = fetched_at or now_utc()
        cur = self.db.execute(
            "INSERT INTO requests(fetched_at,country,url,status,error,content_type,body_gzip) VALUES(?,?,?,?,?,?,?)",
            (fetched_at, country, url, status, error, content_type,
             gzip.compress(body) if body is not None else None),
        )
        self.db.commit()
        return cur.lastrowid

    def theater(self, country, theater_id, name=None, city=None, timezone_name=None, status=None, raw=None):
        self.db.execute("""
            INSERT INTO theaters VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(country,theater_id) DO UPDATE SET
            name=excluded.name,city=excluded.city,timezone=excluded.timezone,
            status=excluded.status,source_json=excluded.source_json,updated_at=excluded.updated_at
        """, (country, str(theater_id), name, city, timezone_name, status,
              json.dumps(raw, ensure_ascii=False) if raw is not None else None, now_utc()))
        self.db.commit()

    def theater_ids(self, country, max_age_hours=24):
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        return [row[0] for row in self.db.execute(
            "SELECT theater_id FROM theaters WHERE country=? AND updated_at>=?", (country, cutoff))]

    def theaters_recent(self, country, max_age_hours=24):
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        return self.db.execute("SELECT theater_id,name,city,timezone,status FROM theaters WHERE country=? AND updated_at>=?",
                               (country, cutoff)).fetchall()

    def theater_movie(self, country, theater_id, movie_id, title=None):
        self.db.execute("""INSERT INTO theater_movies VALUES(?,?,?,?,?)
            ON CONFLICT(country,theater_id,movie_id) DO UPDATE SET
            title=excluded.title,updated_at=excluded.updated_at""",
            (country, str(theater_id), str(movie_id), title, now_utc()))
        self.db.commit()

    def theater_movies(self, country, theater_id, max_age_hours=24):
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        return self.db.execute("SELECT movie_id,title FROM theater_movies WHERE country=? AND theater_id=? AND updated_at>=?",
                               (country, str(theater_id), cutoff)).fetchall()

    def session(self, country, theater_id, session_id, *, request_id=None, observed_at=None,
                preserve_status=False, **fields):
        if observed_at is None and request_id is not None:
            row = self.db.execute("SELECT fetched_at FROM requests WHERE id=?", (request_id,)).fetchone()
            observed_at = row[0] if row else None
        observed_at = observed_at or now_utc()
        allowed = ("movie_id", "movie_title", "starts_at", "room", "format", "audio",
                   "available", "blocked", "occupied", "unavailable", "capacity",
                   "availability_source", "source_json")
        vals = {k: fields.get(k) for k in allowed}
        if vals["source_json"] is not None and not isinstance(vals["source_json"], str):
            vals["source_json"] = json.dumps(vals["source_json"], ensure_ascii=False)
        keys = "country,theater_id,session_id," + ",".join(allowed) + ",first_seen_at,last_seen_at"
        values = [country, str(theater_id), str(session_id)] + list(vals.values()) + [observed_at, observed_at]
        # Atualiza os três números juntos, sem misturar medições de horários diferentes.
        snapshot = ("capacity", "available", "unavailable") if country == "US" and fields.get("availability_source") == "showtimes" else ()
        updates = ",".join(f"{k}=excluded.{k}" if k in snapshot else
                           f"{k}=COALESCE(excluded.{k},sessions.{k})" for k in allowed)
        updates += ",last_seen_at=excluded.last_seen_at"
        if not preserve_status:
            updates += ",status='active'"
        self.db.execute(f"INSERT INTO sessions({keys}) VALUES({','.join('?' for _ in values)}) ON CONFLICT(country,theater_id,session_id) DO UPDATE SET {updates}", values)
        if vals["availability_source"] and any(vals[k] is not None for k in ("available", "blocked", "occupied", "unavailable", "capacity")):
            self.db.execute("""INSERT OR IGNORE INTO session_observations(
                country,theater_id,session_id,observed_at,available,blocked,occupied,
                unavailable,capacity,availability_source,request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (country, str(theater_id), str(session_id), observed_at, vals["available"],
                 vals["blocked"], vals["occupied"], vals["unavailable"],
                 vals["capacity"], vals["availability_source"], request_id))
        self.db.commit()

    def price(self, country, theater_id, session_id, category, currency, *, base=None, fee=None, total=None, scope="session", raw=None):
        self.db.execute("""INSERT INTO prices VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(country,theater_id,session_id,category,scope) DO UPDATE SET
            currency=excluded.currency,base=excluded.base,fee=excluded.fee,
            total=excluded.total,observed_at=excluded.observed_at,source_json=excluded.source_json""",
            (country, str(theater_id), str(session_id), str(category), currency, base, fee,
             total, scope, now_utc(), json.dumps(raw, ensure_ascii=False) if raw is not None else None))
        self.db.commit()

    def active(self, country=None):
        sql = "SELECT country,theater_id,session_id,movie_id,movie_title,starts_at FROM sessions WHERE status='active'"
        return self.db.execute(sql + (" AND country=?" if country else ""), (country,) if country else ()).fetchall()

    def daily_collected(self, country, local_date):
        return self.db.execute("SELECT 1 FROM daily_collections WHERE country=? AND local_date=?",
                               (country, local_date)).fetchone() is not None

    def mark_daily_collected(self, country, local_date):
        self.db.execute("INSERT OR REPLACE INTO daily_collections VALUES(?,?,?)",
                        (country, local_date, now_utc()))
        self.db.commit()

    def update_available(self, country, theater_id, session_id, available, *, request_id=None):
        """Atualiza somente assentos livres na visão atual; preserva os demais campos."""
        if available is None:
            return False
        row = self.db.execute("SELECT fetched_at FROM requests WHERE id=?", (request_id,)).fetchone() if request_id else None
        observed_at = row[0] if row else now_utc()
        cur = self.db.execute("""UPDATE sessions SET available=?,last_seen_at=?
            WHERE country=? AND theater_id=? AND session_id=?""",
            (int(available), observed_at, country, str(theater_id), str(session_id)))
        if cur.rowcount:
            self.db.execute("""INSERT OR IGNORE INTO session_observations(
                country,theater_id,session_id,observed_at,available,availability_source,request_id)
                VALUES(?,?,?,?,?,?,?)""",
                (country, str(theater_id), str(session_id), observed_at, int(available),
                 "availability_refresh", request_id))
        self.db.commit()
        return bool(cur.rowcount)

    def finish_past(self, country, cutoff_iso):
        self.db.execute("UPDATE sessions SET status='ended' WHERE country=? AND status='active' AND starts_at IS NOT NULL AND starts_at<?", (country, cutoff_iso))
        self.db.commit()
