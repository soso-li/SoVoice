import Foundation

enum MediaState: String, Decodable, Sendable, CaseIterable {
    case unprocessed, processing, readable
    case needsAttention = "needs_attention"
    case unknown

    init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .unknown
    }

    var label: String {
        switch self {
        case .unprocessed: "未处理"
        case .processing: "处理中"
        case .readable: "可阅读"
        case .needsAttention: "需关注"
        case .unknown: "状态未知"
        }
    }
}

enum ResultStatus: String, Decodable, Sendable {
    case notRequested = "not_requested"
    case queued, generating, available, failed, unknown

    init(from decoder: any Decoder) throws {
        self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .unknown
    }

    var isActive: Bool { self == .queued || self == .generating }
    var label: String {
        switch self {
        case .notRequested: "未请求"
        case .queued: "排队中"
        case .generating: "生成中"
        case .available: "可用"
        case .failed: "失败"
        case .unknown: "状态待更新"
        }
    }
}

enum ReadingSection: String, CaseIterable, Sendable {
    case retelling, standard, chapter, transcript
    var label: String {
        switch self {
        case .retelling: "转述摘要"
        case .standard: "普通摘要"
        case .chapter: "章节摘要"
        case .transcript: "字幕"
        }
    }
}

struct MediaSource: Decodable, Equatable, Sendable {
    let kind: String
    let canonicalURL: String?
    let playbackID: String?
    enum CodingKeys: String, CodingKey {
        case kind, canonicalURL = "canonical_url", playbackID = "playback_id"
    }
    var label: String {
        switch kind {
        case "youtube": "YouTube"
        case "bilibili": "Bilibili"
        case "upload": "本地上传"
        case "xiaoyuzhou": "小宇宙"
        default: "其他来源"
        }
    }
}

struct MediaAttention: Decodable, Equatable, Sendable {
    let message: String
    let recoveryAction: RecoveryAction?
    enum CodingKeys: String, CodingKey { case message, recoveryAction = "recovery_action" }
}

struct RecoveryAction: Decodable, Equatable, Sendable {
    let action: String
    let label: String
    let options: [RecoveryOption]
}
struct RecoveryOption: Decodable, Equatable, Sendable {
    let id: String
    let label: String
}

struct MediaListItem: Decodable, Equatable, Sendable, Identifiable {
    let mediaID: String
    let title: String
    let creator: String?
    let thumbnailURL: String?
    let publishedAt: String?
    let durationSeconds: Int?
    let source: MediaSource
    let state: MediaState
    let completedAt: String?
    let availableResults: [String]
    let allowedActions: [String]
    let attention: MediaAttention?
    let createdAt: String
    let updatedAt: String

    var coverURL: String? {
        if let thumbnailURL, !thumbnailURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return thumbnailURL
        }
        guard source.kind == "youtube", let id = source.playbackID,
              !id.isEmpty, id.utf8.allSatisfy({
                  (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 95
              }) else { return nil }
        return "https://i.ytimg.com/vi/\(id)/hqdefault.jpg"
    }

    var id: String { mediaID }
    var isCompleted: Bool { completedAt != nil }
    // Older Hubs do not offer uncomplete, so their clients show no undo entry.
    var canUncomplete: Bool { isCompleted && allowedActions.contains("uncomplete") }
    var durationLabel: String? {
        guard let durationSeconds, durationSeconds > 0 else { return nil }
        return clockLabel(durationSeconds, padMinutes: false)
    }
    enum CodingKeys: String, CodingKey {
        case mediaID = "media_id", title, creator, thumbnailURL = "thumbnail_url"
        case publishedAt = "published_at", durationSeconds = "duration_seconds", source, state
        case completedAt = "completed_at", availableResults = "available_results", attention
        case allowedActions = "allowed_actions"
        case createdAt = "created_at", updatedAt = "updated_at"
    }
}

struct MediaSummary: Decodable, Equatable, Sendable {
    let kind: String
    let status: ResultStatus
    let title: String?
    let content: String?
    let needsRefresh: Bool
    let updatedAt: String?
    enum CodingKeys: String, CodingKey {
        case kind, status, title, content, needsRefresh = "needs_refresh", updatedAt = "updated_at"
    }
}

