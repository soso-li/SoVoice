from __future__ import annotations

from sovoice.diagnostics import classify_failure


def test_classifier_prioritizes_challenge_errors() -> None:
    failure = classify_failure(
        "download",
        "Remote components challenge solver script skipped; n challenge solving failed",
    )

    assert failure["category"] == "download_challenge"
    assert "remote_components" in str(failure["hint"])


def test_classifier_maps_403_as_download_forbidden() -> None:
    failure = classify_failure("download", "HTTP Error 403: Forbidden")

    assert failure["category"] == "download_forbidden"
    assert "403" in failure["message"]
    assert "YTDLP_COOKIES" in str(failure["hint"])


def test_classifier_promotes_missing_remote_solver_dependency() -> None:
    failure = classify_failure(
        "download",
        "ERROR: [youtube] No module named yt_dlp_ejs",
    )

    assert failure["category"] == "download_dependency_missing"
    assert "yt-dlp[default]" in str(failure["hint"])


def test_classifier_maps_missing_gvs_po_token() -> None:
    failure = classify_failure(
        "download",
        (
            "mweb client https formats require a GVS PO Token which was not provided. "
            "PO Token Providers: none"
        ),
    )

    assert failure["category"] == "download_po_token_required"
    assert "YTDLP_PO_TOKEN" in str(failure["hint"])


def test_classifier_maps_po_token_provider_failure() -> None:
    failure = classify_failure(
        "download",
        "Error fetching PO Token from bgutil:http provider: Could not get BotGuard challenge",
    )

    assert failure["category"] == "download_po_token_provider_failed"
    assert "proxy" in str(failure["hint"])


def test_classifier_maps_drm_only_client() -> None:
    failure = classify_failure(
        "download",
        "This video is drm protected and only images are available for download",
    )

    assert failure["category"] == "download_drm_protected"
    assert failure["recoverable"] is False
