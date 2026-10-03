#if DEBUG
import Foundation

// Synthetic, transport-only data; never used by a normal Hub session.
enum InboxFixture {
    static let longTitle = "完整标题示例：从音频到可阅读内容，验证手机横竖屏、平板与桌面窄窗口中长标题能够完整换行，不因封面或状态信息而被截断"

    static func item(_ id: String, completedIDs: Set<String> = []) -> [String: Any] {
        let attention = id == "attention-first"
        let completed = id == "completed-processing" || completedIDs.contains(id)
        let empty = id == "empty-results"
        var source: [String: Any] = ["kind": "youtube", "canonical_url": "https://www.youtube.com/watch?v=example", "playback_id": "example"]
        // Explicit live-source acceptance inputs; no real platform entries are committed.
        if id == "reading-long", let url = ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_SOURCE_URL"] {
            source = ["kind": ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_SOURCE_KIND"] ?? "web",
                      "canonical_url": url,
                      "playback_id": ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_SOURCE_ID"] as Any? ?? NSNull()]
        }
        return [
            "media_id": id,
            "title": id == "reading-long" ? longTitle : [
                "attention-first": "需要关注的示例媒体", "completed-processing": "已完成但仍在处理",
                "stale-results": "旧结果仍可阅读", "empty-results": "尚无阅读结果",
            ][id] ?? "示例媒体",
            "creator": "示例作者", "thumbnail_url": NSNull(), "published_at": NSNull(),
            "duration_seconds": 7200,
            "source": source,
            "state": attention ? "needs_attention" : (completed ? "processing" : (empty ? "unprocessed" : "readable")),
            "completed_at": completed ? "2026-09-09T00:00:00Z" as Any : NSNull(),
            "allowed_actions": ["request_retelling", "request_standard", "request_chapter", completed ? "uncomplete" : "complete"],
            "available_results": empty ? [] : ["transcript", "retelling", "standard", "chapter"],
            "attention": attention ? [
                "message": "需要选择处理方式后重试",
                "recovery_action": ["action": "choose_source", "label": "Choose source", "options": [
                    ["id": "source-youtube", "label": "YouTube 原视频"], ["id": "source-bilibili", "label": "Bilibili 转载"],
                ]],
            ] as Any : NSNull(),
            "created_at": attention ? "2026-09-01T00:00:00Z" : "2026-09-08T00:00:00Z",
            "updated_at": "2026-09-09T00:00:00Z", "future_field": ["ignored": true],
        ]
    }

    static func detail(_ id: String, completedIDs: Set<String> = []) -> [String: Any] {
        let empty = id == "empty-results"
        let active = id == "stale-results" || id == "completed-processing"
        let summaries: [[String: Any]] = ["retelling", "standard", "chapter"].map { kind in
            ["kind": kind,
             "status": empty ? "not_requested" : (active ? (kind == "retelling" ? "generating" : (kind == "standard" ? "failed" : "queued")) : "available"),
             "title": item(id)["title"]!,
             "content": empty ? NSNull() : "# \(item(id)["title"]!)\n\n## \(kind == "retelling" ? "完整转述" : (kind == "standard" ? "核心要点" : "章节目录"))\n\n这是**示例内容**，包含 *重点* 和可选择的正文。中文**粗体紧邻标点。**后续正文。\n\n| 项目 | 说明 | 结果 |\n| --- | --- | --- |\n| **表格粗体** | English 中文 | 可阅读 |\n| 字号 | 22 / 20 / 18 | 跟随设置 |\n\n- 第一项\n- 第二项\n\n00:30 时间戳在只读版本中显示为文字。\n\n" + String(repeating: "阅读段落：长内容可以连续滚动，切换摘要不会覆盖其他结果。\n\n", count: 12),
             "needs_refresh": active, "updated_at": "2026-09-08T00:00:00Z"]
        }
        return ["item": item(id, completedIDs: completedIDs), "summaries": summaries,
                "transcript": ["status": empty ? "not_requested" : (active ? "queued" : "available"),
                               "available": !empty, "language": "zh", "timeline_available": !empty,
                               "updated_at": "2026-09-08T00:00:00Z"]]
    }

    static func transcript(_ id: String) -> [String: Any] {
        let segments: [[String: Any]] = (0..<120).map { index in
            ["index": index, "start_ms": index * 30_000, "end_ms": (index + 1) * 30_000,
             "approximate": index == 2,
             "text": "第 \(index + 1) 段示例字幕：这是用于检查长字幕滚动和阅读状态的合成内容，不对应真实用户媒体。"]
        }
        return ["media_id": id, "language": "zh", "segments": segments]
    }

    static func data(_ object: Any) -> Data { try! JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) }

    static let listIDs = ["attention-first", "reading-long", "stale-results", "empty-results", "completed-processing"]

    static func response(path: String, completedIDs: Set<String> = []) -> HubResponse {
        if path == "/client/v1/media" {
            return HubResponse(data: data(["media": listIDs.map { item($0, completedIDs: completedIDs) }]), statusCode: 200)
        }
        let parts = path.split(separator: "/")
        guard parts.count >= 4 else { return HubResponse(data: Data(), statusCode: 404) }
        let id = String(parts[3])
        if parts.last == "transcript" { return HubResponse(data: data(["transcript": transcript(id)]), statusCode: 200) }
        return HubResponse(data: data(["media": detail(id, completedIDs: completedIDs), "reused": false]), statusCode: 200)
    }
}
#endif
