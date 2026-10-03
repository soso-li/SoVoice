import UIKit
#if !targetEnvironment(macCatalyst)
import VisionKit
#endif

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    // Listed in the Mac and iPad menu bar so keyboard users can find them.
    override func buildMenu(with builder: any UIMenuBuilder) {
        super.buildMenu(with: builder)
        guard builder.system == .main else { return }
        let sections = ReadingSection.allCases.enumerated().map { index, section in
            UIKeyCommand(title: section == .transcript ? "字幕列表" : section.label,
                         action: #selector(InboxWorkspaceViewController.showSectionCommand(_:)),
                         input: String(index + 1), modifierFlags: .command, propertyList: index)
        }
        let navigation = [
            UIKeyCommand(title: "返回资料库", action: #selector(InboxWorkspaceViewController.closeReadingCommand),
                         input: "[", modifierFlags: .command),
            UIKeyCommand(title: "上一条", action: #selector(InboxWorkspaceViewController.previousItemCommand),
                         input: UIKeyCommand.inputUpArrow, modifierFlags: .command),
            UIKeyCommand(title: "下一条", action: #selector(InboxWorkspaceViewController.nextItemCommand),
                         input: UIKeyCommand.inputDownArrow, modifierFlags: .command),
        ]
        navigation.forEach { $0.wantsPriorityOverSystemBehavior = true }
        let reading = UIMenu(title: "阅读", children: navigation + [
            UIKeyCommand(title: "标记完成", action: #selector(InboxWorkspaceViewController.toggleCompletionCommand),
                         input: "\r", modifierFlags: .command),
            UIMenu(options: .displayInline, children: sections),
        ])
        builder.insertSibling(reading, afterMenu: .view)
        // Library commands work wherever focus is; ⌘F replaces the system Find, which has nothing to find here.
        let search = UIKeyCommand(title: "搜索资料库", action: #selector(InboxWorkspaceViewController.searchLibraryCommand),
                                  input: "f", modifierFlags: .command)
        if builder.menu(for: .find) != nil {
            builder.replace(menu: .find, with: UIMenu(options: .displayInline, children: [search]))
        } else {
            builder.insertChild(UIMenu(options: .displayInline, children: [search]), atEndOfMenu: .edit)
        }
        builder.insertChild(UIMenu(options: .displayInline, children: [
            UIKeyCommand(title: "添加链接或文件", action: #selector(InboxWorkspaceViewController.addMediaCommand),
                         input: "n", modifierFlags: .command),
        ]), atStartOfMenu: .file)
        builder.insertChild(UIMenu(options: .displayInline, children: [
            UIKeyCommand(title: "刷新", action: #selector(InboxWorkspaceViewController.refreshCommand),
                         input: "r", modifierFlags: .command),
        ]), atStartOfMenu: .view)
    }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func sceneDidBecomeActive(_ scene: UIScene) {
        (window?.rootViewController as? RootViewController)?.setActive(true)
    }

    func sceneWillResignActive(_ scene: UIScene) {
        (window?.rootViewController as? RootViewController)?.setActive(false)
    }

    func scene(
        _ scene: UIScene,
        willConnectTo session: UISceneSession,
        options connectionOptions: UIScene.ConnectionOptions
    ) {
        guard let windowScene = scene as? UIWindowScene else { return }
        #if targetEnvironment(macCatalyst)
        // Below this the library and reading no longer fit their narrowest layouts.
        windowScene.sizeRestrictions?.minimumSize = CGSize(width: 640, height: 480)
        #endif
        Typography.configureAppearance()
        let window = UIWindow(windowScene: windowScene)
        window.rootViewController = RootViewController(session: AppEnvironment.makeSession())
        self.window = window
        window.makeKeyAndVisible()
        if let url = connectionOptions.urlContexts.first?.url {
            (window.rootViewController as? RootViewController)?.openInvitation(url.absoluteString)
        }
    }

    func scene(_ scene: UIScene, openURLContexts contexts: Set<UIOpenURLContext>) {
        if let url = contexts.first?.url {
            (window?.rootViewController as? RootViewController)?.openInvitation(url.absoluteString)
        }
    }
}

