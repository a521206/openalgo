"""Paths for writable state owned by one OpenAlgo service instance."""

import os
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def get_instance_root() -> Path:
    """Return the directory containing this service's configured env file."""
    env_file = os.getenv("OPENALGO_ENV_FILE")
    if env_file:
        return Path(env_file).expanduser().resolve().parent
    return REPOSITORY_ROOT
