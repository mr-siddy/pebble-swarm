# csvlite

A tiny dependency-free reader for the CSV exports our partners upload.

Format (RFC 4180 style, one record per line):

- fields are separated by a delimiter (default `,`);
- a field may be enclosed in double quotes; inside a quoted field the delimiter is literal and a
  double quote is written as two double quotes (`""`);
- whitespace is significant; unquoted fields are taken verbatim;
- a quote that appears inside an unquoted field is a literal character.

`parse_line(line, delimiter=",")` returns the list of fields of one record;
`read_records(text, delimiter=",")` parses every non-empty line, and `read_dicts` maps records
to dicts using the first record as the header.

Run the tests with `python -m pytest tests`.
