import pytest

from temperature import fahrenheit


@pytest.mark.parametrize("celsius, expected", [(0, 32), (100, 212), (-40, -40), (37, 98.6), (20, 68), (-273.15, -459.67)])
def test_fahrenheit(celsius, expected):
    assert fahrenheit(celsius) == pytest.approx(expected)
