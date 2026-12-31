"""
증시 휴장일/영업일 판정 테스트

휴장일 데이터는 손으로 관리하므로 회귀가 나기 쉽다.
알려진 날짜를 고정해 두고, 데이터 갱신 시 깨지도록 한다.

증시 휴장일 = 법정공휴일 + KRX 전용 휴장일(2026 이전 근로자의 날, 연말 휴장)
"""

from datetime import date

import pytest

from market_calendar import (
    COVERED_YEARS,
    HOLIDAYS,
    KRX_ONLY_CLOSURES,
    PUBLIC_HOLIDAYS,
    has_holiday_data,
    is_holiday,
    is_trading_day,
)


class TestKrxOnlyClosures:
    """법정공휴일이 아니지만 증시는 쉬는 날 — 예전에 전부 빠져 있었다"""

    @pytest.mark.parametrize(
        "day",
        [date(2024, 5, 1), date(2025, 5, 1), date(2026, 5, 1)],
    )
    def test_labor_day_is_closed(self, day):
        """근로자의 날(5/1)은 연도와 무관하게 휴장한다"""
        assert is_trading_day(day) is False, f"{day} 근로자의 날이 영업일로 판정됐다"

    @pytest.mark.parametrize(
        "day",
        [date(2024, 12, 31), date(2025, 12, 31), date(2026, 12, 31)],
    )
    def test_year_end_is_closed(self, day):
        """연말 휴장일(그 해 마지막 영업일)"""
        assert is_trading_day(day) is False, f"{day} 연말 휴장일이 영업일로 판정됐다"

    def test_labor_day_before_2026_is_krx_only(self):
        """2026년 전까지 근로자의 날은 법정공휴일이 아니었다"""
        for year in (2024, 2025):
            day = date(year, 5, 1)
            assert day not in PUBLIC_HOLIDAYS, f"{day}가 법정공휴일로 분류됐다"
            assert day in KRX_ONLY_CLOSURES, f"{day}가 KRX 휴장일에 없다"

    def test_labor_day_from_2026_is_a_public_holiday(self):
        """
        2026년 5월 1일부터 노동절이 법정공휴일로 편입됐다.
        휴장 여부는 같지만 분류가 틀리면 두 집합의 의미가 깨진다.
        """
        day = date(2026, 5, 1)
        assert day in PUBLIC_HOLIDAYS, f"{day}가 법정공휴일로 분류되지 않았다"
        assert day not in KRX_ONLY_CLOSURES, f"{day}가 KRX 전용 휴장일에 남아 있다"

    def test_year_end_is_not_a_public_holiday(self):
        """
        연말 휴장을 법정공휴일로 분류하면 '마지막 영업일' 계산이 하루 앞당겨져
        실제 영업일(2024-12-30)을 휴장으로 잘못 판정한다.
        """
        assert date(2024, 12, 31) not in PUBLIC_HOLIDAYS
        assert date(2024, 12, 31) in KRX_ONLY_CLOSURES
        assert is_trading_day(date(2024, 12, 30)) is True


class TestElectionAndRestoredHolidays:
    def test_local_election_day_2026_is_closed(self):
        """2026-06-03 제9회 전국동시지방선거일"""
        assert is_trading_day(date(2026, 6, 3)) is False

    def test_constitution_day_2026_is_closed(self):
        """2026-07-17 제헌절 (공휴일 재지정)"""
        assert is_trading_day(date(2026, 7, 17)) is False

    def test_general_election_day_2024_is_closed(self):
        assert is_trading_day(date(2024, 4, 10)) is False


class TestOrdinaryDays:
    """휴장일을 과잉으로 잡지 않는지 (반대 방향 회귀 방지)"""

    @pytest.mark.parametrize(
        "day",
        [
            date(2026, 5, 4),  # 근로자의 날 다음 영업일(월)
            date(2026, 7, 16),  # 제헌절 전날(목)
            date(2026, 6, 2),  # 지방선거 전날(화)
            date(2025, 12, 30),  # 연말 휴장 전날(화)
            date(2026, 3, 3),  # 평범한 화요일
        ],
    )
    def test_regular_weekday_is_trading_day(self, day):
        assert is_trading_day(day) is True, f"{day}가 휴장으로 잘못 판정됐다"

    def test_weekend_is_not_trading_day(self):
        assert is_trading_day(date(2026, 5, 2)) is False  # 토
        assert is_trading_day(date(2026, 5, 3)) is False  # 일


