import UIKit

@MainActor
final class InboxWorkspaceViewController: UIViewController, UINavigationControllerDelegate, UIGestureRecognizerDelegate {
    private let store: InboxStore
    private let list: InboxViewController
    private let detail: MediaDetailViewController
    private let listNavigation: UINavigationController
    private let readingHost = ReadingHostViewController()
    private let columns = UIStackView()
    private var listWidth: NSLayoutConstraint!
    private var reading = false
    private var hasOpenedReading = false
    // Reading beside the list can hide it; the choice holds until the reader shows the list again.
    private var libraryCollapsed = false
    // Wide layouts show the reading column beside the list; narrow ones push it.
    private var split: Bool?
    private let banner = StatusBanner()
    private let bannerHost = UILayoutGuide()
    private var bannerHostConstraints: [Bool: [NSLayoutConstraint]] = [:]
    private var bannerHostBesideList: Bool?
    private var bannerReading: Bool?
    private var bannerKey: String?
    private var bannerDismissal: Task<Void, Never>?
    private var bannerBottom: NSLayoutConstraint!

    init(identity: Identity, session: HubSession) {
        let store = InboxStore(reader: session)
        self.store = store
        list = InboxViewController(identity: identity, session: session, store: store)
        detail = MediaDetailViewController(store: store)
        listNavigation = UINavigationController(rootViewController: list)
        super.init(nibName: nil, bundle: nil)
        list.onSelect = { [weak self] in
            self?.reading = true
            self?.updateColumns()
        }
        list.onOpenPodcast = { [weak self] in self?.detail.setPlaybackActive(false) }
        list.onClosePodcast = { [weak self] in
            guard let self else { return }
            detail.setPlaybackActive(reading && store.isForeground)
        }
        detail.onClose = { [weak self] in
            self?.reading = false
            self?.updateColumns()
        }
        detail.onToggleLibrary = { [weak self] in
            guard let self else { return }
            libraryCollapsed.toggle()
            updateColumns()
        }
        store.onOpenSelection = { [weak self] in
            self?.reading = true
            self?.updateColumns()
        }
        store.onCompletionNavigation = { [weak self] id in
            // Completing the last item returns to the library; otherwise reading moves to the next one.
            guard id == nil else { return }
            self?.reading = false
            self?.updateColumns()
        }
        store.onChange = { [weak self] in
            self?.list.render()
            self?.detail.render()
            self?.renderBanner()
        }
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = WebPalette.background
        view.tintColor = WebPalette.accentText
        columns.axis = .horizontal
        view.addSubview(columns)
        columns.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            columns.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            columns.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            columns.topAnchor.constraint(equalTo: view.topAnchor),
            columns.bottomAnchor.constraint(equalTo: view.bottomAnchor),
        ])
        addChild(listNavigation)
        columns.addArrangedSubview(listNavigation.view)
        listNavigation.didMove(toParent: self)
        listNavigation.delegate = self
        listNavigation.interactivePopGestureRecognizer?.delegate = self
        // A full-width back swipe would fight the player's scrubber and wide tables; keep the edge swipe.
        listNavigation.interactiveContentPopGestureRecognizer?.isEnabled = false
        listWidth = listNavigation.view.widthAnchor.constraint(equalToConstant: 320)
        detail.showsCloseButton = true

        // The banner stays over the reading column so it never scrolls away or covers the list.
        view.addLayoutGuide(bannerHost)
        view.addSubview(banner)
        banner.translatesAutoresizingMaskIntoConstraints = false
        banner.onAction = { [weak self] in self?.performBannerAction() }
        bannerHostConstraints = [
            false: [bannerHost.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor)],
            true: [bannerHost.leadingAnchor.constraint(equalTo: listNavigation.view.trailingAnchor)],
        ]
        let fill = banner.widthAnchor.constraint(equalTo: bannerHost.widthAnchor, constant: -32)
        fill.priority = .defaultHigh
        bannerBottom = banner.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -12)
        NSLayoutConstraint.activate([
            bannerHost.topAnchor.constraint(equalTo: view.topAnchor),
            bannerHost.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            bannerHost.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor),
            banner.centerXAnchor.constraint(equalTo: bannerHost.centerXAnchor),
            banner.widthAnchor.constraint(lessThanOrEqualToConstant: 560),
            banner.widthAnchor.constraint(lessThanOrEqualTo: bannerHost.widthAnchor, constant: -32),
            fill,
            bannerBottom,
        ])
        updateColumns()
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        updateColumns()
        // In the narrow layout the banner rests on the reading page's completion bar instead of covering it.
        let bar = reading && split == false ? detail.bottomBarHeight : 0
        if bannerBottom.constant != -(12 + bar) { bannerBottom.constant = -(12 + bar) }
        let obstruction = banner.isHidden ? 0 : view.safeAreaLayoutGuide.layoutFrame.maxY - banner.frame.minY + 12
        detail.setBottomObstruction(max(0, obstruction))
    }

    private func updateColumns() {
        guard isViewLoaded else { return }
        let wide = view.bounds.width > 760 && traitCollection.userInterfaceIdiom != .phone
        let switched = split != wide
        if switched { moveDetail(split: wide) }
        detail.showsLibraryToggle = wide
        detail.libraryCollapsed = libraryCollapsed
        // On the Mac the reading actions join the library's in the window toolbar.
        let windowToolbar = wide && traitCollection.userInterfaceIdiom == .mac
        detail.hostsActionsInWindowToolbar = windowToolbar
        list.readingToolbarItems = windowToolbar && reading ? detail.windowToolbarItems : []
        if wide {
            let hidesList = reading && libraryCollapsed
            listWidth.constant = 320 + view.safeAreaInsets.left
            listWidth.isActive = reading && !hidesList
            if listNavigation.view.isHidden != hidesList { listNavigation.view.isHidden = hidesList }
            detail.view.isHidden = !reading
        } else if listNavigation.transitionCoordinator == nil {
            // Never fight an interactive back swipe; its end state reaches the delegate below.
            let pushed = listNavigation.viewControllers.contains(readingHost)
            if reading && !pushed && list.isSearchPresented {
                list.endSearchPresentation { [weak self] in self?.updateColumns() }
            } else {
                if reading && !pushed { listNavigation.pushViewController(readingHost, animated: !switched) }
                if !reading && pushed { listNavigation.popToViewController(list, animated: true) }
            }
        }
        if reading { hasOpenedReading = true }
        // Nothing is highlighted until an item has actually been opened, in every layout.
        list.showsSelection = hasOpenedReading
        store.setDetailVisible(reading)
        detail.setPlaybackActive(reading && store.isForeground && !listIsCovered)
        let besideList = wide && reading && !libraryCollapsed
        if bannerHostBesideList != besideList {
            if let previous = bannerHostBesideList { NSLayoutConstraint.deactivate(bannerHostConstraints[previous] ?? []) }
            NSLayoutConstraint.activate(bannerHostConstraints[besideList] ?? [])
            bannerHostBesideList = besideList
        }
        if bannerReading != reading {
            bannerReading = reading
            renderBanner()
            // Opening or closing reading ends any text editing, so the menu commands can reach us again.
            if isViewLoaded, view.window != nil { becomeFirstResponder() }
        }
    }

    private func moveDetail(split wide: Bool) {
        split = wide
        detail.placesCompletionInHeader = wide
        // The narrow layout always shows the list when reading closes, so a hidden list starts over.
        if !wide { libraryCollapsed = false; listNavigation.view.isHidden = false }
        if wide, listNavigation.viewControllers.contains(readingHost) {
            listNavigation.setViewControllers([list], animated: false)
        }
        if detail.parent != nil {
            detail.willMove(toParent: nil)
            detail.view.removeFromSuperview()
            detail.removeFromParent()
        }
        if wide {
            addChild(detail)
            columns.addArrangedSubview(detail.view)
            detail.didMove(toParent: self)
        } else {
            listWidth.isActive = false
            detail.view.isHidden = false
            readingHost.embed(detail)
        }
    }

    func navigationController(_ navigationController: UINavigationController, didShow viewController: UIViewController, animated: Bool) {
        // A back swipe or back button in the narrow layout ends reading.
        guard split == false, viewController === list, reading else { return }
        reading = false
        updateColumns()
    }

    func gestureRecognizerShouldBegin(_ gestureRecognizer: UIGestureRecognizer) -> Bool {
        listNavigation.viewControllers.count > 1 && listNavigation.transitionCoordinator == nil
    }

    // Reading menu commands (see AppDelegate.buildMenu); this controller stays in the responder chain.
    override var canBecomeFirstResponder: Bool { true }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        becomeFirstResponder()
    }

    // Esc also closes reading unless an embedded page holds keyboard focus; ⌘[ in the menu always works.
    override var keyCommands: [UIKeyCommand]? {
        let escape = UIKeyCommand(input: UIKeyCommand.inputEscape, modifierFlags: [], action: #selector(closeReadingCommand))
        escape.wantsPriorityOverSystemBehavior = true
        return [escape]
    }

    override func canPerformAction(_ action: Selector, withSender sender: Any?) -> Bool {
        switch action {
        case #selector(closeReadingCommand), #selector(showSectionCommand(_:)): reading
        case #selector(toggleCompletionCommand): reading && detail.canToggleCompletion
        case #selector(previousItemCommand), #selector(nextItemCommand): !store.visibleItems.isEmpty && !store.isMutating
        case #selector(searchLibraryCommand), #selector(addMediaCommand), #selector(refreshCommand):
            view.window?.rootViewController?.presentedViewController == nil
        default: super.canPerformAction(action, withSender: sender)
        }
    }

    override func validate(_ command: UICommand) {
        super.validate(command)
        if command.action == #selector(toggleCompletionCommand) { command.title = detail.completionActionTitle }
    }

    @objc func closeReadingCommand() {
        reading = false
        updateColumns()
    }

    @objc func searchLibraryCommand() {
        libraryCollapsed = false
        if split == false { reading = false }
        updateColumns()
        // In the narrow layout the list comes back first; search opens once it is on screen.
        if let coordinator = listNavigation.transitionCoordinator {
            coordinator.animate(alongsideTransition: nil) { [weak self] _ in self?.list.focusSearch() }
        } else {
            list.focusSearch()
        }
    }

    @objc func addMediaCommand() { list.importMedia() }
    @objc func refreshCommand() { Task { await store.refresh() } }

    @objc func previousItemCommand() { moveSelection(by: -1) }
    @objc func nextItemCommand() { moveSelection(by: 1) }
    @objc func toggleCompletionCommand() { detail.toggleCompletion() }

    @objc func showSectionCommand(_ command: UICommand) {
        guard let index = command.propertyList as? Int, ReadingSection.allCases.indices.contains(index) else { return }
        store.section = ReadingSection.allCases[index]
    }

    private func moveSelection(by offset: Int) {
        let items = store.visibleItems
        let current = items.firstIndex { $0.mediaID == store.selectedID }
        let index = current.map { $0 + offset } ?? 0
        guard items.indices.contains(index) else { return }
        store.select(items[index].mediaID)
        reading = true
        updateColumns()
    }

    private func renderBanner() {
        guard isViewLoaded else { return }
        let readError = reading ? (store.detailError ?? (store.section == .transcript ? store.transcriptError : nil)) : nil
        var key: String?
        if let error = store.mutationError {
            key = "error:" + error
            banner.show(error, tone: .error, actionTitle: "重试", identifiers: ("detail-error", "retry-reading"))
        } else if let error = readError {
            key = "error:" + error
            banner.show(error, tone: .error, actionTitle: "重试读取", identifiers: ("detail-error", "retry-reading"))
        } else if let item = store.undoableCompletion {
            key = "undo:" + item.mediaID
            banner.show("已标记完成：" + item.title, tone: .info, actionTitle: "撤销", identifiers: ("completion-undo-message", "undo-completion"))
        } else if let notice = store.notice {
            key = "notice:" + notice
            banner.show(notice, tone: .info, actionTitle: nil, identifiers: ("status-notice", nil))
        }
        banner.setActionEnabled(!store.isMutating)
        if banner.isHidden != (key == nil) {
            banner.isHidden = key == nil
            view.setNeedsLayout()
        }
        guard key != bannerKey else { return }
        bannerKey = key
        bannerDismissal?.cancel()
        guard let key else { return }
        UIAccessibility.post(notification: .announcement, argument: banner.text)
        let undo = key.hasPrefix("undo:")
        guard undo || key.hasPrefix("notice:") else { return }
        let delay: Duration = undo ? .seconds(UIAccessibility.isVoiceOverRunning ? 12 : 6) : .seconds(3)
        bannerDismissal = Task { [weak self] in
            try? await Task.sleep(for: delay)
            guard !Task.isCancelled, let self else { return }
            if undo { store.dismissUndo() } else { store.dismissNotice() }
        }
    }

    private func performBannerAction() {
        if store.mutationError != nil {
            Task { await store.retryMutation() }
        } else if reading, store.detailError != nil || store.transcriptError != nil {
            store.retryRead()
        } else if store.undoableCompletion != nil {
            Task { await store.undoCompletion() }
        }
    }

    func setActive(_ active: Bool) {
        store.setForeground(active)
        // Leaving the foreground releases the player; it reloads, paused, when the app returns.
        if !active { detail.stopPlayback() }
        detail.setPlaybackActive(active && reading && !listIsCovered)
    }

    // A sheet over the library pauses reading playback; the library's own search does not.
    private var listIsCovered: Bool {
        guard let presented = list.presentedViewController else { return false }
        return !(presented is UISearchController)
    }

    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        store.setForeground(false)
    }
}

