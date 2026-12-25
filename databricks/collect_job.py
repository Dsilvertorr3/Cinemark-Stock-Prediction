"""Ponto de entrada para a tarefa Python Script do Databricks."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cinemark_collector.databricks_job import main


if __name__ == "__main__":
    main()
