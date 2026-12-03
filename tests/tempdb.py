"""Import this FIRST in a test: points the app at a throwaway SQLite file (never events.db) and removes it at exit.
Shared by every test module, so several modules can run in one process (python -m unittest discover tests)."""
import atexit
import os
import shutil
import sys
import tempfile

_DIR = tempfile.mkdtemp(prefix='event_tracker_test_')
os.environ['DATABASE_URL'] = f"sqlite:///{os.path.join(_DIR, 'test.db')}"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
config.DATABASE_URL = os.environ['DATABASE_URL']
from database.models import Session  # noqa: E402

assert str(Session.kw['bind'].url) == os.environ['DATABASE_URL'], 'refusing to run against a real database'


@atexit.register
def _cleanup():
    Session.kw['bind'].dispose()
    shutil.rmtree(_DIR, ignore_errors=True)
