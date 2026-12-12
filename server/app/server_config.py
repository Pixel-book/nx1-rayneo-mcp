"""Deployment-owned locations; no production host details or credentials."""
import os
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parents[1]
CONFIG_ROOT = Path(os.environ.get('NX1_CONFIG_ROOT', str(SERVER_ROOT / 'config')))
DATA_ROOT = Path(os.environ.get('NX1_DATA_ROOT', str(SERVER_ROOT / 'data')))
RUNTIME_ROOT = Path(os.environ.get('NX1_RUNTIME_ROOT', str(SERVER_ROOT / 'run')))
