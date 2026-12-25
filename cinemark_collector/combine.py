"""Une bancos de coleta por mercado em um SQLite e exporta CSVs."""
import argparse
import csv
import os
import sqlite3
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from .export import export
from .storage import Storage

MARKETS = ("BR_precos_piloto", "BR", "AR", "BO", "CL", "PY", "PE", "CO", "US", "CA")
TABLES = ("theaters", "theater_movies", "sessions", "prices")


def combine(source_dir, destination, output_dir):
    source_dir = Path(source_dir)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    building = Path(str(destination) + ".building")
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(building) + suffix)
        if target.exists():
            target.unlink()
    dst = Storage(building)
    for market in MARKETS:
        source = source_dir / ("all_countries.db" if market == "BR" else f"{market}.db")
        if not source.exists():
            continue
        src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        br_source = market in ("BR", "BR_precos_piloto")
        for table in TABLES:
            columns = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
            placeholders = ",".join("?" for _ in columns)
            rows = src.execute(f"SELECT * FROM {table}" + (" WHERE country='BR'" if br_source else ""))
            dst.db.executemany(f"INSERT OR REPLACE INTO {table}({','.join(columns)}) VALUES({placeholders})",
                               (tuple(row) for row in rows))
        rows = src.execute("SELECT country,theater_id,session_id,observed_at,available,blocked,occupied,unavailable,capacity,availability_source FROM session_observations" + (" WHERE country='BR'" if br_source else ""))
        dst.db.executemany("""INSERT OR IGNORE INTO session_observations(
            country,theater_id,session_id,observed_at,available,blocked,occupied,
            unavailable,capacity,availability_source) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (tuple(row) for row in rows))
        rows = src.execute("SELECT fetched_at,country,url,status,error,content_type,body_gzip FROM requests" + (" WHERE country='BR'" if br_source else ""))
        dst.db.executemany("""INSERT OR IGNORE INTO requests(
            fetched_at,country,url,status,error,content_type,body_gzip) VALUES(?,?,?,?,?,?,?)""",
            (tuple(row) for row in rows))
        dst.db.commit()
        src.close()
    dst.db.close()
    os.replace(building, destination)
    coverage = export(destination, output_dir)
    for row in coverage:
        country = row["country"]
        source_name = "all_countries" if country == "BR" else "CA" if country in ("CR", "SV", "GT", "HN", "NI", "PA") else country
        source = source_dir / f"{source_name}.db"
        row["source_db"] = source.name
        if not source.exists():
            row["collection_status"] = "not_started"
        else:
            check = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
            run = check.execute("SELECT ended_at FROM runs ORDER BY id DESC LIMIT 1").fetchone()
            row["collection_status"] = "completed" if run and run[0] else "in_progress" if run else "not_started"
            check.close()
    with (Path(output_dir) / "cobertura.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=tuple(coverage[0]))
        writer.writeheader()
        writer.writerows(coverage)
    archive = Path(output_dir) / "cinemark-consolidado.zip"
    building_archive = Path(str(archive) + ".building")
    with ZipFile(building_archive, "w", ZIP_DEFLATED) as bundle:
        bundle.write(destination, "consolidado.db")
        for csv_file in sorted(Path(output_dir).glob("*.csv")):
            bundle.write(csv_file, csv_file.name)
    os.replace(building_archive, archive)
    return coverage


def main():
    parser = argparse.ArgumentParser(description="Consolida os bancos por mercado")
    parser.add_argument("--source-dir", default="data")
    parser.add_argument("--db", default="data/consolidado.db")
    parser.add_argument("--output-dir", default="exports/consolidado")
    args = parser.parse_args()
    for line in combine(args.source_dir, args.db, args.output_dir):
        print(f"{line['country']}: {line['theaters']} cinemas, {line['sessions']} sessões, {line['request_errors']} erros")


if __name__ == "__main__":
    main()
