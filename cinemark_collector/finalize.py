"""Atualiza os arquivos consolidados enquanto a coleta inicial termina."""
import json
import logging
import os
import signal
import sqlite3
import time
from pathlib import Path

from .combine import combine


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def running(pid):
    try:
        state = (Path("/proc") / str(pid) / "stat").read_text().split()[2]
        return state not in ("Z", "X")
    except (FileNotFoundError, IndexError):
        return False


def started_next_market():
    path = DATA / "all_countries.db"
    if not path.exists():
        return False
    con = sqlite3.connect(path)
    try:
        return bool(con.execute("SELECT 1 FROM requests WHERE country!='BR' LIMIT 1").fetchone())
    finally:
        con.close()


def main():
    logging.basicConfig(filename=DATA / "finalize.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ids = json.loads((DATA / "market_pids.json").read_text())
    if "BR" not in ids:
        raise RuntimeError("PID da coleta brasileira ausente em market_pids.json")
    while True:
        if running(ids["BR"]) and started_next_market():
            os.kill(ids["BR"], signal.SIGTERM)
            logging.info("BR terminou; interrompida a repetição dos outros mercados no processo inicial")
        try:
            coverage = combine(DATA, DATA / "consolidado.db", ROOT / "exports/consolidado")
            logging.info("Exportadas %s sessões", sum(row["sessions"] for row in coverage))
        except Exception:
            logging.exception("Falha ao atualizar consolidado")
        if not any(running(pid) for pid in ids.values()):
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