struct TranscriptMetadata: Decodable, Equatable, Sendable {
    let status: ResultStatus
    let available: Bool
    let language: String?
    let timelineAvailable: Bool
    let updatedAt: String?
    enum CodingKeys: String, CodingKey {
        case status, available, language, timelineAvailable = "timeline_available", updatedAt = "updated_at"
    }
}

struct MediaDetail: Decodable, Equatable, Sendable {
    let item: MediaListItem
    let summaries: [MediaSummary]
    let transcript: TranscriptMetadata

    var isActive: Bool {
        transcript.status.isActive || summaries.contains { $0.status.isActive }
    }
    func summary(for section: ReadingSection) -> MediaSummary? {
        summaries.first { $0.kind == section.rawValue }
    }
}

struct TranscriptSegment: Decodable, Equatable, Sendable {
    let index: Int
    let startMilliseconds: Int?
    let endMilliseconds: Int?
    let approximate: Bool
    let text: String
    enum CodingKeys: String, CodingKey {
        case index, startMilliseconds = "start_ms", endMilliseconds = "end_ms", approximate, text
    }
    var timeLabel: String? {
        guard let startMilliseconds, startMilliseconds >= 0 else { return nil }
        return (approximate ? "约 " : "") + clockLabel(startMilliseconds / 1000, padMinutes: true)
    }
}

// "3天前" style labels, matching the web library cards.
func relativeDateLabel(_ value: String, now: Date = Date()) -> String? {
    let fractional = ISO8601DateFormatter()
    fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    guard let date = fractional.date(from: value) ?? ISO8601DateFormatter().date(from: value) else { return nil }
    let formatter = RelativeDateTimeFormatter()
    formatter.locale = Locale(identifier: "zh_Hans")
    formatter.dateTimeStyle = .named
    return formatter.localizedString(for: date, relativeTo: now)
}

// Hours appear only when needed: 05:30 or 1:15:00 rather than 75:00.
func clockLabel(_ seconds: Int, padMinutes: Bool) -> String {
    let hours = seconds / 3600, minutes = seconds / 60 % 60, rest = seconds % 60
    if hours > 0 { return String(format: "%d:%02d:%02d", hours, minutes, rest) }
    return String(format: padMinutes ? "%02d:%02d" : "%d:%02d", minutes, rest)
}

struct MediaTranscript: Decodable, Equatable, Sendable {
    let mediaID: String
    let language: String?
    let segments: [TranscriptSegment]
    enum CodingKeys: String, CodingKey { case mediaID = "media_id", language, segments }
}

protocol MediaReading: Sendable {
    func mediaList() async throws -> [MediaListItem]
    func mediaDetail(id: String) async throws -> MediaDetail
    func mediaTranscript(id: String) async throws -> MediaTranscript
}

struct MediaListEnvelope: Decodable { let media: [MediaListItem] }
struct MediaDetailEnvelope: Decodable { let media: MediaDetail }
struct TranscriptEnvelope: Decodable { let transcript: MediaTranscript }

struct MediaMutationResult: Decodable, Sendable {
    let media: MediaDetail
    let reused: Bool
}

struct UploadSession: Decodable, Sendable {
    let uploadID: String
    let chunkSize: Int
    let nextOffset: Int
    let expiresAt: String
    enum CodingKeys: String, CodingKey {
        case uploadID = "upload_id", chunkSize = "chunk_size", nextOffset = "next_offset", expiresAt = "expires_at"
    }
}
struct UploadEnvelope: Decodable { let upload: UploadSession }

enum MediaMutation: Equatable, Sendable {
    case importURL(String)
    case summary(id: String, kind: String)
    case recover(id: String, action: String, optionID: String?)
    case complete(id: String)
    case uncomplete(id: String)
}

protocol MediaWriting: Sendable {
    func mutate(_ mutation: MediaMutation, key: IdempotencyKey) async throws -> MediaMutationResult
    func createUpload(filename: String, size: Int, contentType: String?, key: IdempotencyKey) async throws -> UploadSession
    func uploadChunk(id: String, data: Data, offset: Int, total: Int, key: IdempotencyKey) async throws -> UploadSession
    func completeUpload(id: String, key: IdempotencyKey) async throws -> MediaMutationResult
    func cancelUpload(id: String, key: IdempotencyKey) async throws
}
