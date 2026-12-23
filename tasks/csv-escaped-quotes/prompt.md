A partner's product export is being imported wrongly: any product name that contains double
quotes loses them. For example the record

    42,"The ""Deluxe"" edition",19.99

comes out with the name `The Deluxe edition` instead of `The "Deluxe" edition`. Some of their
other files have names that start or end with a quoted word, or fields that are nothing but a
quote, and those break in other ways.

Our reader is the `csvlite` package in this repository; the format it should accept is described
in README.md. Please fix the reader so quoted fields with escaped quotes are parsed correctly in
every position, without breaking the cases that work today. Don't change the tests.