@MainActor
private enum AppEnvironment {
    static func makeSession() -> HubSession {
        #if DEBUG
        if let scenario = ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_SCENARIO"] {
            let suiteName = "SoVoiceUITests.\(scenario)"
            let defaults = UserDefaults(suiteName: suiteName)!
            if ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_KEEP_CONNECTION"] != "1" {
                defaults.removePersistentDomain(forName: suiteName)
            }
            // Each scenario starts with the reading player shown.
            UserDefaults.standard.removeObject(forKey: "reading-player-collapsed")
            if scenario == "pairing-network" {
                return HubSession(defaults: defaults, credentialStore: KeychainCredentialStore(service: "io.github.soso-li.sovoice.pairing-acceptance"))
            }
            if scenario == "beta-network" {
                // Isolate acceptance credentials while retaining the real HTTPS transport.
                return HubSession(defaults: defaults, credentialStore: TestCredentialStore(nil))
            }
            let credential: String?
            // Mac checks drive the app from the background, where password fields cannot be typed into.
            let connected = ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_CONNECTED"] == "1"
            if scenario == "reauth" || scenario == "offline-start" || connected {
                defaults.set("https://hub.example.com", forKey: HubSession.hubURLKey)
                credential = "placeholder"
            } else {
                credential = nil
            }
            return HubSession(
                defaults: defaults,
                credentialStore: TestCredentialStore(credential),
                transport: TestTransport(scenario: scenario)
            )
        }
        #endif
        return HubSession()
    }
}

@MainActor
private final class RootViewController: UIViewController {
    private let session: HubSession
    private var isActive = true
    private var pendingInvitation: String?

    func setActive(_ active: Bool) {
        isActive = active
        (children.first as? InboxWorkspaceViewController)?.setActive(active)
    }

    init(session: HubSession) {
        self.session = session
        super.init(nibName: nil, bundle: nil)
        session.onStateChange = { [weak self] state in self?.show(state) }
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        show(session.state)
        Task { await session.restore() }
    }

    func openInvitation(_ value: String) {
        pendingInvitation = value
        presentPendingInvitation()
    }

    private func presentPendingInvitation() {
        guard isViewLoaded, view.window != nil, presentedViewController == nil,
              session.state != .loading, let value = pendingInvitation else { return }
        pendingInvitation = nil
        do {
            let invitation = try DeviceInvitation(value)
            let alert = UIAlertController(title: "连接你的 SoVoice", message: "服务器：\(invitation.endpoint.url.absoluteString)\n确认这是你的服务器。连接成功后会替换此 App 当前的连接。", preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "取消", style: .cancel))
            alert.addAction(UIAlertAction(title: "确认连接", style: .default) { [weak self] _ in
                Task { @MainActor in
                    guard let self else { return }
                    do { try await self.session.connect(invitation: invitation) }
                    catch { self.showInvitationError(error) }
                }
            })
            present(alert, animated: true)
        } catch { showInvitationError(error) }
    }

    private func showInvitationError(_ error: Error) {
        let alert = UIAlertController(title: "未能连接", message: (error as? LocalizedError)?.errorDescription ?? "请重试或重新获取邀请", preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "好", style: .default))
        present(alert, animated: true)
    }

    private func show(_ state: HubSessionState) {
        children.forEach {
            $0.willMove(toParent: nil)
            $0.view.removeFromSuperview()
            $0.removeFromParent()
        }

        let controller: UIViewController
        switch state {
        case .loading:
            let loading = UIActivityIndicatorView(style: .large)
            loading.startAnimating()
            loading.accessibilityLabel = "正在连接 Hub"
            let holder = UIViewController()
            holder.view.backgroundColor = .systemBackground
            holder.view.addSubview(loading)
            loading.translatesAutoresizingMaskIntoConstraints = false
            NSLayoutConstraint.activate([
                loading.centerXAnchor.constraint(equalTo: holder.view.centerXAnchor),
                loading.centerYAnchor.constraint(equalTo: holder.view.centerYAnchor),
            ])
            controller = holder
        case let .configuration(reason, hubURL):
            let configuration = ConfigurationViewController(reason: reason, hubURL: hubURL)
            configuration.onConnect = { [session] hubURL, credential in
                try await session.connect(hubURL: hubURL, credential: credential)
            }
            configuration.onRetry = { [session] in await session.restore() }
            configuration.onInvitation = { [weak self] value in self?.openInvitation(value) }
            controller = configuration
        case let .authenticated(identity):
            let inbox = InboxWorkspaceViewController(identity: identity, session: session)
            inbox.setActive(isActive)
            controller = inbox
        }

        addChild(controller)
        view.addSubview(controller.view)
        controller.view.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            controller.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            controller.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            controller.view.topAnchor.constraint(equalTo: view.topAnchor),
            controller.view.bottomAnchor.constraint(equalTo: view.bottomAnchor),
        ])
        controller.didMove(toParent: self)
        presentPendingInvitation()
    }
}

