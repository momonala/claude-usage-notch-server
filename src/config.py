"""Configuration, read entirely from pyproject.toml.

There are no secrets, so there is no `.env` — project identity comes from
`[project]` and operational config from `[tool.config]`. `DATABASE_URL` is derived
here so the Flask app, the DB layer, and the git backup tool all agree on one path.
"""

import tomllib
from pathlib import Path

_config_file = Path(__file__).parent.parent / "pyproject.toml"
with _config_file.open("rb") as f:
    _config = tomllib.load(f)

_project = _config["project"]
_tool = _config["tool"]["config"]

PROJECT_NAME = _project["name"]

FLASK_PORT = _tool["flask_port"]
FLASK_HOST = _tool["flask_host"]
DB_PATH = _tool["db_path"]
DATABASE_URL = f"sqlite:///{DB_PATH}"
SPYGLASS_HOST = _tool["spyglass_host"]
REPORT_WORK_PATHS: list[str] = _tool["report_work_paths"]
