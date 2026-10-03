from pathlib import Path

import pytest

from sovoice.spoken_text import SpokenTextStore, UnverifiedLanguageError


def test_spoken_text_rules_are_deterministic_for_mandarin_english_and_mixed(
    tmp_path: Path,
) -> None:
    spoken_text = SpokenTextStore(tmp_path)

    zh_first = spoken_text.prepare(
        "owner",
        "2026年7月13日，费用¥1,234.56，上涨12.5%，见https://example.com，API共42次。",
        "zh",
    )
    zh_second = spoken_text.prepare(
        "owner",
        "2026年7月13日，费用¥1,234.56，上涨12.5%，见https://example.com，API共42次。",
        "zh",
    )
    assert zh_first == zh_second
    assert zh_first["spoken_text"] == (
        "二零二六年七月十三日，费用一千二百三十四元五角六分，"
        "上涨百分之十二点五，见h t t p s 冒号 斜杠 斜杠 example 点 com，"
        "A P I共四十二次。"
    )
    assert zh_first["detected_language"] == "mixed"
    assert zh_first["effective_language"] == "zh"

    en = spoken_text.prepare(
        "owner",
        "On July 13, 2026, API usage was 42 at $1,234.56, up 12.5%.",
        "en",
    )
    assert en["spoken_text"] == (
        "On July thirteenth, two thousand twenty-six, A P I usage was forty-two "
        "at one thousand two hundred thirty-four dollars and fifty-six cents, "
        "up twelve point five percent."
    )
    assert en["language_verified"] is True
    assert en["normalizer_version"] == "spoken-text-v1"
    assert en["language_detector_version"] == "language-rules-v1"
    en_url = spoken_text.prepare("owner", "Visit https://example.com/docs.", "en")
    assert en_url["spoken_text"] == (
        "Visit h t t p s colon slash slash example dot com slash docs."
    )

    mixed = spoken_text.prepare(
        "owner",
        "预算¥42，API costs $12.50，上涨5% and gained 6%.",
        "mixed",
    )
    assert mixed["spoken_text"] == (
        "预算四十二元整，A P I costs twelve dollars and fifty cents，"
        "上涨百分之五 and gained six percent."
    )
    assert mixed["detected_language"] == "mixed"
    assert mixed["language_verified"] is True
    assert spoken_text.prepare("owner", "-42 and -5.5%", "en")["spoken_text"] == (
        "minus forty-two and minus five point five percent"
    )
    assert spoken_text.prepare("owner", "日期2026-07-13", "zh")["spoken_text"] == (
        "日期二零二六年七月十三日"
    )

    complex_amount = spoken_text.prepare("owner", "金额¥12,345,678.90", "zh")
    assert complex_amount["spoken_text"] == "金额一千二百三十四万五千六百七十八元九角"


def test_unverified_and_unknown_forms_are_preserved_with_structured_warnings(
    tmp_path: Path,
) -> None:
    spoken_text = SpokenTextStore(tmp_path)
    spoken_text.replace_dictionary(
        "owner", [{"written": "こんにちは", "spoken": "hello"}]
    )

    unverified = spoken_text.prepare("owner", " こんにちは 2026/07/13  ", "auto")
    assert unverified["spoken_text"] == "こんにちは 2026/07/13"
    assert unverified["normalization_warnings"][0]["code"] == "unverified_language"

    unknown = spoken_text.prepare("owner", "Price €42", "en")
    assert unknown["spoken_text"] == "Price €forty-two"
    assert unknown["normalization_warnings"] == [
        {
            "code": "unrecognized_written_form",
            "message": "无法安全展开：€",
            "text": "€",
        }
    ]

    edited = spoken_text.prepare(
        "owner", "English source", "auto", spoken_text="こんにちは"
    )
    assert edited["detected_language"] == "unverified"
    assert edited["language_verified"] is False

    ambiguous = spoken_text.prepare("owner", "42", "auto")
    assert ambiguous["detected_language"] == "undetermined"
    assert ambiguous["spoken_text"] == "42"
    explicit = spoken_text.prepare("owner", "42", "zh")
    assert explicit["spoken_text"] == "四十二"
    assert explicit["language_verified"] is True


def test_invalid_dates_and_unsupported_currency_precision_are_preserved(
    tmp_path: Path,
) -> None:
    spoken_text = SpokenTextStore(tmp_path)

    zh = spoken_text.prepare("owner", "日期2026年2月30日，金额¥12.345", "zh")
    assert zh["spoken_text"] == "日期2026年2月30日，金额¥12.345"
    assert [warning["code"] for warning in zh["normalization_warnings"]] == [
        "invalid_date",
        "unsupported_currency_precision",
    ]

    en = spoken_text.prepare("owner", "February 30, 2026 costs $12.345", "en")
    assert en["spoken_text"] == "February 30, 2026 costs $12.345"
    assert [warning["code"] for warning in en["normalization_warnings"]] == [
        "invalid_date",
        "unsupported_currency_precision",
    ]

    mixed = spoken_text.prepare("owner", "日期2026-02-30 costs $12.345", "mixed")
    assert mixed["spoken_text"] == "日期2026-02-30 costs $12.345"
    assert [warning["code"] for warning in mixed["normalization_warnings"]] == [
        "invalid_date",
        "unsupported_currency_precision",
    ]

    malformed = spoken_text.prepare(
        "owner", "金额¥12,34.56 and $12,34.56", "mixed"
    )
    assert malformed["spoken_text"] == "金额¥12,34.56 and $12,34.56"
    assert [warning["code"] for warning in malformed["normalization_warnings"]] == [
        "invalid_currency_grouping",
        "invalid_currency_grouping",
    ]


