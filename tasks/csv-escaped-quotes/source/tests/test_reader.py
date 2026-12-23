import pytest

from csvlite import CsvError, parse_line, read_dicts


def test_plain_fields():
    assert parse_line("a,b,c") == ["a", "b", "c"]
    assert parse_line("a,,c") == ["a", "", "c"]


def test_quoted_delimiter():
    assert parse_line('1,"Smith, John",NY') == ["1", "Smith, John", "NY"]


def test_other_delimiter():
    assert parse_line("x;y;z", delimiter=";") == ["x", "y", "z"]


def test_escaped_quotes_in_quoted_field():
    line = '42,"The ""Deluxe"" edition",19.99'
    assert parse_line(line) == ["42", 'The "Deluxe" edition', "19.99"]


def test_unterminated_quote():
    with pytest.raises(CsvError):
        parse_line('1,"oops')


def test_read_dicts():
    text = "id,name\n1,Ann\n2,\"Bob, Jr.\"\n"
    assert read_dicts(text) == [{"id": "1", "name": "Ann"}, {"id": "2", "name": "Bob, Jr."}]
