import pytest

from csvlite import CsvError, parse_line, read_dicts, read_records


@pytest.mark.parametrize("line,expected", [
    ('42,"The ""Deluxe"" edition",19.99', ["42", 'The "Deluxe" edition', "19.99"]),
    ('"""Deluxe"" edition",x', ['"Deluxe" edition', "x"]),
    ('7,"Say ""hi"""', ["7", 'Say "hi"']),
    ('""""', ['"']),
    ('a,"""""",b', ["a", '""', "b"]),
    ('"a"",""b",c', ['a","b', "c"]),
    ('"He said ""yes, please""",ok', ['He said "yes, please"', "ok"]),
])
def test_escaped_quotes_in_every_position(line, expected):
    assert parse_line(line) == expected


@pytest.mark.parametrize("line,expected", [
    ('a,"",b', ["a", "", "b"]),
    ('""', [""]),
    ('"",""', ["", ""]),
    ("a,b,", ["a", "b", ""]),
    (",", ["", ""]),
    ("", [""]),
    ('5" screen,12', ['5" screen', "12"]),
    (' "a" ,b', [' "a" ', "b"]),
    ('"x,y",z', ["x,y", "z"]),
])
def test_existing_behaviour_is_kept(line, expected):
    assert parse_line(line) == expected


def test_escaped_quotes_with_other_delimiter():
    assert parse_line('1;"a ""b"";c";"";d', delimiter=";") == ["1", 'a "b";c', "", "d"]
    assert parse_line('"x""\ty"\tz', delimiter="\t") == ['x"\ty', "z"]


@pytest.mark.parametrize("line", ['"abc', '1,"x""', '"""'])
def test_unterminated_quotes_are_errors(line):
    with pytest.raises(CsvError):
        parse_line(line)


def test_records_and_dicts_with_escaped_quotes():
    text = 'sku,name,price\nA1,"12"" pizza ""Margherita""",9.50\nB2,"",0\n'
    assert read_records(text)[1] == ["A1", '12" pizza "Margherita"', "9.50"]
    assert read_dicts(text) == [
        {"sku": "A1", "name": '12" pizza "Margherita"', "price": "9.50"},
        {"sku": "B2", "name": "", "price": "0"},
    ]