@MainActor
private final class ReadingHostViewController: UIViewController {
    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = WebPalette.background
        // The library's large title must not reserve space above the reading page's own header.
        navigationItem.largeTitleDisplayMode = .never
    }

    override func viewWillAppear(_ animated: Bool) {
        super.viewWillAppear(animated)
        // The reading page draws its own header with a back button.
        navigationController?.setNavigationBarHidden(true, animated: animated)
    }

    func embed(_ child: UIViewController) {
        addChild(child)
        view.addSubview(child.view)
        child.view.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            child.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            child.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            child.view.topAnchor.constraint(equalTo: view.topAnchor),
            child.view.bottomAnchor.constraint(equalTo: view.bottomAnchor),
        ])
        child.didMove(toParent: self)
    }
}

@MainActor
private final class StatusBanner: UIView {
    enum Tone { case info, error }

    var onAction: (() -> Void)?
    var text: String? { message.text }
    private let icon = UIImageView()
    private let message = UILabel()
    private let action = UIButton.styled()

    init() {
        super.init(frame: .zero)
        isHidden = true
        layer.cornerRadius = 12
        layer.borderWidth = 1
        layer.borderColor = UIColor(white: 1, alpha: 0.12).cgColor
        layer.shadowColor = UIColor.black.cgColor
        layer.shadowOpacity = 0.2
        layer.shadowRadius = 10
        layer.shadowOffset = CGSize(width: 0, height: 4)
        icon.tintColor = .white
        icon.preferredSymbolConfiguration = UIImage.SymbolConfiguration(textStyle: .body)
        icon.setContentHuggingPriority(.required, for: .horizontal)
        icon.setContentCompressionResistancePriority(.required, for: .horizontal)
        message.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        message.font = Typography.ui(.subheadline)
        message.adjustsFontForContentSizeCategory = true
        message.textColor = .white
        message.numberOfLines = 3
        var configuration = UIButton.Configuration.plain()
        configuration.contentInsets = .init(top: 10, leading: 12, bottom: 10, trailing: 12)
        configuration.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.headline)
            return result
        }
        action.configuration = configuration
        action.setContentHuggingPriority(.required, for: .horizontal)
        action.setContentCompressionResistancePriority(.required, for: .horizontal)
        action.addTarget(self, action: #selector(performAction), for: .touchUpInside)
        let stack = UIStackView(arrangedSubviews: [icon, message, action])
        stack.alignment = .center
        stack.spacing = 10
        stack.isLayoutMarginsRelativeArrangement = true
        stack.directionalLayoutMargins = .init(top: 6, leading: 16, bottom: 6, trailing: 6)
        addSubview(stack)
        stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: trailingAnchor),
            stack.topAnchor.constraint(equalTo: topAnchor),
            stack.bottomAnchor.constraint(equalTo: bottomAnchor),
            heightAnchor.constraint(greaterThanOrEqualToConstant: 52),
            action.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target),
        ])
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    func show(_ text: String, tone: Tone, actionTitle: String?, identifiers: (message: String, action: String?)) {
        if message.text != text { message.text = text }
        // Fixed dark and red fills keep white text and the amber action legible in both themes.
        backgroundColor = tone == .error
            ? UIColor(red: 0.70, green: 0.15, blue: 0.12, alpha: 1) : UIColor(white: 0.16, alpha: 1)
        icon.image = UIImage(systemName: tone == .error ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
        action.configuration?.title = actionTitle
        action.configuration?.baseForegroundColor = tone == .error ? .white : WebPalette.accent
        action.isHidden = actionTitle == nil
        message.accessibilityIdentifier = identifiers.message
        action.accessibilityIdentifier = identifiers.action
    }

    func setActionEnabled(_ enabled: Bool) { action.isEnabled = enabled }

    @objc private func performAction() { onAction?() }
}
