"""Offline calendar, email deduplication and crash safety tests."""
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import campaign_reminders as reminders


class CampaignReminderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.notify = Mock()

    def run_day(self, year, month, day):
        return reminders.run(self.directory, today=date(year, month, day), notify=self.notify)

    def test_calendar_eight_dates_per_year(self):
        dates = [entry[0] for entry in reminders.reminders(2027)]
        self.assertEqual(dates, [date(2027,m,d) for m,d in
                                [(3,15),(3,27),(5,18),(5,29),(9,17),(9,28),(11,3),(11,14)]])

    def test_no_out_of_season_email(self):
        self.run_day(2026,12,1)
        self.notify.assert_not_called()
        self.assertEqual(reminders.upcoming(date(2026,12,1))[0][0],date(2027,3,15))

    def test_one_email_per_event_and_persistent_restart(self):
        self.run_day(2027,3,15)
        self.run_day(2027,3,15)
        self.run_day(2027,3,16)
        self.assertEqual(self.notify.call_count,1)
        self.run_day(2027,3,27)
        self.assertEqual(self.notify.call_count,2)
        self.run_day(2028,3,15)
        self.assertEqual(self.notify.call_count,3)

    def test_catchup_limited_to_three_days(self):
        self.run_day(2027,5,21)
        self.assertEqual(self.notify.call_count,1)
        self.run_day(2027,10,2)
        self.assertEqual(self.notify.call_count,1)

    def test_smtp_uncertainty_no_duplicate(self):
        self.notify.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.run_day(2027,11,3)
        self.notify.side_effect = None
        self.run_day(2027,11,4)
        self.assertEqual(self.notify.call_count,1)
        self.assertEqual(reminders.read_state(self.directory/"reminders.json")["2027:black-friday:1"],"sending")

    def test_test_message_is_labelled_and_no_journal(self):
        subject, body = reminders.message(reminders.reminders(2027)[0],test=True)
        self.assertIn("TESTE",subject)
        self.assertIn("indicativas",body)
        self.assertFalse((self.directory/"reminders.json").exists())

    def test_all_campaigns_have_two_notifications(self):
        for day, *_ in reminders.reminders(2027):
            reminders.run(self.directory,today=day,notify=self.notify)
        self.assertEqual(self.notify.call_count,8)


if __name__ == "__main__":
    unittest.main()
