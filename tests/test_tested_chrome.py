import pytest

from lineups_agent import tested_chrome
from lineups_agent.tested_chrome import TESTED_CHROME_MAJOR, major, untested


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("158.0.8127.108", 158),
        ("159", 159),
        ("", None),
        ("HeadlessChrome/158.0.1", None),
        ("١٥٨.0", None),  # Arabic-Indic digits: isdigit, never a version
    ],
)
def test_the_major_is_the_leading_ascii_number(version, expected):
    assert major(version) == expected


def test_the_pinned_chrome_is_tested_and_any_other_is_not(monkeypatch):
    monkeypatch.setattr(tested_chrome, "TESTED_CHROME_MAJOR", 158)
    assert untested("158.0.8127.108") is None
    problem = untested("159.0.1.2")
    assert problem is not None
    for words in ("Chrome 159.0.1.2", "last passed on Chrome 158", tested_chrome.RERUN):
        assert words in problem
    assert untested("not a version") is not None


def test_the_pin_is_a_chrome_major_version():
    assert isinstance(TESTED_CHROME_MAJOR, int) and TESTED_CHROME_MAJOR >= 158