def test_dictionary_validation_and_placeholders_cannot_corrupt_user_text(
    tmp_path: Path,
) -> None:
    spoken_text = SpokenTextStore(tmp_path)
    with pytest.raises(ValueError, match="language"):
        spoken_text.replace_dictionary(
            "owner", [{"written": "API", "spoken": "接口", "language": []}]
        )

    prepared = spoken_text.prepare("owner", "\ue000 API", "en")
    assert prepared["spoken_text"] == "\ue000 A P I"


def test_pronunciation_dictionary_revisions_are_explicit_and_use_scoped_priority(
    tmp_path: Path,
) -> None:
    first = SpokenTextStore(tmp_path)
    initial = first.dictionary("owner")
    assert initial == {"revision": "0", "entries": []}
    assert first.dictionary("owner", "0") == initial
    assert (
        first.prepare("owner", "API 42", "en", dictionary_revision="0")["spoken_text"]
        == "A P I forty-two"
    )

    updated = first.replace_dictionary(
        "owner",
        [
            {"written": "So", "spoken": "so", "language": "zh"},
            {"written": "SoVoice", "spoken": "搜沃伊斯", "language": "zh"},
            {"written": "SoVoice", "spoken": "so voice", "language": None},
            {"written": "API", "spoken": "应用接口", "language": "zh"},
            {"written": "项目", "spoken": "项木", "language": "zh"},
            {"written": "SDK", "spoken": "S D K", "language": "en"},
        ],
    )
    assert updated["revision"] == "1"

    restarted = SpokenTextStore(tmp_path)
    zh = restarted.prepare("owner", "SoVoice API 2.0", "zh")
    en = restarted.prepare("owner", "SoVoice API 2.0", "en")
    assert zh["spoken_text"] == "搜沃伊斯 应用接口 二点零"
    assert en["spoken_text"] == "so voice A P I two point zero"
    assert zh["dictionary_revision"] == "1"
    mixed = restarted.prepare("owner", "项目 SDK", "mixed")
    assert mixed["spoken_text"] == "项木 S D K"

    second_entries = [
        {**entry, "spoken": "S V"}
        if entry["written"] == "SoVoice" and entry["language"] is None
        else entry
        for entry in updated["entries"]
    ]
    second = restarted.replace_dictionary("owner", second_entries)
    assert second["revision"] == "2"
    assert restarted.prepare("owner", "SoVoice", "en")["spoken_text"] == "S V"
    replayed = restarted.prepare("owner", "SoVoice", "en", dictionary_revision="1")
    assert replayed["spoken_text"] == "so voice"
    assert replayed["dictionary_revision"] == "1"

    global_entry = restarted.replace_dictionary(
        "another-owner", [{"written": "API", "spoken": "application interface"}]
    )
    assert global_entry["entries"] == [
        {"written": "API", "spoken": "application interface", "language": None}
    ]


def test_dictionary_matches_suppress_warnings_using_scoped_then_global_priority(
    tmp_path: Path,
) -> None:
    spoken_text = SpokenTextStore(tmp_path)
    spoken_text.replace_dictionary(
        "owner",
        [
            {
                "written": "2026-02-30",
                "spoken": "the planned date",
                "language": "en",
            },
            {
                "written": "2026-02-30",
                "spoken": "global date fallback",
                "language": None,
            },
            {"written": "€", "spoken": "euro", "language": None},
        ],
    )

    scoped = spoken_text.prepare("owner", "2026-02-30", "en")
    assert scoped["spoken_text"] == "the planned date"
    assert scoped["normalization_warnings"] == []

    global_match = spoken_text.prepare("owner", "Price € 42", "en")
    assert global_match["spoken_text"] == "Price euro forty-two"
    assert global_match["normalization_warnings"] == []


def test_external_full_text_preparation_requires_unverified_permission_each_time(
    tmp_path: Path,
) -> None:
    spoken_text = SpokenTextStore(tmp_path)

    with pytest.raises(UnverifiedLanguageError):
        spoken_text.prepare_external("owner", "こんにちは", "auto")
    allowed = spoken_text.prepare_external(
        "owner", "こんにちは", "auto", allow_unverified_language=True
    )
    assert allowed["allow_unverified_language"] is True
    assert allowed["spoken_text"] == "こんにちは"
    with pytest.raises(UnverifiedLanguageError):
        spoken_text.prepare_external("owner", "こんにちは", "auto")