@MainActor
private final class ConfigurationViewController: UIViewController {
    var onConnect: ((String, String) async throws -> Void)?
    var onRetry: (() async -> Void)?
    var onInvitation: ((String) -> Void)?
    private let advanced = UIStackView()
    // The filled invitation action steps back while the manual form, with its own filled button, is open.
    private var invitationAction: (button: UIButton, title: String)?
    #if !targetEnvironment(macCatalyst)
    private var scanner: DataScannerViewController?
    #endif

    private let reason: HubConfigurationReason
    private let hubField = UITextField()
    private let credentialField = UITextField()
    private let connectButton = UIButton.styled()
    private let retryButton = UIButton.styled()
    private let errorLabel = UILabel()
    private let scroll = UIScrollView()

    init(reason: HubConfigurationReason, hubURL: String) {
        self.reason = reason
        super.init(nibName: nil, bundle: nil)
        #if DEBUG
        hubField.text = ProcessInfo.processInfo.environment["SOVOICE_UI_TEST_HUB_URL"] ?? hubURL
        #else
        hubField.text = hubURL
        #endif
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = WebPalette.background
        view.tintColor = WebPalette.accentText

        let titleLabel = UILabel()
        titleLabel.text = reason == .offline ? "暂时无法连接" : (reason == .invalidCredential ? "此设备已断开" : "连接你的 SoVoice")
        titleLabel.font = UIFontMetrics(forTextStyle: .title2).scaledFont(for: Typography.font(size: 22, bold: true))
        titleLabel.numberOfLines = 0
        titleLabel.adjustsFontForContentSizeCategory = true

        let explanation = UILabel()
        explanation.text = message
        explanation.font = Typography.ui(.body)
        explanation.textColor = WebPalette.secondary
        explanation.numberOfLines = 0
        explanation.adjustsFontForContentSizeCategory = true

        configure(hubField, placeholder: "https://hub.example.com", identifier: "hub-url")
        hubField.keyboardType = .URL
        hubField.textContentType = .URL
        hubField.autocapitalizationType = .none
        hubField.autocorrectionType = .no
        hubField.returnKeyType = .next
        hubField.addTarget(credentialField, action: #selector(becomeFirstResponder), for: .editingDidEndOnExit)

        configure(credentialField, placeholder: "设备凭据", identifier: "device-credential")
        credentialField.isSecureTextEntry = true
        // Device credentials are app-managed; do not offer Password AutoFill storage.
        credentialField.textContentType = .oneTimeCode
        credentialField.returnKeyType = .go
        credentialField.addTarget(self, action: #selector(connect), for: .editingDidEndOnExit)

        connectButton.configuration = .primaryAction("验证并连接")
        connectButton.titleLabel?.numberOfLines = 0
        connectButton.titleLabel?.textAlignment = .center
        connectButton.accessibilityIdentifier = "connect-hub"
        connectButton.addTarget(self, action: #selector(connect), for: .touchUpInside)

        errorLabel.font = Typography.ui(.footnote)
        errorLabel.textColor = .systemRed
        errorLabel.numberOfLines = 0
        errorLabel.adjustsFontForContentSizeCategory = true
        errorLabel.accessibilityIdentifier = "configuration-error"

        [labeled("Hub 地址", field: hubField), labeled("设备凭据", field: credentialField), connectButton].forEach(advanced.addArrangedSubview)
        advanced.axis = .vertical
        advanced.spacing = 12
        advanced.isHidden = true
        // Manual entry is the fallback, so it reads as a small link under the invitation actions.
        let advancedButton = UIButton.styled()
        advancedButton.configuration = .plain()
        advancedButton.configuration?.title = "手动输入地址和凭据"
        advancedButton.configuration?.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.subheadline)
            return result
        }
        advancedButton.accessibilityIdentifier = "advanced-connection"
        advancedButton.addTarget(self, action: #selector(toggleAdvanced), for: .touchUpInside)
        // Scanning leads where a camera exists; the Mac, which has none here, leads with pasting.
        #if targetEnvironment(macCatalyst)
        let canScan = false
        #else
        let canScan = true
        #endif
        let paste = UIButton.styled()
        paste.configuration = canScan || reason == .offline ? .secondaryAction("粘贴连接邀请") : .primaryAction("粘贴连接邀请")
        paste.accessibilityIdentifier = "paste-invitation"
        paste.addTarget(self, action: #selector(pasteInvitation), for: .touchUpInside)
        let scan = UIButton.styled()
        scan.configuration = reason == .offline ? .secondaryAction("扫码连接") : .primaryAction("扫码连接")
        scan.accessibilityIdentifier = "scan-invitation"
        scan.addTarget(self, action: #selector(scanInvitation), for: .touchUpInside)
        scan.isHidden = !canScan
        if reason != .offline { invitationAction = canScan ? (scan, "扫码连接") : (paste, "粘贴连接邀请") }
        [paste, scan, advancedButton].forEach { $0.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true }
        let stack = UIStackView(arrangedSubviews: [titleLabel, explanation])
        if reason == .firstRun || reason == .invalidCredential {
            let steps = invitationSteps(canScan: canScan)
            stack.addArrangedSubview(steps)
            stack.setCustomSpacing(24, after: steps)
        }
        stack.addArrangedSubview(errorLabel)
        if reason != .offline {
            let footnote = UILabel()
            footnote.text = "设备凭据只保存在这台设备的钥匙串里。"
            footnote.font = Typography.ui(.footnote)
            footnote.textColor = WebPalette.secondary
            footnote.numberOfLines = 0
            footnote.adjustsFontForContentSizeCategory = true
            [scan, paste, advancedButton, advanced, footnote].forEach(stack.addArrangedSubview)
            stack.setCustomSpacing(4, after: paste)
        }
        stack.axis = .vertical
        stack.spacing = 12
        stack.backgroundColor = WebPalette.surface
        stack.layer.cornerRadius = 12
        stack.isLayoutMarginsRelativeArrangement = true
        stack.directionalLayoutMargins = .init(top: 28, leading: 24, bottom: 24, trailing: 24)
        stack.setCustomSpacing(8, after: titleLabel)
        stack.setCustomSpacing(20, after: explanation)

        if reason == .offline {
            retryButton.configuration = .primaryAction("重试连接")
            retryButton.accessibilityIdentifier = "retry-connection"
            retryButton.addTarget(self, action: #selector(retryConnection), for: .touchUpInside)
            // A moved server needs a new invitation; the credential form stays hidden while offline.
            let moved = UILabel()
            moved.text = "服务器地址变了？可以使用新的连接邀请。"
            moved.font = Typography.ui(.footnote)
            moved.textColor = WebPalette.secondary
            moved.numberOfLines = 0
            moved.adjustsFontForContentSizeCategory = true
            [retryButton, moved, scan, paste].forEach(stack.addArrangedSubview)
            stack.setCustomSpacing(20, after: retryButton)
        }

        scroll.keyboardDismissMode = .interactive
        let fillWidth = stack.widthAnchor.constraint(equalToConstant: 440)
        fillWidth.priority = .defaultHigh
        let shrinkToFrame = scroll.contentLayoutGuide.heightAnchor.constraint(equalTo: scroll.frameLayoutGuide.heightAnchor)
        shrinkToFrame.priority = .defaultLow
        let centered = stack.centerYAnchor.constraint(equalTo: scroll.contentLayoutGuide.centerYAnchor)
        centered.priority = .defaultHigh
        view.addSubview(scroll)
        scroll.addSubview(stack)
        scroll.translatesAutoresizingMaskIntoConstraints = false
        stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            scroll.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor),
            scroll.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
            scroll.bottomAnchor.constraint(equalTo: view.keyboardLayoutGuide.topAnchor),
            scroll.contentLayoutGuide.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor),
            stack.centerXAnchor.constraint(equalTo: scroll.contentLayoutGuide.centerXAnchor),
            stack.topAnchor.constraint(greaterThanOrEqualTo: scroll.contentLayoutGuide.topAnchor, constant: 16),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: scroll.contentLayoutGuide.bottomAnchor, constant: -24),
            stack.widthAnchor.constraint(lessThanOrEqualTo: scroll.frameLayoutGuide.widthAnchor, constant: -48),
            stack.widthAnchor.constraint(lessThanOrEqualToConstant: 440),
            fillWidth,
            // Centered while it fits; a taller card or the keyboard makes the page scroll instead.
            scroll.contentLayoutGuide.heightAnchor.constraint(greaterThanOrEqualTo: scroll.frameLayoutGuide.heightAnchor),
            shrinkToFrame,
            centered,
        ])
    }

