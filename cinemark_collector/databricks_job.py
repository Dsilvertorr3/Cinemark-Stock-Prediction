"""Executa a coleta em um Databricks Job e publica tabelas Delta."""
import argparse
import csv
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from cinemark_collector.__main__ import run_once
from cinemark_collector.export import FIELDS, export
from cinemark_collector.http import HttpClient
from cinemark_collector.storage import Storage


SQLITE_TABLES = {
    "theaters": (("country", "theater_id"), "updated_at"),
    "theater_movies": (("country", "theater_id", "movie_id"), "updated_at"),
    "sessions": (("country", "theater_id", "session_id"), "last_seen_at"),
    "session_observations": (("id",), "observed_at"),
    "prices": (("country", "theater_id", "session_id", "category", "scope"), "observed_at"),
    "requests": (("id",), "fetched_at"),
    "runs": (("id",), "started_at"),
    "daily_collections": (("country", "local_date"), "completed_at"),
}
NUMERIC_FIELDS = {"available", "blocked", "occupied", "unavailable", "capacity"}
PRICE_FIELDS = {"preco_inteira_total", "preco_meia_total"}


def volume_location(path):
    parts = Path(path).parts
    if len(parts) != 5 or parts[:2] != ("/", "Volumes") or not all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in parts[2:]
    ):
        raise ValueError("Use --volume-path /Volumes/catalog/schema/volume")
    return Path(path), parts[2], parts[3]


def sqlite_frame(spark, connection, table, since=None):
    from pyspark.sql.types import BinaryType, DoubleType, LongType, StringType, StructField, StructType

    metadata = connection.execute(f"PRAGMA table_info({table})").fetchall()
    schema = StructType([
        StructField(name, {"INTEGER": LongType, "REAL": DoubleType, "BLOB": BinaryType}.get(kind, StringType)(), True)
        for _, name, kind, *_ in metadata
    ])
    changed_at = SQLITE_TABLES[table][1]
    query = f"SELECT * FROM {table}" + (f" WHERE {changed_at} >= ?" if since else "")
    rows = connection.execute(query, (since,) if since else ()).fetchall()
    return spark.createDataFrame(rows, schema), len(rows)


def consolidated_frame(spark, path, since=None):
    from pyspark.sql.types import DoubleType, LongType, StringType, StructField, StructType

    schema = StructType([
        StructField(field, LongType() if field in NUMERIC_FIELDS else
                    DoubleType() if field in PRICE_FIELDS else StringType(), True)
        for field in FIELDS
    ])
    rows = []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        for record in csv.DictReader(stream):
            if since and record["last_seen_at"] < since:
                continue
            rows.append(tuple(
                int(record[field]) if field in NUMERIC_FIELDS and record[field] else
                float(record[field]) if field in PRICE_FIELDS and record[field] else
                record[field] or None
                for field in FIELDS
            ))
    return spark.createDataFrame(rows, schema), len(rows)


def merge_table(spark, name, frame, keys, count):
    if spark.catalog.tableExists(name):
        if count:
            from delta.tables import DeltaTable
            condition = " AND ".join(f"target.`{key}` = source.`{key}`" for key in keys)
            DeltaTable.forName(spark, name).alias("target").merge(
                frame.alias("source"), condition
            ).whenMatchedUpdateAll().whenNotMatchedInsertAll().execute()
    else:
        frame.write.format("delta").mode("append").saveAsTable(name)
    logging.info("Delta %s: %s linhas sincronizadas", name, count)


def copy_persistent(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(target.name + ".pending")
    shutil.copy2(source, pending)
    os.replace(pending, target)


def main():
    parser = argparse.ArgumentParser(description="Coleta Cinemark em Databricks")
    parser.add_argument("--volume-path", default=os.environ.get(
        "CINEMARK_VOLUME_PATH", "/Volumes/workspace/default/cinemark"))
    parser.add_argument("--countries", default="BR,US,CR,SV,GT,HN,NI,PA,AR,BO,CL,PY,PE,CO")
    parser.add_argument("--mode", choices=("auto", "full", "refresh"), default="auto")
    parser.add_argument("--skip-seatmaps", action="store_true")
    parser.add_argument("--us-movie-ids", default="")
    parser.add_argument("--per-host-per-minute", type=float, default=60)
    parser.add_argument("--us-per-minute", type=float, default=20)
    parser.add_argument("--us-seatmap-max", type=int, default=1000)
    parser.add_argument("--global-per-minute", type=float, default=80)
    args = parser.parse_args()
    volume, catalog, schema = volume_location(args.volume_path)
    if not volume.is_dir():
        parser.error(f"Volume não encontrado: {volume}. Crie o Volume no Catalog Explorer antes de executar.")

    from pyspark.sql import SparkSession
    spark = SparkSession.builder.getOrCreate()
    namespace = f"`{catalog}`.`{schema}`"
    state_file = volume / "delta_sync_state.json"
    persistent_db = volume / "cinemark.db"
    if state_file.exists() and not persistent_db.exists():
        raise RuntimeError("Estado Delta existente sem cinemark.db no Volume; restaure o SQLite antes de continuar")
    last_sync = json.loads(state_file.read_text())["cycle_started_at"] if state_file.exists() else None
    cycle_started = datetime.now(timezone.utc).isoformat()

    with tempfile.TemporaryDirectory(prefix="cinemark-") as temp_dir:
        work = Path(temp_dir)
        db_path = work / "cinemark.db"
        if persistent_db.exists():
            shutil.copy2(persistent_db, db_path)
        log_path = work / "cinemark.log"
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                            handlers=[logging.StreamHandler(), logging.FileHandler(log_path, encoding="utf-8")],
                            force=True)
        if persistent_db.exists() and not state_file.exists():
            logging.info("Sincronização inicial do SQLite existente; sem novas requisições neste ciclo")
        else:
            db = Storage(db_path)
            try:
                http = HttpClient(db, args.per_host_per_minute, args.global_per_minute,
                                  host_limits={"www.cinemark.com": args.us_per_minute})
                countries = [part.strip().upper() for part in args.countries.split(",") if part.strip()]
                run_once(db, http, countries, 0,
                         [part.strip() for part in args.us_movie_ids.split(",") if part.strip()], 4,
                         skip_seatmaps=args.skip_seatmaps, mode=args.mode,
                         us_seatmap_max=args.us_seatmap_max)
                db.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.db.close()

        exports = work / "exports"
        export(db_path, exports)
        if persistent_db.exists():
            copy_persistent(persistent_db, volume / "cinemark.previous.db")
        copy_persistent(db_path, persistent_db)
        for file in exports.glob("*.csv"):
            copy_persistent(file, volume / "exports" / file.name)
        copy_persistent(log_path, volume / "cinemark.log")

        connection = sqlite3.connect(db_path)
        try:
            for table, (keys, _) in SQLITE_TABLES.items():
                frame, count = sqlite_frame(spark, connection, table, last_sync)
                merge_table(spark, f"{namespace}.`cinemark_{table}`", frame, keys, count)
            frame, count = consolidated_frame(spark, exports / "consolidado.csv", last_sync)
            merge_table(spark, f"{namespace}.`cinemark_consolidado`", frame,
                        ("country", "theater_id", "session_id"), count)
        finally:
            connection.close()
        state_path = work / "delta_sync_state.json"
        state_path.write_text(json.dumps({"cycle_started_at": cycle_started}))
        copy_persistent(state_path, state_file)


if __name__ == "__main__":
    main()
