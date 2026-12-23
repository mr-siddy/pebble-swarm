from temperature import fahrenheit


def test_water_freezes_at_32():
    assert fahrenheit(0) == 32


def test_water_boils_at_212():
    assert fahrenheit(100) == 212
