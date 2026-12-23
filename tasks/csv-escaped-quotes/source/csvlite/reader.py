"""A small CSV reader; see README.md for the accepted format."""
from __future__ import annotations


class CsvError(ValueError):
    pass


def parse_line(line: str, delimiter: str = ",") -> list[str]:
    if len(delimiter) != 1 or delimiter == '"':
        raise CsvError("delimiter must be a single character other than '\"'")
    fields: list[str] = []
    field: list[str] = []
    in_quotes = False
    for ch in line:
        if ch == '"' and (in_quotes or not field):
            # Opening or closing quote of a quoted field.
            in_quotes = not in_quotes
        elif ch == delimiter and not in_quotes:
            fields.append("".join(field))
            field = []
        else:
            field.append(ch)
    if in_quotes:
        raise CsvError(f"unterminated quoted field in line: {line!r}")
    fields.append("".join(field))
    return fields


def read_records(text: str, delimiter: str = ",") -> list[list[str]]:
    return [parse_line(line, delimiter) for line in text.splitlines() if line.strip()]


def read_dicts(text: str, delimiter: str = ",") -> list[dict[str, str]]:
    records = read_records(text, delimiter)
    if not records:
        return []
    header, rows = records[0], records[1:]
    out = []
    for n, row in enumerate(rows, start=2):
        if len(row) != len(header):
            raise CsvError(f"record {n} has {len(row)} fields, expected {len(header)}")
        out.append(dict(zip(header, row)))
    return out
