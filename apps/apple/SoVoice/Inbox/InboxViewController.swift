import UIKit

@MainActor
final class InboxViewController: UIViewController, UICollectionViewDelegate, UISearchResultsUpdating {
    private let session: HubSession
    private let store: InboxStore
    // Completion is its own control; processing state lives only in the status menu.
    private let completion = UISegmentedControl(items: ["未完成", "已完成"])
    private let search = UISearchController(searchResultsController: nil)
    private let filterButton = UIButton(type: .system)
    private let messageLabel = UILabel()
    // Both filters share one row that stays pinned above the cards while the large title and search scroll away.
    private let filterBar = UIStackView()
    private static let margin: CGFloat = 12
    private lazy var table = UICollectionView(frame: .zero, collectionViewLayout: UICollectionViewCompositionalLayout { [weak self] _, environment in
        let width = environment.container.effectiveContentSize.width - 2 * Self.margin
        let compact = self?.usesCompactCards ?? (width <= 760)
        let phone = self?.traitCollection.userInterfaceIdiom == .phone
        let columns = compact ? (phone && width > 640 ? 2 : 1) : max(1, Int((width + 16) / 256))
        let cardWidth = (width - CGFloat(columns - 1) * 16) / CGFloat(columns)
        let item = NSCollectionLayoutItem(layoutSize: .init(widthDimension: .absolute(cardWidth), heightDimension: .estimated(110)))
        let group = NSCollectionLayoutGroup.horizontal(layoutSize: .init(widthDimension: .fractionalWidth(1), heightDimension: .estimated(110)), subitems: Array(repeating: item, count: columns))
        group.interItemSpacing = .fixed(16)
        group.contentInsets = .init(top: 0, leading: Self.margin, bottom: 0, trailing: Self.margin)
        let section = NSCollectionLayoutSection(group: group)
        section.interGroupSpacing = compact ? 12 : 16
        section.contentInsets = .init(top: 4, leading: 0, bottom: 16, trailing: 0)
        let header = NSCollectionLayoutBoundarySupplementaryItem(
            layoutSize: .init(widthDimension: .fractionalWidth(1), heightDimension: .estimated(56)),
            elementKind: UICollectionView.elementKindSectionHeader, alignment: .top
        )
        header.pinToVisibleBounds = true
        header.zIndex = 2
        section.boundarySupplementaryItems = [header]
        return section
    })
    private var previousWidth: CGFloat = 0
    private var compactCards = true
    private let refreshControl = UIRefreshControl()
    private var dataSource: UICollectionViewDiffableDataSource<Int, String>!
    private var displayedItems: [MediaListItem] = []
    private var displayedFilter: MediaState?
    private var hasRenderedFilter = false
    var onSelect: (() -> Void)?
    // Narrow layouts only highlight an item after it has been opened, not the automatic first pick.
    var showsSelection = true { didSet { if showsSelection != oldValue { render() } } }
    // Reading actions that follow the library's own in the Mac window toolbar.
    var readingToolbarItems: [UIBarButtonItem] = [] {
        didSet { if readingToolbarItems != oldValue { updateBarItems() } }
    }
    private var libraryBarItems: [UIBarButtonItem] = []

    private func updateBarItems() {
        #if targetEnvironment(macCatalyst)
        // Two groups in the window toolbar: the library's actions, then the open item's.
        navigationItem.trailingItemGroups = [libraryBarItems, readingToolbarItems].filter { !$0.isEmpty }
            .map { UIBarButtonItemGroup(barButtonItems: $0, representativeItem: nil) }
        #else
        navigationItem.rightBarButtonItems = libraryBarItems
        #endif
    }
    var onOpenPodcast: (() -> Void)?
    var onClosePodcast: (() -> Void)?
    private var signOutKey: IdempotencyKey?

