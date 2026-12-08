import pytest

from minicalc.core import DEFAULT_ROUNDING, clamp, count_words, is_leap_year, mean


def test_clamp_inside_and_edges():
    assert clamp(5, 0, 10) == 5
    assert clamp(0, 0, 10) == 0
    assert clamp(10, 0, 10) == 10


def test_clamp_outside():
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10


def test_clamp_equal_bounds_allowed():
    assert clamp(3, 2, 2) == 2


def test_clamp_bad_range():
    with pytest.raises(ValueError):
        clamp(1, 5, 0)


def test_mean():
    assert mean([1, 2, 3, 6]) == 3
    assert mean([2]) == 2
    with pytest.raises(ValueError):
        mean([])


@pytest.mark.parametrize("year,leap", [(2024, True), (2023, False), (1900, False), (2000, True)])
def test_leap(year, leap):
    assert is_leap_year(year) is leap


def test_count_words():
    assert count_words("a bb ccc") == 3
    assert count_words("a bb ccc", min_len=2) == 2
    assert count_words("a bb ccc", min_len=3) == 1
    assert count_words("") == 0


def test_default_rounding():
    assert DEFAULT_ROUNDING == "half_even"