    private func invitationSteps(canScan: Bool) -> UIStackView {
        let texts = [
            "在网页版打开「设置 › 我的设备」",
            "点「添加设备」，网页上会出现二维码",
            canScan ? "用这台设备扫码，或复制邀请后粘贴到这里" : "点网页上的「在 SoVoice 中打开」，或复制邀请后粘贴到这里",
        ]
        let rows = texts.enumerated().map { index, text -> UIView in
            let number = UILabel()
            number.text = "\(index + 1)"
            number.font = Typography.ui(.footnote)
            number.textAlignment = .center
            number.textColor = .black
            number.backgroundColor = WebPalette.accent
            number.layer.cornerRadius = 11
            number.clipsToBounds = true
            number.isAccessibilityElement = false
            number.widthAnchor.constraint(equalToConstant: 22).isActive = true
            number.heightAnchor.constraint(equalToConstant: 22).isActive = true
            let label = UILabel()
            label.text = text
            label.font = Typography.ui(.body)
            label.adjustsFontForContentSizeCategory = true
            label.numberOfLines = 0
            label.accessibilityLabel = "第 \(index + 1) 步：" + text
            let row = UIStackView(arrangedSubviews: [number, label])
            row.spacing = 12
            row.alignment = .firstBaseline
            return row
        }
        let steps = UIStackView(arrangedSubviews: rows)
        steps.axis = .vertical
        steps.spacing = 10
        return steps
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        // Keep the connect button above the keyboard while the form is being filled in.
        guard hubField.isFirstResponder || credentialField.isFirstResponder else { return }
        scroll.scrollRectToVisible(connectButton.convert(connectButton.bounds, to: scroll).insetBy(dx: 0, dy: -12), animated: false)
    }

