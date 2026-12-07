"""A tiny module used to test the grader. Small, but has branches worth testing."""
from __future__ import annotations


def clamp(x: float, lo: float, hi: float) -> float:
    """Limit x to the range [lo, hi]."""
    if lo > hi:
        raise ValueError("lo must be <= hi")
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x


def mean(values: list[float]) -> float:
    if not values:
        raise ValueError("mean of empty list")
    return sum(values) / len(values)


def is_leap_year(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def count_words(text: str, min_len: int = 1) -> int:
    n = 0
    for word in text.split():
        if len(word) >= min_len:
            n += 1
    return n
