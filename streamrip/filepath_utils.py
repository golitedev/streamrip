from string import printable

from pathvalidate import sanitize_filename, sanitize_filepath  # type: ignore

ALLOWED_CHARS = set(printable)
FILENAME_MAX_BYTES = 255


# TODO: remove this when new pathvalidate release arrives with https://github.com/thombashi/pathvalidate/pull/48
def truncate_str(text: str, max_bytes: int = FILENAME_MAX_BYTES) -> str:
    return text.encode()[:max_bytes].decode(errors="ignore")


def clean_filename(fn: str, restrict: bool = False) -> str:
    path = truncate_str(str(sanitize_filename(fn)))
    if restrict:
        path = "".join(c for c in path if c in ALLOWED_CHARS)

    return path


def disambiguated_name(stem: str, item_id: str, extension: str = "") -> str:
    suffix = f" [{truncate_str(clean_filename(item_id), 80)}]{extension}"
    return truncate_str(stem, FILENAME_MAX_BYTES - len(suffix.encode())) + suffix


def clean_filepath(fn: str, restrict: bool = False) -> str:
    path = str(sanitize_filepath(fn))
    if restrict:
        path = "".join(c for c in path if c in ALLOWED_CHARS)

    return path
