"""POST /pin with and without an explicit "pinned" (the Telegram bot's contract). Throwaway SQLite file.
    docker exec -w /app event_tracker-web-1 python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tempdb  # noqa: E402,F401  (must come before the app imports)
from database.models import Session, Event  # noqa: E402
from server.app import app  # noqa: E402


class PinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = Session()
        e = Event(title='Jam', date=datetime.now() + timedelta(days=1), source='fibber')
        s.add(e)
        s.commit()
        cls.id = e.id
        s.close()
        cls.client = app.test_client()


    def pin(self, body):
        r = self.client.post('/pin', json=body)
        return r.status_code, r.get_json()

    def test_explicit_is_idempotent_and_toggle_still_works(self):
        self.assertEqual(self.pin({'event_id': self.id, 'pinned': True}), (200, {'status': 'success', 'pinned': True}))
        self.assertEqual(self.pin({'event_id': self.id, 'pinned': True})[1]['pinned'], True)    # twice: still pinned
        self.assertEqual(self.pin({'event_id': self.id})[1]['pinned'], False)                   # web UI toggle
        self.assertEqual(self.pin({'event_id': self.id, 'pinned': False})[1]['pinned'], False)

    def test_errors(self):
        self.assertEqual(self.pin({'event_id': 999999, 'pinned': True})[0], 404)
        for bad in [{'event_id': self.id, 'pinned': 'yes'}, {'event_id': self.id, 'pinned': 1},
                    {'event_id': True, 'pinned': True}, {'event_id': '1'}, {'pinned': True}]:
            self.assertEqual(self.pin(bad)[0], 400, bad)


    def test_feedback_rejects_true_as_event_id(self):
        r = self.client.post('/feedback', json={'event_id': True, 'interested': False})
        self.assertEqual(r.status_code, 400)                 # before: recorded feedback for event 1


if __name__ == '__main__':
    unittest.main()