    init(identity: Identity, session: HubSession, store: InboxStore) {
        self.session = session
        self.store = store
        super.init(nibName: nil, bundle: nil)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func viewDidLoad() {
        super.viewDidLoad()
        title = "资料库"
        view.backgroundColor = WebPalette.background
        view.tintColor = WebPalette.accentText
        let appearance = UINavigationBarAppearance()
        appearance.configureWithOpaqueBackground()
        appearance.backgroundColor = WebPalette.background
        appearance.shadowColor = .clear
        appearance.titleTextAttributes = [.font: Typography.ui(.headline)]
        appearance.largeTitleTextAttributes = [
            .font: UIFontMetrics(forTextStyle: .largeTitle).scaledFont(for: Typography.font(size: 30, bold: true)),
        ]
        navigationItem.standardAppearance = appearance
        navigationItem.scrollEdgeAppearance = appearance
        navigationController?.navigationBar.prefersLargeTitles = true
        navigationItem.largeTitleDisplayMode = .always
        // The bar collapses over the list, so the view runs under it.
        extendedLayoutIncludesOpaqueBars = true
        let add = UIBarButtonItem(barButtonSystemItem: .add, target: self, action: #selector(importMedia))
        add.accessibilityLabel = "导入媒体"
        add.accessibilityIdentifier = "import-media"
        // Disconnecting revokes this device, so it sits behind the account menu and a confirmation.
        let host = UserDefaults.standard.string(forKey: HubSession.hubURLKey).flatMap { URL(string: $0)?.host() }
        let account = UIBarButtonItem(image: UIImage(systemName: "person.crop.circle"), menu: UIMenu(
            title: host.map { "已连接到 \($0)" } ?? "",
            children: [
                UIAction(title: "断开此设备…", image: UIImage(systemName: "rectangle.portrait.and.arrow.right"),
                         attributes: .destructive) { [weak self] _ in self?.confirmSignOut() },
            ]
        ))
        account.accessibilityIdentifier = "library-more"
        account.accessibilityLabel = "账户与连接"
        libraryBarItems = [add, account]
        #if targetEnvironment(macCatalyst)
        // There is no pull gesture on the Mac, so the window keeps a refresh button.
        let reload = UIBarButtonItem(barButtonSystemItem: .refresh, target: self, action: #selector(refresh))
        reload.accessibilityLabel = "刷新资料库"
        reload.accessibilityIdentifier = "refresh-inbox"
        libraryBarItems = [reload, account, add]
        #endif
        updateBarItems()
        navigationItem.backButtonTitle = "资料库"
        completion.selectedSegmentIndex = 0
        // System segmented styling, shared with the reading switcher, keeps the selection obvious.
        completion.setTitleTextAttributes([.font: Typography.ui(.subheadline)], for: .normal)
        completion.accessibilityIdentifier = "completion-filter"
        completion.addTarget(self, action: #selector(changeCompletion), for: .valueChanged)
        search.obscuresBackgroundDuringPresentation = false
        search.searchResultsUpdater = self
        search.searchBar.placeholder = "搜索标题或作者"
        search.searchBar.searchTextField.font = Typography.ui(.body)
        search.searchBar.searchTextField.accessibilityIdentifier = "inbox-search"
        search.searchBar.enablesReturnKeyAutomatically = false
        navigationItem.searchController = search
        navigationItem.preferredSearchBarPlacement = .stacked
        definesPresentationContext = true
        var filterConfiguration = UIButton.Configuration.bordered()
        filterConfiguration.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { attributes in
            var result = attributes
            result.font = Typography.ui(.body)
            return result
        }
        filterButton.configuration = filterConfiguration
        filterButton.showsMenuAsPrimaryAction = true
        filterButton.accessibilityIdentifier = "processing-filter"
        filterButton.setContentHuggingPriority(.required, for: .horizontal)
        messageLabel.font = Typography.ui(.footnote)
        messageLabel.adjustsFontForContentSizeCategory = true
        messageLabel.numberOfLines = 0
        messageLabel.accessibilityIdentifier = "inbox-message"
        let filterRow = UIStackView(arrangedSubviews: [completion, UIView(), filterButton])
        filterRow.spacing = 12
        filterRow.alignment = .center
        completion.setContentHuggingPriority(.required, for: .horizontal)
        filterBar.addArrangedSubview(filterRow)
        filterBar.addArrangedSubview(messageLabel)
        filterBar.axis = .vertical
        filterBar.spacing = 6
        filterBar.isLayoutMarginsRelativeArrangement = true
        filterBar.directionalLayoutMargins = .init(top: 4, leading: Self.margin, bottom: 8, trailing: Self.margin)
        filterBar.backgroundColor = WebPalette.background
        table.delegate = self
        table.register(MediaCardCell.self, forCellWithReuseIdentifier: "media")
        table.backgroundColor = .clear
        table.alwaysBounceVertical = true
        table.keyboardDismissMode = .onDrag
        table.accessibilityIdentifier = "media-list"
        table.refreshControl = refreshControl
        refreshControl.addTarget(self, action: #selector(refresh), for: .valueChanged)
        table.register(FilterBarHeader.self, forSupplementaryViewOfKind: UICollectionView.elementKindSectionHeader,
                       withReuseIdentifier: "filters")
        dataSource = UICollectionViewDiffableDataSource<Int, String>(collectionView: table) { [weak self] table, path, id in
            guard let self, let item = store.visibleItems.first(where: { $0.mediaID == id }),
                  let cell = table.dequeueReusableCell(withReuseIdentifier: "media", for: path) as? MediaCardCell else { return nil }
            cell.configure(item, compact: usesCompactCards)
            return cell
        }
        dataSource.supplementaryViewProvider = { [weak self] table, kind, path in
            let header = table.dequeueReusableSupplementaryView(ofKind: kind, withReuseIdentifier: "filters", for: path) as? FilterBarHeader
            if let self { header?.host(filterBar) }
            return header
        }
        view.addSubview(table)
        table.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            table.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            table.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            table.topAnchor.constraint(equalTo: view.topAnchor),
            table.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            completion.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target),
            filterButton.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target),
        ])
        setContentScrollView(table, for: .top)
        render()
        Task { await store.refresh() }
    }

    // Phones always use row cards: a landscape phone is wide but too short for cover cards.
    // A full-width iPad list, even a portrait iPad mini, has room for a cover grid.
    private var usesCompactCards: Bool {
        traitCollection.userInterfaceIdiom == .phone || view.bounds.width < 600
    }

    override func viewWillAppear(_ animated: Bool) {
        super.viewWillAppear(animated)
        // Returning from the pushed reading page, which hides this bar.
        navigationController?.setNavigationBarHidden(false, animated: animated)
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        let width = view.bounds.width
        guard width > 0, width != previousWidth else { return }
        let wasCompact = compactCards
        compactCards = usesCompactCards
        previousWidth = width
        table.collectionViewLayout.invalidateLayout()
        if wasCompact != compactCards { updateVisibleCards() }
    }

    override func viewWillTransition(to size: CGSize, with coordinator: any UIViewControllerTransitionCoordinator) {
        super.viewWillTransition(to: size, with: coordinator)
        coordinator.animate(alongsideTransition: nil) { [weak self] _ in
            self?.table.collectionViewLayout.invalidateLayout()
            self?.updateVisibleCards()
        }
    }

    private func updateVisibleCards() {
        for path in table.indexPathsForVisibleItems {
            guard let id = dataSource.itemIdentifier(for: path),
                  let item = store.visibleItems.first(where: { $0.mediaID == id }),
                  let cell = table.cellForItem(at: path) as? MediaCardCell else { continue }
            cell.configure(item, compact: usesCompactCards)
        }
        table.collectionViewLayout.invalidateLayout()
    }

    func render() {
        guard isViewLoaded else { return }
        completion.selectedSegmentIndex = store.completed ? 1 : 0
        if !hasRenderedFilter || displayedFilter != store.filter {
            displayedFilter = store.filter
            hasRenderedFilter = true
            let choices: [MediaState?] = [nil, .needsAttention, .processing, .readable, .unprocessed]
            filterButton.setTitle(store.filter?.label ?? "全部状态", for: .normal)
            filterButton.menu = UIMenu(children: choices.map { value in
                UIAction(title: value?.label ?? "全部状态", state: store.filter == value ? .on : .off) { [weak self] _ in
                    self?.store.filter = value
                }
            })
        }
        messageLabel.text = store.listError
        messageLabel.textColor = .systemRed
        messageLabel.isHidden = store.listError == nil
        if !store.isRefreshing { refreshControl.endRefreshing() }
        let items = store.visibleItems
        if items != displayedItems || dataSource.snapshot().sectionIdentifiers.isEmpty {
            let existing = Set(dataSource.snapshot().itemIdentifiers)
            var snapshot = NSDiffableDataSourceSnapshot<Int, String>()
            snapshot.appendSections([0])
            snapshot.appendItems(items.map(\.mediaID))
            snapshot.reconfigureItems(items.map(\.mediaID).filter { existing.contains($0) })
            displayedItems = items
            dataSource.apply(snapshot, animatingDifferences: false)
        }
        if showsSelection, let id = store.selectedID, let path = dataSource.indexPath(for: id) {
            table.selectItem(at: path, animated: false, scrollPosition: [])
        } else if !showsSelection {
            table.indexPathsForSelectedItems?.forEach { table.deselectItem(at: $0, animated: false) }
        }
        var empty = UIContentUnavailableConfiguration.empty()
        empty.image = UIImage(systemName: "tray")
        empty.text = store.isRefreshing ? "正在读取资料库" : (store.items.isEmpty ? "还没有媒体内容" : "没有符合条件的内容")
        empty.secondaryText = store.listError ?? "可刷新重试，或调整搜索与筛选条件。"
        table.backgroundView = items.isEmpty ? UIContentUnavailableView(configuration: empty) : nil
    }

    func collectionView(_ collectionView: UICollectionView, didSelectItemAt indexPath: IndexPath) {
        guard let id = dataSource.itemIdentifier(for: indexPath) else { return }
        open(id)
    }

    private func open(_ id: String) {
        store.select(id)
        search.searchBar.resignFirstResponder()
        onSelect?()
    }

    // Cancel clears the text, so this also ends a search.
    func updateSearchResults(for searchController: UISearchController) { store.search = searchController.searchBar.text ?? "" }

    var isSearchPresented: Bool { search.isActive }

    // A presented search would bring the navigation bar back over the pushed reading page,
    // so it closes first; the query stays applied and in the field.
    func endSearchPresentation(then completion: @escaping () -> Void) {
        let query = search.searchBar.text ?? ""
        search.isActive = false
        search.searchBar.text = query
        store.search = query
        if let coordinator = search.transitionCoordinator {
            coordinator.animate(alongsideTransition: nil) { _ in completion() }
        } else {
            DispatchQueue.main.async(execute: completion)
        }
    }
    @objc private func changeCompletion() { store.completed = completion.selectedSegmentIndex == 1 }
    @objc private func refresh() { Task { await store.refresh() } }
    func focusSearch() {
        search.isActive = true
        search.searchBar.becomeFirstResponder()
    }

    // Right-click on the Mac, or a long press, offers the item's own actions.
    func collectionView(_ collectionView: UICollectionView, contextMenuConfigurationForItemsAt indexPaths: [IndexPath],
                        point: CGPoint) -> UIContextMenuConfiguration? {
        guard indexPaths.count == 1, let indexPath = indexPaths.first, let id = dataSource.itemIdentifier(for: indexPath),
              let item = store.visibleItems.first(where: { $0.mediaID == id }) else { return nil }
        return UIContextMenuConfiguration(identifier: id as NSString, previewProvider: nil) { [weak self] _ in
            var actions: [UIMenuElement] = [UIAction(title: "打开", image: UIImage(systemName: "doc.text")) { _ in
                self?.open(id)
            }]
            if let url = SourcePlayback.externalURL(item.source) {
                actions.append(UIAction(title: "打开原视频", image: UIImage(systemName: "safari")) { _ in
                    UIApplication.shared.open(url)
                })
                actions.append(UIAction(title: "拷贝原链接", image: UIImage(systemName: "link")) { _ in
                    UIPasteboard.general.url = url
                })
            }
            return UIMenu(children: actions)
        }
    }

    @objc func importMedia() {
        guard presentedViewController == nil else { return }
        let controller = MediaImportViewController(writer: session) { [weak self] result in
            self?.store.openImported(result)
        }
        // Podcasts cannot be imported yet, so the import page offers listening on the original page instead.
        controller.onListenPodcast = { [weak self, weak controller] in
            guard let self, let controller else { return }
            onOpenPodcast?()
            let podcast = PodcastViewController()
            podcast.onDismiss = { [weak self] in self?.onClosePodcast?() }
            controller.present(UINavigationController(rootViewController: podcast), animated: true)
        }
        present(UINavigationController(rootViewController: controller), animated: true)
    }

    private func confirmSignOut() {
        let alert = UIAlertController(
            title: "断开此设备？",
            message: "断开后，这台设备需要在网页版「我的设备」重新添加才能再次连接。",
            preferredStyle: .alert
        )
        alert.addAction(UIAlertAction(title: "取消", style: .cancel))
        alert.addAction(UIAlertAction(title: "断开", style: .destructive) { [weak self] _ in self?.signOut() })
        present(alert, animated: true)
    }

    private func signOut() {
        if signOutKey == nil { signOutKey = IdempotencyKey() }
        performSignOut()
    }

    private func performSignOut() {
        guard let signOutKey else { return }
        navigationItem.rightBarButtonItems?.forEach { $0.isEnabled = false }
        Task {
            defer { navigationItem.rightBarButtonItems?.forEach { $0.isEnabled = true } }
            do {
                try await session.signOut(idempotencyKey: signOutKey)
                self.signOutKey = nil
            } catch {
                showSignOutFailure(message: error.localizedDescription)
            }
        }
    }

    private func showSignOutFailure(message: String) {
        let alert = UIAlertController(title: "断开失败", message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "取消", style: .cancel))
        alert.addAction(UIAlertAction(title: "重试", style: .default) { [weak self] _ in
            self?.performSignOut()
        })
        alert.addAction(UIAlertAction(title: "离线本地清除", style: .destructive) { [weak self] _ in
            self?.confirmLocalClear()
        })
        present(alert, animated: true)
    }

