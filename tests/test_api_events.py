"""Tests for GET /api/events (the Telegram bot's contract). Uses a throwaway SQLite file, never events.db.

Run (inside the container, which has the app's dependencies):
    docker exec -w /app event_tracker-web-1 python -m unittest tests.test_api_events -v
"""
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

_DB = os.path.join(tempfile.mkdtemp(prefix='api_events_test_'), 'test.db')
os.environ['DATABASE_URL'] = f'sqlite:///{_DB}'   # must be set before the app/models are imported
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
config.DATABASE_URL = os.environ['DATABASE_URL']
from database.models import Session, Event  # noqa: E402
from server.app import app  # noqa: E402

assert str(Session.kw['bind'].url).endswith('test.db'), 'refusing to run against a real database'


class ApiEventsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        s = Session()
        s.query(Event).delete()
        rows = [
            # title, days from today, hour, minute, score, pinned, venue, description
            ('Yesterday show', -1, 19, 0, 0.9, False, 'Fibber', ''),
            ('Fig tasting', 0, 12, 34, 0.2, False, 'Garden', 'figs and pomegranates'),
            ('Bluegrass jam', 0, 18, 0, 0.8, False, 'Tempe Library', ''),
            ('Pinned low score', 1, 10, 0, 0.1, True, 'Mesa', ''),
            ('Unscored talk', 2, 9, 0, None, False, 'ASU', '100% fun_stuff'),
            ('Far future', 30, 9, 0, 0.95, False, 'Phoenix', ''),
        ]
        for title, days, h, m, score, pinned, venue, desc in rows:
            s.add(Event(title=title, date=today + timedelta(days=days, hours=h, minutes=m), score=score,
                        pinned=pinned, venue=venue, description=desc, source='fibber', url='https://x/' + title))
        s.commit()
        s.close()
        cls.today = today
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        Session.kw['bind'].dispose()
        shutil.rmtree(os.path.dirname(_DB), ignore_errors=True)

    def get(self, query=''):
        return self.client.get('/api/events' + query)

    def titles(self, query=''):
        r = self.get(query)
        self.assertEqual(r.status_code, 200, r.get_json())
        return [e['title'] for e in r.get_json()]

    def test_shape(self):
        ev = [e for e in self.get().get_json() if e['title'] == 'Fig tasting'][0]
        self.assertEqual(set(ev), {'id', 'title', 'date', 'end_date', 'time_tba', 'venue', 'source',
                                   'source_name', 'score', 'pinned', 'url'})
        self.assertTrue(ev['time_tba'])
        self.assertIsNone(ev['end_date'])
        self.assertEqual(ev['source_name'], 'Fibber Magees')
        datetime.fromisoformat(ev['date'])

    def test_upcoming_only_sorted_by_date(self):
        self.assertEqual(self.titles(), ['Fig tasting', 'Bluegrass jam', 'Pinned low score', 'Unscored talk', 'Far future'])
        # a start in the past is still floored at today
        past = (self.today - timedelta(days=5)).strftime('%Y-%m-%d')
        self.assertNotIn('Yesterday show', self.titles(f'?start={past}'))

    def test_range_and_score_sort(self):
        d0, d2 = self.today.strftime('%Y-%m-%d'), (self.today + timedelta(days=2)).strftime('%Y-%m-%d')
        # pinned first, then score (unscored = 0.5), then date
        self.assertEqual(self.titles(f'?start={d0}&end={d2}&sort=score'),
                         ['Pinned low score', 'Bluegrass jam', 'Unscored talk', 'Fig tasting'])
        self.assertEqual(self.titles(f'?start={d0}&end={d0}'), ['Fig tasting', 'Bluegrass jam'])

    def test_search_and_limit(self):
        self.assertEqual(self.titles('?q=FIG'), ['Fig tasting'])
        self.assertEqual(self.titles('?q=figs+pomegranates'), ['Fig tasting'])   # every word must match
        self.assertEqual(self.titles('?q=figs+banjo'), [])
        self.assertEqual(self.titles('?q=tempe'), ['Bluegrass jam'])             # venue
        self.assertEqual(self.titles('?q=100%25'), ['Unscored talk'])            # % is literal, not a wildcard
        self.assertEqual(self.titles('?q=d_t'), [])   # _ is literal: 'Unscored talk' would match a wildcard
        self.assertEqual(len(self.titles('?limit=2')), 2)

    def test_bad_params_are_400(self):
        for q in ['?start=12/03', '?end=x', '?sort=random', '?limit=0', '?limit=201', '?limit=abc']:
            self.assertEqual(self.get(q).status_code, 400, q)


if __name__ == '__main__':
    unittest.main()
