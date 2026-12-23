Customers are reporting that the order history in the admin UI sometimes ends with an empty page.
For example, a customer with exactly 20 orders (10 per page) sees "Page 2 of 3", the "Next" button
on page 2 is enabled, and clicking it shows an empty page 3. Accounts whose order count is not a
multiple of the page size look fine.

The pagination helpers live in the `pager` package of this repository. Please find and fix the
problem so that page counts, the next/previous flags and the pager bar links are right for every
collection size. Keep the public API the same, and don't change the tests.
