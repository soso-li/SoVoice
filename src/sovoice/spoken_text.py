from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sqlite3
from typing import Any
import unicodedata

from .sqlite_connection import connect_sqlite
from .text_validation import required_text as _required_text


NORMALIZER_VERSION = "spoken-text-v1"
LANGUAGE_DETECTOR_VERSION = "language-rules-v1"
LANGUAGE_MODES = ("auto", "zh", "en", "mixed")
VERIFIED_LANGUAGES = {"zh", "en", "mixed"}

_ZH_DIGITS = "零一二三四五六七八九"
_EN_SMALL = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)
_EN_TENS = (
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
)
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_COMMON_ABBREVIATIONS = re.compile(
    r"(?<![A-Za-z])(?:AI|API|ASR|CPU|GPU|HTTP|HTTPS|LLM|TTS|URL)(?![A-Za-z])"
)


class UnverifiedLanguageError(ValueError):
    pass


class SpokenTextStore:
    def __init__(self, workspace: Path) -> None:
        self.database_path = Path(workspace).resolve() / "media.sqlite3"
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS pronunciation_dictionary_revisions(
                    owner_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    entries_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(owner_id, revision)
                )
                """
            )

    def dictionary(self, owner_id: str, revision: str | None = None) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        if revision is not None and (
            not isinstance(revision, str) or not revision.isdigit()
        ):
            raise ValueError("dictionary revision must be a non-negative integer")
        if revision == "0":
            return {"revision": "0", "entries": []}
        with self._connect() as connection:
            if revision is None:
                row = connection.execute(
                    """
                    SELECT revision, entries_json
                    FROM pronunciation_dictionary_revisions
                    WHERE owner_id = ?
                    ORDER BY revision DESC
                    LIMIT 1
                    """,
                    (owner_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT revision, entries_json
                    FROM pronunciation_dictionary_revisions
                    WHERE owner_id = ? AND revision = ?
                    """,
                    (owner_id, int(revision)),
                ).fetchone()
        if row is None:
            if revision is not None:
                raise FileNotFoundError(
                    f"pronunciation dictionary revision not found: {revision}"
                )
            return {"revision": "0", "entries": []}
        return {
            "revision": str(row["revision"]),
            "entries": json.loads(str(row["entries_json"])),
        }

    def replace_dictionary(self, owner_id: str, entries: object) -> dict[str, Any]:
        owner_id = _required_text(owner_id, "owner_id")
        normalized = _validate_entries(entries)
        now = datetime.now(UTC).isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT MAX(revision) AS revision
                FROM pronunciation_dictionary_revisions
                WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()
            revision = int(row["revision"] or 0) + 1
            connection.execute(
                """
                INSERT INTO pronunciation_dictionary_revisions(
                    owner_id, revision, entries_json, updated_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (owner_id, revision, json.dumps(normalized, ensure_ascii=False), now),
            )
        return {"revision": str(revision), "entries": normalized}

    def prepare(
        self,
        owner_id: str,
        text: str,
        language_mode: str = "auto",
        *,
        spoken_text: str | None = None,
        dictionary_revision: str | None = None,
    ) -> dict[str, Any]:
        original_text = _required_text(text, "text", preserve=True)
        if language_mode not in LANGUAGE_MODES:
            raise ValueError("language_mode must be auto, zh, en, or mixed")
        detected_language = detect_language(
            spoken_text if spoken_text is not None else original_text
        )
        effective_language = (
            detected_language if language_mode == "auto" else language_mode
        )
        language_verified = (
            detected_language != "unverified"
            and effective_language in VERIFIED_LANGUAGES
        )
        dictionary = self.dictionary(owner_id, dictionary_revision)
        warnings: list[dict[str, str]] = []
        handled_spans: list[tuple[int, int]] = []
        if spoken_text is None:
            if language_verified:
                handled_spans = [
                    (start, end)
                    for start, end, _ in _dictionary_matches(
                        original_text, dictionary["entries"], effective_language
                    )
                ]
            final_spoken_text = normalize_spoken_text(
                original_text,
                dictionary["entries"],
                effective_language,
                language_verified=language_verified,
            )
        else:
            final_spoken_text = _required_text(
                spoken_text, "spoken_text", preserve=True
            )
        if not language_verified:
            warnings.append(
                {
                    "code": "unverified_language",
                    "message": "该朗读语言未经验证，不提供规范化、准确度或音色质量承诺。",
                }
            )
        warnings.extend(_written_form_warnings(original_text, handled_spans))
        warned_tokens: set[str] = set()
        for index, token in enumerate(original_text):
            if (
                token not in "€£@"
                or token in warned_tokens
                or _span_is_handled(index, index + 1, handled_spans)
            ):
                continue
            warned_tokens.add(token)
            warnings.append(
                {
                    "code": "unrecognized_written_form",
                    "message": f"无法安全展开：{token}",
                    "text": token,
                }
            )
        return {
            "original_text": original_text,
            "spoken_text": final_spoken_text,
            "language_mode": language_mode,
            "detected_language": detected_language,
            "effective_language": effective_language,
            "language_verified": language_verified,
            "language_detector_version": LANGUAGE_DETECTOR_VERSION,
            "normalizer_version": NORMALIZER_VERSION,
            "dictionary_revision": dictionary["revision"],
            "normalization_warnings": warnings,
        }

    def prepare_external(
        self,
        owner_id: str,
        text: str,
        language_mode: str = "auto",
        *,
        spoken_text: str | None = None,
        dictionary_revision: str | None = None,
        allow_unverified_language: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(allow_unverified_language, bool):
            raise ValueError("allow_unverified_language must be a boolean")
        prepared = self.prepare(
            owner_id,
            text,
            language_mode,
            spoken_text=spoken_text,
            dictionary_revision=dictionary_revision,
        )
        if not prepared["language_verified"] and not allow_unverified_language:
            raise UnverifiedLanguageError(
                "unverified language trials require allow_unverified_language=true"
            )
        prepared["allow_unverified_language"] = allow_unverified_language
        return prepared

    def _connect(self) -> sqlite3.Connection:
        connection = connect_sqlite(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection


def detect_language(value: str) -> str:
    has_zh = any("\u4e00" <= character <= "\u9fff" for character in value)
    has_en = any(character.isascii() and character.isalpha() for character in value)
    has_other_script = any(
        character.isalpha()
        and not character.isascii()
        and not ("\u4e00" <= character <= "\u9fff")
        for character in value
    )
    if has_other_script:
        return "unverified"
    if has_zh and has_en:
        return "mixed"
    if has_zh:
        return "zh"
    return "en" if has_en else "undetermined"


def normalize_spoken_text(
    value: str,
    entries: list[dict[str, Any]],
    language: str,
    *,
    language_verified: bool,
) -> str:
    text = unicodedata.normalize("NFC", value)
    protected: dict[str, str] = {}
    next_protected_codepoint = 0xF0000

    def protect(replacement: str) -> str:
        nonlocal next_protected_codepoint
        while True:
            token = chr(next_protected_codepoint)
            next_protected_codepoint += 1
            if token not in text and token not in replacement:
                protected[token] = replacement
                return token

    if language_verified:
        matches = sorted(
            _dictionary_matches(text, entries, language), key=lambda item: item[0]
        )
        if matches:
            parts: list[str] = []
            cursor = 0
            for start, end, spoken in matches:
                parts.extend((text[cursor:start], protect(spoken)))
                cursor = end
            parts.append(text[cursor:])
            text = "".join(parts)
        formatter = {
            "zh": _normalize_zh,
            "en": _normalize_en,
            "mixed": _normalize_mixed,
        }[language]
        text = formatter(text, protect)

    text = " ".join(text.split())
    for token, replacement in protected.items():
        text = text.replace(token, replacement)
    return text


def _prioritized_dictionary_entries(
    entries: list[dict[str, Any]], language: str
) -> list[dict[str, Any]]:
    scoped = [entry for entry in entries if entry["language"] == language]
    if language == "mixed":
        scoped.extend(
            entry
            for entry in entries
            if (
                entry["language"] == "zh"
                and any("\u4e00" <= item <= "\u9fff" for item in entry["written"])
            )
            or (
                entry["language"] == "en"
                and not any(
                    "\u4e00" <= item <= "\u9fff" for item in entry["written"]
                )
            )
        )
    global_entries = [entry for entry in entries if entry["language"] is None]
    return [
        *sorted(scoped, key=lambda item: len(item["written"]), reverse=True),
        *sorted(global_entries, key=lambda item: len(item["written"]), reverse=True),
    ]


def _dictionary_matches(
    value: str, entries: list[dict[str, Any]], language: str
) -> list[tuple[int, int, str]]:
    matches: list[tuple[int, int, str]] = []
    for entry in _prioritized_dictionary_entries(entries, language):
        start = 0
        written = entry["written"]
        while (index := value.find(written, start)) >= 0:
            end = index + len(written)
            overlaps = any(
                index < match_end and end > match_start
                for match_start, match_end, _ in matches
            )
            if not overlaps:
                matches.append((index, end, entry["spoken"]))
            start = index + 1 if overlaps else end
    return matches


def _span_is_handled(
    start: int, end: int, handled_spans: list[tuple[int, int]]
) -> bool:
    return any(
        handled_start <= start and end <= handled_end
        for handled_start, handled_end in handled_spans
    )


def _normalize_zh(text: str, protect) -> str:
    text = _replace_zh_dates(text, protect)
    text = _replace_iso_dates(text, protect, "zh")
    text = _replace_urls(text, protect, "zh")
    text = _replace_currency(text, protect, "zh")
    text = re.sub(
        r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)%",
        lambda match: protect("百分之" + _zh_number(match.group(1))),
        text,
    )
    text = _COMMON_ABBREVIATIONS.sub(
        lambda match: protect(" ".join(match.group(0))), text
    )
    return re.sub(
        r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)(?![\d.])",
        lambda match: protect(_zh_number(match.group(1))),
        text,
    )


def _normalize_en(text: str, protect) -> str:
    text = _replace_en_dates(text, protect)
    text = _replace_iso_dates(text, protect, "en")
    text = _replace_urls(text, protect, "en")
    text = _replace_currency(text, protect, "en")
    text = re.sub(
        r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)%",
        lambda match: protect(_en_number(match.group(1)) + " percent"),
        text,
    )
    text = _COMMON_ABBREVIATIONS.sub(
        lambda match: protect(" ".join(match.group(0))), text
    )
    return re.sub(
        r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)(?![\d.])",
        lambda match: protect(_en_number(match.group(1))),
        text,
    )


def _normalize_mixed(text: str, protect) -> str:
    text = _replace_zh_dates(text, protect)
    text = _replace_en_dates(text, protect)
    text = _replace_iso_dates(text, protect, "mixed")
    text = _replace_urls(text, protect, "en")
    text = _replace_currency(text, protect, "mixed")

    def percent(match: re.Match[str]) -> str:
        number = match.group(1)
        spoken = (
            "百分之" + _zh_number(number)
            if _has_zh_context(text, match.start(), match.end())
            else _en_number(number) + " percent"
        )
        return protect(spoken)

    text = re.sub(r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)%", percent, text)
    text = _COMMON_ABBREVIATIONS.sub(
        lambda match: protect(" ".join(match.group(0))), text
    )

    def number(match: re.Match[str]) -> str:
        value = match.group(1)
        spoken = (
            _zh_number(value)
            if _has_zh_context(text, match.start(), match.end())
            else _en_number(value)
        )
        return protect(spoken)

    return re.sub(
        r"(?<![\d.])(-?\d[\d,]*(?:\.\d+)?)(?![\d.])",
        number,
        text,
    )


def _has_zh_context(text: str, start: int, end: int) -> bool:
    for index in range(start - 1, -1, -1):
        character = text[index]
        if character.isspace() or character in "，。！？,.!?":
            continue
        return "\u4e00" <= character <= "\u9fff"
    for character in text[end:]:
        if character.isspace() or character in "，。！？,.!?":
            continue
        return "\u4e00" <= character <= "\u9fff"
    return False


def _replace_zh_dates(text: str, protect) -> str:
    def replacement(match: re.Match[str]) -> str:
        year, month, day = (int(match.group(index)) for index in range(1, 4))
        if not _valid_date(year, month, day):
            return protect(match.group(0))
        return protect(
            "".join(_ZH_DIGITS[int(digit)] for digit in str(year))
            + "年"
            + _zh_integer(month)
            + "月"
            + _zh_integer(day)
            + "日"
        )

    return re.sub(r"(?<!\d)(\d{4})年(\d{1,2})月(\d{1,2})日", replacement, text)


def _replace_en_dates(text: str, protect) -> str:
    month_names = "|".join(name.title() for name in _MONTHS)

    def replacement(match: re.Match[str]) -> str:
        month = _MONTHS[match.group(1).lower()]
        day = int(match.group(2))
        year = int(match.group(3))
        if not _valid_date(year, month, day):
            return protect(match.group(0))
        return protect(f"{match.group(1)} {_en_ordinal(day)}, {_en_integer(year)}")

    return re.sub(
        rf"\b({month_names})\s+(\d{{1,2}}),\s*(\d{{4}})\b",
        replacement,
        text,
        flags=re.IGNORECASE,
    )


def _replace_iso_dates(text: str, protect, language: str) -> str:
    def replacement(match: re.Match[str]) -> str:
        year, month, day = (int(match.group(index)) for index in range(1, 4))
        if not _valid_date(year, month, day):
            return protect(match.group(0))
        use_zh = language == "zh" or (
            language == "mixed" and _has_zh_context(text, match.start(), match.end())
        )
        if use_zh:
            return protect(
                "".join(_ZH_DIGITS[int(digit)] for digit in str(year))
                + "年"
                + _zh_integer(month)
                + "月"
                + _zh_integer(day)
                + "日"
            )
        month_name = next(
            name.title() for name, number in _MONTHS.items() if number == month
        )
        return protect(f"{month_name} {_en_ordinal(day)}, {_en_integer(year)}")

    return re.sub(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)", replacement, text)


def _valid_date(year: int, month: int, day: int) -> bool:
    try:
        datetime(year, month, day)
    except ValueError:
        return False
    return True


def _replace_currency(text: str, protect, language: str) -> str:
    def zh_replacement(match: re.Match[str]) -> str:
        fraction = match.group(2)
        return protect(
            match.group(0)
            if not _valid_grouped_number(match.group(1))
            or (fraction and len(fraction) > 2)
            else _zh_currency(match.group(1), fraction)
        )

    def en_replacement(match: re.Match[str]) -> str:
        fraction = match.group(2)
        return protect(
            match.group(0)
            if not _valid_grouped_number(match.group(1))
            or (fraction and len(fraction) > 2)
            else _en_currency(match.group(1), fraction)
        )

    if language in {"zh", "mixed"}:
        text = re.sub(r"[¥￥]\s*(-?[\d,]+)(?:\.(\d+))?(?![\d.])", zh_replacement, text)
    if language in {"en", "mixed"}:
        text = re.sub(r"\$\s*(-?[\d,]+)(?:\.(\d+))?(?![\d.])", en_replacement, text)
    return text


def _valid_grouped_number(value: str) -> bool:
    unsigned = value.removeprefix("-")
    return bool(re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", unsigned))


def _replace_urls(text: str, protect, language: str) -> str:
    def replacement(match: re.Match[str]) -> str:
        url = match.group(0)
        trailing = ""
        while url and url[-1] in ".,!":
            trailing = url[-1] + trailing
            url = url[:-1]
        return protect(_speak_url(url, language)) + trailing

    return re.sub(
        r"https?://[^\s，。！？]+",
        replacement,
        text,
        flags=re.IGNORECASE,
    )


def _speak_url(url: str, language: str) -> str:
    scheme, remainder = url.split("://", 1)
    words = " ".join(scheme.lower())
    if language == "zh":
        replacements = {
            ".": " 点 ",
            "/": " 斜杠 ",
            "?": " 问号 ",
            "=": " 等于 ",
            "-": " 连字符 ",
        }
        separator = " 冒号 斜杠 斜杠 "
    else:
        replacements = {
            ".": " dot ",
            "/": " slash ",
            "?": " question mark ",
            "=": " equals ",
            "-": " dash ",
        }
        separator = " colon slash slash "
    for symbol, spoken in replacements.items():
        remainder = remainder.replace(symbol, spoken)
    return words + separator + " ".join(remainder.split())


def _zh_currency(whole: str, fraction: str | None) -> str:
    negative = whole.startswith("-")
    whole = whole.removeprefix("-")
    result = (
        ("负" if negative else "") + _zh_integer(int(whole.replace(",", ""))) + "元"
    )
    if not fraction or int(fraction) == 0:
        return result + "整"
    fraction = fraction.ljust(2, "0")
    if fraction[0] != "0":
        result += _ZH_DIGITS[int(fraction[0])] + "角"
    if fraction[1] != "0":
        result += _ZH_DIGITS[int(fraction[1])] + "分"
    return result


def _zh_number(value: str) -> str:
    value = value.replace(",", "")
    prefix = "负" if value.startswith("-") else ""
    value = value.removeprefix("-")
    if "." not in value:
        return prefix + _zh_integer(int(value))
    whole, fraction = value.split(".", 1)
    return (
        prefix
        + _zh_integer(int(whole))
        + "点"
        + "".join(_ZH_DIGITS[int(item)] for item in fraction)
    )


def _zh_integer(value: int) -> str:
    if value == 0:
        return "零"
    if value >= 1_000_000_000_000:
        return "".join(_ZH_DIGITS[int(item)] for item in str(value))
    if value >= 100_000_000:
        high, low = divmod(value, 100_000_000)
        result = _zh_integer(high) + "亿"
        if low:
            result += ("零" if low < 10_000_000 else "") + _zh_integer(low)
        return result
    if value >= 10_000:
        high, low = divmod(value, 10_000)
        result = _zh_integer(high) + "万"
        if low:
            result += ("零" if low < 1_000 else "") + _zh_integer(low)
        return result
    units = ("", "十", "百", "千")
    digits = str(value)
    result = ""
    zero_pending = False
    for index, digit_text in enumerate(digits):
        digit = int(digit_text)
        position = len(digits) - index - 1
        if digit == 0:
            zero_pending = bool(result)
            continue
        if zero_pending:
            result += "零"
            zero_pending = False
        result += _ZH_DIGITS[digit] + units[position]
    result = result.replace("一十", "十", 1)
    return result.rstrip("零")


def _en_currency(whole: str, fraction: str | None) -> str:
    negative = whole.startswith("-")
    whole = whole.removeprefix("-")
    dollars = int(whole.replace(",", ""))
    result = (
        ("minus " if negative else "")
        + _en_integer(dollars)
        + (" dollar" if dollars == 1 else " dollars")
    )
    cents = int((fraction or "0").ljust(2, "0"))
    if cents:
        result += " and " + _en_integer(cents) + (" cent" if cents == 1 else " cents")
    return result


def _en_number(value: str) -> str:
    value = value.replace(",", "")
    prefix = "minus " if value.startswith("-") else ""
    value = value.removeprefix("-")
    if "." not in value:
        return prefix + _en_integer(int(value))
    whole, fraction = value.split(".", 1)
    return (
        prefix
        + _en_integer(int(whole))
        + " point "
        + " ".join(_EN_SMALL[int(item)] for item in fraction)
    )


def _en_integer(value: int) -> str:
    if value < 20:
        return _EN_SMALL[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return _EN_TENS[tens] + (f"-{_EN_SMALL[ones]}" if ones else "")
    for size, name in (
        (1_000_000_000, "billion"),
        (1_000_000, "million"),
        (1_000, "thousand"),
        (100, "hundred"),
    ):
        if value >= size:
            head, tail = divmod(value, size)
            result = f"{_en_integer(head)} {name}"
            return result + (f" {_en_integer(tail)}" if tail else "")
    raise ValueError("number is too large")


def _en_ordinal(value: int) -> str:
    exceptions = {
        1: "first",
        2: "second",
        3: "third",
        5: "fifth",
        8: "eighth",
        9: "ninth",
        12: "twelfth",
    }
    if value in exceptions:
        return exceptions[value]
    if value < 20:
        return _EN_SMALL[value] + "th"
    tens, ones = divmod(value, 10)
    if ones == 0:
        return _EN_TENS[tens][:-1] + "ieth"
    return _EN_TENS[tens] + "-" + _en_ordinal(ones)


def _written_form_warnings(
    value: str, handled_spans: list[tuple[int, int]]
) -> list[dict[str, str]]:
    warnings: list[tuple[int, dict[str, str]]] = []
    date_patterns = [
        re.compile(r"(?<!\d)(\d{4})年(\d{1,2})月(\d{1,2})日"),
        re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)"),
    ]
    for pattern in date_patterns:
        for match in pattern.finditer(value):
            year, month, day = (int(match.group(index)) for index in range(1, 4))
            if not _valid_date(year, month, day) and not _span_is_handled(
                match.start(), match.end(), handled_spans
            ):
                warnings.append(
                    (
                        match.start(),
                        {
                            "code": "invalid_date",
                            "message": f"无法安全展开无效日期：{match.group(0)}",
                            "text": match.group(0),
                        },
                    )
                )

    month_names = "|".join(name.title() for name in _MONTHS)
    for match in re.finditer(
        rf"\b({month_names})\s+(\d{{1,2}}),\s*(\d{{4}})\b",
        value,
        flags=re.IGNORECASE,
    ):
        month = _MONTHS[match.group(1).lower()]
        day = int(match.group(2))
        year = int(match.group(3))
        if not _valid_date(year, month, day) and not _span_is_handled(
            match.start(), match.end(), handled_spans
        ):
            warnings.append(
                (
                    match.start(),
                    {
                        "code": "invalid_date",
                        "message": f"无法安全展开无效日期：{match.group(0)}",
                        "text": match.group(0),
                    },
                )
            )

    for match in re.finditer(
        r"(?:[¥￥$])\s*(-?[\d,]+)(?:\.(\d+))?(?![\d.])", value
    ):
        if _span_is_handled(match.start(), match.end(), handled_spans):
            continue
        if not _valid_grouped_number(match.group(1)):
            warnings.append(
                (
                    match.start(),
                    {
                        "code": "invalid_currency_grouping",
                        "message": f"无法安全展开分组格式错误的金额：{match.group(0)}",
                        "text": match.group(0),
                    },
                )
            )
        elif match.group(2) and len(match.group(2)) > 2:
            warnings.append(
                (
                    match.start(),
                    {
                        "code": "unsupported_currency_precision",
                        "message": f"无法安全展开超过两位小数的金额：{match.group(0)}",
                        "text": match.group(0),
                    },
                )
            )
    return [warning for _, warning in sorted(warnings, key=lambda item: item[0])]


def _validate_entries(value: object) -> list[dict[str, str | None]]:
    if not isinstance(value, list):
        raise ValueError("entries must be an array")
    if len(value) > 500:
        raise ValueError("entries cannot contain more than 500 items")
    normalized: list[dict[str, str | None]] = []
    seen: set[tuple[str, str | None]] = set()
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError("dictionary entry must be an object")
        fields = set(raw)
        if not {"written", "spoken"}.issubset(fields) or fields - {
            "written",
            "spoken",
            "language",
        }:
            raise ValueError(
                "dictionary entry requires written and spoken with optional language"
            )
        written = _required_text(raw.get("written"), "written")
        spoken = _required_text(raw.get("spoken"), "spoken")
        language = raw.get("language")
        if language is not None and (
            not isinstance(language, str) or language not in {"zh", "en", "mixed"}
        ):
            raise ValueError("dictionary language must be zh, en, mixed, or null")
        key = (written, language)
        if key in seen:
            raise ValueError(
                "dictionary entries must be unique by written form and language"
            )
        seen.add(key)
        normalized.append({"written": written, "spoken": spoken, "language": language})
    return normalized
