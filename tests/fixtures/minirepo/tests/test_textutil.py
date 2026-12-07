import pytest

from minicalc.textutil import chunk, first_repeated, is_palindrome, truncate


def test_truncate():
    assert truncate("hello", 10) == "hello"
    assert truncate("hello", 5) == "hello"
    assert truncate("hello world", 8) == "hello..."
    assert truncate("abcdef", 3) == "..."
    with pytest.raises(ValueError):
        truncate("abc", 2)


def test_palindrome():
    assert is_palindrome("A man, a plan, a canal: Panama")
    assert is_palindrome("")
    assert not is_palindrome("abc")


def test_chunk():
    assert chunk([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    assert chunk([1, 2], 1) == [[1], [2]]
    assert chunk([], 3) == []
    with pytest.raises(ValueError):
        chunk([1], 0)


def test_first_repeated():
    assert first_repeated([1, 2, 3, 2, 1]) == 2
    assert first_repeated([1, 2, 3]) is None
    assert first_repeated([]) is None
