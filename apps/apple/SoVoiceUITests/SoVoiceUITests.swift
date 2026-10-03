import XCTest

final class SoVoiceUITests: XCTestCase {
    @MainActor
    func testReturnConnectsFromCredentialField() {
        let app = launch(scenario: "success")
        let credential = app.secureTextFields["device-credential"]
        press(credential)
        credential.typeText("placeholder\r")
        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 3))
    }

    @MainActor
    func testConfigurationSuccessAndLogout() {
        let app = launch(scenario: "success")
        configure(app)

        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 3))
        XCTAssertTrue(app.staticTexts["还没有媒体内容"].exists)
        record(app, name: "connected")

        press(app.buttons["library-more"])
        press(app.buttons["断开此设备…"])
        XCTAssertTrue(app.alerts["断开此设备？"].waitForExistence(timeout: 3))
        record(app, name: "disconnect-confirmation")
        press(app.alerts.buttons["取消"])
        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 3))
        disconnect(app)
        XCTAssertTrue(app.staticTexts["连接你的 SoVoice"].waitForExistence(timeout: 3))
        record(app, name: "signed-out")
    }

    @MainActor
    func testImportReuseSummaryAndCompletion() {
        let app = launch(scenario: "inbox-writes")
        configure(app)
        XCTAssertTrue(app.buttons["import-media"].waitForExistence(timeout: 5))
        press(app.buttons["import-media"])
        let field = app.textFields["import-url"]
        XCTAssertTrue(field.waitForExistence(timeout: 3))
        press(field)
        field.typeText("https://www.youtube.com/watch?v=example")
        press(app.buttons["import-submit"])
        XCTAssertTrue(app.staticTexts["media-title"].waitForExistence(timeout: 5))
        XCTAssertTrue(readingBody(app).waitForExistence(timeout: 5))
        // A readable result is regenerated from the menu and only after a confirmation.
        XCTAssertFalse(app.buttons["request-summary"].exists)
        press(app.buttons["media-more"])
        press(app.buttons["重新生成转述摘要…"])
        let confirm = app.alerts.buttons["重新生成"]
        XCTAssertTrue(confirm.waitForExistence(timeout: 3))
        press(confirm)
        XCTAssertTrue(app.staticTexts["result-status"].waitForExistence(timeout: 3))
        let queued = NSPredicate(format: "label CONTAINS %@", "排队中")
        expectation(for: queued, evaluatedWith: app.staticTexts["result-status"])
        waitForExpectations(timeout: 5)
        record(app, name: "summary-updating-old-content")
        press(app.buttons["complete-media"])
        let next = NSPredicate(format: "label == %@", "旧结果仍可阅读")
        expectation(for: next, evaluatedWith: app.staticTexts["media-title"])
        waitForExpectations(timeout: 5)
        record(app, name: "complete-next-confirmed")
    }

    @MainActor
    func testConfigurationFailureStaysOnForm() {
        let app = launch(scenario: "failure")
        configure(app)

        let error = app.staticTexts["configuration-error"]
        XCTAssertTrue(error.waitForExistence(timeout: 3))
        XCTAssertEqual(error.label, "设备凭据权限不足，请在 Hub Web 检查设备权限")
        XCTAssertTrue(app.buttons["connect-hub"].exists)
        record(app, name: "expected-403")
    }

    @MainActor
    func testInvalidStoredCredentialCanReauthenticate() {
        let app = launch(scenario: "reauth")
        XCTAssertTrue(app.staticTexts["此设备已断开"].waitForExistence(timeout: 3))

        let credential = app.secureTextFields["device-credential"]
        press(credential)
        credential.typeText("placeholder")
        connect(app)

        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 3))
        record(app, name: "reauthenticated")
    }

    #if !targetEnvironment(macCatalyst)
    @MainActor
    func testYouTubeTimestampAndForegroundRecovery() { runSourcePlayback("youtube") }

    @MainActor
    func testBilibiliTimestampAndForegroundRecovery() { runSourcePlayback("bilibili") }

    @MainActor
    private func runSourcePlayback(_ source: String) {
        let app = launch(scenario: "inbox-player-" + source)
        configure(app)
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        press(card)
        let status = app.staticTexts["player-status"]
        XCTAssertTrue(app.webViews["source-player"].waitForExistence(timeout: 10))
        // A working player shows no status line; any message here would be a load failure.
        // Not registered with the test case, so the waits below do not wait on it a second time.
        let message = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == true"), object: status)
        XCTAssertEqual(XCTWaiter.wait(for: [message], timeout: 8), .timedOut)
        record(app, name: source + "-initial-paused")
        let link = app.links["00:30"].firstMatch
        XCTAssertTrue(link.waitForExistence(timeout: 3))
        // Links in the summary page report as hittable even below the visible reading area.
        let reading = app.scrollViews["detail-scroll"]
        for _ in 0..<6 where link.frame.maxY > reading.frame.maxY {
            reading.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.8)).press(forDuration: 0.1,
                thenDragTo: reading.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.4)), withVelocity: .slow, thenHoldForDuration: 0.3)
        }
        // YouTube asks for another tap until its player is ready.
        for _ in 0..<20 {
            press(link)
            guard status.waitForExistence(timeout: 2), status.label.contains("尚未就绪") else { break }
            Thread.sleep(forTimeInterval: 1)
        }
        press(link)
        let seek = NSPredicate(format: "label CONTAINS %@", source == "youtube" ? "并开始播放" : "实际起播位置未知")
        expectation(for: seek, evaluatedWith: status)
        waitForExpectations(timeout: 20)
        for _ in 0..<3 where !status.isHittable { app.scrollViews["detail-scroll"].swipeDown() }
        record(app, name: source + "-timestamp-request")
        XCTAssertTrue(app.buttons["complete-media"].exists)
        XCUIDevice.shared.press(.home)
        app.activate()
        // Returning reloads the player paused, again without a status line.
        XCTAssertTrue(app.webViews["source-player"].waitForExistence(timeout: 30))
        expectation(for: NSPredicate(format: "exists == false"), evaluatedWith: status)
        waitForExpectations(timeout: 30)
        XCTAssertTrue(readingBody(app).exists)
        record(app, name: source + "-foreground-paused")
    }

    @MainActor
    func testProductionReadOnlyInbox() throws {
        try runProductionReadOnlyInbox(appearance: .light)
    }

    @MainActor
    func testProductionReadOnlyInboxDark() throws {
        try runProductionReadOnlyInbox(appearance: .dark)
    }

    @MainActor
    private func runProductionReadOnlyInbox(appearance: XCUIDevice.Appearance) throws {
        let environment = ProcessInfo.processInfo.environment
        guard let hubURL = environment["SOVOICE_ACCEPTANCE_HUB_URL"],
              let credential = environment["SOVOICE_ACCEPTANCE_CREDENTIAL"], !credential.isEmpty,
              let mediaID = environment["SOVOICE_ACCEPTANCE_MEDIA_ID"],
              let mediaTitle = environment["SOVOICE_ACCEPTANCE_MEDIA_TITLE"] else {
            throw XCTSkip("Requires explicit production acceptance configuration and a temporary credential")
        }
        let selectedCompletion = environment["SOVOICE_ACCEPTANCE_COMPLETED"] == "1" ? "已完成" : "未完成"
        let originalOrientation = XCUIDevice.shared.orientation
        // XCTest can report .unspecified on hardware but cannot restore that value.
        // Use the actual appearance recorded by the device preflight instead.
        let originalAppearance: XCUIDevice.Appearance
        switch environment["SOVOICE_ACCEPTANCE_ORIGINAL_APPEARANCE"] {
        case "light": originalAppearance = .light
        case "dark": originalAppearance = .dark
        default: throw XCTSkip("Requires the device's preflight-recorded appearance")
        }
        defer {
            XCUIDevice.shared.orientation = originalOrientation
            XCUIDevice.shared.appearance = originalAppearance
        }
        let app = XCUIApplication()
        // Real HTTPS, but no access to the user's saved account or Keychain.
        app.launchEnvironment["SOVOICE_UI_TEST_SCENARIO"] = "beta-network"
        app.launchEnvironment["SOVOICE_UI_TEST_HUB_URL"] = hubURL
        app.launch()
        defer { app.terminate() } // Do not call sign-out, which revokes the shared test identity.
        let credentialField = app.secureTextFields["device-credential"]
        XCTAssertTrue(credentialField.waitForExistence(timeout: 5))
        press(credentialField)
        credentialField.typeText(credential)
        connect(app)
        let completion = app.segmentedControls["completion-filter"]
        guard completion.waitForExistence(timeout: 35) else {
            record(app, name: "production-connection-failed")
            let error = app.staticTexts["configuration-error"]
            XCTFail(error.exists ? error.label : "Production connection did not reach the inbox")
            return
        }
        let card = app.cells["media-card-\(mediaID)"]
        guard app.collectionViews["media-list"].cells.firstMatch.waitForExistence(timeout: 35) else {
            record(app, name: "production-list-failed")
            XCTFail("The preflight-confirmed nonempty inbox was not loaded")
            return
        }
        record(app, name: "production-before-appearance-switch")
        XCUIDevice.shared.appearance = appearance
        XCTAssertEqual(XCUIDevice.shared.appearance, appearance)
        XCTAssertTrue(completion.exists)
        record(app, name: "production-after-appearance-switch")
        let search = searchField(app)
        func searchFor(_ text: String) {
            clearSearch(search)
            search.typeText(text + "\n")
        }
        for orientation in [UIDeviceOrientation.portrait, .landscapeRight] {
            XCUIDevice.shared.orientation = orientation
            waitForOrientation(orientation, in: app)
            searchFor("")
            record(app, name: "production-\(orientation.rawValue)-list-before")
            press(completion.buttons["已完成"])
            XCTAssertTrue(completion.buttons["已完成"].isSelected)
            record(app, name: "production-\(orientation.rawValue)-completed")
            press(completion.buttons["未完成"])
            press(app.buttons["processing-filter"])
            press(app.buttons["可阅读"].firstMatch)
            press(completion.buttons[selectedCompletion])
            searchFor(mediaTitle)
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            refreshLibrary(app)
            XCTAssertTrue(card.waitForExistence(timeout: 10))
            searchFor("sovoice-acceptance-no-match-\(UUID().uuidString)")
            XCTAssertTrue(app.staticTexts["没有符合条件的内容"].waitForExistence(timeout: 5))
            record(app, name: "production-\(orientation.rawValue)-empty-search")
            searchFor("")
            record(app, name: "production-\(orientation.rawValue)-search-cleared")
            searchFor(mediaTitle)
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            record(app, name: "production-\(orientation.rawValue)-list-after")
            press(card)
            let title = app.staticTexts["media-title"]
            guard title.waitForExistence(timeout: 35) else {
                record(app, name: "production-\(orientation.rawValue)-detail-failed")
                let error = app.staticTexts["detail-error"]
                XCTFail(error.exists ? error.label : "Production detail did not load")
                return
            }
            XCTAssertEqual(title.label, mediaTitle)
            refreshDetail(app)
            XCTAssertTrue(title.waitForExistence(timeout: 10))
            XCTAssertEqual(title.label, mediaTitle)
            for label in ["转述摘要", "普通摘要", "章节摘要", "字幕列表"] {
                press(app.segmentedControls["reading-sections"].buttons[label])
                let contentLoaded = NSPredicate { element, _ in
                    guard let body = element as? XCUIElement else { return false }
                    let text = Self.readingText(body)
                    return body.exists && text.count > 200 && !text.contains("正在读取")
                }
                expectation(for: contentLoaded, evaluatedWith: readingBody(app))
                waitForExpectations(timeout: 35)
                record(app, name: "production-\(orientation.rawValue)-reading-\(label)")
            }
            let bodyTop = readingBody(app).frame.minY
            app.scrollViews["detail-scroll"].swipeUp()
            XCTAssertLessThan(readingBody(app).frame.minY, bodyTop,
                              "The loaded transcript must actually scroll")
            record(app, name: "production-\(orientation.rawValue)-transcript-scrolled")
            press(app.buttons["media-more"])
            press(app.buttons["媒体信息"])
            XCTAssertTrue(app.alerts["媒体信息"].waitForExistence(timeout: 5))
            record(app, name: "production-\(orientation.rawValue)-more")
            press(app.alerts.buttons["关闭"])
            if app.buttons["close-reading"].exists { press(app.buttons["close-reading"]) }
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            record(app, name: "production-\(orientation.rawValue)-returned")
            refreshLibrary(app)
            XCTAssertTrue(card.waitForExistence(timeout: 10))
            press(card)
            XCTAssertTrue(title.waitForExistence(timeout: 10))
            XCTAssertEqual(title.label, mediaTitle)
            record(app, name: "production-\(orientation.rawValue)-refreshed-reentered")
            if app.buttons["close-reading"].exists { press(app.buttons["close-reading"]) }
        }
    }

    @MainActor
    func testBetaInboxCoreAndRotation() throws {
        let environment = ProcessInfo.processInfo.environment
        guard let hubURL = environment["SOVOICE_BETA_HUB_URL"],
              let credential = environment["SOVOICE_BETA_CREDENTIAL"], !credential.isEmpty else {
            throw XCTSkip("Requires an isolated HTTPS Beta and a temporary credential")
        }
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        XCUIDevice.shared.orientation = .portrait
        let app = XCUIApplication()
        app.launchEnvironment["SOVOICE_UI_TEST_SCENARIO"] = "beta-network"
        app.launchEnvironment["SOVOICE_UI_TEST_HUB_URL"] = hubURL
        app.launch()
        let credentialField = app.secureTextFields["device-credential"]
        XCTAssertTrue(credentialField.waitForExistence(timeout: 5))
        press(credentialField)
        credentialField.typeText(credential)
        connect(app)
        let completion = app.segmentedControls["completion-filter"]
        guard completion.waitForExistence(timeout: 35) else {
            record(app, name: "beta-connection-failed")
            let error = app.staticTexts["configuration-error"]
            XCTFail(error.exists ? error.label : "Beta connection did not reach the inbox")
            return
        }
        for orientation in [UIDeviceOrientation.portrait, .landscapeRight] {
            XCUIDevice.shared.orientation = orientation
            waitForOrientation(orientation, in: app)
            record(app, name: "beta-\(orientation.rawValue)-list-before")
            press(completion.buttons["已完成"])
            press(app.buttons["processing-filter"])
            press(app.buttons["处理中"].firstMatch)
            let completed = app.cells.matching(NSPredicate(format: "label == %@", "已完成但仍在处理")).firstMatch
            XCTAssertTrue(completed.waitForExistence(timeout: 5))
            refreshLibrary(app)
            XCTAssertTrue(completed.waitForExistence(timeout: 5))
            record(app, name: "beta-\(orientation.rawValue)-completed-processing")
            press(completion.buttons["未完成"])
            press(app.buttons["processing-filter"])
            press(app.buttons["全部状态"].firstMatch)
            let search = searchField(app)
            press(search)
            search.typeText("完整标题\n")
            let card = app.cells.matching(NSPredicate(format: "label BEGINSWITH %@", "完整标题示例：")).firstMatch
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            press(card)
            let title = app.staticTexts["media-title"]
            XCTAssertTrue(title.waitForExistence(timeout: 10))
            XCTAssertTrue(title.label.contains("不因封面或状态信息而被截断"))
            refreshDetail(app)
            for (label, expected) in [("转述摘要", "retelling 独立结果"), ("普通摘要", "standard 独立结果"), ("章节摘要", "chapter 独立结果"), ("字幕列表", "第 120 段 Beta 合成字幕")] {
                press(app.segmentedControls["reading-sections"].buttons[label])
                expectation(for: NSPredicate { element, _ in
                    guard let body = element as? XCUIElement else { return false }
                    return Self.readingText(body).contains(expected)
                }, evaluatedWith: readingBody(app))
                waitForExpectations(timeout: 10)
                record(app, name: "beta-\(orientation.rawValue)-\(label)")
            }
            app.scrollViews["detail-scroll"].swipeUp()
            app.scrollViews["detail-scroll"].swipeUp()
            record(app, name: "beta-\(orientation.rawValue)-transcript-scrolled")
            press(app.buttons["media-more"])
            press(app.buttons["媒体信息"])
            XCTAssertTrue(app.alerts["媒体信息"].waitForExistence(timeout: 5))
            record(app, name: "beta-\(orientation.rawValue)-more")
            press(app.alerts.buttons["关闭"])
            if app.buttons["close-reading"].exists { press(app.buttons["close-reading"]) }
            clearSearch(search)
            search.typeText("no-matching-title\n")
            XCTAssertTrue(app.staticTexts["没有符合条件的内容"].waitForExistence(timeout: 5))
            record(app, name: "beta-\(orientation.rawValue)-empty-search")
            clearSearch(search)
            search.typeText("\n")
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            record(app, name: "beta-\(orientation.rawValue)-list-after")
        }
        disconnect(app)
        XCTAssertTrue(app.staticTexts["连接你的 SoVoice"].waitForExistence(timeout: 10))
        record(app, name: "beta-signed-out")
    }

    @MainActor
    func testLibraryLayoutAndReturn() {
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        let app = launch(scenario: "inbox")
        configure(app)
        for orientation in [UIDeviceOrientation.portrait, .landscapeRight] {
            XCUIDevice.shared.orientation = orientation
            waitForOrientation(orientation, in: app)
            let list = app.collectionViews["media-list"]
            let card = app.cells["media-card-reading-long"]
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            if !card.isHittable { list.swipeUp() }
            XCTAssertGreaterThanOrEqual(card.frame.minX, list.frame.minX - 1)
            XCTAssertLessThanOrEqual(card.frame.maxX, list.frame.maxX + 1, "Cards must fit their grid column")
            XCTAssertTrue(card.isHittable)
            // The first screen shows readable titles in both orientations, not just covers.
            XCTAssertTrue(app.cells["media-card-attention-first"].isHittable)
            record(app, name: "library-layout-\(orientation.rawValue)")
            press(card)
            XCTAssertTrue(readingBody(app).waitForExistence(timeout: 5))
            press(app.buttons["close-reading"])
            XCTAssertTrue(card.waitForExistence(timeout: 5))
            XCTAssertTrue(card.isHittable)
        }
    }

    @MainActor
    func testPodcastOriginalPageEntry() {
        let app = launch(scenario: "inbox")
        configure(app)
        press(app.buttons["import-media"])
        XCTAssertTrue(app.buttons["listen-podcast"].waitForExistence(timeout: 5))
        record(app, name: "import-page")
        press(app.buttons["listen-podcast"])
        let input = app.textFields["podcast-url"]
        XCTAssertTrue(input.waitForExistence(timeout: 5))
        press(app.buttons["open-podcast"])
        XCTAssertTrue(app.staticTexts["podcast-message"].label.contains("请输入"))
        press(input)
        input.typeText("https://www.xiaoyuzhoufm.com/episode/000000000000000000000000")
        press(app.buttons["open-podcast"])
        XCTAssertTrue(app.webViews["source-browser"].waitForExistence(timeout: 5))
        record(app, name: "podcast-original-page")
        press(app.buttons["close-podcast"])
        XCTAssertTrue(app.textFields["import-url"].waitForExistence(timeout: 5))
    }

    @MainActor
    private func readingBody(_ app: XCUIApplication) -> XCUIElement {
        // The switcher is gone once reading closes, e.g. after credential loss.
        let transcript = app.segmentedControls["reading-sections"].buttons["字幕列表"]
        return transcript.exists && transcript.isSelected ? app.textViews["reading-body"] : app.webViews["summary-body"]
    }

    private static func readingText(_ body: XCUIElement) -> String {
        if let value = body.value as? String, !value.isEmpty { return value }
        return body.staticTexts.allElementsBoundByIndex.map { $0.label }.joined(separator: "\n")
    }

    @MainActor
    func testSummaryMarkdownAndCompleteFromDetail() {
        let app = launch(scenario: "inbox-complete-failure")
        configure(app)
        press(app.cells["media-card-reading-long"])
        let summary = app.webViews["summary-body"]
        XCTAssertTrue(summary.staticTexts["表格粗体"].waitForExistence(timeout: 15))
        XCTAssertTrue(summary.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "粗体紧邻标点。")).firstMatch.exists)
        record(app, name: "detail-markdown-table-bold")
        // This sample source cannot be embedded, so its status line stands in for the player.
        let player = app.staticTexts["player-status"].frame
        let summaryTop = summary.frame.minY
        app.scrollViews["detail-scroll"].swipeUp()
        XCTAssertLessThan(summary.frame.minY, summaryTop - 10)
        XCTAssertEqual(app.staticTexts["player-status"].frame, player)
        record(app, name: "detail-markdown-scroll")
        press(app.buttons["complete-media"])
        XCTAssertTrue(app.staticTexts["detail-error"].waitForExistence(timeout: 5))
        // The reading area is scrolled down, so the failure must still be on screen.
        XCTAssertTrue(app.staticTexts["detail-error"].isHittable)
        XCTAssertTrue(app.buttons["retry-reading"].isHittable)
        XCTAssertTrue(app.staticTexts["media-title"].label.hasPrefix("完整标题示例"))
        record(app, name: "detail-complete-failed-retained")
        press(app.buttons["complete-media"])
        expectation(for: NSPredicate(format: "label == %@", "旧结果仍可阅读"), evaluatedWith: app.staticTexts["media-title"])
        waitForExpectations(timeout: 10)
        XCTAssertTrue(app.buttons["undo-completion"].waitForExistence(timeout: 3))
        record(app, name: "detail-complete-next")
        press(app.buttons["complete-media"])
        expectation(for: NSPredicate(format: "label == %@", "尚无阅读结果"), evaluatedWith: app.staticTexts["media-title"])
        waitForExpectations(timeout: 10)
        press(app.buttons["complete-media"])
        XCTAssertTrue(app.segmentedControls["completion-filter"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.cells["media-card-reading-long"].exists)
        press(app.segmentedControls["completion-filter"].buttons["已完成"])
        XCTAssertTrue(app.cells["media-card-reading-long"].waitForExistence(timeout: 5))
        refreshLibrary(app)
        let completedCard = app.cells["media-card-reading-long"]
        XCTAssertTrue(completedCard.waitForExistence(timeout: 5))
        // Wide layouts show cover cards, so this one may sit below the first screen.
        if !completedCard.isHittable { app.collectionViews["media-list"].swipeUp() }
        press(completedCard)
        let moveBack = app.buttons["complete-media"]
        expectation(for: NSPredicate(format: "label == %@ AND enabled == true", "移回未完成"), evaluatedWith: moveBack)
        waitForExpectations(timeout: 5)
        record(app, name: "detail-complete-persisted")
        press(moveBack)
        XCTAssertTrue(app.staticTexts["status-notice"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.cells["media-card-reading-long"].exists)
        record(app, name: "detail-moved-back")
    }

    @MainActor
    func testPlayerCollapsesAndEdgeSwipeReturnsToLibrary() {
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        XCUIDevice.shared.orientation = .portrait
        let app = launch(scenario: "inbox-player-youtube")
        waitForOrientation(.portrait, in: app)
        configure(app)
        // The automatic first selection is not highlighted until something has been opened.
        XCTAssertTrue(app.cells["media-card-attention-first"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.cells["media-card-attention-first"].isSelected)
        press(app.cells["media-card-reading-long"])
        let reading = app.scrollViews["detail-scroll"]
        XCTAssertTrue(app.webViews["source-player"].waitForExistence(timeout: 5))
        let expandedHeight = reading.frame.height
        press(app.buttons["toggle-player"])
        XCTAssertEqual(app.buttons["toggle-player"].label, "展开播放器")
        XCTAssertGreaterThan(reading.frame.height, expandedHeight + 100)
        record(app, name: "player-collapsed")
        press(app.buttons["toggle-player"])
        XCTAssertEqual(app.buttons["toggle-player"].label, "收起播放器")
        XCTAssertEqual(reading.frame.height, expandedHeight, accuracy: 1)
        let edge = app.coordinate(withNormalizedOffset: CGVector(dx: 0.005, dy: 0.6))
        edge.press(forDuration: 0.05, thenDragTo: app.coordinate(withNormalizedOffset: CGVector(dx: 0.85, dy: 0.6)))
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        XCTAssertTrue(card.isHittable)
        XCTAssertTrue(card.isSelected)
        XCTAssertFalse(reading.exists)
        record(app, name: "edge-swipe-returned")
    }

    @MainActor
    func testSearchCanBeCancelled() {
        let app = launch(scenario: "inbox")
        configure(app)
        let search = searchField(app)
        press(search)
        search.typeText("完整标题")
        XCTAssertFalse(app.cells["media-card-attention-first"].waitForExistence(timeout: 2))
        // Phones show a close button beside the field (取消 on older systems); iPad keeps the field in the bar
        // without one, so clearing the text ends the search there. Either way the whole list comes back.
        let cancel = app.navigationBars["资料库"].buttons.matching(
            NSPredicate(format: "label IN %@", ["关闭", "取消", "Close", "Cancel"])).firstMatch
        if cancel.waitForExistence(timeout: 3) {
            press(cancel)
            XCTAssertTrue(app.cells["media-card-attention-first"].waitForExistence(timeout: 5))
            XCTAssertFalse(cancel.exists)
        } else {
            XCTAssertNotEqual(UIDevice.current.userInterfaceIdiom, .phone, "Phones must offer a close button")
            clearSearch(search)
            XCTAssertTrue(app.cells["media-card-attention-first"].waitForExistence(timeout: 5))
        }
    }

    @MainActor
    func testKeyboardCommandsMoveBetweenItemsAndClose() {
        let app = launch(scenario: "inbox")
        configure(app)
        press(app.cells["media-card-reading-long"])
        let title = app.staticTexts["media-title"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        app.typeKey(.downArrow, modifierFlags: .command)
        expectation(for: NSPredicate(format: "label == %@", "旧结果仍可阅读"), evaluatedWith: title)
        waitForExpectations(timeout: 5)
        app.typeKey("2", modifierFlags: .command)
        expectation(for: NSPredicate(format: "isSelected == true"), evaluatedWith: app.segmentedControls["reading-sections"].buttons["普通摘要"])
        waitForExpectations(timeout: 5)
        // A focused page can consume a bare Esc, so ⌘[ is the reliable back key.
        app.typeKey("[", modifierFlags: .command)
        XCTAssertTrue(app.cells["media-card-stale-results"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.segmentedControls["completion-filter"].isHittable)
    }

    @MainActor
    func testLibraryShortcutsAndCardMenu() {
        let app = launch(scenario: "inbox")
        configure(app)
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        // ⌘N adds from anywhere in the library.
        app.typeKey("n", modifierFlags: .command)
        let url = app.textFields["import-url"]
        XCTAssertTrue(url.waitForExistence(timeout: 3))
        press(app.navigationBars.buttons["关闭"])
        expectation(for: NSPredicate(format: "exists == false"), evaluatedWith: url)
        waitForExpectations(timeout: 5)
        // A right-click on the Mac, or a long press, offers the item's own actions.
        #if targetEnvironment(macCatalyst)
        card.rightClick()
        #else
        card.press(forDuration: 1.2)
        #endif
        XCTAssertTrue(app.buttons["打开原视频"].waitForExistence(timeout: 3))
        XCTAssertTrue(app.buttons["拷贝原链接"].exists)
        record(app, name: "card-context-menu")
        press(app.buttons["打开"])
        XCTAssertTrue(app.staticTexts["media-title"].waitForExistence(timeout: 5))
        // Let the menu finish closing before the next shortcut.
        expectation(for: NSPredicate(format: "exists == false"), evaluatedWith: app.buttons["拷贝原链接"])
        waitForExpectations(timeout: 5)
        // ⌘F reaches search even while an item is open.
        app.typeKey("f", modifierFlags: .command)
        let search = app.searchFields["inbox-search"]
        expectation(for: NSPredicate(format: "hasKeyboardFocus == true"), evaluatedWith: search)
        waitForExpectations(timeout: 5)
        app.typeText("完整标题")
        expectation(for: NSPredicate(format: "exists == false"), evaluatedWith: app.cells["media-card-attention-first"])
        waitForExpectations(timeout: 5)
        record(app, name: "search-from-shortcut")
    }

    @MainActor
    func testCompletionOffersUndoThatRestoresTheItem() {
        let app = launch(scenario: "inbox")
        configure(app)
        press(app.cells["media-card-reading-long"])
        let title = app.staticTexts["media-title"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        press(app.buttons["complete-media"])
        expectation(for: NSPredicate(format: "label == %@", "旧结果仍可阅读"), evaluatedWith: title)
        waitForExpectations(timeout: 10)
        let undo = app.buttons["undo-completion"]
        XCTAssertTrue(undo.waitForExistence(timeout: 3))
        XCTAssertTrue(undo.isHittable)
        record(app, name: "completion-undo-offered")
        press(undo)
        expectation(for: NSPredicate(format: "label BEGINSWITH %@", "完整标题示例"), evaluatedWith: title)
        waitForExpectations(timeout: 10)
        XCTAssertFalse(undo.exists)
        XCTAssertEqual(app.buttons["complete-media"].label, "完成并下一条")
        record(app, name: "completion-undone")
    }

    @MainActor
    func testReadingTextSizeMenuAndMixedContent() {
        let app = launch(scenario: "inbox")
        configure(app)
        let search = searchField(app)
        press(search)
        search.typeText("完整标题\n")
        press(app.cells["media-card-reading-long"])
        for label in ["大", "小", "标准"] {
            press(app.buttons["media-more"])
            press(app.buttons["正文大小"])
            press(app.buttons[label])
            XCTAssertTrue(readingBody(app).exists)
            app.scrollViews["detail-scroll"].swipeUp()
            record(app, name: "reading-size-\(label)")
            app.scrollViews["detail-scroll"].swipeDown()
        }
        press(app.segmentedControls["reading-sections"].buttons["字幕列表"])
        app.scrollViews["detail-scroll"].swipeUp()
        record(app, name: "reading-font-transcript")
    }

    @MainActor
    func testPlayerStaysPinnedWhileReadingScrolls() {
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        XCUIDevice.shared.orientation = .portrait
        let app = launch(scenario: "inbox-player-youtube")
        configure(app)
        let search = searchField(app)
        press(search)
        search.typeText("完整标题\n")
        press(app.cells["media-card-reading-long"])
        let player = app.webViews["source-player"]
        XCTAssertTrue(player.waitForExistence(timeout: 5))
        record(app, name: "compact-player")
        press(app.segmentedControls["reading-sections"].buttons["字幕列表"])
        let body = readingBody(app)
        XCTAssertTrue(body.waitForExistence(timeout: 5))
        for orientation in [UIDeviceOrientation.portrait, .landscapeRight] {
            XCUIDevice.shared.orientation = orientation
            waitForOrientation(orientation, in: app)
            let before = player.frame
            let window = app.windows.firstMatch.frame
            let reading = app.scrollViews["detail-scroll"]
            if UIDevice.current.userInterfaceIdiom == .phone && orientation.isLandscape {
                // A landscape phone puts the video beside the text, which keeps the full height.
                XCTAssertLessThanOrEqual(before.maxX, reading.frame.minX + 1)
                XCTAssertGreaterThan(reading.frame.height, before.height)
            } else {
                let bounds = UIDevice.current.userInterfaceIdiom == .phone ? window : reading.frame
                XCTAssertEqual(before.minX, bounds.minX, accuracy: 1)
                XCTAssertEqual(before.width, bounds.width, accuracy: 1)
                // The full title sits below the video.
                XCTAssertGreaterThan(app.staticTexts["media-title"].frame.minY, before.maxY)
            }
            XCTAssertGreaterThan(reading.frame.height, 80)
            // Only going back and the menu sit above the video.
            let back = app.buttons["close-reading"].frame
            let menu = app.buttons["media-more"].frame
            XCTAssertEqual(back.midY, menu.midY, accuracy: 1)
            XCTAssertEqual(before.minY, max(back.maxY, menu.maxY) + 2, accuracy: 1)
            // Reading stays primary: the video never takes more height than the text below it.
            XCTAssertLessThanOrEqual(before.height, reading.frame.height + 1)
            let bodyY = body.frame.minY
            app.scrollViews["detail-scroll"].swipeUp()
            XCTAssertEqual(player.frame.minY, before.minY, accuracy: 1)
            XCTAssertEqual(player.frame.height, before.height, accuracy: 1)
            XCTAssertLessThan(body.frame.minY, bodyY - 10)
            XCTAssertTrue(app.segmentedControls["reading-sections"].isHittable, "Sections must stay reachable while scrolled")
            record(app, name: "pinned-player-\(orientation.rawValue)")
            app.scrollViews["detail-scroll"].swipeDown()
        }
    }

    @MainActor
    func testSourceContentAndReadingStayAvailable() {
        let app = launch(scenario: "inbox-player-youtube")
        configure(app)
        let search = searchField(app)
        press(search)
        search.typeText("完整标题\n")
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        press(card)
        XCTAssertTrue(app.buttons["media-more"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.webViews["source-player"].waitForExistence(timeout: 5))
        record(app, name: "source-embedded")
        press(app.buttons["media-more"])
        // Opening the source leaves the app, so only its entry is checked here.
        XCTAssertTrue(app.buttons["打开原视频"].waitForExistence(timeout: 3))
        press(app.buttons["重新加载播放器"])
        XCTAssertTrue(app.webViews["source-player"].waitForExistence(timeout: 5))
        let reading = app.segmentedControls["reading-sections"]
        press(reading.buttons["字幕列表"])
        XCTAssertTrue(readingBody(app).waitForExistence(timeout: 5))
        record(app, name: "source-reading-retained")
        press(app.buttons["close-reading"])
        XCTAssertTrue(card.waitForExistence(timeout: 5))
    }

    @MainActor
    func testInboxReadingSearchAndRotation() {
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        XCUIDevice.shared.orientation = .portrait
        let app = launch(scenario: "inbox")
        configure(app)
        let search = searchField(app)
        press(search)
        search.typeText("完整标题")
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        record(app, name: "library-filtered")
        press(card)
        let title = app.staticTexts["media-title"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        XCTAssertTrue(title.label.contains("不因封面或状态信息而被截断"))
        for label in ["转述摘要", "普通摘要", "章节摘要", "字幕列表"] {
            press(app.segmentedControls["reading-sections"].buttons[label])
            XCTAssertTrue(readingBody(app).waitForExistence(timeout: 5))
            record(app, name: "inbox-reading-\(label)")
        }
        XCTAssertTrue(readingBody(app).value as? String != nil)
        XCUIDevice.shared.orientation = .landscapeRight
        waitForOrientation(.landscapeRight, in: app)
        XCTAssertTrue(app.segmentedControls["reading-sections"].buttons["字幕列表"].isSelected)
        record(app, name: "inbox-landscape-selection")
        press(app.buttons["media-more"])
        press(app.buttons["媒体信息"])
        XCTAssertTrue(app.alerts["媒体信息"].waitForExistence(timeout: 3))
        press(app.alerts.buttons["关闭"])
        app.scrollViews["detail-scroll"].swipeUp()
        record(app, name: "inbox-transcript-scroll")
    }

    @MainActor
    func testInboxFiltersEmptySearchAndRefresh() {
        let app = launch(scenario: "inbox")
        configure(app)
        let completion = app.segmentedControls["completion-filter"]
        XCTAssertTrue(completion.waitForExistence(timeout: 5))
        // Completion and processing state are separate filters.
        XCTAssertEqual(completion.buttons.count, 2)
        press(completion.buttons["已完成"])
        XCTAssertTrue(app.cells["media-card-completed-processing"].waitForExistence(timeout: 3))
        press(app.buttons["processing-filter"])
        press(app.buttons["处理中"].firstMatch)
        XCTAssertEqual(app.buttons["processing-filter"].label, "处理中")
        XCTAssertTrue(app.cells["media-card-completed-processing"].exists)
        refreshLibrary(app)
        XCTAssertTrue(app.cells["media-card-completed-processing"].waitForExistence(timeout: 3))
        let search = searchField(app)
        press(search)
        search.typeText("no-matching-title")
        XCTAssertTrue(app.staticTexts["没有符合条件的内容"].waitForExistence(timeout: 3))
        record(app, name: "inbox-empty-search")
    }

    @MainActor
    func testInboxReadFailureRetainsContentAndRecovers() {
        let app = launch(scenario: "inbox-offline")
        configure(app)
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        record(app, name: "library-filtered")
        press(card)
        let body = readingBody(app)
        XCTAssertTrue(body.waitForExistence(timeout: 5))
        let content = Self.readingText(body)
        refreshDetail(app)
        XCTAssertTrue(app.staticTexts["detail-error"].waitForExistence(timeout: 5))
        XCTAssertEqual(Self.readingText(body), content)
        record(app, name: "inbox-expected-offline-retains-content")
        press(app.buttons["retry-reading"])
        expectation(for: NSPredicate(format: "exists == false"), evaluatedWith: app.staticTexts["detail-error"])
        waitForExpectations(timeout: 5)
        XCTAssertEqual(Self.readingText(body), content)
        record(app, name: "inbox-read-recovered")
    }

    @MainActor
    func testInboxIndependentStaleAndEmptyResults() {
        let app = launch(scenario: "inbox")
        configure(app)
        let search = searchField(app)
        press(search)
        search.typeText("旧结果")
        press(app.cells["media-card-stale-results"])
        for (label, state) in [("转述摘要", "生成中"), ("普通摘要", "失败"), ("章节摘要", "排队中"), ("字幕列表", "排队中")] {
            press(app.segmentedControls["reading-sections"].buttons[label])
            let status = app.staticTexts["result-status"]
            expectation(for: NSPredicate(format: "label CONTAINS %@", state), evaluatedWith: status)
            waitForExpectations(timeout: 5)
            if label != "字幕列表" { XCTAssertTrue(status.label.contains("可能已过时")) }
            XCTAssertTrue(readingBody(app).exists)
            record(app, name: "inbox-stale-\(label)")
        }
        if app.buttons["close-reading"].exists { press(app.buttons["close-reading"]) }
        clearSearch(search)
        search.typeText("尚无阅读")
        press(app.cells["media-card-empty-results"])
        XCTAssertTrue(app.staticTexts["result-status"].label.contains("还没有转述摘要"))
        XCTAssertEqual(app.buttons["request-summary"].label, "生成转述摘要")
        record(app, name: "inbox-empty-result")
    }

    @MainActor
    func testInboxSelectedItemDisappearsOnRefresh() {
        let app = launch(scenario: "inbox-disappears")
        configure(app)
        let card = app.cells["media-card-reading-long"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        record(app, name: "library-filtered")
        press(card)
        XCTAssertTrue(app.buttons["media-more"].waitForExistence(timeout: 5))
        refreshDetail(app)
        let title = app.staticTexts["media-title"]
        let replacement = NSPredicate(format: "label == %@", "需要关注的示例媒体")
        expectation(for: replacement, evaluatedWith: title)
        waitForExpectations(timeout: 5)
        record(app, name: "inbox-selection-reconciled")
    }

    @MainActor
    func testInboxCredentialLossReturnsToConfiguration() {
        let app = launch(scenario: "inbox-reauth")
        configure(app)
        if app.cells["media-card-attention-first"].waitForExistence(timeout: 3) {
            press(app.cells["media-card-attention-first"])
        }
        XCTAssertTrue(app.staticTexts["此设备已断开"].waitForExistence(timeout: 5))
        XCTAssertFalse(readingBody(app).exists)
        record(app, name: "inbox-expected-401")
    }

    @MainActor
    func testAttentionCardRecoversWithTheChosenSource() {
        let app = launch(scenario: "inbox-writes")
        configure(app)
        let card = app.cells["media-card-attention-first"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        press(card)
        let message = app.staticTexts["attention-message"]
        XCTAssertTrue(message.waitForExistence(timeout: 5))
        XCTAssertEqual(message.label, "需要选择处理方式后重试")
        let recover = app.buttons["recover-media"]
        XCTAssertEqual(recover.label, "按所选重试")
        record(app, name: "attention-card")
        // The fake Hub only clears the item for the second source, so this proves the choice is sent.
        press(app.buttons["attention-option"])
        press(app.buttons["Bilibili 转载"])
        XCTAssertEqual(app.buttons["attention-option"].value as? String, "Bilibili 转载")
        press(recover)
        expectation(for: NSPredicate(format: "exists == false"), evaluatedWith: message)
        waitForExpectations(timeout: 5)
        record(app, name: "attention-recovered")
    }

    @MainActor
    func testWideReadingCanHideTheLibrary() throws {
        guard UIDevice.current.userInterfaceIdiom == .pad else { throw XCTSkip("Only iPad shows the library beside reading") }
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        XCUIDevice.shared.orientation = .landscapeRight
        let app = launch(scenario: "inbox-player-youtube")
        waitForOrientation(.landscapeRight, in: app)
        configure(app)
        // Nothing is highlighted before an item is opened.
        XCTAssertTrue(app.cells["media-card-attention-first"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.cells["media-card-attention-first"].isSelected)
        press(app.cells["media-card-reading-long"])
        let player = app.webViews["source-player"]
        XCTAssertTrue(player.waitForExistence(timeout: 5))
        let card = app.cells["media-card-reading-long"]
        let toggle = app.buttons["toggle-library"]
        XCTAssertTrue(toggle.waitForExistence(timeout: 3))
        XCTAssertEqual(toggle.label, "收起资料库栏")
        press(toggle)
        // With the whole window, the video and the text sit side by side.
        let reading = app.scrollViews["detail-scroll"]
        expectation(for: NSPredicate { _, _ in !(card.exists && card.isHittable) && player.frame.maxX <= reading.frame.minX + 1 },
                    evaluatedWith: app)
        waitForExpectations(timeout: 5)
        XCTAssertGreaterThan(reading.frame.height, player.frame.height)
        XCTAssertEqual(toggle.label, "展开资料库栏")
        record(app, name: "wide-reading-side-by-side")
        press(toggle)
        expectation(for: NSPredicate { _, _ in card.exists && card.isHittable }, evaluatedWith: app)
        waitForExpectations(timeout: 5)
        record(app, name: "wide-reading-library-shown")
    }

    @MainActor
    func testPortraitAndLandscape() {
        let originalOrientation = XCUIDevice.shared.orientation
        defer { XCUIDevice.shared.orientation = originalOrientation }
        for orientation in [UIDeviceOrientation.portrait, .landscapeRight] {
            XCUIDevice.shared.orientation = orientation
            let app = launch(scenario: "success")
            waitForOrientation(orientation, in: app)
            configure(app)
            XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 3))
            record(app, name: "geometry-connected")
            disconnect(app)
            XCTAssertTrue(app.staticTexts["连接你的 SoVoice"].waitForExistence(timeout: 3))
            record(app, name: "geometry-signed-out")
        }
    }
    #endif

    @MainActor
    private func waitForOrientation(_ orientation: UIDeviceOrientation, in app: XCUIApplication) {
        let matches = NSPredicate { _, _ in
            let frame = app.windows.firstMatch.frame
            return frame.width > 0 && (frame.width > frame.height) == orientation.isLandscape
        }
        expectation(for: matches, evaluatedWith: app)
        waitForExpectations(timeout: 5)
    }

    @MainActor
    func testRealInvitationPersistsAcrossRelaunch() throws {
        guard let invitation = ProcessInfo.processInfo.environment["SOVOICE_ACCEPTANCE_INVITATION"] else {
            throw XCTSkip("Requires a disposable device invitation for the selected HTTPS Hub")
        }
        let app = XCUIApplication()
        app.launchEnvironment["SOVOICE_UI_TEST_SCENARIO"] = "pairing-network"
        app.launch()
        XCTAssertTrue(app.buttons["paste-invitation"].waitForExistence(timeout: 5))
        press(app.buttons["paste-invitation"])
        let field = app.textFields["connection-invitation"]
        XCTAssertTrue(field.waitForExistence(timeout: 3))
        // The short-lived invitation is kept out of permanent test fixtures.
        field.typeText(invitation)
        press(app.buttons["继续"])
        XCTAssertTrue(app.buttons["确认连接"].waitForExistence(timeout: 5))
        press(app.buttons["确认连接"])
        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 30))
        record(app, name: "real-pairing-connected")
        app.terminate()
        app.launchEnvironment["SOVOICE_UI_TEST_KEEP_CONNECTION"] = "1"
        app.launch()
        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 30))
        XCTAssertFalse(app.buttons["paste-invitation"].exists)
        record(app, name: "real-pairing-keychain-restored")
    }

    @MainActor
    func testInvitationConnectsWithoutManualFields() {
        let app = XCUIApplication()
        app.launchEnvironment["SOVOICE_UI_TEST_SCENARIO"] = "success"
        app.launch()
        XCTAssertTrue(app.buttons["paste-invitation"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.textFields["hub-url"].exists)
        record(app, name: "pairing-first-run")
        press(app.buttons["paste-invitation"])
        let field = app.textFields["connection-invitation"]
        XCTAssertTrue(field.waitForExistence(timeout: 3))
        field.typeText("io.github.soso-li.sovoice://connect?hub=https%3A%2F%2Fhub.example.com#sovoice_pair_" + String(repeating: "a", count: 43))
        press(app.buttons["继续"])
        XCTAssertTrue(app.buttons["确认连接"].waitForExistence(timeout: 5))
        record(app, name: "pairing-confirm-server")
        press(app.buttons["确认连接"])
        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 5))
        record(app, name: "pairing-connected")
    }

    @MainActor
    func testOfflineStartupRetriesWithoutCredentialForm() {
        let app = XCUIApplication()
        app.launchEnvironment["SOVOICE_UI_TEST_SCENARIO"] = "offline-start"
        app.launch()
        XCTAssertTrue(app.buttons["retry-connection"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.textFields["hub-url"].exists)
        XCTAssertFalse(app.secureTextFields["device-credential"].exists)
        XCTAssertTrue(app.buttons["paste-invitation"].exists, "A moved server can still be reached with a new invitation")
        record(app, name: "offline-retry-only")
        press(app.buttons["retry-connection"])
        XCTAssertTrue(app.navigationBars["资料库"].waitForExistence(timeout: 5))
        record(app, name: "offline-restored")
    }

    @MainActor
    private func launch(scenario: String) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchEnvironment["SOVOICE_UI_TEST_SCENARIO"] = scenario
        app.launchEnvironment["SOVOICE_UI_TEST_HUB_URL"] = "https://hub.example.com"
        for key in ["SOVOICE_UI_TEST_SOURCE_URL", "SOVOICE_UI_TEST_SOURCE_KIND", "SOVOICE_UI_TEST_SOURCE_ID"] {
            app.launchEnvironment[key] = ProcessInfo.processInfo.environment[key]
        }
        app.launch()
        let advanced = app.buttons["advanced-connection"]
        XCTAssertTrue(advanced.waitForExistence(timeout: 5))
        record(app, name: "connection-first-screen")
        press(advanced)
        XCTAssertTrue(app.textFields["hub-url"].waitForExistence(timeout: 3))
        record(app, name: "\(scenario)-configuration")
        return app
    }

    @MainActor
    private func configure(_ app: XCUIApplication) {
        let hubURL = app.textFields["hub-url"]
        XCTAssertTrue(hubURL.waitForExistence(timeout: 3))
        XCTAssertEqual(hubURL.value as? String, "https://hub.example.com")
        let credential = app.secureTextFields["device-credential"]
        press(credential)
        credential.typeText("placeholder")
        connect(app)
    }

    @MainActor
    private func connect(_ app: XCUIApplication) {
        let button = app.buttons["connect-hub"]
        #if !targetEnvironment(macCatalyst)
        let form = app.scrollViews.firstMatch
        let keyboard = app.keyboards.firstMatch
        // Hardware typing can finish before the software keyboard lays out.
        if keyboard.waitForExistence(timeout: 3) {
            let layout = XCTNSPredicateExpectation(
                predicate: NSPredicate { _, _ in form.frame.maxY <= keyboard.frame.minY },
                object: nil
            )
            XCTAssertEqual(XCTWaiter.wait(for: [layout], timeout: 5), .completed)
        }
        // The software keyboard can leave the button below the scroll viewport.
        // Reveal it with a real gesture before tapping its screen position.
        if form.exists && !form.frame.contains(button.frame) { form.swipeUp() }
        XCTAssertTrue(form.frame.contains(button.frame))
        #endif
        XCTAssertTrue(button.isHittable)
        record(app, name: "configuration-ready-to-connect")
        press(button)
    }

    @MainActor
    private func searchField(_ app: XCUIApplication) -> XCUIElement {
        let search = app.searchFields["inbox-search"]
        // The field folds into the bar once the list scrolls; pulling the list down shows it again.
        if !search.waitForExistence(timeout: 5) || !search.isHittable { app.collectionViews["media-list"].swipeDown() }
        XCTAssertTrue(search.waitForExistence(timeout: 3))
        return search
    }

    // The field may hold other buttons (such as dictation), so clear it by name and refocus before typing.
    @MainActor
    private func clearSearch(_ search: XCUIElement) {
        press(search)
        let clear = search.buttons.matching(NSPredicate(format: "label IN %@", ["清除文本", "Clear text"])).firstMatch
        if clear.exists { press(clear) }
        press(search)
    }

    @MainActor
    private func refreshLibrary(_ app: XCUIApplication) {
        #if targetEnvironment(macCatalyst)
        press(app.buttons["refresh-inbox"])
        #else
        // Start on the cards rather than the bar above them, so the pull reaches the list's refresh control.
        let list = app.collectionViews["media-list"]
        list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.35)).press(
            forDuration: 0.05, thenDragTo: list.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.95)))
        #endif
    }

    @MainActor
    private func refreshDetail(_ app: XCUIApplication) {
        press(app.buttons["media-more"])
        press(app.buttons["刷新"])
    }

    @MainActor
    private func disconnect(_ app: XCUIApplication) {
        press(app.buttons["library-more"])
        press(app.buttons["断开此设备…"])
        XCTAssertTrue(app.alerts["断开此设备？"].waitForExistence(timeout: 3))
        press(app.alerts.buttons["断开"])
    }

    @MainActor
    private func press(_ element: XCUIElement) {
        #if targetEnvironment(macCatalyst)
        element.click()
        #else
        element.tap()
        #endif
    }

    @MainActor
    private func record(_ app: XCUIApplication, name: String) {
        #if targetEnvironment(macCatalyst)
        let screenshot = XCTAttachment(screenshot: app.screenshot())
        #else
        let screenshot = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        #endif
        screenshot.name = name
        screenshot.lifetime = .keepAlways
        add(screenshot)
    }
}