class TestHolidayData:
    def test_holidays_is_union_of_both_sources(self):
        assert HOLIDAYS == PUBLIC_HOLIDAYS | KRX_ONLY_CLOSURES

    def test_covered_years_are_contiguous(self):
        years = sorted(COVERED_YEARS)
        assert years == list(range(years[0], years[-1] + 1))

    def test_every_covered_year_has_labor_day_and_year_end(self):
        for year in COVERED_YEARS:
            assert date(year, 5, 1) in HOLIDAYS, f"{year} 근로자의 날 누락"
            december = {
                d for d in KRX_ONLY_CLOSURES if d.year == year and d.month == 12
            }
            assert december, f"{year} 연말 휴장일 누락"

    def test_is_holiday_matches_holidays_set(self):
        assert is_holiday(date(2026, 1, 1)) is True
        assert is_holiday(date(2026, 5, 1)) is True
        assert is_holiday(date(2026, 3, 3)) is False

    def test_has_holiday_data_reports_coverage(self):
        assert has_holiday_data(max(COVERED_YEARS)) is True
        assert has_holiday_data(max(COVERED_YEARS) + 1) is False


class Test2027Calendar:
    @pytest.mark.parametrize(
        "month,day",
        [
            (1, 1),
            (2, 6),
            (2, 7),
            (2, 8),
            (2, 9),
            (3, 1),
            (5, 1),
            (5, 3),
            (5, 5),
            (5, 13),
            (6, 6),
            (7, 17),
            (7, 19),
            (8, 15),
            (8, 16),
            (9, 14),
            (9, 15),
            (9, 16),
            (10, 3),
            (10, 4),
            (10, 9),
            (10, 11),
            (12, 25),
            (12, 27),
            (12, 31),
        ],
    )
    def test_public_and_year_end_closures(self, month, day):
        d = date(2027, month, day)
        assert is_holiday(d)
        assert not is_trading_day(d)
        assert (d in KRX_ONLY_CLOSURES) == (month == 12 and day == 31)

    @pytest.mark.parametrize(
        "month,day",
        [
            (1, 4),
            (1, 5),
            (2, 5),
            (2, 10),
            (5, 4),
            (5, 14),
            (7, 16),
            (7, 20),
            (9, 13),
            (9, 17),
            (12, 28),
            (12, 30),
        ],
    )
    def test_adjacent_regular_days(self, month, day):
        assert is_trading_day(date(2027, month, day))

    @pytest.mark.parametrize(
        "local_time,expected,message",
        [
            ("2026-12-31T10:00", "CLOSED", "공휴일"),
            ("2027-01-01T09:00", "CLOSED", "공휴일"),
            ("2027-01-01T16:00", "CLOSED", "공휴일"),
            ("2027-01-04T08:30", "CLOSED", "정규장 10:00"),
            ("2027-01-04T09:00", "CLOSED", "정규장 10:00"),
            ("2027-01-04T09:29", "CLOSED", "정규장 10:00"),
            ("2027-01-04T09:30", "PRE_MARKET", "09:30~10:00"),
            ("2027-01-04T09:59", "PRE_MARKET", "09:30~10:00"),
            ("2027-01-04T10:00", "REGULAR", "10:00~15:30"),
            ("2027-01-04T15:29", "REGULAR", "10:00~15:30"),
            ("2027-01-04T15:30", "CLOSED", "장 마감"),
            ("2027-01-04T15:39", "CLOSED", "장 마감"),
            ("2027-01-04T15:40", "AFTER_HOURS", "15:40~18:00"),
            ("2027-01-04T18:00", "CLOSED", "장 마감"),
            ("2027-01-05T08:30", "PRE_MARKET", "08:30~09:00"),
            ("2027-01-05T09:00", "REGULAR", "09:00~15:30"),
        ],
    )
    def test_session_boundaries(self, monkeypatch, local_time, expected, message):
        from datetime import datetime
        import market_calendar as m

        local = m.KST.localize(datetime.fromisoformat(local_time))
        monkeypatch.setattr(m, "now_kst", lambda: local)
        assert m.get_market_status() == expected
        assert m.is_market_open() == (expected == m.MarketStatus.REGULAR)
        assert m.is_trading_available() == (expected in m.TRADING_STATUSES)
        assert m.is_market_closed() == (expected == m.MarketStatus.CLOSED)
        assert message in m.get_market_status_message()

    def test_2027_coverage(self):
        assert has_holiday_data(2027)
        assert not has_holiday_data(2028)