    private var message: String {
        switch reason {
        case .firstRun:
            "在已登录的网页版里生成一次连接邀请，这台设备就能读取你的资料库。"
        case .invalidCredential:
            "此设备的授权已失效，请在网页版重新添加这台设备。"
        case .insufficientScope:
            "设备凭据权限不足，请在 Hub Web 检查设备权限。"
        case .offline:
            "目前无法连接 Hub。已保留本地配置和设备凭据。"
        case .invalidStoredConfiguration:
            "已保存的配置无法使用，请重新输入。"
        case .credentialCleanupFailed:
            "设备凭据已失效，但本地安全凭据未能清除。请重试或检查系统钥匙串权限。"
        }
    }

    private func configure(_ field: UITextField, placeholder: String, identifier: String) {
        field.placeholder = placeholder
        field.applyFieldStyle()
        field.clearButtonMode = .whileEditing
        field.font = Typography.ui(.body)
        field.adjustsFontForContentSizeCategory = true
        field.accessibilityIdentifier = identifier
        field.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target + 4).isActive = true
    }

    private func labeled(_ text: String, field: UITextField) -> UIStackView {
        let label = UILabel()
        label.text = text
        label.font = Typography.ui(.headline)
        label.adjustsFontForContentSizeCategory = true
        let stack = UIStackView(arrangedSubviews: [label, field])
        stack.axis = .vertical
        stack.spacing = 8
        return stack
    }

    @objc private func toggleAdvanced() {
        advanced.isHidden.toggle()
        if let (button, title) = invitationAction {
            button.configuration = advanced.isHidden ? .primaryAction(title) : .secondaryAction(title)
        }
    }

    @objc private func pasteInvitation() {
        let alert = UIAlertController(title: "粘贴连接邀请", message: "粘贴从网页版「我的设备」复制的邀请。", preferredStyle: .alert)
        alert.addTextField { field in
            field.placeholder = "连接邀请"
            field.accessibilityIdentifier = "connection-invitation"
            field.autocapitalizationType = .none
            field.autocorrectionType = .no
        }
        alert.addAction(UIAlertAction(title: "取消", style: .cancel))
        alert.addAction(UIAlertAction(title: "继续", style: .default) { [weak self, weak alert] _ in
            guard let value = alert?.textFields?.first?.text else { return }
            // Wait for the input alert to dismiss before presenting confirmation.
            self?.dismiss(animated: true) { self?.onInvitation?(value) }
        })
        present(alert, animated: true)
    }

    @objc private func scanInvitation() {
        #if !targetEnvironment(macCatalyst)
        guard DataScannerViewController.isSupported, DataScannerViewController.isAvailable else {
            errorLabel.text = "无法使用相机。请检查相机权限，或选择「粘贴连接邀请」。"
            return
        }
        let scanner = DataScannerViewController(recognizedDataTypes: [.barcode(symbologies: [.qr])], recognizesMultipleItems: false)
        scanner.delegate = self
        scanner.navigationItem.rightBarButtonItem = UIBarButtonItem(title: "取消", style: .plain, target: self, action: #selector(cancelScan))
        self.scanner = scanner
        present(UINavigationController(rootViewController: scanner), animated: true) {
            do { try scanner.startScanning() }
            catch { self.cancelScan(); self.errorLabel.text = "无法启动相机，请粘贴连接邀请。" }
        }
        #endif
    }

    @objc private func cancelScan() {
        #if !targetEnvironment(macCatalyst)
        scanner?.stopScanning()
        scanner = nil
        #endif
        dismiss(animated: true)
    }

    @objc private func connect() {
        guard connectButton.isEnabled else { return }
        view.endEditing(true)
        errorLabel.text = nil
        connectButton.isEnabled = false
        retryButton.isEnabled = false
        Task {
            defer {
                connectButton.isEnabled = true
                retryButton.isEnabled = true
            }
            do {
                try await onConnect?(hubField.text ?? "", credentialField.text ?? "")
            } catch {
                errorLabel.text = (error as? LocalizedError)?.errorDescription
                    ?? "无法完成连接，请重试"
                UIAccessibility.post(notification: .announcement, argument: errorLabel.text)
            }
        }
    }

    @objc private func retryConnection() {
        guard retryButton.isEnabled else { return }
        connectButton.isEnabled = false
        retryButton.isEnabled = false
        Task {
            defer {
                connectButton.isEnabled = true
                retryButton.isEnabled = true
            }
            await onRetry?()
        }
    }
}

