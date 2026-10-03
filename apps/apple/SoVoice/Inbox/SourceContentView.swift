import UIKit
import WebKit

extension MediaSource {
    var originalURL: URL? {
        guard let canonicalURL, let url = URL(string: canonicalURL),
              url.scheme?.lowercased() == "https", url.host != nil,
              url.user == nil, url.password == nil else { return nil }
        return url
    }

    var embeddedURL: URL? {
        guard let id = playbackID, !id.isEmpty,
              id.utf8.allSatisfy({ (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 95 }) else { return nil }
        if kind == "youtube" {
            return URL(string: "https://www.youtube.com/embed/\(id)?playsinline=1&autoplay=0&rel=0")
        }
        guard kind == "bilibili", id.hasPrefix("BV") || (id.hasPrefix("av") && Int(id.dropFirst(2)) != nil) else { return nil }
        var url = URLComponents(string: "https://player.bilibili.com/player.html")!
        let page = originalURL.flatMap { URLComponents(url: $0, resolvingAgainstBaseURL: false) }?
            .queryItems?.first { $0.name == "p" }?.value.flatMap(Int.init) ?? 1
        url.queryItems = [URLQueryItem(name: id.hasPrefix("BV") ? "bvid" : "aid", value: id.hasPrefix("BV") ? id : String(id.dropFirst(2))),
                         URLQueryItem(name: "p", value: String(max(1, page))),
                         URLQueryItem(name: "autoplay", value: "0"), URLQueryItem(name: "danmaku", value: "1")]
        return url.url
    }
}

@MainActor
final class SourceContentView: UIStackView, WKNavigationDelegate, WKUIDelegate {
    private let message = UILabel()
    private let browserHost = UIView()
    private var browser: WKWebView?
    private var mediaID: String?
    private var source: MediaSource?
    private var original = false
    private var height: NSLayoutConstraint!
    private var active = false

    init(edgeToEdge: Bool = false) {
        super.init(frame: .zero)
        axis = .vertical
        spacing = 8
        message.font = Typography.ui(.footnote)
        message.adjustsFontForContentSizeCategory = true
        message.numberOfLines = 0
        message.textColor = .secondaryLabel
        message.accessibilityIdentifier = "source-message"
        browserHost.accessibilityIdentifier = "source-content"
        browserHost.layer.cornerRadius = edgeToEdge ? 0 : 8
        browserHost.clipsToBounds = true
        [message, browserHost].forEach(addArrangedSubview)
        height = browserHost.heightAnchor.constraint(equalToConstant: 280)
        height.isActive = true
        message.isHidden = true
    }

    @available(*, unavailable)
    required init(coder: NSCoder) { fatalError() }

    func configure(_ item: MediaListItem?) {
        configure(id: item?.mediaID, source: item?.source)
    }

    func configure(id: String?, source: MediaSource?) {
        guard mediaID != id || self.source != source else { return }
        mediaID = id
        self.source = source
        original = source?.embeddedURL == nil && source?.originalURL != nil
        load()
    }

    func setBrowserHeight(_ value: CGFloat) { height.constant = value }

    var menuItems: [UIMenuElement] {
        guard let source else { return [] }
        var actions: [UIMenuElement] = []
        if original && source.embeddedURL != nil {
            actions.append(UIAction(title: "显示播放器", image: UIImage(systemName: "play.rectangle")) { [weak self] _ in
                self?.original = false
                self?.load()
            })
        } else if !original && source.originalURL != nil {
            actions.append(UIAction(title: "查看原网页", image: UIImage(systemName: "doc.text")) { [weak self] _ in
                self?.original = true
                self?.load()
            })
        }
        if source.originalURL != nil {
            actions.append(UIAction(title: "打开原站", image: UIImage(systemName: "safari")) { [weak self] _ in self?.openOriginal() })
        }
        if source.originalURL != nil || source.embeddedURL != nil {
            actions.append(UIAction(title: "重新加载", image: UIImage(systemName: "arrow.clockwise")) { [weak self] _ in self?.load() })
        }
        return actions
    }

    func setActive(_ active: Bool) {
        guard self.active != active else { return }
        self.active = active
        if active { if browser == nil { load() } }
        else { browser?.pauseAllMediaPlayback(completionHandler: nil) }
    }

    func stop() {
        browser?.stopLoading()
        browser?.pauseAllMediaPlayback(completionHandler: nil)
        browser?.navigationDelegate = nil
        browser?.uiDelegate = nil
        browser?.removeFromSuperview()
        browser = nil
    }

    @objc private func openOriginal() {
        guard let url = source?.originalURL else { return }
        browser?.pauseAllMediaPlayback(completionHandler: nil)
        UIApplication.shared.open(url)
    }

