import XCTest
import UIKit
import CoreText
import WebKit
@testable import SoVoice

private actor FixedTransport: HubTransport {
    private var responses: [HubResponse]
    private(set) var requests: [URLRequest] = []

    init(_ responses: [HubResponse]) {
        self.responses = responses
    }

    func send(_ request: URLRequest) async throws -> HubResponse {
        requests.append(request)
        return responses.removeFirst()
    }
}

private struct ErrorTransport: HubTransport {
    let code: URLError.Code

    func send(_ request: URLRequest) async throws -> HubResponse {
        throw URLError(code)
    }
}

private enum TransportOutcome: Sendable {
    case response(HubResponse)
    case failure(URLError.Code)
}

private actor SequenceTransport: HubTransport {
    private var outcomes: [TransportOutcome]

    init(_ outcomes: [TransportOutcome]) {
        self.outcomes = outcomes
    }

    func send(_ request: URLRequest) async throws -> HubResponse {
        switch outcomes.removeFirst() {
        case let .response(response): return response
        case let .failure(code): throw URLError(code)
        }
    }
}

private actor LogRecorder {
    private(set) var entries: [HubLogEntry] = []

    func record(_ entry: HubLogEntry) {
        entries.append(entry)
    }
}

private actor MemoryCredentialStore: CredentialStore {
    private var value: String?

    init(_ value: String? = nil) {
        self.value = value
    }

    func load() async throws -> String? { value }
    func save(_ credential: String) async throws { value = credential }
    func delete() async throws { value = nil }
}

