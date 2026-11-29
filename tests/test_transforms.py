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


import pytest as _pytest


@_pytest.mark.parametrize("text,iso", [
    ("2026-05-01T09:00:00Z", "2026-05-01"),        # Reapit created
    ("2024-03-01T00:00:00", "2024-03-01"),         # .NET datetime (agentOS)
    ("2026-12-09T09:10:07.2432207+00:00", "2026-12-09"),
    ("2026-05-01 09:00", "2026-05-01"),
    ("2026-05-01", "2026-05-01"),
])
def test_date_iso_reads_a_datetime_and_keeps_the_day_as_written(text, iso):
    assert transforms.date_iso(text) == iso


def test_date_dmy_reads_a_time_after_the_date():
    assert transforms.date_dmy("01/05/2026 09:00") == "2026-05-01"
    assert transforms.date_dmy("01/05/2026 09:00:00") == "2026-05-01"


@_pytest.mark.parametrize("bad", ["2026-05-01T", "2026-05-01T9", "2026-05-01 tomorrow", "2026-05-01T25:00", "2026-05-01T09:70"])
def test_date_with_a_broken_time_is_not_guessed(bad):
    with _pytest.raises(ValueError):
        transforms.date_iso(bad)


@_pytest.mark.parametrize("text,kind", [("true", "company"), ("Yes", "company"), ("false", "person"), ("N", "person")])
def test_company_flag(text, kind):
    assert transforms.to_type(transforms.company_flag(text), "kind") == kind


def test_company_flag_rejects_other_words():
    with _pytest.raises(ValueError):
        transforms.company_flag("maybe")


@_pytest.mark.parametrize("word,kind", [("contact", "person"), ("Business", "company"), ("organisation", "company")])
def test_more_words_for_person_and_company(word, kind):
    assert transforms.to_type(word, "kind") == kind


@_pytest.mark.parametrize("text,iso", [("2021-01-15", "2031-01-15"), ("15/01/2021", "2031-01-15"),
                                       ("2020-02-29", "2030-02-28"), ("2021-01-15T00:00:00Z", "2031-01-15")])
def test_epc_issue_date_becomes_its_expiry(text, iso):
    assert transforms.epc_issued_to_expiry(text) == iso