    private func confirmLocalClear() {
        let alert = UIAlertController(
            title: "服务器端吊销未确认",
            message: "本地清除后，请前往 Hub Web 检查并吊销此设备。",
            preferredStyle: .alert
        )
        alert.addAction(UIAlertAction(title: "取消", style: .cancel))
        alert.addAction(UIAlertAction(title: "清除并打开 Hub Web", style: .destructive) { [weak self] _ in
            guard let self else { return }
            Task {
                do {
                    if let url = try await session.clearLocallyAfterUnconfirmedRevocation() {
                        await UIApplication.shared.open(url)
                    }
                } catch {
                    let alert = UIAlertController(
                        title: "本地清除未完成",
                        message: error.localizedDescription,
                        preferredStyle: .alert
                    )
                    alert.addAction(UIAlertAction(title: "好", style: .default))
                    present(alert, animated: true)
                }
            }
        })
        present(alert, animated: true)
    }
}

// Hosts the shared filter row; there is one section, so the row simply moves into whichever header is shown.
private final class FilterBarHeader: UICollectionReusableView {
    func host(_ content: UIView) {
        guard content.superview !== self else { return }
        content.removeFromSuperview()
        addSubview(content)
        content.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            content.leadingAnchor.constraint(equalTo: leadingAnchor),
            content.trailingAnchor.constraint(equalTo: trailingAnchor),
            content.topAnchor.constraint(equalTo: topAnchor),
            content.bottomAnchor.constraint(equalTo: bottomAnchor),
        ])
    }
}