private actor DelayedRestoreTransport: HubTransport {
    private var pending: CheckedContinuation<HubResponse, Never>?
    private(set) var restoreStarted = false

    func send(_ request: URLRequest) async throws -> HubResponse {
        if request.value(forHTTPHeaderField: "Authorization") == "Bearer stored-placeholder" {
            restoreStarted = true
            return await withCheckedContinuation { pending = $0 }
        }
        return HubResponse(
            data: Data(#"{"api_version":"1","identity":{"identity_id":"new-device","name":"Test","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}"#.utf8),
            statusCode: 200
        )
    }

    func rejectRestore() {
        pending?.resume(returning: HubResponse(data: Data(), statusCode: 401))
        pending = nil
    }
}

private actor FailingDeleteCredentialStore: CredentialStore {
    private var value: String? = "stored-placeholder"

    func load() async throws -> String? { value }
    func save(_ credential: String) async throws { value = credential }
    func delete() async throws { throw HubClientError.invalidResponse }
}

private actor DelayedReadTransport: HubTransport {
    private var pending: CheckedContinuation<HubResponse, Never>?
    private(set) var isWaiting = false

    func send(_ request: URLRequest) async throws -> HubResponse {
        if request.httpMethod == "DELETE" { return HubResponse(data: Data(), statusCode: 204) }
        if request.url?.path == "/client/v1/me" {
            return HubResponse(data: Data(#"{"api_version":"1","identity":{"identity_id":"device-example","name":"Example","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}"#.utf8), statusCode: 200)
        }
        if request.url?.path == "/client/v1/media/reading-long" {
            isWaiting = true
            return await withCheckedContinuation { pending = $0 }
        }
        return InboxFixture.response(path: request.url!.path)
    }

    func finish() {
        pending?.resume(returning: InboxFixture.response(path: "/client/v1/media/reading-long"))
        pending = nil
    }
}

private actor FixtureReader: MediaReading {
    var failDetail = false
    var failTranscript = false
    var terminal = false
    var completedIDs: Set<String> = []
    private(set) var detailCalls = 0
    private(set) var transcriptCalls = 0

    func setFailure(_ value: Bool) { failDetail = value }
    func setTranscriptFailure(_ value: Bool) { failTranscript = value }
    func setTerminal() { terminal = true }
    func mediaList() async throws -> [MediaListItem] {
        try JSONDecoder().decode(MediaListEnvelope.self, from: InboxFixture.response(path: "/client/v1/media", completedIDs: completedIDs).data).media
    }
    func mediaDetail(id: String) async throws -> MediaDetail {
        detailCalls += 1
        if failDetail { throw HubClientError.networkUnavailable }
        var value = InboxFixture.detail(id, completedIDs: completedIDs)
        if terminal {
            var transcript = value["transcript"] as! [String: Any]
            transcript["status"] = "available"
            value["transcript"] = transcript
            var summaries = value["summaries"] as! [[String: Any]]
            for index in summaries.indices { summaries[index]["status"] = "available" }
            value["summaries"] = summaries
        }
        return try JSONDecoder().decode(MediaDetail.self, from: InboxFixture.data(value))
    }
    func mediaTranscript(id: String) async throws -> MediaTranscript {
        transcriptCalls += 1
        if failTranscript { throw HubClientError.networkUnavailable }
        return try JSONDecoder().decode(MediaTranscript.self, from: InboxFixture.data(InboxFixture.transcript(id)))
    }
}

final class InboxReadTests: XCTestCase {
    func testSourcePlayerURLsStayHTTPSAndKeepPlatformContext() throws {
        func source(_ kind: String, _ id: String?, _ url: String?) throws -> MediaSource {
            let value: [String: Any] = ["kind": kind, "playback_id": id as Any? ?? NSNull(), "canonical_url": url as Any? ?? NSNull()]
            return try JSONDecoder().decode(MediaSource.self, from: InboxFixture.data(value))
        }
        XCTAssertNotNil(MediaSource.xiaoyuzhouEpisode("https://www.xiaoyuzhoufm.com/episode/0123456789abcdef01234567?share=1"))
        XCTAssertNil(MediaSource.xiaoyuzhouEpisode("https://www.xiaoyuzhoufm.com.evil.test/episode/0123456789abcdef01234567"))
        XCTAssertNil(MediaSource.xiaoyuzhouEpisode("https://www.xiaoyuzhoufm.com/podcast/0123456789abcdef01234567"))
        XCTAssertNil(MediaSource.xiaoyuzhouEpisode("http://www.xiaoyuzhoufm.com/episode/0123456789abcdef01234567"))
        let youtube = try source("youtube", "example_-12", "https://www.youtube.com/watch?v=example_-12")
        XCTAssertEqual(youtube.embeddedURL?.host, "www.youtube.com")
        XCTAssertTrue(youtube.embeddedURL!.absoluteString.contains("autoplay=0"))
        let bilibili = try source("bilibili", "BVexample123", "https://www.bilibili.com/video/BVexample123?p=2")
        XCTAssertTrue(bilibili.embeddedURL!.absoluteString.contains("p=2"))
        XCTAssertTrue(bilibili.embeddedURL!.absoluteString.contains("danmaku=1"))
        XCTAssertTrue(try source("bilibili", "av123", nil).embeddedURL!.absoluteString.contains("aid=123"))
        XCTAssertNil(try source("youtube", "../../evil", nil).embeddedURL)
        XCTAssertNil(try source("bilibili", "avhello", nil).embeddedURL)
        XCTAssertNil(try source("upload", nil, "file:///private/example.wav").originalURL)
        XCTAssertNil(try source("web", nil, "https://user:password@example.com").originalURL)
        XCTAssertNil(try source("web", nil, "javascript:alert(1)").originalURL)
        XCTAssertEqual(try source("web", nil, "https://example.com/episode").originalURL?.host, "example.com")
    }

    func testCoverURLMatchesWebFallbackAndPreservesExplicitImages() throws {
        func cover(_ kind: String, _ id: String?, _ thumbnail: String?) throws -> String? {
            var payload = InboxFixture.item("reading-long")
            payload["thumbnail_url"] = thumbnail as Any? ?? NSNull()
            payload["source"] = ["kind": kind, "playback_id": id as Any? ?? NSNull()]
            return try JSONDecoder().decode(MediaListItem.self, from: InboxFixture.data(payload)).coverURL
        }
        let explicit = "https://images.example.com/cover.jpg"
        XCTAssertEqual(try cover("youtube", "example_-12", nil), "https://i.ytimg.com/vi/example_-12/hqdefault.jpg")
        XCTAssertEqual(try cover("youtube", "example_-12", " "), "https://i.ytimg.com/vi/example_-12/hqdefault.jpg")
        XCTAssertEqual(try cover("youtube", "example_-12", explicit), explicit)
        XCTAssertEqual(try cover("bilibili", "example", explicit), explicit)
        XCTAssertNil(try cover("bilibili", "example", nil))
        XCTAssertNil(try cover("upload", nil, nil))
        XCTAssertNil(try cover("youtube", nil, nil))
        XCTAssertNil(try cover("youtube", "", nil))
        XCTAssertNil(try cover("youtube", "../image?x=1", nil))
    }

    @MainActor
    func testDetailUpdatesDoNotReplaceAnOpenFilterMenu() async throws {
        let suite = "SoVoiceTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let session = HubSession(defaults: defaults, credentialStore: MemoryCredentialStore())
        let store = InboxStore(reader: FixtureReader())
        let controller = InboxViewController(
            identity: Identity(identityID: "example", name: "Example", scopes: ["media:read"]),
            session: session, store: store
        )
        controller.loadViewIfNeeded()
        // The filter row lives in the list's pinned header, which exists once the list lays out.
        controller.view.frame = CGRect(x: 0, y: 0, width: 390, height: 844)
        controller.view.layoutIfNeeded()
        func findFilter(in view: UIView) -> UIButton? {
            if let button = view as? UIButton, button.accessibilityIdentifier == "processing-filter" { return button }
            return view.subviews.lazy.compactMap { findFilter(in: $0) }.first
        }
        let filter = try XCTUnwrap(findFilter(in: controller.view))
        let search = try XCTUnwrap(controller.navigationItem.searchController?.searchBar)
        XCTAssertFalse(search.enablesReturnKeyAutomatically)
        let originalMenu = try XCTUnwrap(filter.menu)
        controller.render()
        XCTAssertTrue(filter.menu === originalMenu)
        store.filter = .processing
        controller.render()
        XCTAssertFalse(filter.menu === originalMenu)
        XCTAssertEqual(filter.title(for: .normal), "处理中")
        store.setForeground(false)
    }

    @MainActor
    func testOldDetailCannotOverwriteNewSelection() async throws {
        let transport = DelayedReadTransport()
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let store = InboxStore(reader: client)
        await store.refresh()
        store.select("reading-long")
        store.setDetailVisible(true)
        await waitUntilAsync { await transport.isWaiting }
        store.select("empty-results")
        await waitUntil { store.detail?.item.mediaID == "empty-results" }
        await transport.finish()
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertEqual(store.detail?.item.mediaID, "empty-results")
        XCTAssertNil(store.detailError)
        store.setForeground(false)
    }

    @MainActor
    func testSuccessfulLateReadIsDiscardedAfterLogout() async throws {
        let suite = "SoVoiceTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let transport = DelayedReadTransport()
        let session = HubSession(defaults: defaults, credentialStore: MemoryCredentialStore(), transport: transport, log: { _ in })
        try await session.connect(hubURL: "https://hub.example.com", credential: "placeholder")
        let pending = Task { try await session.mediaDetail(id: "reading-long") }
        await waitUntilAsync { await transport.isWaiting }
        try await session.signOut(idempotencyKey: IdempotencyKey())
        await transport.finish()
        do { _ = try await pending.value; XCTFail("Logged-out data must be discarded") }
        catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertEqual(session.state, .configuration(reason: .firstRun, hubURL: ""))
    }

    func testReadDTOsKeepIndependentStatusOldResultsAndUnknownFields() async throws {
        let transport = FixedTransport([
            InboxFixture.response(path: "/client/v1/media"),
            InboxFixture.response(path: "/client/v1/media/stale-results"),
            InboxFixture.response(path: "/client/v1/media/reading-long/transcript"),
            InboxFixture.response(path: "/client/v1/media/empty-results"),
        ])
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let items = try await client.mediaList()
        XCTAssertEqual(items.first?.mediaID, "attention-first")
        XCTAssertEqual(items[1].title, InboxFixture.longTitle)
        XCTAssertTrue(items.last!.isCompleted)
        XCTAssertEqual(items.last?.state, .processing)
        let detail = try await client.mediaDetail(id: "stale-results")
        XCTAssertEqual(detail.transcript.status, .queued)
        XCTAssertEqual(detail.summary(for: .retelling)?.status, .generating)
        XCTAssertEqual(detail.summary(for: .standard)?.status, .failed)
        XCTAssertEqual(detail.summary(for: .chapter)?.status, .queued)
        XCTAssertTrue(detail.transcript.available)
        XCTAssertTrue(detail.summaries.allSatisfy { $0.content != nil && $0.needsRefresh })
        let transcript = try await client.mediaTranscript(id: "reading-long")
        XCTAssertEqual(transcript.segments.count, 120)
        XCTAssertEqual(transcript.segments[2].timeLabel, "约 01:00")
        let empty = try await client.mediaDetail(id: "empty-results")
        XCTAssertFalse(empty.transcript.available)
        XCTAssertFalse(empty.isActive)
        XCTAssertTrue(empty.summaries.allSatisfy { $0.content == nil && $0.status == .notRequested })
    }

    func testOpaquePathIsEncodedAndLogsDoNotIncludeMediaIdentity() async throws {
        let id = "opaque /?+%value"
        let transport = FixedTransport([HubResponse(data: InboxFixture.data(["media": InboxFixture.detail(id)]), statusCode: 200)])
        let logs = LogRecorder()
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { await logs.record($0) })
        _ = try await client.mediaDetail(id: id)
        let request = await transport.requests.first!
        XCTAssertNil(request.url?.query)
        XCTAssertTrue(request.url!.absoluteString.contains("opaque%20%2F%3F%2B%25value"))
        XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer placeholder")
        let message = await logs.entries.first!.description
        XCTAssertTrue(message.contains("/client/v1/media/{media_id}"))
        XCTAssertFalse(message.contains("opaque"))
    }

    func testMismatchedMediaAndDuplicateSummaryKindsAreRejected() async throws {
        var duplicate = InboxFixture.detail("reading-long")
        var summaries = duplicate["summaries"] as! [[String: Any]]
        summaries[1]["kind"] = "retelling"
        duplicate["summaries"] = summaries
        for payload in [InboxFixture.detail("wrong-id"), duplicate] {
            let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder",
                                       transport: FixedTransport([HubResponse(data: InboxFixture.data(["media": payload]), statusCode: 200)]), log: { _ in })
            do { _ = try await client.mediaDetail(id: "reading-long"); XCTFail("Invalid detail was accepted") }
            catch { XCTAssertEqual(error as? HubClientError, .invalidResponse) }
        }
    }

    @MainActor
    func testFilteringKeepsServerOrderAndSelectionWithoutSecondSorting() async throws {
        let store = InboxStore(reader: FixtureReader())
        await store.refresh()
        XCTAssertEqual(store.visibleItems.map(\.mediaID), ["attention-first", "reading-long", "stale-results", "empty-results"])
        store.select("reading-long")
        store.search = "示例作者"
        XCTAssertEqual(store.selectedID, "reading-long")
        store.filter = .readable
        XCTAssertEqual(store.selectedID, "reading-long")
        store.search = "does-not-match"
        XCTAssertNil(store.selectedID)
        store.search = ""
        XCTAssertEqual(store.selectedID, "reading-long")
        store.filter = .processing
        store.completed = true
        XCTAssertEqual(store.selectedID, "completed-processing")
        XCTAssertEqual(store.visibleItems.count, 1)
        await store.refresh()
        XCTAssertEqual(store.selectedID, "completed-processing")
    }

    @MainActor
    func testTranscriptIsLazyAndReadFailurePreservesExistingDetail() async throws {
        let reader = FixtureReader()
        let store = InboxStore(reader: reader)
        await store.refresh()
        store.select("reading-long")
        store.setDetailVisible(true)
        await waitUntil { store.detail != nil }
        let initialCalls = await reader.transcriptCalls
        XCTAssertEqual(initialCalls, 0)
        store.section = .transcript
        await waitUntil { store.transcript != nil }
        store.section = .retelling
        store.section = .transcript
        let calls = await reader.transcriptCalls
        XCTAssertEqual(calls, 1)
        let oldDetail = store.detail
        await reader.setFailure(true)
        await store.refreshDetail()
        XCTAssertEqual(store.detail, oldDetail)
        XCTAssertNotNil(store.detailError)
        XCTAssertEqual(store.transcript?.segments.count, 120)
        store.setForeground(false)
    }

    @MainActor
    func testTranscriptFailureWaitsForExplicitRetryWhileDetailPolls() async throws {
        let reader = FixtureReader()
        await reader.setTranscriptFailure(true)
        let store = InboxStore(reader: reader, pollInterval: .milliseconds(10), pollLimit: 2)
        await store.refresh()
        store.select("stale-results")
        store.setDetailVisible(true)
        await waitUntil { store.detail != nil }
        store.section = .transcript
        await waitUntil { store.transcriptError != nil && store.pollingPaused }
        let failedCalls = await reader.transcriptCalls
        XCTAssertEqual(failedCalls, 1)
        await reader.setTranscriptFailure(false)
        store.requestTranscript(force: true)
        await waitUntil { store.transcript != nil }
        let retriedCalls = await reader.transcriptCalls
        XCTAssertEqual(retriedCalls, 2)
        XCTAssertNil(store.transcriptError)
        store.setForeground(false)
    }

    @MainActor
    func testPollingIsBoundedStopsInBackgroundAndStopsAtTerminalState() async throws {
        let reader = FixtureReader()
        let store = InboxStore(reader: reader, pollInterval: .milliseconds(10), pollLimit: 2)
        await store.refresh()
        store.select("stale-results")
        store.setDetailVisible(true)
        await waitUntil { store.pollingPaused }
        let bounded = await reader.detailCalls
        XCTAssertEqual(bounded, 3)
        store.setForeground(false)
        try await Task.sleep(for: .milliseconds(50))
        let background = await reader.detailCalls
        XCTAssertEqual(background, bounded)
        await reader.setTerminal()
        store.setForeground(true)
        await waitUntil { store.detail?.isActive == false }
        let terminal = await reader.detailCalls
        try await Task.sleep(for: .milliseconds(50))
        let afterTerminal = await reader.detailCalls
        XCTAssertEqual(terminal, bounded + 1)
        XCTAssertEqual(afterTerminal, terminal)
        store.setForeground(false)
    }

    @MainActor
    func testRead401ClearsCredentialAndPreventsFurtherProtectedRequests() async throws {
        let suite = "SoVoiceTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let credentialStore = MemoryCredentialStore()
        let identity = Data(#"{"api_version":"1","identity":{"identity_id":"device-example","name":"Example","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}"#.utf8)
        let transport = FixedTransport([HubResponse(data: identity, statusCode: 200), HubResponse(data: Data(), statusCode: 401)])
        let session = HubSession(defaults: defaults, credentialStore: credentialStore, transport: transport, log: { _ in })
        try await session.connect(hubURL: "https://hub.example.com", credential: "placeholder")
        for _ in 0..<2 {
            do { _ = try await session.mediaList(); XCTFail("401 must stop reads") }
            catch { XCTAssertEqual(error as? HubClientError, .unauthenticated) }
        }
        let count = await transport.requests.count
        XCTAssertEqual(count, 2)
        let saved = try await credentialStore.load()
        XCTAssertNil(saved)
        XCTAssertEqual(session.state, .configuration(reason: .invalidCredential, hubURL: "https://hub.example.com"))
    }

    @MainActor
    func testBundledTypographyResolvesBothScriptsAndReadingSizes() {
        let previous = ReadingTextSize.current
        defer { ReadingTextSize.current = previous }
        for size in ReadingTextSize.allCases {
            ReadingTextSize.current = size
            XCTAssertEqual(ReadingTextSize.current, size)
            for serif in [false, true] {
                for bold in [false, true] {
                    let font = Typography.font(size: CGFloat(size.rawValue), bold: bold, serif: serif)
                    XCTAssertEqual(font.pointSize, CGFloat(size.rawValue))
                    let line = CTLineCreateWithAttributedString(NSAttributedString(string: "English 中文", attributes: [.font: font]))
                    let names = (CTLineGetGlyphRuns(line) as! [CTRun]).map { run in
                        let attrs = CTRunGetAttributes(run) as NSDictionary
                        return CTFontCopyPostScriptName(attrs[kCTFontAttributeName] as! CTFont) as String
                    }
                    let weight = bold ? "Bold" : "Regular"
                    XCTAssertTrue(names.contains((serif ? "SourceSerif4-" : "SourceSans3-") + weight), "\(names)")
                    XCTAssertTrue(names.contains((serif ? "SourceHanSerifCN-" : "SourceHanSansCN-") + weight), "\(names)")
                }
            }
            XCTAssertNotNil(UIFont(name: "SourceSerif4-It", size: CGFloat(size.rawValue)))
        }
    }

    @MainActor
    func testSummaryMarkdownTablesEmphasisAndUntrustedContent() async throws {
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
        let controller = UIViewController()
        window.rootViewController = controller
        window.makeKeyAndVisible()
        defer { window.isHidden = true }
        let summary = SummaryContentView()
        controller.view.addSubview(summary)
        summary.frame = CGRect(x: 0, y: 0, width: 361, height: 1)
        var rendered = false
        summary.onResize = { rendered = true }
        summary.render("# Same title\n\n中文**粗体。**后续 *italic*\n\n| 名称 | 内容 |\n| --- | --- |\n| **重点** | 数据 |\n\n- item\n[unsafe](javascript:alert)\n<script>alert(1)</script>\n```\nlet x = 1\n```", excludingTitle: "Same title")
        for _ in 0..<500 {
            if rendered { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertTrue(rendered)
        let result = try await summary.evaluateJavaScript("JSON.stringify({strong:[...document.querySelectorAll('strong')].map(n=>n.textContent),tables:document.querySelectorAll('table').length,rows:document.querySelectorAll('tr').length,unsafe:document.querySelectorAll('script,a').length,text:document.body.textContent,size:getComputedStyle(document.body).fontSize,height:document.body.getBoundingClientRect().height})") as! String
        let values = try JSONSerialization.jsonObject(with: Data(result.utf8)) as! [String: Any]
        XCTAssertEqual(values["strong"] as? [String], ["粗体。", "重点"])
        XCTAssertEqual(values["tables"] as? Int, 1)
        XCTAssertEqual(values["rows"] as? Int, 2)
        XCTAssertEqual(values["unsafe"] as? Int, 0)
        XCTAssertFalse((values["text"] as! String).contains("Same title"))
        XCTAssertTrue((values["text"] as! String).contains("let x = 1"))
        XCTAssertGreaterThan(values["height"] as! Double, 200)
    }

    @MainActor
    private func waitUntil(_ condition: @MainActor () -> Bool) async {
        for _ in 0..<200 {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Expected read state did not arrive")
    }

    @MainActor
    private func waitUntilAsync(_ condition: @MainActor () async -> Bool) async {
        for _ in 0..<200 {
            if await condition() { return }
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Expected request did not arrive")
    }
}

final class HubEndpointTests: XCTestCase {
    @MainActor
    func testAcceptsAndNormalizesHTTPSOrigin() throws {
        let endpoint = try HubEndpoint("  https://Hub.Example.com/  ")
        XCTAssertEqual(endpoint.url.absoluteString, "https://hub.example.com")
    }

    @MainActor
    func testRejectsUnsafeHubURLs() {
        for value in [
            "http://hub.example.com",
            "https://user:pass@hub.example.com",
            "https://hub.example.com/private",
            "https://hub.example.com?token=value",
            "not a URL",
        ] {
            XCTAssertThrowsError(try HubEndpoint(value), value)
        }
    }
}

final class HubClientTests: XCTestCase {
    func testCurrentIdentityUsesBearerAndIgnoresUnknownFields() async throws {
        let data = Data(#"""
        {
          "api_version":"1",
          "identity":{
            "identity_id":"device-1",
            "name":"My iPhone",
            "scopes":["media:read","media:import","media:summarize","media:retry","media:complete"],
            "future_identity_field":true
          },
          "future_envelope_field":{"value":1}
        }
        """#.utf8)
        let transport = FixedTransport([HubResponse(data: data, statusCode: 200)])
        let client = try HubClient(
            endpoint: HubEndpoint("https://hub.example.com"),
            credential: "credential-placeholder",
            transport: transport
        )

        let identity = try await client.currentIdentity()

        XCTAssertEqual(identity.identityID, "device-1")
        XCTAssertEqual(identity.name, "My iPhone")
        XCTAssertEqual(
            identity.scopes,
            ["media:read", "media:import", "media:summarize", "media:retry", "media:complete"]
        )
        let requests = await transport.requests
        XCTAssertEqual(requests.first?.url?.path, "/client/v1/me")
        XCTAssertEqual(
            requests.first?.value(forHTTPHeaderField: "Authorization"),
            "Bearer credential-placeholder"
        )
    }

    func testAuthenticationFailuresUseFixedSafeErrors() async throws {
        let unsafeBody = Data(#"""
        {"code":"private_failure","message":"credential-placeholder at https://private.example.test"}
        """#.utf8)
        for (status, expected) in [
            (401, HubClientError.unauthenticated),
            (403, HubClientError.forbidden),
        ] {
            let transport = FixedTransport([HubResponse(data: unsafeBody, statusCode: status)])
            let client = try HubClient(
                endpoint: HubEndpoint("https://hub.example.com"),
                credential: "credential-placeholder",
                transport: transport
            )
            do {
                _ = try await client.currentIdentity()
                XCTFail("Expected HTTP \(status) to fail")
            } catch let error as HubClientError {
                XCTAssertEqual(error, expected)
                XCTAssertFalse(error.localizedDescription.contains("credential-placeholder"))
                XCTAssertFalse(error.localizedDescription.contains("private.example.test"))
            }
        }
    }

    func testCurrentIdentityRequiresIdentityIDAndMinimumScopes() async throws {
        let missingIdentityID = Data(#"""
        {"api_version":"1","identity":{"identity_id":"","name":"Device","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}
        """#.utf8)
        let missingScope = Data(#"""
        {"api_version":"1","identity":{"identity_id":"device-1","name":"Device","scopes":["media:read"]}}
        """#.utf8)

        for (data, expected) in [
            (missingIdentityID, HubClientError.invalidResponse),
            (missingScope, HubClientError.forbidden),
        ] {
            let client = try HubClient(
                endpoint: HubEndpoint("https://hub.example.com"),
                credential: "credential-placeholder",
                transport: FixedTransport([HubResponse(data: data, statusCode: 200)])
            )
            do {
                _ = try await client.currentIdentity()
                XCTFail("Expected invalid identity to fail")
            } catch let error as HubClientError {
                XCTAssertEqual(error, expected)
            }
        }
    }

    func testRevokeReusesOperationKeyAndLogsOnlySafeMetadata() async throws {
        let transport = FixedTransport([
            HubResponse(data: Data(), statusCode: 204),
            HubResponse(data: Data(), statusCode: 204),
        ])
        let logs = LogRecorder()
        let client = try HubClient(
            endpoint: HubEndpoint("https://private.example.test"),
            credential: "credential-placeholder",
            transport: transport,
            log: { entry in await logs.record(entry) }
        )
        let operationKey = try IdempotencyKey("same-operation-key")

        try await client.revokeCurrentIdentity(idempotencyKey: operationKey)
        try await client.revokeCurrentIdentity(idempotencyKey: operationKey)

        let requests = await transport.requests
        XCTAssertEqual(requests.count, 2)
        XCTAssertEqual(
            Set(requests.compactMap { $0.value(forHTTPHeaderField: "Idempotency-Key") }),
            ["same-operation-key"]
        )
        let renderedLogs = await logs.entries.map(\.description).joined(separator: "\n")
        XCTAssertTrue(renderedLogs.contains("DELETE /client/v1/me status=204"))
        XCTAssertFalse(renderedLogs.contains("private.example.test"))
        XCTAssertFalse(renderedLogs.contains("credential-placeholder"))
        XCTAssertFalse(renderedLogs.contains("same-operation-key"))
    }
}

final class KeychainCredentialStoreTests: XCTestCase {
    func testCredentialCanBeAddedReadAndDeleted() async throws {
        let store = KeychainCredentialStore(
            service: "io.github.soso-li.sovoice.tests.\(UUID().uuidString)"
        )
        try? await store.delete()

        let initial = try await store.load()
        XCTAssertNil(initial)
        try await store.save("credential-placeholder")
        let saved = try await store.load()
        XCTAssertEqual(saved, "credential-placeholder")
        try await store.delete()
        let deleted = try await store.load()
        XCTAssertNil(deleted)
    }
}

final class HubSessionTests: XCTestCase {
    @MainActor
    func testRestoreAndConnectCannotMutateCredentialsConcurrently() async throws {
        let suiteName = "SoVoiceTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }
        defaults.set("https://hub.example.com", forKey: HubSession.hubURLKey)
        let store = MemoryCredentialStore("stored-placeholder")
        let transport = DelayedRestoreTransport()
        let session = HubSession(defaults: defaults, credentialStore: store, transport: transport, log: { _ in })
        let restoring = Task { await session.restore() }
        while !(await transport.restoreStarted) { await Task.yield() }
        do {
            try await session.connect(hubURL: "https://hub.example.com", credential: "new-placeholder")
            XCTFail("Concurrent credential mutation must be rejected")
        } catch {
            XCTAssertEqual(error as? HubClientError, .sessionBusy)
        }
        await transport.rejectRestore()
        await restoring.value
        try await session.connect(hubURL: "https://hub.example.com", credential: "new-placeholder")
        let credential = try await store.load()
        XCTAssertEqual(credential, "new-placeholder")
        guard case .authenticated = session.state else { return XCTFail("New connection should be retained") }
    }

    @MainActor
    func testConfigurationPersistsOnlyAfterIdentityValidation() async throws {
        let suiteName = "SoVoiceTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let store = MemoryCredentialStore()
        let identityData = Data(#"""
        {"api_version":"1","identity":{"identity_id":"device-1","name":"My iPhone","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}
        """#.utf8)
        let transport = FixedTransport([
            HubResponse(data: Data(#"{"code":"insufficient_scope","message":"safe"}"#.utf8), statusCode: 403),
            HubResponse(data: identityData, statusCode: 200),
        ])
        let session = HubSession(
            defaults: defaults,
            credentialStore: store,
            transport: transport,
            log: { _ in }
        )

        do {
            try await session.connect(
                hubURL: "https://hub.example.com",
                credential: "first-placeholder"
            )
            XCTFail("Expected validation failure")
        } catch {
            XCTAssertEqual(error as? HubClientError, .forbidden)
        }
        XCTAssertNil(defaults.string(forKey: HubSession.hubURLKey))
        let credentialAfterFailure = try await store.load()
        XCTAssertNil(credentialAfterFailure)

        try await session.connect(
            hubURL: "https://hub.example.com/",
            credential: "second-placeholder"
        )

        XCTAssertEqual(defaults.string(forKey: HubSession.hubURLKey), "https://hub.example.com")
        let savedCredential = try await store.load()
        XCTAssertEqual(savedCredential, "second-placeholder")
        XCTAssertEqual(
            session.state,
            .authenticated(Identity(
                identityID: "device-1",
                name: "My iPhone",
                scopes: ["media:read", "media:import", "media:summarize", "media:retry", "media:complete"]
            ))
        )
    }

    @MainActor
    func testRestoreSeparatesInvalidScopeAndOfflineStates() async throws {
        let hubURL = "https://hub.example.com"
        let unsafeBody = Data(#"{"code":"failure","message":"do not expose"}"#.utf8)

        let invalidCredential = try await makeStoredSession(
            hubURL: hubURL,
            transport: FixedTransport([HubResponse(data: unsafeBody, statusCode: 401)])
        )
        await invalidCredential.session.restore()
        XCTAssertEqual(
            invalidCredential.session.state,
            .configuration(reason: .invalidCredential, hubURL: hubURL)
        )
        let credentialAfter401 = try await invalidCredential.store.load()
        XCTAssertNil(credentialAfter401)
        XCTAssertEqual(invalidCredential.defaults.string(forKey: HubSession.hubURLKey), hubURL)

        let insufficientScope = try await makeStoredSession(
            hubURL: hubURL,
            transport: FixedTransport([HubResponse(data: unsafeBody, statusCode: 403)])
        )
        await insufficientScope.session.restore()
        XCTAssertEqual(
            insufficientScope.session.state,
            .configuration(reason: .insufficientScope, hubURL: hubURL)
        )
        let credentialAfter403 = try await insufficientScope.store.load()
        XCTAssertEqual(credentialAfter403, "stored-placeholder")

        let offline = try await makeStoredSession(
            hubURL: hubURL,
            transport: ErrorTransport(code: .notConnectedToInternet)
        )
        await offline.session.restore()
        XCTAssertEqual(
            offline.session.state,
            .configuration(reason: .offline, hubURL: hubURL)
        )
        let offlineCredential = try await offline.store.load()
        XCTAssertEqual(offlineCredential, "stored-placeholder")
        XCTAssertEqual(offline.defaults.string(forKey: HubSession.hubURLKey), hubURL)
    }

    @MainActor
    func testSignOutClearsOnlyAfterConfirmationOrExplicitLocalClear() async throws {
        let hubURL = "https://hub.example.com"
        let identityData = Data(#"""
        {"api_version":"1","identity":{"identity_id":"device-1","name":"My iPhone","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}
        """#.utf8)
        let confirmed = try await makeStoredSession(
            hubURL: hubURL,
            transport: SequenceTransport([
                .response(HubResponse(data: identityData, statusCode: 200)),
                .response(HubResponse(data: Data(), statusCode: 204)),
            ])
        )
        await confirmed.session.restore()
        try await confirmed.session.signOut(
            idempotencyKey: IdempotencyKey("sign-out-operation")
        )
        XCTAssertNil(confirmed.defaults.string(forKey: HubSession.hubURLKey))
        let confirmedCredential = try await confirmed.store.load()
        XCTAssertNil(confirmedCredential)
        XCTAssertEqual(
            confirmed.session.state,
            .configuration(reason: .firstRun, hubURL: "")
        )

        let offline = try await makeStoredSession(
            hubURL: hubURL,
            transport: SequenceTransport([
                .response(HubResponse(data: identityData, statusCode: 200)),
                .failure(.notConnectedToInternet),
            ])
        )
        await offline.session.restore()
        do {
            try await offline.session.signOut(
                idempotencyKey: IdempotencyKey("offline-sign-out-operation")
            )
            XCTFail("Expected offline sign-out failure")
        } catch {
            XCTAssertEqual(error as? HubClientError, .networkUnavailable)
        }
        XCTAssertEqual(offline.defaults.string(forKey: HubSession.hubURLKey), hubURL)
        let retainedCredential = try await offline.store.load()
        XCTAssertEqual(retainedCredential, "stored-placeholder")

        let webURL = try await offline.session.clearLocallyAfterUnconfirmedRevocation()
        XCTAssertEqual(webURL?.absoluteString, hubURL)
        XCTAssertNil(offline.defaults.string(forKey: HubSession.hubURLKey))
        let clearedCredential = try await offline.store.load()
        XCTAssertNil(clearedCredential)
    }

    @MainActor
    func testSignOutWithAlreadyInvalidCredentialReturnsToReauthentication() async throws {
        let hubURL = "https://hub.example.com"
        let identityData = Data(#"""
        {"api_version":"1","identity":{"identity_id":"device-1","name":"My iPhone","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}
        """#.utf8)
        let stored = try await makeStoredSession(
            hubURL: hubURL,
            transport: SequenceTransport([
                .response(HubResponse(data: identityData, statusCode: 200)),
                .response(HubResponse(data: Data(), statusCode: 401)),
            ])
        )
        await stored.session.restore()

        try await stored.session.signOut(idempotencyKey: IdempotencyKey("sign-out-operation"))

        XCTAssertEqual(
            stored.session.state,
            .configuration(reason: .invalidCredential, hubURL: hubURL)
        )
        let credential = try await stored.store.load()
        XCTAssertNil(credential)
        XCTAssertEqual(stored.defaults.string(forKey: HubSession.hubURLKey), hubURL)
    }

    @MainActor
    func testCredentialDeletionFailureIsReportedWithoutDroppingHubURL() async throws {
        let hubURL = "https://hub.example.com"
        let suiteName = "SoVoiceTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }
        defaults.set(hubURL, forKey: HubSession.hubURLKey)
        let store = FailingDeleteCredentialStore()
        let session = HubSession(
            defaults: defaults,
            credentialStore: store,
            transport: FixedTransport([HubResponse(data: Data(), statusCode: 401)]),
            log: { _ in }
        )

        await session.restore()

        XCTAssertEqual(
            session.state,
            .configuration(reason: .credentialCleanupFailed, hubURL: hubURL)
        )
        do {
            try await session.clearLocallyAfterUnconfirmedRevocation()
            XCTFail("Expected credential cleanup failure")
        } catch let error as HubClientError {
            XCTAssertEqual(error, .credentialCleanupFailed)
        }
        XCTAssertEqual(defaults.string(forKey: HubSession.hubURLKey), hubURL)
        let credential = try await store.load()
        XCTAssertEqual(credential, "stored-placeholder")
    }

    func testDeviceInvitationRejectsMalformedAndInsecureLinks() throws {
        let token = "sovoice_pair_" + String(repeating: "a", count: 43)
        let prefix = "io.github.soso-li.sovoice://connect?hub="
        XCTAssertEqual(try DeviceInvitation(prefix + "https%3A%2F%2Fhub.example.com#" + token).endpoint.url.host, "hub.example.com")
        for value in [prefix + "http%3A%2F%2Fhub.example.com#" + token,
                      prefix + "https%3A%2F%2Fu%3Ap%40hub.example.com#" + token,
                      prefix + "https%3A%2F%2Fhub.example.com&hub=https%3A%2F%2Fother.example#" + token,
                      prefix + "https%3A%2F%2Fhub.example.com#short",
                      "https://hub.example.com/#" + token] {
            XCTAssertThrowsError(try DeviceInvitation(value))
        }
    }

    @MainActor
    func testInvitationConnectionAndOfflineRecoveryPreserveCredentials() async throws {
        let defaults = UserDefaults(suiteName: "SoVoiceTests.\(UUID().uuidString)")!
        let store = MemoryCredentialStore("old-credential")
        defaults.set("https://old.example.com", forKey: HubSession.hubURLKey)
        let identityData = Data(#"{"api_version":"1","identity":{"identity_id":"paired","name":"My Phone","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}"#.utf8)
        let transport = SequenceTransport([
            .response(HubResponse(data: Data(), statusCode: 410)),
            .response(HubResponse(data: Data(#"{"credential":"sovoice_client_synthetic"}"#.utf8), statusCode: 201)),
            .response(HubResponse(data: identityData, statusCode: 200)),
            .failure(.notConnectedToInternet),
            .response(HubResponse(data: identityData, statusCode: 200)),
        ])
        let session = HubSession(defaults: defaults, credentialStore: store, transport: transport, log: { _ in })
        let invitation = try DeviceInvitation("io.github.soso-li.sovoice://connect?hub=https%3A%2F%2Fhub.example.com#sovoice_pair_" + String(repeating: "a", count: 43))
        do { try await session.connect(invitation: invitation); XCTFail("Expired invite must fail") }
        catch { XCTAssertEqual(error as? HubClientError, .invitationUnavailable) }
        let old = try await store.load()
        XCTAssertEqual(old, "old-credential")
        XCTAssertEqual(defaults.string(forKey: HubSession.hubURLKey), "https://old.example.com")
        try await session.connect(invitation: invitation)
        let paired = try await store.load()
        XCTAssertEqual(paired, "sovoice_client_synthetic")
        await session.restore()
        XCTAssertEqual(session.state, .configuration(reason: .offline, hubURL: "https://hub.example.com"))
        await session.restore()
        guard case .authenticated = session.state else { return XCTFail("Retry should reconnect without pairing") }
        let restored = try await store.load()
        XCTAssertEqual(restored, paired)
    }

    @MainActor
    private func makeStoredSession(
        hubURL: String,
        transport: any HubTransport
    ) async throws -> (session: HubSession, defaults: UserDefaults, store: MemoryCredentialStore) {
        let defaults = UserDefaults(suiteName: "SoVoiceTests.\(UUID().uuidString)")!
        defaults.set(hubURL, forKey: HubSession.hubURLKey)
        let store = MemoryCredentialStore("stored-placeholder")
        return (
            HubSession(
                defaults: defaults,
                credentialStore: store,
                transport: transport,
                log: { _ in }
            ),
            defaults,
            store
        )
    }

}

private actor MutationTransport: HubTransport {
    private(set) var writes: [URLRequest] = []
    var failNext = true
    private var legacyHub = false
    private var completed: Set<String> = []
    func setFailNext(_ value: Bool) { failNext = value }
    func setLegacyHub() { legacyHub = true }
    func send(_ request: URLRequest) async throws -> HubResponse {
        let path = request.url!.path
        if request.httpMethod == "GET" {
            if path == "/client/v1/media" {
                let items = ["attention-first", "reading-long", "stale-results", "empty-results"].map {
                    adapted(InboxFixture.item($0, completedIDs: completed))
                }
                return HubResponse(data: InboxFixture.data(["media": items]), statusCode: 200)
            }
            if path.hasSuffix("/transcript") { return InboxFixture.response(path: path) }
            return HubResponse(data: InboxFixture.data(["media": detail(String(path.split(separator: "/")[3]))]), statusCode: 200)
        }
        writes.append(request)
        if failNext { failNext = false; throw URLError(.networkConnectionLost) }
        try await Task.sleep(for: .milliseconds(40))
        let id = String(path.split(separator: "/")[3])
        if path.hasSuffix("/complete") { completed.insert(id) }
        if path.hasSuffix("/uncomplete") { completed.remove(id) }
        return HubResponse(data: InboxFixture.data(["media": detail(id), "reused": false]), statusCode: 200)
    }
    private func detail(_ id: String) -> [String: Any] {
        var detail = InboxFixture.detail(id, completedIDs: completed)
        detail["item"] = adapted(detail["item"] as! [String: Any])
        return detail
    }
    // Older Hubs never offer uncomplete.
    private func adapted(_ item: [String: Any]) -> [String: Any] {
        guard legacyHub else { return item }
        var item = item
        item["allowed_actions"] = (item["allowed_actions"] as? [String] ?? []).filter { $0 != "uncomplete" }
        return item
    }
}

final class MediaMutationTests: XCTestCase {
    func testUploadExpiryAcceptsHubFractionalSecondsAndRejectsInvalidDates() async throws {
        for expiry in ["2030-01-01T00:00:00.995683+00:00", "2030-01-01T00:00:00Z", "invalid"] {
            let response = HubResponse(data: InboxFixture.data(["upload": ["upload_id": "expiry-example", "chunk_size": 3, "next_offset": 0, "expires_at": expiry]]), statusCode: 200)
            let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: FixedTransport([response]), log: { _ in })
            do {
                let upload = try await client.createUpload(filename: "sample.wav", size: 5, contentType: "audio/wav", key: IdempotencyKey())
                XCTAssertNotEqual(expiry, "invalid")
                XCTAssertEqual(upload.expiresAt, expiry)
            } catch {
                XCTAssertEqual(expiry, "invalid")
                XCTAssertEqual(error as? HubClientError, .invalidResponse)
            }
        }
    }

    func testUploadRangesAndKeysFollowHubOffsets() async throws {
        func upload(_ offset: Int) -> HubResponse {
            HubResponse(data: InboxFixture.data(["upload": ["upload_id": "opaque/example", "chunk_size": 3, "next_offset": offset, "expires_at": "2030-01-01T00:00:00Z"]]), statusCode: 200)
        }
        let transport = FixedTransport([upload(0), upload(3), upload(3), HubResponse(data: Data(), statusCode: 204)])
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let created = try await client.createUpload(filename: "sample.wav", size: 5, contentType: "audio/wav", key: IdempotencyKey())
        XCTAssertEqual(created.chunkSize, 3)
        let key = IdempotencyKey()
        for _ in 0..<2 {
            let accepted = try await client.uploadChunk(id: created.uploadID, data: Data([1, 2, 3]), offset: 0, total: 5, key: key)
            XCTAssertEqual(accepted.nextOffset, 3)
        }
        try await client.cancelUpload(id: created.uploadID, key: IdempotencyKey())
        let requests = await transport.requests
        XCTAssertEqual(requests[1].value(forHTTPHeaderField: "Content-Range"), "bytes 0-2/5")
        XCTAssertEqual(requests[1].httpBody, requests[2].httpBody)
        XCTAssertEqual(requests[1].value(forHTTPHeaderField: "Idempotency-Key"), requests[2].value(forHTTPHeaderField: "Idempotency-Key"))
        XCTAssertTrue(requests[1].url!.absoluteString.contains("opaque%2Fexample"))
        XCTAssertTrue(requests.allSatisfy { $0.value(forHTTPHeaderField: "Idempotency-Key") != nil })
    }

    @MainActor
    func testFileUploadResumesLostRangeWithoutCreatingSecondSession() async throws {
        func upload(_ offset: Int) -> HubResponse {
            HubResponse(data: InboxFixture.data(["upload": ["upload_id": "file-example", "chunk_size": 3, "next_offset": offset, "expires_at": "2030-01-01T00:00:00Z"]]), statusCode: 200)
        }
        let transport = FixedTransport([upload(0), HubResponse(data: Data(), statusCode: 503), upload(3), upload(5),
            HubResponse(data: InboxFixture.data(["media": InboxFixture.detail("reading-long"), "reused": true]), statusCode: 200)])
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let controller = MediaImportViewController(writer: client, onImported: { _ in })
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".wav")
        try Data([1, 2, 3, 4, 5]).write(to: file)
        defer { try? FileManager.default.removeItem(at: file) }
        do { _ = try await controller.sendFile(file); XCTFail("Expected first range failure") }
        catch { XCTAssertEqual(error as? HubClientError, .server(status: 503, code: "http_503")) }
        let result = try await controller.sendFile(file)
        XCTAssertTrue(result.reused)
        let requests = await transport.requests
        XCTAssertEqual(requests.count, 5)
        XCTAssertEqual(requests[1].httpBody, requests[2].httpBody)
        XCTAssertEqual(requests[1].value(forHTTPHeaderField: "Idempotency-Key"), requests[2].value(forHTTPHeaderField: "Idempotency-Key"))
        XCTAssertEqual(requests[3].value(forHTTPHeaderField: "Content-Range"), "bytes 3-4/5")
        XCTAssertEqual(requests[3].httpBody, Data([4, 5]))
        XCTAssertEqual(try Data(contentsOf: file), Data([1, 2, 3, 4, 5]))
    }

    func testMutationErrorsDoNotAutomaticallyReplayAndHaveSafeMessages() async throws {
        for status in [401, 403, 409, 413, 503] {
            let transport = FixedTransport([HubResponse(data: Data(#"{"code":"safe_code","message":"private diagnostic"}"#.utf8), statusCode: status)])
            let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
            do { _ = try await client.mutate(.summary(id: "reading-long", kind: "standard"), key: IdempotencyKey()); XCTFail("Expected failure") }
            catch { XCTAssertFalse(error.localizedDescription.contains("private diagnostic")) }
            let count = await transport.requests.count
            XCTAssertEqual(count, 1)
        }
    }

    @MainActor
    func testExplicitRetryKeepsKeyOldResultsAndSuppressesDoubleClick() async throws {
        let transport = MutationTransport()
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let store = InboxStore(reader: client)
        await store.refresh()
        store.select("reading-long")
        store.setDetailVisible(true)
        for _ in 0..<100 where store.detail == nil { await Task.yield() }
        let previous = store.detail
        XCTAssertNotNil(previous)
        await store.perform(.summary(id: "reading-long", kind: "standard"))
        XCTAssertNotNil(store.mutationError)
        XCTAssertEqual(store.detail, previous)
        let retry = Task { await store.perform(.summary(id: "reading-long", kind: "standard")) }
        for _ in 0..<100 where !store.isMutating { await Task.yield() }
        await store.perform(.summary(id: "reading-long", kind: "standard"))
        await retry.value
        let writes = await transport.writes
        XCTAssertEqual(writes.count, 2)
        XCTAssertEqual(writes[0].value(forHTTPHeaderField: "Idempotency-Key"), writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        XCTAssertEqual(store.detail?.summaries, previous?.summaries)
        store.setForeground(false)
    }

    @MainActor
    func testCompleteWaitsForConfirmationAndDoesNotWrap() async throws {
        let transport = MutationTransport()
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let store = InboxStore(reader: client)
        await store.refresh()
        store.select("empty-results")
        store.setDetailVisible(true)
        for _ in 0..<100 where store.detail == nil { await Task.yield() }
        await store.perform(.complete(id: "empty-results"))
        XCTAssertEqual(store.selectedID, "empty-results")
        await store.perform(.complete(id: "empty-results"))
        XCTAssertNil(store.selectedID)
        XCTAssertFalse(store.visibleItems.isEmpty, "Earlier entries remain, but completion must not wrap")
        store.setForeground(false)
    }

    @MainActor
    func testDetailOpensTheFirstResultThatHasContent() throws {
        func item(_ results: [String]) throws -> MediaListItem {
            var value = InboxFixture.item("reading-long")
            value["available_results"] = results
            return try JSONDecoder().decode(MediaListItem.self, from: InboxFixture.data(value))
        }
        XCTAssertEqual(InboxStore.defaultSection(for: try item(["transcript", "retelling", "standard"])), .retelling)
        XCTAssertEqual(InboxStore.defaultSection(for: try item(["transcript", "standard"])), .standard)
        XCTAssertEqual(InboxStore.defaultSection(for: try item(["chapter", "transcript"])), .chapter)
        XCTAssertEqual(InboxStore.defaultSection(for: try item(["transcript"])), .transcript)
        XCTAssertEqual(InboxStore.defaultSection(for: try item([])), .retelling)
        XCTAssertEqual(InboxStore.defaultSection(for: nil), .retelling)
    }

    func testCardDatesAreRelative() throws {
        let now = ISO8601DateFormatter().date(from: "2026-09-11T00:00:00Z")!
        XCTAssertEqual(relativeDateLabel("2026-09-08T00:00:00Z", now: now), "3天前")
        XCTAssertEqual(relativeDateLabel("2026-09-10T12:00:00.250Z", now: now), "11小时前")
        XCTAssertNil(relativeDateLabel("not a date", now: now))
    }

    func testClockLabelsShowHoursOnlyWhenNeeded() throws {
        XCTAssertEqual(clockLabel(330, padMinutes: true), "05:30")
        XCTAssertEqual(clockLabel(330, padMinutes: false), "5:30")
        XCTAssertEqual(clockLabel(4_500, padMinutes: true), "1:15:00")
        let item = try JSONDecoder().decode(MediaListItem.self, from: InboxFixture.data(InboxFixture.item("reading-long")))
        XCTAssertEqual(item.durationLabel, "2:00:00")
        let segment = try JSONDecoder().decode(TranscriptSegment.self, from: InboxFixture.data([
            "index": 0, "start_ms": 4_530_000, "end_ms": 4_560_000, "approximate": true, "text": "示例",
        ]))
        XCTAssertEqual(segment.timeLabel, "约 1:15:30")
        // Hour labels stay recognizable as seek targets.
        XCTAssertEqual(SourcePlayback.timestamps(in: segment.timeLabel!).map(\.1), [4_530_000])
    }

    func testUncompleteUsesClientRouteWithIdempotencyKey() async throws {
        let transport = FixedTransport([HubResponse(data: InboxFixture.data(["media": InboxFixture.detail("reading-long"), "reused": false]), statusCode: 200)])
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let key = IdempotencyKey()
        let result = try await client.mutate(.uncomplete(id: "reading-long"), key: key)
        XCTAssertFalse(result.media.item.isCompleted)
        let request = await transport.requests.first!
        XCTAssertEqual(request.httpMethod, "POST")
        XCTAssertEqual(request.url?.path, "/client/v1/media/reading-long/uncomplete")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Idempotency-Key"), key.rawValue)
    }

    @MainActor
    func testUndoRestoresCompletedItemAndReusesKeyAfterFailure() async throws {
        let transport = MutationTransport()
        await transport.setFailNext(false)
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let store = InboxStore(reader: client)
        var reopened = 0
        store.onOpenSelection = { reopened += 1 }
        await store.refresh()
        store.select("reading-long")
        store.setDetailVisible(true)
        for _ in 0..<100 where store.detail == nil { await Task.yield() }
        await store.perform(.complete(id: "reading-long"))
        XCTAssertEqual(store.selectedID, "stale-results")
        XCTAssertEqual(store.undoableCompletion?.mediaID, "reading-long")
        await transport.setFailNext(true)
        await store.undoCompletion()
        XCTAssertEqual(store.failedMutation, .uncomplete(id: "reading-long"))
        XCTAssertNotNil(store.mutationError)
        store.dismissUndo()
        XCTAssertNotNil(store.undoableCompletion, "A failed undo must stay retryable")
        await store.retryMutation()
        XCTAssertEqual(store.selectedID, "reading-long")
        XCTAssertEqual(reopened, 1)
        XCTAssertNil(store.undoableCompletion)
        XCTAssertNil(store.mutationError)
        XCTAssertFalse(store.items.first { $0.mediaID == "reading-long" }!.isCompleted)
        let undos = await transport.writes.filter { $0.url!.path.hasSuffix("/uncomplete") }
        XCTAssertEqual(undos.count, 2)
        XCTAssertEqual(undos[0].value(forHTTPHeaderField: "Idempotency-Key"), undos[1].value(forHTTPHeaderField: "Idempotency-Key"))
        store.setForeground(false)
    }

    @MainActor
    func testCompletedItemMovesBackAndSelectionAdvances() async throws {
        let transport = MutationTransport()
        await transport.setFailNext(false)
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let store = InboxStore(reader: client)
        await store.refresh()
        store.select("reading-long")
        store.setDetailVisible(true)
        for _ in 0..<100 where store.detail == nil { await Task.yield() }
        await store.perform(.complete(id: "reading-long"))
        for _ in 0..<100 where store.detail?.item.mediaID != "stale-results" { await Task.yield() }
        await store.perform(.complete(id: "stale-results"))
        store.completed = true
        XCTAssertEqual(store.visibleItems.map(\.mediaID), ["reading-long", "stale-results"])
        store.select("reading-long")
        for _ in 0..<100 where store.detail?.item.mediaID != "reading-long" { await Task.yield() }
        await store.perform(.uncomplete(id: "reading-long"))
        XCTAssertEqual(store.selectedID, "stale-results")
        XCTAssertEqual(store.notice, "已移回未完成")
        XCTAssertFalse(store.items.first { $0.mediaID == "reading-long" }!.isCompleted)
        store.setForeground(false)
    }

    @MainActor
    func testLegacyHubOffersNoUndoOrMoveBack() async throws {
        let transport = MutationTransport()
        await transport.setFailNext(false)
        await transport.setLegacyHub()
        let client = try HubClient(endpoint: HubEndpoint("https://hub.example.com"), credential: "placeholder", transport: transport, log: { _ in })
        let store = InboxStore(reader: client)
        await store.refresh()
        store.select("reading-long")
        store.setDetailVisible(true)
        for _ in 0..<100 where store.detail == nil { await Task.yield() }
        await store.perform(.complete(id: "reading-long"))
        XCTAssertNil(store.undoableCompletion)
        store.completed = true
        for _ in 0..<100 where store.detail?.item.mediaID != "reading-long" { await Task.yield() }
        await store.perform(.uncomplete(id: "reading-long"))
        let writes = await transport.writes
        XCTAssertFalse(writes.contains { $0.url!.path.hasSuffix("/uncomplete") })
        store.setForeground(false)
    }
}

final class SourcePlaybackTests: XCTestCase {
    private func detail(stale: Bool = false, timeline: Bool = true, kind: String = "youtube") throws -> MediaDetail {
        var value = InboxFixture.detail("reading-long")
        var item = value["item"] as! [String: Any]
        item["source"] = ["kind": kind, "canonical_url": "https://www.youtube.com/watch?v=M7lc1UVf-VE", "playback_id": "M7lc1UVf-VE"]
        value["item"] = item
        var metadata = value["transcript"] as! [String: Any]
        metadata["timeline_available"] = timeline
        value["transcript"] = metadata
        var summaries = value["summaries"] as! [[String: Any]]
        for index in summaries.indices { summaries[index]["needs_refresh"] = stale }
        value["summaries"] = summaries
        return try JSONDecoder().decode(MediaDetail.self, from: InboxFixture.data(value))
    }

    func testTimestampEligibilityAndMalformedText() throws {
        let current = try detail()
        XCTAssertTrue(SourcePlayback.canSeek(milliseconds: 1500, detail: current, section: .transcript))
        XCTAssertTrue(SourcePlayback.canSeek(milliseconds: 120_000, detail: current, section: .chapter))
        XCTAssertFalse(SourcePlayback.canSeek(milliseconds: 120_000, detail: current, section: .standard))
        XCTAssertFalse(SourcePlayback.canSeek(milliseconds: -1, detail: current, section: .retelling))
        XCTAssertFalse(SourcePlayback.canSeek(milliseconds: Int.max, detail: current, section: .retelling))
        XCTAssertFalse(SourcePlayback.canSeek(milliseconds: 1000, detail: try detail(stale: true), section: .chapter))
        XCTAssertFalse(SourcePlayback.canSeek(milliseconds: 1000, detail: try detail(timeline: false), section: .transcript))
        XCTAssertFalse(SourcePlayback.canSeek(milliseconds: 1000, detail: try detail(kind: "upload"), section: .transcript))
        let values = SourcePlayback.timestamps(in: "00:30 [1:02:03] 90:00 -00:15 00:99 01:02:999").map(\.1)
        XCTAssertEqual(values, [30_000, 3_723_000, 5_400_000])
    }

    func testOnlyOfficialSourcesAndExplicitBilibiliSeekAutoplay() {
        let upload = MediaSource(kind: "upload", canonicalURL: nil, playbackID: nil)
        XCTAssertNil(SourcePlayback.externalURL(upload))
        for url in ["javascript:alert(1)", "https://attacker.example/video", "https://user:secret@youtube.com/watch?v=example"] {
            XCTAssertNil(SourcePlayback.externalURL(MediaSource(kind: "youtube", canonicalURL: url, playbackID: "M7lc1UVf-VE")))
        }
        XCTAssertFalse(SourcePlayback.supported(MediaSource(kind: "youtube", canonicalURL: nil, playbackID: "';alert(1)//")))
        let initial = URLComponents(url: SourcePlayback.bilibiliURL(id: "BV1B7411m7LV", seconds: nil), resolvingAgainstBaseURL: false)!
        XCTAssertEqual(initial.queryItems?.first { $0.name == "autoplay" }?.value, "0")
        XCTAssertNil(initial.queryItems?.first { $0.name == "t" })
        let seek = SourcePlayback.bilibiliURL(id: "BV1B7411m7LV", seconds: 1.5)
        XCTAssertTrue(seek.absoluteString.contains("autoplay=1"))
        XCTAssertTrue(seek.absoluteString.contains("t=1.5"))
        XCTAssertEqual(seek, SourcePlayback.bilibiliURL(id: "BV1B7411m7LV", seconds: 1.5))
    }

    @MainActor
    func testPlayerTerminationOffersRecoveryAndStopReleasesWebView() {
        let player = SourcePlayerView()
        player.configure(MediaSource(kind: "youtube", canonicalURL: "https://www.youtube.com/watch?v=M7lc1UVf-VE", playbackID: "M7lc1UVf-VE"))
        let holder = player.arrangedSubviews[0]
        XCTAssertTrue(holder.subviews.isEmpty, "A hidden player must not load")
        player.setActive(true)
        guard let web = holder.subviews.first as? WKWebView else { return XCTFail("No player") }
        player.webViewWebContentProcessDidTerminate(web)
        XCTAssertTrue(player.statusText.contains("阅读内容仍保留"))
        player.stop()
        XCTAssertTrue(holder.subviews.isEmpty)
        player.configure(MediaSource(kind: "upload", canonicalURL: nil, playbackID: nil))
        XCTAssertEqual(player.statusText, "原始媒体未保留")
        XCTAssertTrue(holder.subviews.isEmpty)
        XCTAssertTrue(SourcePlayback.errorMessage(153).contains("身份"))
        XCTAssertTrue(SourcePlayback.errorMessage(100).contains("不可用"))
    }
}
