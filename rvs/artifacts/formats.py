"""The public format vocabulary and shared set-valued option parser."""

from ..config import FORMAT_VALUES, OPTIONAL_PACKAGE_FORMATS, PACKAGE_FORMAT_VALUES


FORMATS: tuple[str, ...] = FORMAT_VALUES
# Formats with packages and Ravenstash-provided mirrors; OCI has neither.
PACKAGE_FORMATS: tuple[str, ...] = PACKAGE_FORMAT_VALUES
# Formats that not every server and account has. A summary names one only when the
# account uses it.
OPTIONAL_FORMATS: frozenset[str] = frozenset(OPTIONAL_PACKAGE_FORMATS)

# For the help of an option, such as "pypi | npm".
FORMAT_CHOICES = " | ".join(FORMATS)
PACKAGE_FORMAT_CHOICES = " | ".join(PACKAGE_FORMATS)


def joined(names: tuple[str, ...], conjunction: str = "and") -> str:
    """Return the names as a sentence has them: `a`, `a and b`, `a, b, and c`."""
    if len(names) < 3:
        return f" {conjunction} ".join(names)
    return f"{', '.join(names[:-1])}, {conjunction} {names[-1]}"


def flatten_formats(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        for item in value.split(","):
            item = item.strip()
            if item not in FORMATS:
                raise ValueError(f"Unknown or empty format '{item}'. Choose {', '.join(FORMATS)}.")
            if item not in result:
                result.append(item)
    return result
