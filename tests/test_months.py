"""Month-by-month sources step through calendar months (no skipped February, no month fetched twice).
    docker exec -w /app event_tracker-web-1 python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scrape.pagination import absolute_next_url, month_start  # noqa: E402


class MonthStart(unittest.TestCase):
    def months(self, base, n=4):
        return [(d.year, d.month) for d in (month_start(base, i) for i in range(n))]

    def test_end_of_month_starts_never_skip_february(self):
        self.assertEqual(self.months(datetime(2027, 1, 30)), [(2027, 1), (2027, 2), (2027, 3), (2027, 4)])
        self.assertEqual(self.months(datetime(2027, 1, 31)), [(2027, 1), (2027, 2), (2027, 3), (2027, 4)])

    def test_year_rollover(self):
        self.assertEqual(self.months(datetime(2026, 12, 31)), [(2026, 12), (2027, 1), (2027, 2), (2027, 3)])

    def test_always_the_first(self):
        self.assertEqual(month_start(datetime(2026, 12, 4, 15, 30), 2), datetime(2027, 2, 1))



class NextPageUrl(unittest.TestCase):
    def test_relative_links_are_resolved(self):
        page = 'https://site.test/events/list?page=1'
        self.assertEqual(absolute_next_url(page, '/events/list?page=2'), 'https://site.test/events/list?page=2')
        self.assertEqual(absolute_next_url(page, '?page=2'), 'https://site.test/events/list?page=2')
        self.assertEqual(absolute_next_url(page, 'page/2/'), 'https://site.test/events/page/2/')
        self.assertEqual(absolute_next_url(page, 'https://other.test/x'), 'https://other.test/x')

    def test_no_link_or_not_a_web_link_stops(self):
        page = 'https://site.test/events'
        for nxt in (None, '', 'javascript:void(0)', 'mailto:a@b.test'):
            self.assertIsNone(absolute_next_url(page, nxt), nxt)

    def test_fragment_is_the_same_page(self):
        page = 'https://site.test/events'
        self.assertEqual(absolute_next_url(page, '#events'), page)   # the loop check then stops it, no extra fetch



class EndDates(unittest.TestCase):
    def test_end_date_with_a_time_counts(self):
        import llm_scraper
        self.assertEqual(llm_scraper._day('2026-12-20T17:00'), datetime(2026, 12, 20))   # was dropped as "past"
        self.assertEqual(llm_scraper._day('2026-12-20'), datetime(2026, 12, 20))
        self.assertIsNone(llm_scraper._day('junk'))


if __name__ == '__main__':
    unittest.main()
