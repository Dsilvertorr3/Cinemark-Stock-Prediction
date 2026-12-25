"""Ponto de entrada para a tarefa Python Script do Databricks."""
import sys
import inspect
from pathlib import Path

script_path = Path(inspect.currentframe().f_code.co_filename).resolve()
sys.path.insert(0, str(script_path.parents[1]))

from cinemark_collector.databricks_job import main


if __name__ == "__main__":
    main()
