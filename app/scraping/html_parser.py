"""Site-independent HTML helpers for adapters consuming FetchResult.content."""

from bs4 import BeautifulSoup, Tag


def normalize_whitespace(value: str) -> str:
    """Trim and collapse whitespace, including nonbreaking spaces."""
    return " ".join(value.split())


def element_text(element: Tag | None) -> str | None:
    """Distinguish a missing element (None) from an empty element ("")."""
    if element is None:
        return None
    return normalize_whitespace(element.get_text(separator=" "))


def element_attribute(element: Tag | None, name: str) -> str | None:
    """Return None for a missing attribute and join multi-valued attributes."""
    if element is None:
        return None
    value = element.get(name)
    if isinstance(value, list):
        return " ".join(value)
    return value


class HTMLParser:
    """Parse one HTML string using BeautifulSoup's tolerant html.parser backend.

    Empty input is an error. Malformed markup is interpreted as recovered by
    the backend. Invalid CSS selectors propagate their selector syntax errors.
    """

    def __init__(self, content: str) -> None:
        if not isinstance(content, str):
            raise TypeError("HTML content must be a string")
        if not content.strip():
            raise ValueError("HTML content cannot be empty")
        self._soup = BeautifulSoup(content, "html.parser")

    def select_one(self, selector: str) -> Tag | None:
        """Return the first CSS match, or None if no element matches."""
        return self._soup.select_one(selector)

    def select(self, selector: str) -> list[Tag]:
        """Return all CSS matches in document order, or an empty list."""
        return list(self._soup.select(selector))

    def text(self, selector: str) -> str | None:
        """Return normalized text from the first match, or None if absent."""
        return element_text(self.select_one(selector))

    def attribute(self, selector: str, name: str) -> str | None:
        """Read an attribute from the first match without resolving URLs."""
        return element_attribute(self.select_one(selector), name)

    def table_rows(self, selector: str) -> list[list[str]] | None:
        """Read the first matching table in source order, including headers.

        A missing table returns None and a table without rows returns [].
        Preserve empty cells, empty rows, repeated rows and uneven row lengths.
        Each physical th or td contributes one string, without expanding spans
        or inferring numeric types. Nested tables contribute cell text only.
        Raise ValueError if recovered cells cannot be assigned unambiguously.
        """
        table = self.select_one(selector)
        if table is None:
            return None
        if table.name != "table":
            raise ValueError("Table selector must match a table element")

        for cell in table.find_all(["th", "td"]):
            if cell.find_parent("table") is table and cell.parent.name != "tr":
                raise ValueError("Malformed table cell outside a direct row")

        rows: list[list[str]] = []
        for row in table.find_all("tr"):
            if row.find_parent("table") is not table:
                continue
            cells = row.find_all(["th", "td"], recursive=False)
            rows.append([normalize_whitespace(cell.get_text(separator=" ")) for cell in cells])
        return rows
