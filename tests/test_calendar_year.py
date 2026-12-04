from datetime import datetime

from cogs.calendrier import dates_with_year


def test_january_event_read_in_late_december_is_next_year():
    start, end = dates_with_year("02/01", "05/01", "10:00", "09:00", datetime(2026, 12, 28))
    assert (start, end) == (datetime(2027, 1, 2, 10), datetime(2027, 1, 5, 9))


def test_new_year_event_read_in_early_january_started_last_year():
    start, end = dates_with_year("28/12", "03/01", "10:00", "09:00", datetime(2027, 1, 2))
    assert (start, end) == (datetime(2026, 12, 28, 10), datetime(2027, 1, 3, 9))


def test_new_year_event_read_in_december():
    start, end = dates_with_year("28/12", "03/01", "10:00", "09:00", datetime(2026, 12, 4))
    assert (start, end) == (datetime(2026, 12, 28, 10), datetime(2027, 1, 3, 9))


def test_recent_past_event_keeps_this_year():
    start, end = dates_with_year("20/11", "25/11", "10:00", "09:00", datetime(2026, 12, 4))
    assert (start, end) == (datetime(2026, 11, 20, 10), datetime(2026, 11, 25, 9))