#if !targetEnvironment(macCatalyst)
extension ConfigurationViewController: DataScannerViewControllerDelegate {
    func dataScanner(_ dataScanner: DataScannerViewController, didAdd addedItems: [RecognizedItem], allItems: [RecognizedItem]) {
        for item in addedItems {
            if case .barcode(let barcode) = item, let value = barcode.payloadStringValue {
                dataScanner.stopScanning()
                scanner = nil
                dismiss(animated: true) { self.onInvitation?(value) }
                return
            }
        }
    }
}
#endif

#if DEBUG
private actor TestCredentialStore: CredentialStore {
    private var credential: String?

    init(_ credential: String?) { self.credential = credential }
    func load() async throws -> String? { credential }
    func save(_ credential: String) async throws { self.credential = credential }
    func delete() async throws { credential = nil }
}

private actor TestTransport: HubTransport {
    private let scenario: String
    private var identityRequestCount = 0
    private var mediaRequestCount = 0
    private var readingDetailCount = 0
    private var completedMedia: Set<String> = []
    private var recoveredMedia: Set<String> = []
    private var generated: Set<String> = []
    private var uploadOffset = 0
    private var completedIDs: Set<String> = []
    private var completionCount = 0

    init(scenario: String) { self.scenario = scenario }

    func send(_ request: URLRequest) async throws -> HubResponse {
        if scenario.hasPrefix("inbox-player-"), request.url?.path == "/client/v1/media/reading-long" {
            var detail = InboxFixture.detail("reading-long")
            var item = detail["item"] as! [String: Any]
            let bilibili = scenario == "inbox-player-bilibili"
            item["source"] = ["kind": bilibili ? "bilibili" : "youtube",
                "canonical_url": bilibili ? "https://www.bilibili.com/video/BV1B7411m7LV" : "https://www.youtube.com/watch?v=M7lc1UVf-VE",
                "playback_id": bilibili ? "BV1B7411m7LV" : "M7lc1UVf-VE"]
            detail["item"] = item
            return HubResponse(data: InboxFixture.data(["media": detail]), statusCode: 200)
        }
        if scenario == "inbox-writes", let path = request.url?.path {
            if path.hasPrefix("/client/v1/uploads") {
                guard request.value(forHTTPHeaderField: "Idempotency-Key") != nil else { return HubResponse(data: Data(), statusCode: 400) }
                if request.httpMethod == "DELETE" { return HubResponse(data: Data(), statusCode: 204) }
                if path.hasSuffix("/complete") {
                    return HubResponse(data: InboxFixture.data(["media": InboxFixture.detail("reading-long"), "reused": true]), statusCode: 200)
                }
                if request.httpMethod == "POST" { uploadOffset = 0 }
                if request.httpMethod == "PUT" { uploadOffset += request.httpBody?.count ?? 0 }
                return HubResponse(data: InboxFixture.data(["upload": ["upload_id": "test-upload", "chunk_size": 1024, "next_offset": uploadOffset, "expires_at": "2030-01-01T00:00:00Z"]]), statusCode: 200)
            }
            if path == "/client/v1/imports/url" {
                return HubResponse(data: InboxFixture.data(["media": InboxFixture.detail("reading-long"), "reused": true]), statusCode: 200)
            }
            if path == "/client/v1/media", request.httpMethod == "GET" {
                let items = ["attention-first", "reading-long", "stale-results", "empty-results"].map { id -> [String: Any] in
                    var item = InboxFixture.item(id)
                    if completedMedia.contains(id) { item["completed_at"] = "2026-09-11T00:00:00Z" }
                    if recoveredMedia.contains(id) { item["state"] = "processing"; item["attention"] = NSNull() }
                    return item
                }
                return HubResponse(data: InboxFixture.data(["media": items]), statusCode: 200)
            }
            let parts = path.split(separator: "/")
            if parts.count >= 4, parts[2] == "media", parts.last != "transcript" {
                let id = String(parts[3])
                if request.httpMethod == "POST" {
                    guard request.value(forHTTPHeaderField: "Idempotency-Key") != nil else { return HubResponse(data: Data(), statusCode: 400) }
                    if parts.last == "complete" { completedMedia.insert(id) }
                    if parts.contains("summaries") { generated.insert(id + "/" + String(parts.last!)) }
                    // Only the second source is accepted, so the test proves the chosen option was sent.
                    if parts.last == "retry",
                       let body = request.httpBody.flatMap({ try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }),
                       body["action"] as? String == "choose_source", body["option_id"] as? String == "source-bilibili" {
                        recoveredMedia.insert(id)
                    }
                }
                var detail = InboxFixture.detail(id)
                var item = detail["item"] as! [String: Any]
                if completedMedia.contains(id) { item["completed_at"] = "2026-09-11T00:00:00Z" }
                if recoveredMedia.contains(id) { item["state"] = "processing"; item["attention"] = NSNull() }
                detail["item"] = item
                var summaries = detail["summaries"] as! [[String: Any]]
                for index in summaries.indices where generated.contains(id + "/" + (summaries[index]["kind"] as! String)) {
                    summaries[index]["status"] = "queued"
                }
                detail["summaries"] = summaries
                return HubResponse(data: InboxFixture.data(["media": detail, "reused": false]), statusCode: 200)
            }
        }
        if scenario.hasPrefix("inbox"), let path = request.url?.path, path.hasPrefix("/client/v1/media") {
            mediaRequestCount += 1
            if scenario == "inbox-reauth", path != "/client/v1/media", mediaRequestCount == 2 {
                return HubResponse(data: Data(), statusCode: 401)
            }
            if scenario == "inbox-offline", path == "/client/v1/media/reading-long" {
                readingDetailCount += 1
                if readingDetailCount == 2 { throw URLError(.notConnectedToInternet) }
            }
            if scenario == "inbox-disappears", path == "/client/v1/media", mediaRequestCount > 1 {
                return HubResponse(data: InboxFixture.data(["media": [InboxFixture.item("attention-first")]]), statusCode: 200)
            }
            if request.httpMethod == "POST", path.hasSuffix("/complete") {
                completionCount += 1
                if scenario == "inbox-complete-failure", completionCount == 1 { throw URLError(.timedOut) }
                completedIDs.insert(String(path.split(separator: "/")[3]))
            }
            if request.httpMethod == "POST", path.hasSuffix("/uncomplete") {
                completedIDs.remove(String(path.split(separator: "/")[3]))
            }
            return InboxFixture.response(path: path, completedIDs: completedIDs)
        }
        if request.url?.path == "/client/v1/media" {
            return HubResponse(data: Data(#"{"media":[]}"#.utf8), statusCode: 200)
        }
        if request.httpMethod == "DELETE" {
            return HubResponse(data: Data(), statusCode: 204)
        }
        if request.url?.path == "/client/v1/pair" {
            return HubResponse(data: Data(#"{"credential":"sovoice_client_synthetic"}"#.utf8), statusCode: 201)
        }
        identityRequestCount += 1
        if scenario == "offline-start" && identityRequestCount == 1 { throw URLError(.notConnectedToInternet) }
        if scenario == "failure" || (scenario == "reauth" && identityRequestCount == 1) {
            let status = scenario == "failure" ? 403 : 401
            return HubResponse(data: Data(#"{"code":"authorization_failed"}"#.utf8), statusCode: status)
        }
        return HubResponse(
            data: Data(#"{"api_version":"1","identity":{"identity_id":"ui-test-device","name":"测试设备","scopes":["media:read","media:import","media:summarize","media:retry","media:complete"]}}"#.utf8),
            statusCode: 200
        )
    }
}
#endif
