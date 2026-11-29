import pytest

from ctc.answers import ALL, parse_answers, unanswered


@pytest.mark.parametrize(
    ("body", "total", "pending", "expected"),
    [
        ("yes", 1, {}, {1: "yes"}),
        ("3.11 is fine", 1, {}, {1: "3.11 is fine"}),
        ("1. port 80", 1, {}, {1: "port 80"}),
        ("do this:\n1. a\n2. b", 1, {}, {1: "do this:\n1. a\n2. b"}),
        ("1. a\n2. b", 1, {}, {1: "1. a\n2. b"}),
        ("1. 8080\n2) keep it", 2, {}, {1: "8080", 2: "keep it"}),
        ("2: no", 2, {}, {2: "no"}),
        ("1. Python\n3.11 is fine\n2. no", 2, {}, {1: "Python\n3.11 is fine", 2: "no"}),
        ("keep it", 2, {1: "80"}, {2: "keep it"}),
        ("All: whatever you think", 3, {}, {ALL: "whatever you think"}),
    ],
)
def test_parse_answers(body, total, pending, expected):
    assert parse_answers(body, total, pending) == expected


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ("  ", "empty"),
        ("all:", "empty"),
        ("yes", "Number your answers"),
        ("3. yes", "no question 3"),
        ("1. a\n1. b", "twice"),
        ("1.\n2. b", "empty"),
    ],
)
def test_parse_answers_errors(body, fragment):
    assert fragment in parse_answers(body, 2, {})


def test_unanswered():
    assert unanswered(3, {2: "x"}) == [1, 3]
    assert unanswered(3, {ALL: "x"}) == []