    @objc private func load() {
        stop()
        guard active, let source else { return }
        let url = original ? source.originalURL : source.embeddedURL
        guard let url else {
            browserHost.isHidden = true
            showMessage(source.kind == "upload" ? "当前没有可回放的原始文件，仍可阅读摘要和字幕。" : "此内容暂无可播放的来源，仍可阅读摘要和字幕。")
            return
        }
        browserHost.isHidden = false
        showMessage(nil)
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = .all
        let browser = WKWebView(frame: .zero, configuration: config)
        browser.navigationDelegate = self
        browser.uiDelegate = self
        browser.accessibilityIdentifier = "source-browser"
        self.browser = browser
        browserHost.addSubview(browser)
        browser.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            browser.leadingAnchor.constraint(equalTo: browserHost.leadingAnchor), browser.trailingAnchor.constraint(equalTo: browserHost.trailingAnchor),
            browser.topAnchor.constraint(equalTo: browserHost.topAnchor), browser.bottomAnchor.constraint(equalTo: browserHost.bottomAnchor),
        ])
        var request = URLRequest(url: url)
        // YouTube's documented app identity for direct WKWebView embeds.
        if !original && source.kind == "youtube" {
            request.setValue("https://\(Bundle.main.bundleIdentifier ?? "io.github.soso-li.sovoice")/", forHTTPHeaderField: "Referer")
        }
        browser.load(request)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
        let url = action.request.url
        let allowed = url?.scheme == "https" && url?.user == nil && url?.password == nil
            || url?.absoluteString == "about:blank"
        return allowed ? .allow : .cancel
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if action.targetFrame == nil, let url = action.request.url, url.scheme == "https", url.user == nil, url.password == nil {
            webView.load(URLRequest(url: url))
        }
        return nil
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: any Error) { showFailure(error) }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: any Error) { showFailure(error) }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { showMessage("页面已停止，可从右上角更多菜单重新加载。") }
    private func showMessage(_ text: String?) {
        message.text = text
        message.isHidden = text == nil
    }

    private func showFailure(_ error: any Error) {
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        showMessage("页面加载失败，可从右上角更多菜单重新加载或打开原站。")
    }
}

extension MediaSource {
    static func xiaoyuzhouEpisode(_ text: String) -> MediaSource? {
        guard let url = URL(string: text.trimmingCharacters(in: .whitespacesAndNewlines)),
              url.scheme?.lowercased() == "https", url.user == nil, url.password == nil,
              ["www.xiaoyuzhoufm.com", "xiaoyuzhoufm.com"].contains(url.host?.lowercased() ?? ""),
              url.port == nil || url.port == 443 else { return nil }
        let parts = url.path.split(separator: "/")
        guard parts.count == 2, parts[0] == "episode", parts[1].count == 24,
              parts[1].utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
        return MediaSource(kind: "xiaoyuzhou", canonicalURL: "https://www.xiaoyuzhoufm.com/episode/\(parts[1])", playbackID: nil)
    }
}

@MainActor
final class PodcastViewController: UIViewController, UITextFieldDelegate {
    var onDismiss: (() -> Void)?
    private let link = UITextField()
    private let message = UILabel()
    private let source = SourceContentView()

    override func viewDidLoad() {
        super.viewDidLoad()
        title = "小宇宙"
        view.backgroundColor = WebPalette.background
        view.tintColor = WebPalette.accentText
        navigationItem.leftBarButtonItem = UIBarButtonItem(barButtonSystemItem: .close, target: self, action: #selector(close))
        navigationItem.leftBarButtonItem?.accessibilityIdentifier = "close-podcast"
        navigationItem.rightBarButtonItem = UIBarButtonItem(image: UIImage(systemName: "ellipsis.circle"), menu: UIMenu(children: [
            UIDeferredMenuElement.uncached { [weak self] completion in completion(self?.source.menuItems ?? []) }
        ]))
        navigationItem.rightBarButtonItem?.accessibilityLabel = "更多"
        link.font = Typography.ui(.body)
        link.placeholder = "粘贴小宇宙单集链接"
        link.accessibilityIdentifier = "podcast-url"
        link.applyFieldStyle()
        link.keyboardType = .URL
        link.autocapitalizationType = .none
        link.autocorrectionType = .no
        link.returnKeyType = .go
        link.delegate = self
        link.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        let go = UIButton.styled()
        go.titleLabel?.font = Typography.ui(.body)
        go.setTitle("打开", for: .normal)
        go.accessibilityIdentifier = "open-podcast"
        go.addTarget(self, action: #selector(openEpisode), for: .touchUpInside)
        let input = UIStackView(arrangedSubviews: [link, go])
        input.spacing = 12
        input.heightAnchor.constraint(equalToConstant: Metrics.target).isActive = true
        go.setContentHuggingPriority(.required, for: .horizontal)
        go.setContentCompressionResistancePriority(.required, for: .horizontal)
        message.text = "在原网页收听并查看节目介绍、评论。暂不加入资料库或生成摘要。"
        message.font = Typography.ui(.footnote)
        message.adjustsFontForContentSizeCategory = true
        message.textColor = .secondaryLabel
        message.numberOfLines = 0
        message.accessibilityIdentifier = "podcast-message"
        let stack = UIStackView(arrangedSubviews: [input, message, source])
        stack.axis = .vertical
        stack.spacing = 12
        view.addSubview(stack)
        stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 16),
            stack.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -16),
            stack.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor, constant: 12),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -12),
        ])
        NotificationCenter.default.addObserver(self, selector: #selector(pause), name: UIApplication.willResignActiveNotification, object: nil)
        NotificationCenter.default.addObserver(self, selector: #selector(resume), name: UIApplication.didBecomeActiveNotification, object: nil)
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        source.setBrowserHeight(max(120, view.safeAreaLayoutGuide.layoutFrame.height - 160))
    }

    override func viewDidAppear(_ animated: Bool) { super.viewDidAppear(animated); source.setActive(true) }
    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        source.setActive(false)
        source.stop()
        onDismiss?()
    }
    func textFieldShouldReturn(_ textField: UITextField) -> Bool { openEpisode(); return true }
    @objc private func close() { dismiss(animated: true) }
    @objc private func pause() { source.setActive(false) }
    @objc private func resume() { source.setActive(view.window != nil) }
    @objc private func openEpisode() {
        guard let value = MediaSource.xiaoyuzhouEpisode(link.text ?? "") else {
            message.text = "请输入小宇宙单集的 HTTPS 链接（/episode/…）。"
            return
        }
        link.resignFirstResponder()
        message.text = "正在查看原网页，尚未加入资料库。"
        source.configure(id: value.canonicalURL, source: value)
    }
}
