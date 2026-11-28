"""Transforms: day-first dates with the month in words, rent period words. SPEC §6."""

import pytest

from letmiga import transforms



@pytest.mark.parametrize("text,iso", [("1 May 2026", "2026-05-01"), ("20 Nov 2026", "2026-11-20"),
                                      ("3 April 2026", "2026-04-03"), ("20-Nov-2026", "2026-11-20"),
                                      ("1st May 2026", "2026-05-01"), ("03/04/2026", "2026-04-03")])
def test_day_first_dates_with_the_month_in_words(text, iso):
    assert transforms.date_dmy(text) == iso


@pytest.mark.parametrize("text", ["1 Mayo 2026", "32 Nov 2026", "May 1 2026", "1 Foo 2026"])
def test_a_date_that_is_not_day_month_year_is_refused(text):
    with pytest.raises(ValueError):
        transforms.date_dmy(text)


def test_per_calendar_month_is_monthly():
    assert transforms.to_type("Per Calendar Month", "frequency") == "monthly"
