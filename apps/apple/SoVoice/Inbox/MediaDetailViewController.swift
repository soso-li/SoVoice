import UIKit

@MainActor
final class MediaDetailViewController: UIViewController, UITextViewDelegate {
    private let player = SourcePlayerView()
    private let store: InboxStore
    private let scroll = UIScrollView()
    private let heading = UILabel()
    private let metaLabel = UILabel()
    private let more = UIButton.styled()
    private let closeButton = UIButton.styled()
    var onClose: (() -> Void)?
    var showsCloseButton = false { didSet { closeButton.isHidden = !showsCloseButton } }
    // Wide layouts keep “完成并下一条” beside the menu; narrow ones put it in a bar under the thumb.
    var placesCompletionInHeader = false {
        didSet { if oldValue != placesCompletionInHeader, isViewLoaded { placeCompletion() } }
    }
    // Beside the library the reading column can hide the list to give video and text the whole window.
    var onToggleLibrary: (() -> Void)?
    var showsLibraryToggle = false { didSet { if isViewLoaded { updateColumnChrome() } } }
    var libraryCollapsed = false { didSet { if isViewLoaded { updateColumnChrome() } } }
    private let libraryToggle = UIButton.styled()
    private let leadingSeparator = UIView()
    // On the Mac the window toolbar carries these actions beside the library's own, so the column has no header.
    var hostsActionsInWindowToolbar = false {
        didSet { if isViewLoaded, oldValue != hostsActionsInWindowToolbar { header.isHidden = hostsActionsInWindowToolbar } }
    }
    private(set) lazy var windowToolbarItems: [UIBarButtonItem] = [toolbarLibraryItem, toolbarCompleteItem, toolbarMoreItem]
    private lazy var toolbarCompleteItem: UIBarButtonItem = {
        let item = UIBarButtonItem(title: "完成并下一条", style: .prominent, target: self, action: #selector(toggleCompletion))
        item.tintColor = WebPalette.accent
        return item
    }()
    private lazy var toolbarMoreItem = UIBarButtonItem(image: UIImage(systemName: "ellipsis.circle"), menu: more.menu)
    private lazy var toolbarLibraryItem = UIBarButtonItem(image: UIImage(systemName: "sidebar.left"),
                                                          primaryAction: UIAction { [weak self] _ in self?.onToggleLibrary?() })
    // Wide, landscape-shaped reading areas put the video beside the text instead of above it.
    private var stackedConstraints: [NSLayoutConstraint] = []
    private var sideBySideConstraints: [NSLayoutConstraint] = []
    private var sideBySide = false
    private let sections = UISegmentedControl(items: ["转述摘要", "普通摘要", "章节摘要", "字幕列表"])
    private let playerToggle = UIButton.styled()
    private let header = UIStackView()
    private let toolbar = UIStackView()
    private let sectionBar = UIStackView()
    private let bottomBar = UIView()
    private var completionConstraints: [NSLayoutConstraint] = []
    private var scrollAboveBar: NSLayoutConstraint!
    private var scrollAboveSafeArea: NSLayoutConstraint!
    private let refreshControl = UIRefreshControl()
    private var playbackRequested = false
    private static let playerCollapsedKey = "reading-player-collapsed"
    // About 36 characters per line at the standard reading size, even in wide windows.
    private static let readingWidth: CGFloat = 720
    private var playerCollapsed = UserDefaults.standard.bool(forKey: MediaDetailViewController.playerCollapsedKey) {
        didSet { UserDefaults.standard.set(playerCollapsed, forKey: Self.playerCollapsedKey) }
    }
    private let status = UILabel()
    private let mutationStatus = UILabel()
    private let summarize = UIButton.styled()
    private let attentionCard = UIStackView()
    private let attentionMessage = UILabel()
    private let attentionOptions = UIButton.styled()
    private let recovery = UIButton.styled()
    private var selectedOptionID: String?
    private var attentionKey: String?
    private let body = UITextView()
    private let summary = SummaryContentView()
    private let completeButton = UIButton.styled()
    private var completionStyle: String?
    private var pendingOffset: CGPoint?
    private var displayedKey: String?
    private var displayedBody = ""
    private var displayedDetail: MediaDetail?
    private var offsets: [String: CGPoint] = [:]

    init(store: InboxStore) {
        self.store = store
        super.init(nibName: nil, bundle: nil)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = WebPalette.background
        view.tintColor = WebPalette.accentText
        // The full title sits under the player instead of being cut short in the top bar.
        heading.font = UIFontMetrics(forTextStyle: .title3).scaledFont(for: Typography.font(size: 20, bold: true))
        heading.adjustsFontForContentSizeCategory = true
        heading.numberOfLines = 0
        heading.accessibilityIdentifier = "media-title"
        heading.accessibilityTraits = .header
        metaLabel.font = Typography.ui(.footnote)
        metaLabel.adjustsFontForContentSizeCategory = true
        metaLabel.numberOfLines = 0
        metaLabel.textColor = WebPalette.secondary
        metaLabel.accessibilityIdentifier = "media-meta"
        more.setImage(UIImage(systemName: "ellipsis.circle"), for: .normal)
        more.accessibilityLabel = "更多信息"
        more.accessibilityIdentifier = "media-more"
        more.showsMenuAsPrimaryAction = true
        more.menu = UIMenu(children: [UIDeferredMenuElement.uncached { [weak self] completion in
            guard let self else { completion([]); return }
            let info = UIAction(title: "媒体信息", image: UIImage(systemName: "info.circle")) { [weak self] _ in self?.showMore() }
            let sizes = UIMenu(title: "正文大小", children: ReadingTextSize.allCases.map { size in
                UIAction(title: size.label, state: ReadingTextSize.current == size ? .on : .off) { [weak self] _ in
                    ReadingTextSize.current = size
                    self?.displayedKey = nil
                    self?.render()
                }
            })
            let refresh = UIAction(title: "刷新", image: UIImage(systemName: "arrow.clockwise")) { [weak self] _ in self?.refresh() }
            completion(playerMenuItems + regenerateMenuItems + [sizes, refresh, info])
        }])
        var back = UIButton.Configuration.plain()
        back.image = UIImage(systemName: "chevron.left")
        back.title = "资料库"
        back.imagePadding = 4
        back.contentInsets = .init(top: 10, leading: 0, bottom: 10, trailing: 8)
        back.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.body)
            return result
        }
        closeButton.configuration = back
        closeButton.accessibilityLabel = "返回资料库"
        closeButton.accessibilityIdentifier = "close-reading"
        closeButton.isHidden = !showsCloseButton
        closeButton.addTarget(self, action: #selector(closeReading), for: .touchUpInside)
        closeButton.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        completeButton.accessibilityIdentifier = "complete-media"
        completeButton.addTarget(self, action: #selector(toggleCompletion), for: .touchUpInside)
        completeButton.setContentCompressionResistancePriority(.required, for: .horizontal)
        completeButton.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        libraryToggle.setImage(UIImage(systemName: "sidebar.left"), for: .normal)
        libraryToggle.accessibilityIdentifier = "toggle-library"
        libraryToggle.addAction(UIAction { [weak self] _ in self?.onToggleLibrary?() }, for: .touchUpInside)
        libraryToggle.widthAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        libraryToggle.heightAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        leadingSeparator.backgroundColor = WebPalette.line
        // Only going back and the menu stay on top; refreshing is a pull or a menu item.
        [closeButton, libraryToggle, UIView(), more].forEach(header.addArrangedSubview)
        header.alignment = .center
        header.spacing = 8
        more.widthAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        more.heightAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        sections.selectedSegmentIndex = 0
        // System segmented styling, shared with the completion switch, keeps the selection obvious.
        sections.setTitleTextAttributes([.font: Typography.ui(.subheadline)], for: .normal)
        sections.accessibilityLabel = "阅读内容"
        sections.accessibilityIdentifier = "reading-sections"
        sections.addTarget(self, action: #selector(changeSection), for: .valueChanged)
        sections.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        playerToggle.accessibilityIdentifier = "toggle-player"
        playerToggle.addTarget(self, action: #selector(togglePlayer), for: .touchUpInside)
        playerToggle.widthAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        playerToggle.heightAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        for label in [status, mutationStatus] {
            label.font = Typography.ui(.footnote)
            label.adjustsFontForContentSizeCategory = true
            label.numberOfLines = 0
            label.textColor = WebPalette.secondary
        }
        status.accessibilityIdentifier = "result-status"
        mutationStatus.accessibilityIdentifier = "mutation-status"
        summarize.titleLabel?.font = Typography.ui(.body)
        summarize.accessibilityIdentifier = "request-summary"
        summarize.addTarget(self, action: #selector(requestSummary), for: .touchUpInside)
        summarize.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        buildAttentionCard()
        body.isEditable = false
        #if targetEnvironment(macCatalyst)
        body.isAccessibilityElement = true
        #endif
        body.isScrollEnabled = false
        body.backgroundColor = .clear
        body.font = Typography.reading(size: CGFloat(ReadingTextSize.current.rawValue))
        body.adjustsFontForContentSizeCategory = true
        body.textContainerInset = .zero
        body.textContainer.lineFragmentPadding = 0
        body.accessibilityIdentifier = "reading-body"
        body.delegate = self
        summary.onResize = { [weak self] in self?.restoreOffset() }
        summary.onSeek = { [weak self] milliseconds in self?.seek(milliseconds) }
        toolbar.addArrangedSubview(header)
        toolbar.axis = .vertical
        toolbar.spacing = 12
        // The section switcher stays fixed under the player instead of scrolling away.
        [sections, playerToggle].forEach(sectionBar.addArrangedSubview)
        sectionBar.alignment = .center
        sectionBar.spacing = 8
        // Errors and retries appear in the workspace banner, which stays visible while reading scrolls.
        let titleBlock = UIStackView(arrangedSubviews: [heading, metaLabel])
        titleBlock.axis = .vertical
        titleBlock.spacing = 4
        let readingViews: [UIView] = [titleBlock, attentionCard, status, mutationStatus, summarize, summary, body]
        let stack = UIStackView(arrangedSubviews: readingViews)
        stack.axis = .vertical
        stack.spacing = 8
        stack.setCustomSpacing(14, after: titleBlock)
        stack.setCustomSpacing(14, after: attentionCard)
        bottomBar.backgroundColor = WebPalette.background
        let hairline = UIView()
        hairline.backgroundColor = WebPalette.line
        bottomBar.addSubview(hairline)
        hairline.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(scroll)
        view.addSubview(toolbar)
        view.addSubview(sectionBar)
        view.addSubview(bottomBar)
        scroll.addSubview(stack)
        scroll.accessibilityIdentifier = "detail-scroll"
        scroll.refreshControl = refreshControl
        refreshControl.addTarget(self, action: #selector(refresh), for: .valueChanged)
        scroll.translatesAutoresizingMaskIntoConstraints = false
        stack.translatesAutoresizingMaskIntoConstraints = false
        toolbar.translatesAutoresizingMaskIntoConstraints = false
        sectionBar.translatesAutoresizingMaskIntoConstraints = false
        bottomBar.translatesAutoresizingMaskIntoConstraints = false
        scrollAboveBar = scroll.bottomAnchor.constraint(equalTo: bottomBar.topAnchor)
        scrollAboveSafeArea = scroll.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor)
        NSLayoutConstraint.activate([
            bottomBar.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            bottomBar.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            bottomBar.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            hairline.leadingAnchor.constraint(equalTo: bottomBar.leadingAnchor),
            hairline.trailingAnchor.constraint(equalTo: bottomBar.trailingAnchor),
            hairline.topAnchor.constraint(equalTo: bottomBar.topAnchor),
            hairline.heightAnchor.constraint(equalToConstant: 1 / max(1, traitCollection.displayScale)),
            toolbar.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 16),
            toolbar.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -16),
            toolbar.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
            scroll.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor),
            scroll.contentLayoutGuide.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor),
            stack.centerXAnchor.constraint(equalTo: scroll.contentLayoutGuide.centerXAnchor),
            stack.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor, constant: 4),
            stack.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor, constant: -24),
            stack.widthAnchor.constraint(lessThanOrEqualTo: scroll.frameLayoutGuide.widthAnchor, constant: -32),
            stack.widthAnchor.constraint(lessThanOrEqualToConstant: Self.readingWidth),
            fill(stack.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor, constant: -32)),
        ])
        view.addSubview(player)
        player.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(leadingSeparator)
        leadingSeparator.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            player.topAnchor.constraint(equalTo: toolbar.bottomAnchor, constant: 2),
            scroll.topAnchor.constraint(equalTo: sectionBar.bottomAnchor, constant: 4),
            leadingSeparator.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            leadingSeparator.topAnchor.constraint(equalTo: view.topAnchor),
            leadingSeparator.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            leadingSeparator.widthAnchor.constraint(equalToConstant: 1 / max(1, traitCollection.displayScale)),
        ])
        // Stacked: the video spans the page above the switcher and the text.
        stackedConstraints = [
            player.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            player.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            sectionBar.topAnchor.constraint(equalTo: player.bottomAnchor, constant: 6),
            sectionBar.centerXAnchor.constraint(equalTo: view.safeAreaLayoutGuide.centerXAnchor),
            sectionBar.widthAnchor.constraint(lessThanOrEqualTo: view.safeAreaLayoutGuide.widthAnchor, constant: -32),
            sectionBar.widthAnchor.constraint(lessThanOrEqualToConstant: Self.readingWidth),
            fill(sectionBar.widthAnchor.constraint(equalTo: view.safeAreaLayoutGuide.widthAnchor, constant: -32)),
            scroll.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor),
        ]
        // Side by side: the video takes the left half and the switcher and text the full height on the right.
        sideBySideConstraints = [
            player.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor),
            player.widthAnchor.constraint(equalTo: view.safeAreaLayoutGuide.widthAnchor, multiplier: 0.5),
            sectionBar.topAnchor.constraint(equalTo: toolbar.bottomAnchor, constant: 2),
            sectionBar.leadingAnchor.constraint(equalTo: player.trailingAnchor, constant: 16),
            sectionBar.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -16),
            scroll.leadingAnchor.constraint(equalTo: player.trailingAnchor),
        ]
        NSLayoutConstraint.activate(stackedConstraints)
        updateColumnChrome()
        placeCompletion()
    }

    private func updateColumnChrome() {
        libraryToggle.isHidden = !showsLibraryToggle
        libraryToggle.accessibilityLabel = libraryCollapsed ? "展开资料库栏" : "收起资料库栏"
        toolbarLibraryItem.accessibilityLabel = libraryToggle.accessibilityLabel
        toolbarLibraryItem.title = libraryToggle.accessibilityLabel
        // Beside the library the reading column reads as a separate white page.
        view.backgroundColor = showsLibraryToggle ? WebPalette.surface : WebPalette.background
        leadingSeparator.isHidden = !showsLibraryToggle || libraryCollapsed
    }

    private func updateLayoutMode() {
        let size = view.bounds.size
        let wanted = player.hasVideo && !playerCollapsed && size.width >= 700 && size.width >= size.height * 1.25
        guard wanted != sideBySide else { return }
        sideBySide = wanted
        NSLayoutConstraint.deactivate(wanted ? stackedConstraints : sideBySideConstraints)
        NSLayoutConstraint.activate(wanted ? sideBySideConstraints : stackedConstraints)
        view.setNeedsLayout()
    }

    private func placeCompletion() {
        NSLayoutConstraint.deactivate(completionConstraints)
        completeButton.removeFromSuperview()
        completionStyle = nil
        // Beside the menu the button hugs its title; in the bottom bar it spans the reading width.
        completeButton.setContentHuggingPriority(placesCompletionInHeader ? .required : .defaultLow, for: .horizontal)
        if placesCompletionInHeader {
            header.insertArrangedSubview(completeButton, at: header.arrangedSubviews.count - 1)
            completionConstraints = []
        } else {
            bottomBar.addSubview(completeButton)
            completeButton.translatesAutoresizingMaskIntoConstraints = false
            let fill = completeButton.widthAnchor.constraint(equalTo: view.safeAreaLayoutGuide.widthAnchor, constant: -32)
            fill.priority = .defaultHigh
            completionConstraints = [
                completeButton.centerXAnchor.constraint(equalTo: view.safeAreaLayoutGuide.centerXAnchor),
                completeButton.widthAnchor.constraint(lessThanOrEqualTo: view.safeAreaLayoutGuide.widthAnchor, constant: -32),
                completeButton.widthAnchor.constraint(lessThanOrEqualToConstant: Self.readingWidth),
                fill,
                completeButton.topAnchor.constraint(equalTo: bottomBar.topAnchor, constant: 8),
                completeButton.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
            ]
            NSLayoutConstraint.activate(completionConstraints)
        }
        render()
    }

    // Height of the completion bar above the safe area, so the workspace banner can sit on top of it.
    var bottomBarHeight: CGFloat {
        guard isViewLoaded, !bottomBar.isHidden else { return 0 }
        return max(0, view.safeAreaLayoutGuide.layoutFrame.maxY - bottomBar.frame.minY)
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        updateLayoutMode()
        let footer = player.frame.height - player.videoHeight
        if sideBySide {
            // Beside the text the video may use the column's height, never more.
            let available = view.safeAreaLayoutGuide.layoutFrame.height - toolbar.frame.height - footer - 14 - bottomBarHeight
            player.setMaximumHeight(max(0, available))
        } else {
            let chrome = toolbar.frame.height + sectionBar.frame.height + footer + 12 + bottomBarHeight
            // The video never takes more height than the reading area below it.
            let maximumHeight = max(0, (view.safeAreaLayoutGuide.layoutFrame.height - chrome) / 2)
            player.setMaximumHeight(min(view.bounds.width * 9 / 16, maximumHeight))
        }
    }

    private func fill(_ constraint: NSLayoutConstraint) -> NSLayoutConstraint {
        constraint.priority = .defaultHigh
        return constraint
    }

    private var currentItem: MediaListItem? {
        store.detail?.item ?? store.visibleItems.first { $0.mediaID == store.selectedID }
    }

    private var playerMenuItems: [UIMenuElement] {
        guard let source = currentItem?.source else { return [] }
        var items: [UIMenuElement] = []
        if SourcePlayback.externalURL(source) != nil {
            items.append(UIAction(title: "打开原视频", image: UIImage(systemName: "safari")) { [weak self] _ in self?.player.openSource() })
        }
        if SourcePlayback.supported(source) {
            items.append(UIAction(title: "重新加载播放器", image: UIImage(systemName: "arrow.clockwise")) { [weak self] _ in self?.player.reloadPlayer() })
        }
        return items
    }

    // A readable result is regenerated from the menu, after a confirmation, rather than from above the text.
    private var regenerateMenuItems: [UIMenuElement] {
        guard store.section != .transcript, let detail = store.detail,
              detail.item.allowedActions.contains("request_" + store.section.rawValue),
              let summary = detail.summary(for: store.section), summary.content != nil, !summary.status.isActive else { return [] }
        let label = store.section.label
        return [UIAction(title: "重新生成\(label)…", image: UIImage(systemName: "arrow.triangle.2.circlepath")) { [weak self] _ in
            let alert = UIAlertController(title: "重新生成\(label)？", message: "完成后会替换当前的\(label)，生成期间仍可阅读。", preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "取消", style: .cancel))
            alert.addAction(UIAlertAction(title: "重新生成", style: .default) { [weak self] _ in self?.requestSummary() })
            self?.present(alert, animated: true)
        }]
    }

    func render() {
        guard isViewLoaded else { return }
        let item = currentItem
        player.configure(item?.source)
        player.isHidden = item == nil
        heading.text = item?.title ?? "选择一条媒体内容"
        metaLabel.text = item.map { [$0.creator, $0.source.label, $0.durationLabel].compactMap { $0 }.joined(separator: " · ") }
        more.isEnabled = item != nil
        if !store.isRefreshing { refreshControl.endRefreshing() }
        let actions = store.detail?.item.allowedActions ?? []
        let completed = item?.isCompleted == true
        let canChange = completed ? store.detail?.item.canUncomplete == true : actions.contains("complete")
        completeButton.isEnabled = canChange && !store.isMutating
        let completionTitle = store.isMutating ? "保存中" : (completed ? (canChange ? "移回未完成" : "已完成") : "完成并下一条")
        toolbarCompleteItem.title = completionTitle
        toolbarCompleteItem.isEnabled = completeButton.isEnabled
        toolbarCompleteItem.style = completed ? .plain : .prominent
        toolbarMoreItem.isEnabled = item != nil
        // Completing is the page's one filled action; moving back is a quieter one.
        let style = (completed ? "secondary:" : "primary:") + completionTitle + (placesCompletionInHeader ? ":header" : "")
        if style != completionStyle {
            completionStyle = style
            var configuration: UIButton.Configuration = completed ? .secondaryAction(completionTitle) : .primaryAction(completionTitle)
            if placesCompletionInHeader { configuration.contentInsets = .init(top: 8, leading: 14, bottom: 8, trailing: 14) }
            completeButton.configuration = configuration
        }
        let barVisible = !placesCompletionInHeader && item != nil
        bottomBar.isHidden = !barVisible
        // Release the old bottom edge first so the two never conflict.
        (barVisible ? scrollAboveSafeArea : scrollAboveBar).isActive = false
        (barVisible ? scrollAboveBar : scrollAboveSafeArea).isActive = true
        sectionBar.isHidden = item == nil
        let collapsed = playerCollapsed && player.hasVideo
        player.setCollapsed(collapsed)
        updateLayoutMode()
        playerToggle.isHidden = !player.hasVideo
        playerToggle.setImage(UIImage(systemName: collapsed ? "rectangle.expand.vertical" : "rectangle.compress.vertical"), for: .normal)
        playerToggle.accessibilityLabel = collapsed ? "展开播放器" : "收起播放器"
        sections.selectedSegmentIndex = ReadingSection.allCases.firstIndex(of: store.section) ?? 0
        sections.accessibilityValue = store.section.label
        var text = ""
        var stateText = store.isLoadingDetail ? "正在读取详情…" : ""
        var stateColor = WebPalette.secondary
        if let detail = store.detail {
            // The status line stays empty while a result reads normally; it only explains gaps and changes.
            var notes: [String] = []
            if store.section == .transcript {
                let status = detail.transcript.status
                if status == .failed {
                    notes.append("字幕生成失败")
                    stateColor = WebPalette.attention
                } else if status.isActive {
                    notes.append("字幕" + status.label + (detail.transcript.available ? "，仍可阅读上次结果" : ""))
                } else if !detail.transcript.available {
                    notes.append("还没有字幕")
                }
                if let transcript = store.transcript {
                    text = transcript.segments.map { segment in
                        [segment.timeLabel, segment.text].compactMap { $0 }.joined(separator: "\n")
                    }.joined(separator: "\n\n")
                    if text.isEmpty { text = "字幕结果为空。" }
                } else if store.isLoadingTranscript { text = "正在读取字幕…" }
                else { text = detail.transcript.available ? "字幕尚未读取。" : "" }
            } else if let summary = detail.summary(for: store.section) {
                let label = store.section.label
                if summary.status == .failed {
                    notes.append(label + "生成失败")
                    stateColor = WebPalette.attention
                } else if summary.status.isActive {
                    notes.append(label + summary.status.label + (summary.content != nil ? "，仍可阅读上次结果" : ""))
                } else if summary.content == nil {
                    notes.append("还没有" + label)
                }
                if summary.needsRefresh && summary.content != nil {
                    notes.append("当前内容可能已过时")
                    if summary.status != .failed { stateColor = WebPalette.accentText }
                }
                text = summary.content ?? ""
            }
            stateText = notes.joined(separator: " · ")
        }
        if store.pollingPaused { stateText += "\n已暂停自动更新，可手动刷新。" }
        status.text = stateText
        status.textColor = stateColor
        status.isHidden = stateText.isEmpty
        mutationStatus.text = store.isMutating ? "正在提交…" : nil
        mutationStatus.isHidden = !store.isMutating
        let current = store.detail?.summary(for: store.section)
        let canRequest = store.section != .transcript && actions.contains("request_" + store.section.rawValue)
        // The inline action only fills a gap: missing, failed or outdated; readable results regenerate from the menu.
        let needsAction = current?.content == nil || current?.status == .failed || current?.needsRefresh == true
        summarize.isHidden = !canRequest || !needsAction || current?.status.isActive == true
        let verb = current?.status == .failed ? "重试" : (current?.content == nil ? "生成" : "重新生成")
        summarize.setTitle(verb + store.section.label, for: .normal)
        renderAttention(store.detail?.item, actions: actions)
        for button in [summarize, recovery] { button.isEnabled = !store.isMutating }
        body.isHidden = store.section != .transcript
        summary.isHidden = store.section == .transcript
        let key = (store.selectedID ?? "") + "/" + store.section.rawValue
        if key != displayedKey || text != displayedBody || displayedDetail != store.detail {
            if let previous = displayedKey, previous != key { offsets[previous] = scroll.contentOffset }
            let changedSection = displayedKey != nil && key != displayedKey
            displayedKey = key
            displayedBody = text
            displayedDetail = store.detail
            if changedSection { pendingOffset = offsets[key] ?? .zero }
            if store.section == .transcript {
                body.attributedText = transcriptText(text)
                restoreOffset()
            } else {
                summary.render(text, excludingTitle: item?.title, seekable: seekableMilliseconds(in: text))
            }
        }
    }

    // Timestamps are smaller and muted so the spoken text leads; they link to the player when the source timeline allows seeking.
    private func transcriptText(_ text: String) -> NSAttributedString {
        let reading: [NSAttributedString.Key: Any] = [
            .font: Typography.reading(size: CGFloat(ReadingTextSize.current.rawValue)), .foregroundColor: UIColor.label,
        ]
        guard let detail = store.detail, let segments = store.transcript?.segments, !segments.isEmpty else {
            return NSAttributedString(string: text, attributes: reading)
        }
        let time: [NSAttributedString.Key: Any] = [.font: Typography.ui(.footnote), .foregroundColor: WebPalette.secondary]
        let result = NSMutableAttributedString()
        for (index, segment) in segments.enumerated() {
            if index > 0 { result.append(NSAttributedString(string: "\n\n", attributes: reading)) }
            if let label = segment.timeLabel {
                var attributes = time
                if let ms = segment.startMilliseconds, segment.endMilliseconds.map({ $0 >= ms }) ?? true,
                   SourcePlayback.canSeek(milliseconds: ms, detail: detail, section: .transcript) {
                    attributes[.link] = URL(string: "sovoice-seek://time/\(ms)")!
                }
                result.append(NSAttributedString(string: label, attributes: attributes))
                result.append(NSAttributedString(string: "\n", attributes: time))
            }
            result.append(NSAttributedString(string: segment.text, attributes: reading))
        }
        return result
    }

    private func seekableMilliseconds(in text: String) -> Set<Int> {
        guard let detail = store.detail else { return [] }
        return Set(SourcePlayback.timestamps(in: text).map(\.1).filter {
            SourcePlayback.canSeek(milliseconds: $0, detail: detail, section: store.section)
        })
    }

    private func seek(_ milliseconds: Int) {
        guard let detail = store.detail, SourcePlayback.canSeek(milliseconds: milliseconds, detail: detail, section: store.section) else { return }
        player.seek(milliseconds: milliseconds)
    }

    func textView(_ textView: UITextView, primaryActionFor textItem: UITextItem, defaultAction: UIAction) -> UIAction? {
        if case let .link(url) = textItem.content, url.scheme == "sovoice-seek",
           let ms = Int(url.lastPathComponent), let detail = store.detail,
           SourcePlayback.canSeek(milliseconds: ms, detail: detail, section: store.section) {
            return UIAction { [weak self] _ in
                guard let self, let current = store.detail,
                      current.item.mediaID == detail.item.mediaID,
                      current.transcript.updatedAt == detail.transcript.updatedAt else { return }
                seek(ms)
            }
        }
        guard case let .link(url) = textItem.content,
              url.scheme?.lowercased() == "https", url.user == nil, url.password == nil else { return nil }
        return defaultAction
    }

    private func restoreOffset() {
        view.layoutIfNeeded()
        guard let offset = pendingOffset else { return }
        pendingOffset = nil
        scroll.setContentOffset(CGPoint(x: 0, y: min(offset.y, max(0, scroll.contentSize.height - scroll.bounds.height))), animated: false)
    }

    var canToggleCompletion: Bool {
        guard let item = store.detail?.item, !store.isMutating else { return false }
        return item.isCompleted ? item.canUncomplete : item.allowedActions.contains("complete")
    }

    var completionActionTitle: String { currentItem?.isCompleted == true ? "移回未完成" : "完成并下一条" }

    @objc func toggleCompletion() {
        guard let id = store.selectedID else { return }
        let completed = currentItem?.isCompleted == true
        Task { await store.perform(completed ? .uncomplete(id: id) : .complete(id: id)) }
    }

    // Keeps the last lines readable above the status banner; the completion bar already ends the scroll area.
    func setBottomObstruction(_ height: CGFloat) {
        let inset = max(0, height - bottomBarHeight)
        scroll.contentInset.bottom = inset
        scroll.verticalScrollIndicatorInsets.bottom = inset
    }

    @objc private func requestSummary() {
        guard let id = store.selectedID else { return }
        let kind = store.section.rawValue
        Task { await store.perform(.summary(id: id, kind: kind)) }
    }

    // The reason, the available choice and one action stay together above the text.
    private func buildAttentionCard() {
        let title = UILabel()
        title.text = "需关注"
        title.font = Typography.ui(.headline)
        title.adjustsFontForContentSizeCategory = true
        title.textColor = WebPalette.attention
        title.accessibilityTraits = .header
        attentionMessage.font = Typography.ui(.body)
        attentionMessage.adjustsFontForContentSizeCategory = true
        attentionMessage.numberOfLines = 0
        attentionMessage.accessibilityIdentifier = "attention-message"
        attentionOptions.configuration = .secondaryAction("")
        attentionOptions.showsMenuAsPrimaryAction = true
        attentionOptions.changesSelectionAsPrimaryAction = true
        attentionOptions.accessibilityLabel = "处理方式"
        attentionOptions.accessibilityIdentifier = "attention-option"
        var action = UIButton.Configuration.tinted()
        action.baseBackgroundColor = WebPalette.attention
        action.baseForegroundColor = WebPalette.attention
        action.cornerStyle = .fixed
        action.background.cornerRadius = 6
        action.contentInsets = .init(top: 11, leading: 16, bottom: 11, trailing: 16)
        action.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.headline)
            return result
        }
        recovery.configuration = action
        recovery.accessibilityIdentifier = "recover-media"
        recovery.addTarget(self, action: #selector(recoverMedia), for: .touchUpInside)
        for button in [attentionOptions, recovery] {
            button.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        }
        [title, attentionMessage, attentionOptions, recovery].forEach(attentionCard.addArrangedSubview)
        attentionCard.axis = .vertical
        attentionCard.alignment = .leading
        attentionCard.spacing = 8
        attentionCard.setCustomSpacing(12, after: attentionMessage)
        attentionCard.isLayoutMarginsRelativeArrangement = true
        attentionCard.directionalLayoutMargins = .init(top: 14, leading: 16, bottom: 14, trailing: 16)
        attentionCard.backgroundColor = WebPalette.attentionBackground
        attentionCard.layer.cornerRadius = 12
        attentionCard.accessibilityIdentifier = "attention-card"
        attentionCard.isHidden = true
    }

    private func renderAttention(_ item: MediaListItem?, actions: [String]) {
        guard let attention = item?.attention else { attentionCard.isHidden = true; return }
        attentionCard.isHidden = false
        attentionMessage.text = attention.message
        let action = attention.recoveryAction
        let options = action?.options ?? []
        let canRetry = actions.contains("retry")
        recovery.isHidden = !(action.map { $0.action != "retry" || canRetry } ?? canRetry)
        // Hub labels are English codes, so each recovery reads as the step it takes.
        let title = switch action?.action {
        case "choose_source": options.count == 1 ? "改用「\(options[0].label)」重试" : "按所选重试"
        case "use_local_transcript": "改用本地转写"
        case "confirm_source_identity": "确认来源后重试"
        default: "重试处理"
        }
        if recovery.configuration?.title != title { recovery.configuration?.title = title }
        // Rebuild the choice only when it changes, so an open menu is not replaced while polling.
        let key = (item?.mediaID ?? "") + "|" + options.map(\.id).joined(separator: ",")
        attentionOptions.isHidden = options.count < 2
        guard key != attentionKey else { return }
        attentionKey = key
        selectedOptionID = options.first?.id
        attentionOptions.accessibilityValue = options.first?.label
        attentionOptions.menu = UIMenu(title: "处理方式", children: options.map { option in
            UIAction(title: option.label, state: option.id == selectedOptionID ? .on : .off) { [weak self] _ in
                self?.selectedOptionID = option.id
                self?.attentionOptions.accessibilityValue = option.label
            }
        })
    }

    @objc private func recoverMedia() {
        guard let id = store.selectedID else { return }
        let action = store.detail?.item.attention?.recoveryAction
        let options = action?.options ?? []
        let option = options.isEmpty ? nil : (options.first { $0.id == selectedOptionID } ?? options[0]).id
        Task { await store.perform(.recover(id: id, action: action?.action ?? "retry", optionID: option)) }
    }

    func setPlaybackActive(_ active: Bool) {
        playbackRequested = active
        // A collapsed player stays paused until it is shown again.
        player.setActive(active && !(playerCollapsed && player.hasVideo))
    }

    @objc private func togglePlayer() {
        playerCollapsed.toggle()
        render()
        setPlaybackActive(playbackRequested)
    }

    func stopPlayback() {
        player.setActive(false)
        player.stop()
    }

    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        stopPlayback()
    }

    @objc private func changeSection() { store.section = ReadingSection.allCases[sections.selectedSegmentIndex] }
    @objc private func closeReading() { onClose?() }
    @objc private func refresh() { Task { await store.refresh() } }

    @objc private func showMore() {
        guard let detail = store.detail else { return }
        let item = detail.item
        var lines = [item.title, "来源：\(item.source.label)", "作者：\(item.creator ?? "未知")",
                     "时间：\(item.publishedAt ?? item.createdAt)",
                     "整理状态：\(item.isCompleted ? "已完成" : "未完成")", "处理状态：\(item.state.label)",
                     "字幕：\(detail.transcript.status.label)"]
        for section in ReadingSection.allCases where section != .transcript {
            if let summary = detail.summary(for: section) { lines.append("\(section.label)：\(summary.status.label)") }
        }
        let alert = UIAlertController(title: "媒体信息", message: lines.joined(separator: "\n"), preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "关闭", style: .cancel))
        present(alert, animated: true)
    }
}
