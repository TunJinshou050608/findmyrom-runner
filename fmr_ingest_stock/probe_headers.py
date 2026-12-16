"""Validate the response to an identity-encoded bytes=0-63 probe."""
import re
import httpx


class UncertainProbe(ValueError):
    """The response cannot establish whether a package is usable."""


def probe_size(status: int, headers: httpx.Headers) -> int:
    if headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
        raise UncertainProbe("encoded_probe")
    length = headers.get("content-length")
    if length is not None:
        length = length.strip()
        if not re.fullmatch(r"[0-9]{1,18}", length):
            raise UncertainProbe("invalid_probe_length")
    if status == 200:
        if "content-range" in headers or length is None:
            raise UncertainProbe("ambiguous_full_response")
        return int(length)
    match = re.fullmatch(r"bytes\s+0-63/([0-9]{1,18})", headers.get("content-range", "").strip(), re.I)
    if status != 206 or not match or int(match[1]) < 64 or (length is not None and int(length) != 64):
        raise UncertainProbe("invalid_probe_range")
    return int(match[1])
