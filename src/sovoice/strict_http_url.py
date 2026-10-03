from __future__ import annotations

from ipaddress import ip_address
from typing import NamedTuple
import unicodedata
from urllib.parse import SplitResult, urlsplit

import idna


MAX_STRICT_HTTP_URL_CHARS = 8192
_ROOT_SEPARATORS = ".。．｡"


class StrictHttpUrl(NamedTuple):
    value: str
    parsed: SplitResult
    identity_host: str
    port: int | None
    has_query_delimiter: bool


def validate_strict_http_url(value: object, name: str) -> str:
    return parse_strict_http_url(value, name).value


def parse_strict_http_url(value: object, name: str) -> StrictHttpUrl:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > MAX_STRICT_HTTP_URL_CHARS:
        raise ValueError(f"{name} is too long")
    if any(
        character.isspace()
        or unicodedata.category(character) in {"Cc", "Cf", "Cs"}
        for character in value
    ):
        raise ValueError(f"{name} must not contain whitespace or control characters")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{name} must contain a valid HTTP(S) authority") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not hostname:
        raise ValueError(f"{name} must be an HTTP(S) URL with a hostname")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} must not contain embedded credentials")
    if parsed.netloc.endswith(":") or port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{name} must contain a valid port")
    raw_host = hostname.lower()
    if raw_host[-1] in _ROOT_SEPARATORS:
        raw_host = raw_host[:-1]
        if not raw_host or raw_host[-1] in _ROOT_SEPARATORS:
            raise ValueError(f"{name} must contain a valid hostname")
    if not raw_host:
        raise ValueError(f"{name} must contain a valid hostname")
    try:
        address = ip_address(raw_host)
    except ValueError:
        if _is_ambiguous_ipv4_host(raw_host):
            raise ValueError(f"{name} host must use canonical IP syntax")
        try:
            identity_host = idna.encode(
                raw_host, uts46=True, std3_rules=True
            ).decode("ascii")
        except idna.IDNAError as exc:
            raise ValueError(f"{name} host must be valid IDNA2008") from exc
        try:
            normalized_address = ip_address(identity_host)
        except ValueError:
            normalized_address = None
        if normalized_address is not None or _is_ambiguous_ipv4_host(identity_host):
            raise ValueError(f"{name} host must use canonical IP syntax")
    else:
        identity_host = address.compressed
        if address.version == 6:
            mapped_address = address.ipv4_mapped
            if mapped_address is not None:
                identity_host = mapped_address.compressed
            else:
                identity_host = f"[{identity_host}]"
    has_query_delimiter = "?" in value.partition("#")[0]
    return StrictHttpUrl(value, parsed, identity_host, port, has_query_delimiter)


def _is_ambiguous_ipv4_host(host: str) -> bool:
    return all(_is_numeric_ipv4_label(label) for label in host.split("."))


def _is_numeric_ipv4_label(label: str) -> bool:
    if label.startswith("0x"):
        digits = label[2:]
        return bool(digits) and all(
            character in "0123456789abcdef" for character in digits
        )
    return bool(label) and all(character in "0123456789" for character in label)
