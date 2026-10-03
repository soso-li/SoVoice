from pathlib import Path
import re


def test_primary_navigation_matches_the_desktop_home_hierarchy() -> None:
    html = (
        Path(__file__).parents[1] / "src/sovoice/web/static/index.html"
    ).read_text(encoding="utf-8")
    navigation = re.search(
        r'<nav class="rail-nav" aria-label="主要导航">(.*?)</nav>',
        html,
        flags=re.DOTALL,
    )

    assert navigation is not None
    assert '<span>资料库</span>' in navigation.group(1)
    assert '<span>订阅</span>' in navigation.group(1)
    assert '<span>语音</span>' in navigation.group(1)
    assert '<span>设置</span>' in navigation.group(1)
    assert '<summary>选择</summary>' not in navigation.group(1)
    assert '<span>处理状态</span>' not in navigation.group(1)
    assert 'class="rail-group media-results-section"' not in html
    assert html.index('id="queue-toggle"') > navigation.end()


def test_voice_design_ready_candidates_are_selectable_in_the_studio() -> None:
    root = Path(__file__).parents[1]
    javascript = (
        root / "src/sovoice/web/static/voice-studio.js"
    ).read_text(encoding="utf-8")
    html = (root / "src/sovoice/web/static/voice-studio.html").read_text(encoding="utf-8")

    assert "candidate.status === 'ready'" in javascript
    # The studio shares the library's rail and amber theme instead of its own header.
    assert '<body class="voice-studio-body" data-page="desktop">' in html
    assert html.index('class="left-rail"') < html.index('id="voice-studio-main"')
    assert 'href="/voice-studio" class="rail-nav-item active" aria-current="page"' in html


def test_media_workbench_keeps_feedback_and_long_content_bounded() -> None:
    root = Path(__file__).parents[1]
    html = (root / "src/sovoice/web/static/index.html").read_text(encoding="utf-8")
    css = (root / "src/sovoice/web/static/styles.css").read_text(encoding="utf-8")

    import_panel = html.index('class="tab-panel active home-import-panel"')
    import_panel_end = html.index('id="rss-page"', import_panel)
    assert import_panel < html.index('id="home-status"') < import_panel_end
    assert html.index('class="action-row home-submit-row"') < html.index('id="home-status"')
    assert re.search(
        r'aria-labelledby="media-result-title".*?<header class="detail-head" hidden>',
        html,
        flags=re.DOTALL,
    )
    result_views = re.search(
        r'<div class="detail-tabs"[^>]*aria-label="阅读内容视图">(.*?)</div>',
        html,
        flags=re.DOTALL,
    )
    assert result_views is not None
    assert re.findall(r">([^<>]+)</button>", result_views.group(1)) == [
        "转述摘要",
        "普通摘要",
        "章节摘要",
        "字幕列表",
    ]
    assert (
        html.index('class="workbench-right-column"')
        < result_views.start()
        < html.index('id="media-summary-panel"')
    )
    assert 'id="workbench-player-note"' not in html
    assert '<h3 id="workbench-player-title">视频播放</h3>' not in html
    assert '<h3><a id="workbench-open-source"' in html
    assert 'id="workbench-stage-history"' in html
    assert re.search(
        r"\.workbench-transcript-list\s*\{[^}]*max-height:",
        css,
        flags=re.DOTALL,
    )


def test_reference_material_is_not_a_settings_tab() -> None:
    html = (
        Path(__file__).parents[1] / "src/sovoice/web/static/index.html"
    ).read_text(encoding="utf-8")
    tabs = re.search(
        r'<div class="settings-tabs"[^>]*>(.*?)</div>',
        html,
        flags=re.DOTALL,
    )

    assert tabs is not None
    assert 'data-settings-tab="cli"' not in tabs.group(1)
    assert 'data-settings-tab="mcp"' not in tabs.group(1)
    assert 'data-settings-tab="skill"' not in tabs.group(1)
    assert "CLI、MCP 与 Skill 集成说明" in html
