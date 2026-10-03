import UIKit
import WebKit

@MainActor
final class SummaryContentView: WKWebView, WKNavigationDelegate {
    var onResize: (() -> Void)?
    var onSeek: ((Int) -> Void)?
    private var ready = false
    private var text = ""
    private var seekable: [Int] = []
    private var size: CGFloat = 20
    private var measuredWidth: CGFloat = 0
    private var generation = UUID()
    private lazy var contentHeight = heightAnchor.constraint(equalToConstant: 1)

    init() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let script = try! String(contentsOf: Bundle.main.url(forResource: "summary-markdown", withExtension: "js")!, encoding: .utf8)
        configuration.userContentController.addUserScript(WKUserScript(source: script, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        super.init(frame: .zero, configuration: configuration)
        navigationDelegate = self
        isOpaque = false
        backgroundColor = .clear
        scrollView.backgroundColor = .clear
        scrollView.isScrollEnabled = false
        accessibilityIdentifier = "summary-body"
        contentHeight.isActive = true
        loadFileURL(Bundle.main.url(forResource: "summary", withExtension: "html")!, allowingReadAccessTo: Bundle.main.resourceURL!)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    // Only timestamps the player can reach become links; the rest stay plain text.
    func render(_ markdown: String, excludingTitle: String?, seekable: Set<Int> = []) {
        self.seekable = seekable.sorted()
        var lines = markdown.components(separatedBy: "\n")
        if let first = lines.firstIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }),
           let prefix = lines[first].range(of: "^#{1,6} +", options: .regularExpression) {
            let title = String(lines[first][prefix.upperBound...])
            if title == excludingTitle || ReadingSection.allCases.contains(where: { $0.label == title }) {
                lines.remove(at: first)
            }
        }
        text = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        size = Typography.reading(size: CGFloat(ReadingTextSize.current.rawValue)).pointSize
        updateContent()
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        if bounds.width > 0, measuredWidth != bounds.width {
            measuredWidth = bounds.width
            updateContent()
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        ready = true
        updateContent()
    }

    private func updateContent() {
        guard ready, bounds.width > 0 else { return }
        let request = UUID()
        generation = request
        callAsyncJavaScript("""
            document.documentElement.style.fontSize = size + 'px';
            SoVoiceMarkdown.render(document.body, text);
            if (seekable.length) {
                const allowed = new Set(seekable);
                const pattern = /(?<![0-9:−-])(?:[0-9]{1,3}:[0-5][0-9]:[0-5][0-9]|[0-9]{1,6}:[0-5][0-9])(?![0-9:])/g;
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                const nodes = [];
                while (walker.nextNode()) {
                    if (!walker.currentNode.parentElement.closest('a, code, pre')) nodes.push(walker.currentNode);
                }
                for (const node of nodes) {
                    const value = node.nodeValue;
                    let last = 0, changed = false;
                    const fragment = document.createDocumentFragment();
                    for (const match of value.matchAll(pattern)) {
                        const ms = match[0].split(':').reduce((sum, part) => sum * 60 + Number(part), 0) * 1000;
                        if (!allowed.has(ms)) continue;
                        fragment.append(value.slice(last, match.index));
                        const link = document.createElement('a');
                        link.href = 'sovoice-seek://time/' + ms;
                        link.textContent = match[0];
                        fragment.append(link);
                        last = match.index + match[0].length;
                        changed = true;
                    }
                    if (!changed) continue;
                    fragment.append(value.slice(last));
                    node.replaceWith(fragment);
                }
            }
            await document.fonts.ready;
            return Math.ceil(document.body.getBoundingClientRect().height);
            """, arguments: ["text": text, "size": size, "seekable": seekable], in: nil, in: .page) { [weak self] result in
                guard let self, generation == request,
                      case let .success(value) = result, let height = value as? Double else { return }
                contentHeight.constant = max(1, height)
                onResize?()
            }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void) {
        if let url = navigationAction.request.url, url.scheme == "sovoice-seek" {
            if let ms = Int(url.lastPathComponent) { onSeek?(ms) }
            decisionHandler(.cancel)
        } else if navigationAction.navigationType == .linkActivated {
            if let url = navigationAction.request.url, url.scheme?.lowercased() == "https",
               url.user == nil, url.password == nil { UIApplication.shared.open(url) }
            decisionHandler(.cancel)
        } else {
            decisionHandler(navigationAction.request.url?.isFileURL == true ? .allow : .cancel)
        }
    }
}
