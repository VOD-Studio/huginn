import pytest

from huginn.spec import SpecError, parse_range

NOW = 1_000_000


def p(arg):
    return parse_range(arg, default_count=200, max_count=2000, now=NOW)


def test_default():
    r = p("")
    assert (r.count, r.since) == (200, None)


def test_count_is_capped():
    assert p("300").count == 300
    assert p("99999").count == 2000


@pytest.mark.parametrize("arg,seconds", [("30m", 1800), ("6h", 21600), ("2d", 172800), (" 6H ", 21600)])
def test_durations(arg, seconds):
    r = p(arg)
    assert r.since == NOW - seconds
    assert r.count == 2000


@pytest.mark.parametrize("arg", ["0", "abc", "6w", "-3", "0h"])
def test_rejects(arg):
    with pytest.raises(SpecError):
        p(arg)
