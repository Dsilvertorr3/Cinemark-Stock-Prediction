"""Exporta a visão atual por país e a base consolidada."""
import argparse
import csv
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

COUNTRIES = ("AR", "BO", "BR", "CL", "CO", "CR", "GT", "HN", "NI", "PA", "PE", "PY", "SV", "US")
FIELDS = ("country", "theater_id", "theater_name", "city", "session_id", "movie_id",
          "movie_title", "starts_at_utc", "room", "format", "audio", "available",
          "blocked", "occupied", "unavailable", "capacity", "availability_source",
          "status", "first_seen_at", "last_seen_at", "price_currency",
          "preco_inteira_total", "preco_meia_total", "prices_json")


def price_columns(tariffs, country):
    def find(label):
        return next((p for p in tariffs if p["category"].strip().casefold() == label), None)

    if country == "US":
        def general(p):
            name = p["category"].casefold()
            return "general admission" in name or "general admision" in name or "genad" in name or name.endswith(" ga")

        def matinee(p):
            name = p["category"].casefold()
            return "matinee" in name and not any(word in name for word in ("child", "senior"))

        full = find("general admission") or next((p for p in tariffs if general(p)), None)
        full = full or find("matinee") or next((p for p in tariffs if matinee(p)), None)
        half = find("child") or next((p for p in tariffs if "child" in p["category"].casefold()), None)
    else:
        full = find("inteira")
        half = find("meia")
    currency = next((p["currency"] for p in (full, half) if p), None)
    return {
        "price_currency": currency,
        "preco_inteira_total": full["total"] if full else None,
        "preco_meia_total": half["total"] if half else None,
    }


def export(db_path, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    prices = defaultdict(list)
    for price in con.execute("SELECT country,theater_id,session_id,category,currency,base,fee,total,scope,observed_at FROM prices"):
        prices[(price["country"], price["theater_id"], price["session_id"])].append(dict(price))
    rows = []
    query = """SELECT s.country,s.theater_id,t.name AS theater_name,t.city,s.session_id,
        s.movie_id,s.movie_title,s.starts_at AS starts_at_utc,s.room,s.format,s.audio,
        s.available,s.blocked,s.occupied,s.unavailable,s.capacity,
        s.availability_source,s.status,s.first_seen_at,s.last_seen_at
        FROM sessions s LEFT JOIN theaters t
        ON s.country=t.country AND s.theater_id=t.theater_id
        ORDER BY s.country,s.theater_id,s.starts_at,s.session_id"""
    for row in con.execute(query):
        record = dict(row)
        tariffs = prices[(row["country"], row["theater_id"], row["session_id"])]
        record.update(price_columns(tariffs, row["country"]))
        record["prices_json"] = json.dumps(tariffs, ensure_ascii=False)
        rows.append(record)

    def write(path, records, fields):
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            writer.writerows(records)

    write(output_dir / "consolidado.csv", rows, FIELDS)
    for country in COUNTRIES:
        write(output_dir / f"{country}.csv", (r for r in rows if r["country"] == country), FIELDS)
    coverage = []
    for country in COUNTRIES:
        coverage.append({
            "country": country,
            "theaters": con.execute("SELECT count(*) FROM theaters WHERE country=?", (country,)).fetchone()[0],
            "sessions": sum(r["country"] == country for r in rows),
            "observations": con.execute("SELECT count(*) FROM session_observations WHERE country=?", (country,)).fetchone()[0],
            "prices": con.execute("SELECT count(*) FROM prices WHERE country=?", (country,)).fetchone()[0],
            "request_errors": con.execute("SELECT count(*) FROM requests WHERE country=? AND error IS NOT NULL", (country,)).fetchone()[0],
        })
    write(output_dir / "cobertura.csv", coverage, tuple(coverage[0]))
    con.close()
    return coverage


def main():
    parser = argparse.ArgumentParser(description="Exporta sessões por país e consolidadas")
    parser.add_argument("--db", default="data/cinemark.db")
    parser.add_argument("--output-dir", default="exports/consolidado")
    args = parser.parse_args()
    for line in export(args.db, args.output_dir):
        print(f"{line['country']}: {line['sessions']} sessões, {line['request_errors']} erros HTTP")


if __name__ == "__main__":
    main()
