"""The week of 25 Dec 2026: the shop promised to ship on Christmas Day, and "by Friday, January 8" was read as this
Friday, so an order that would arrive in time was called too late."""
from datetime import date

import pytest

from opencounter import shop

T = date(2026, 12, 29)   # a Tuesday


@pytest.mark.parametrize("paid,ships", [("2026-12-23", "2026-12-24"), ("2026-12-24", "2026-12-28"), ("2026-12-31", "2027-01-04"),
                                        ("2027-01-15", "2027-01-19"), ("2026-11-25", "2026-11-27")])
def test_nothing_ships_on_a_day_the_post_office_is_closed(paid, ships):
    assert shop.next_ship_day(date.fromisoformat(paid)) == date.fromisoformat(ships)


def test_a_holiday_is_not_a_delivery_day_either():
    assert shop._add_business_days(date(2026, 12, 23), 2) == date(2026, 12, 28)


def test_the_post_office_calendar():
    # about.usps.com: the 11 holidays of 2027 (July 4 is a Sunday, kept on the 5th; Christmas and Juneteenth on a Saturday)
    assert sorted(d.isoformat()[5:] for d in shop.usps_holidays(2027)) == [
        "01-01", "01-18", "02-15", "05-31", "06-19", "07-05", "09-06", "10-11", "11-11", "11-25", "12-25"]


@pytest.mark.parametrize("said,day", [
    ("Denver, by January 5", "2027-01-05"), ("need it by Jan 5th", "2027-01-05"), ("by Friday, January 8 please", "2027-01-08"),
    ("I need it by 5 January", "2027-01-05"), ("by 1/5", "2027-01-05"), ("by the 5th", "2027-01-05"), ("before New Year\u2019s Eve", "2026-12-31"),
    ("a present for Christmas", "2027-12-25"), ("by Jan 5, 2027", "2027-01-05"), ("by next Friday", "2027-01-08"), ("by Friday", "2027-01-01"),
    ("by 2027-01-05", "2027-01-05"), ("by May, maybe", None), ("before I decide", None), ("a 1/18 scale car", None), ("by 13/45", None)])
def test_a_day_the_way_people_write_it(said, day):
    got = shop._need_by_date(shop.deadline_in(said), T)
    assert (got and got.isoformat()) == day


def test_an_order_that_makes_it_is_not_refused():
    # paid Tue 29 Dec, ships Wed 30, New Year's Day doesn't count
    e = shop.delivery_estimate("CO", T, need_by=shop.deadline_in("by Friday, January 8"))
    assert e["need_by"] == "Friday 2027-01-08" and e["need_by_verdict"] == "on time"


def test_a_day_that_cannot_be_read_is_asked_about_not_guessed():
    e = shop.delivery_estimate("CO", T, need_by="my son's birthday")
    assert "need_by_verdict" not in e and "Ask for the date" in e["need_by_note"]
