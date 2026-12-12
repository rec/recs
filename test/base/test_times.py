import pytest

from recs.base.times import to_str


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        (0, '0.000'),
        (59.125, '59.125'),
        (59.9999, '1:00.000'),
        (3599.9999, '1:00:00.000'),
        (7523.5, '2:05:23.500'),
    ],
)
def test_duration_carries_rounded_seconds(value: float, expected: str) -> None:
    assert to_str(value) == expected
