"""Path setup so tests can import app.store without installing anything."""
import os
import sys

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app"))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

DATA_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "tmp_data"))
