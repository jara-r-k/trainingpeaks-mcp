"""Shared URL-path normalisation for HTTP safety decisions."""

from urllib.parse import unquote

import httpx


def normalise_path(endpoint: str) -> str | None:
    """Return a lowercase safety path, or None when it cannot be resolved safely.

    Start with httpx's wire spelling: it removes literal dot segments before a
    server can decode escapes. Then decode up to five times and drop single dots, path
    parameters and repeated slashes too. A ".." that only appears after decoding is
    never resolved: servers disagree on what it removes, so the path is unsafe.
    Query/fragment text is
    excluded before decoding, so encoded delimiters inside the path remain part of
    the path being checked.
    """
    path = endpoint.split("#", 1)[0].split("?", 1)[0]
    try:
        # Build only; the dummy authority ensures absolute-URL path handling.
        path = httpx.URL(scheme="https", host="path.invalid", path=path).raw_path.decode("ascii")
    except httpx.InvalidURL:
        return None
    for _ in range(5):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    if unquote(path) != path:
        return None

    # A server may read a backslash as "/", ignore ";params" and collapse repeated slashes, so
    # compare the plainest spelling. Guarded paths must already be spelled this way.
    parts = [""]
    for part in path.replace("\\", "/").split("/"):
        part = part.split(";", 1)[0]
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if path.endswith("/"):
        parts.append("")
    return "/".join(parts).lower()
