import UIKit
import WebKit

enum SourcePlayback {
    static func supported(_ source: MediaSource) -> Bool {
        guard let id = source.playbackID else { return false }
        switch source.kind {
        case "youtube": return id.range(of: "^[A-Za-z0-9_-]{11}$", options: .regularExpression) != nil
        case "bilibili": return id.range(of: "^BV[A-Za-z0-9]{10}$", options: .regularExpression) != nil
        default: return false
        }
    }

    static func externalURL(_ source: MediaSource) -> URL? {
        guard let raw = source.canonicalURL, let url = URLComponents(string: raw),
              url.scheme == "https", url.user == nil, url.password == nil else { return nil }
        let hosts = source.kind == "youtube" ? ["www.youtube.com", "youtube.com", "m.youtube.com", "youtu.be"]
            : source.kind == "bilibili" ? ["www.bilibili.com", "bilibili.com", "m.bilibili.com", "b23.tv"] : []
        return hosts.contains(url.host?.lowercased() ?? "") ? url.url : nil
    }

    static func canSeek(milliseconds: Int, detail: MediaDetail, section: ReadingSection) -> Bool {
        guard milliseconds >= 0, supported(detail.item.source), detail.transcript.timelineAvailable,
              let duration = detail.item.durationSeconds, duration >= 0,
              Double(milliseconds) / 1000 <= Double(duration), section != .standard else { return false }
        if section == .transcript { return detail.transcript.available }
        return detail.summary(for: section).map { !$0.needsRefresh && $0.content != nil } ?? false
    }

    static func timestamps(in text: String) -> [(NSRange, Int)] {
        let pattern = "(?<![0-9:−-])(?:[0-9]{1,3}:[0-5][0-9]:[0-5][0-9]|[0-9]{1,6}:[0-5][0-9])(?![0-9:])"
        let regex = try! NSRegularExpression(pattern: pattern)
        return regex.matches(in: text, range: NSRange(text.startIndex..., in: text)).compactMap { match in
            guard let range = Range(match.range, in: text) else { return nil }
            let parts = text[range].split(separator: ":").compactMap { Int($0) }
            let seconds = parts.reduce(0) { $0 * 60 + $1 }
            return (match.range, seconds * 1000)
        }
    }

    static func bilibiliURL(id: String, seconds: Double?) -> URL {
        var url = URLComponents(string: "https://player.bilibili.com/player.html")!
        url.queryItems = [URLQueryItem(name: "bvid", value: id), URLQueryItem(name: "autoplay", value: seconds == nil ? "0" : "1")]
        if let seconds { url.queryItems?.append(URLQueryItem(name: "t", value: String(seconds))) }
        return url.url!
    }

    static func errorMessage(_ code: Int) -> String {
        switch code {
        case 2: "视频标识无效，可打开原视频查看。"
        case 5: "播放器无法播放此内容，可重试或打开原视频。"
        case 100: "视频不可用或已设为私密，可打开原视频查看。"
        case 101, 150: "这个视频不允许嵌入播放，请打开原视频。"
        case 153: "视频网站未接受播放器身份，请打开原视频。"
        default: "播放器暂不可用，可重试或打开原视频。"
        }
    }
}

@MainActor
final class SourcePlayerView: UIStackView, WKNavigationDelegate, WKScriptMessageHandler {
    private var web: WKWebView?
    private var source: MediaSource?
    private var navigation: WKNavigation?
    private var generation = UUID()
    private var timeout: Task<Void, Never>?
    private var ready = false
    private var pendingSeconds: Double?
    private let message = UILabel()
    private let retry = UIButton.styled()
    private let external = UIButton.styled()
    private let buttons = UIStackView()
    private let footer = UIStackView()
    private let holder = UIView()
    private(set) var statusText = ""
    // A hidden player keeps its page but stays paused; it loads the first time it is shown.
    private var active = false
    private var collapsed = false
    private var maximumHeight: NSLayoutConstraint?

    var hasVideo: Bool { source.map(SourcePlayback.supported) ?? false }
    var videoHeight: CGFloat { holder.isHidden ? 0 : holder.bounds.height }

    override init(frame: CGRect) {
        super.init(frame: frame)
        axis = .vertical
        spacing = 8
        message.font = .preferredFont(forTextStyle: .footnote)
        message.adjustsFontForContentSizeCategory = true
        message.numberOfLines = 0
        message.accessibilityIdentifier = "player-status"
        retry.setTitle("重试播放器", for: .normal)
        retry.accessibilityIdentifier = "retry-player"
        retry.addTarget(self, action: #selector(reloadPlayer), for: .touchUpInside)
        external.setTitle("打开原视频", for: .normal)
        external.accessibilityIdentifier = "open-source"
        external.addTarget(self, action: #selector(openSource), for: .touchUpInside)
        [retry, external].forEach(buttons.addArrangedSubview)
        buttons.distribution = .fillEqually
        for button in [retry, external] { button.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true }
        holder.clipsToBounds = true
        #if targetEnvironment(macCatalyst)
        holder.layer.cornerRadius = 12
        #endif
        // The video runs edge to edge; its status line and buttons keep a readable inset.
        [message, buttons].forEach(footer.addArrangedSubview)
        footer.axis = .vertical
        footer.spacing = 8
        footer.isLayoutMarginsRelativeArrangement = true
        footer.directionalLayoutMargins = .init(top: 0, leading: 16, bottom: 0, trailing: 16)
        [holder, footer].forEach(addArrangedSubview)
        let aspect = holder.heightAnchor.constraint(equalTo: holder.widthAnchor, multiplier: 9.0 / 16)
        aspect.priority = .defaultHigh
        aspect.isActive = true
        let minimum = holder.heightAnchor.constraint(greaterThanOrEqualToConstant: 200)
        minimum.priority = .defaultHigh
        minimum.isActive = true
    }
    @available(*, unavailable)
    required init(coder: NSCoder) { fatalError() }

    func configure(_ value: MediaSource?) {
        guard source != value || (active && web == nil) else { return }
        source = value
        updateVisibility()
        if active { reloadPlayer() } else { stop() }
    }

    func setActive(_ value: Bool) {
        guard active != value else { return }
        active = value
        if value { if web == nil { reloadPlayer() } }
        else { web?.pauseAllMediaPlayback(completionHandler: nil) }
    }

    // Collapsing hides the video and its status without unloading the page.
    func setCollapsed(_ value: Bool) {
        collapsed = value
        updateVisibility()
    }

    // The footer only appears when there is something to say or do; a working player shows no status line.
    private func updateVisibility() {
        holder.isHidden = collapsed || !hasVideo
        footer.isHidden = collapsed || (message.isHidden && buttons.isHidden)
    }

    func setMaximumHeight(_ value: CGFloat) {
        if maximumHeight == nil {
            maximumHeight = holder.heightAnchor.constraint(lessThanOrEqualToConstant: value)
            maximumHeight?.isActive = true
        }
        maximumHeight?.constant = value
    }

    func stop() {
        timeout?.cancel()
        web?.stopLoading()
        web?.configuration.userContentController.removeScriptMessageHandler(forName: "playback")
        web?.navigationDelegate = nil
        web?.removeFromSuperview()
        web = nil
        navigation = nil
        generation = UUID()
        ready = false
    }

    @objc func reloadPlayer() {
        stop()
        pendingSeconds = nil
        guard let source, SourcePlayback.supported(source) else {
            showActions(retry: false)
            setStatus(source?.kind == "upload" ? "原始媒体未保留" : "无法嵌入此来源，仍可阅读摘要和字幕。")
            return
        }
        // A working player keeps these actions in the reading menu; failures bring them back here.
        showActions(retry: false, external: false)
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.allowsInlineMediaPlayback = true
        configuration.mediaTypesRequiringUserActionForPlayback = []
        configuration.userContentController.add(self, name: "playback")
        let web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        web.scrollView.isScrollEnabled = false
        web.accessibilityIdentifier = "source-player"
        self.web = web
        holder.addSubview(web)
        web.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: holder.leadingAnchor), web.trailingAnchor.constraint(equalTo: holder.trailingAnchor),
            web.topAnchor.constraint(equalTo: holder.topAnchor), web.bottomAnchor.constraint(equalTo: holder.bottomAnchor),
        ])
        load(seconds: nil)
    }

    private func load(seconds: Double?) {
        guard let source, let id = source.playbackID, let web else { return }
        ready = false
        let token = UUID()
        generation = token
        let origin = "https://" + (Bundle.main.bundleIdentifier ?? "io.github.soso-li.sovoice").lowercased()
        let html: String
        if source.kind == "youtube" {
            html = """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="strict-origin-when-cross-origin"><style>html,body,#player{margin:0;width:100%;height:100%;background:#000}</style></head><body><div id="player"></div><script>
            const generation='\(token.uuidString)';
            function report(kind,value){window.webkit.messageHandlers.playback.postMessage({generation,kind,value});}
            let player;
            function onYouTubeIframeAPIReady(){player=new YT.Player('player',{videoId:'\(id)',playerVars:{playsinline:1,autoplay:0,origin:'\(origin)'},events:{onReady:()=>report('ready',0),onStateChange:e=>report('state',e.data),onError:e=>report('error',e.data),onAutoplayBlocked:()=>report('blocked',0)}});}
            let seekToken=0;
            function seek(seconds){const token=++seekToken;player.seekTo(seconds,true);player.playVideo();let attempts=0;
              function observe(){if(token!==seekToken)return;const actual=player.getCurrentTime();
                if(player.getPlayerState()===1&&Math.abs(actual-seconds)<2){report('position',actual);return;}
                if(++attempts<32)setTimeout(observe,250);else report('unknown',0);}
              observe();}
            </script><script src="https://www.youtube.com/iframe_api"></script></body></html>
            """
        } else {
            let url = SourcePlayback.bilibiliURL(id: id, seconds: seconds).absoluteString.replacingOccurrences(of: "&", with: "&amp;")
            html = """
            <!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="strict-origin-when-cross-origin"><style>html,body,iframe{margin:0;width:100%;height:100%;border:0;background:#000}</style></head><body><iframe src="\(url)" allow="autoplay; fullscreen" allowfullscreen onload="window.webkit.messageHandlers.playback.postMessage({generation:'\(token.uuidString)',kind:'loaded',value:0})"></iframe></body></html>
            """
        }
        setStatus(seconds.map { "正在定位 \(Self.time($0))…" } ?? "")
        navigation = web.loadHTMLString(html, baseURL: URL(string: origin)!)
        armTimeout(token)
    }

    func seek(milliseconds: Int) {
        guard let source, SourcePlayback.supported(source), milliseconds >= 0 else { return }
        let seconds = Double(milliseconds) / 1000
        pendingSeconds = seconds
        if source.kind == "bilibili" { load(seconds: seconds); return }
        guard ready, let web else { pendingSeconds = nil; setStatus("播放器尚未就绪，请稍后再次点击时间戳。"); return }
        setStatus("正在定位 \(Self.time(seconds))…")
        let token = generation
        web.evaluateJavaScript("seek(\(seconds))") { [weak self] _, error in
            guard let self, generation == token, pendingSeconds == seconds else { return }
            if error != nil { fail("定位未确认，请在播放器中操作或打开原视频。") }
            else { setStatus("已请求定位 \(Self.time(seconds))；实际起播位置待确认。") }
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, message.webView === web,
              let value = message.body as? [String: Any], value["generation"] as? String == generation.uuidString,
              let kind = value["kind"] as? String else { return }
        switch kind {
        case "ready": ready = true; timeout?.cancel(); setStatus("")
        case "loaded":
            timeout?.cancel()
            // A loaded frame does not prove the seek, so a requested position stays marked unknown.
            setStatus(pendingSeconds.map { "已请求定位 \(Self.time($0))；实际起播位置未知。" } ?? "")
        case "state":
            if let state = value["value"] as? Int, state == 1 {
                setStatus(pendingSeconds.map { "播放器报告正在播放；\(Self.time($0)) 定位结果待确认。" } ?? "")
            }
        case "position":
            if let seconds = pendingSeconds, let actual = value["value"] as? Double,
               actual.isFinite, abs(actual - seconds) < 2 {
                setStatus("播放器已报告定位到 \(Self.time(actual)) 并开始播放。")
                pendingSeconds = nil
            }
        case "unknown": setStatus("定位未确认，请在播放器中操作或打开原视频。")
        case "blocked": fail("播放请求被系统阻止，请点击播放器中的播放按钮。")
        case "error": fail(SourcePlayback.errorMessage(value["value"] as? Int ?? -1))
        default: break
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        guard webView === web, navigation === self.navigation else { return }
        fail("播放器加载失败，仍可阅读或打开原视频。")
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        self.webView(webView, didFail: navigation, withError: error)
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard webView === web else { return }
        fail("播放器进程已结束，可重试；阅读内容仍保留。")
    }
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void) {
        // Keep source pages in the external app; the local host page never navigates away.
        let origin = "https://" + (Bundle.main.bundleIdentifier ?? "io.github.soso-li.sovoice").lowercased()
        let local = [origin, origin + "/", "about:blank"].contains(navigationAction.request.url?.absoluteString ?? "")
        if navigationAction.targetFrame == nil || (navigationAction.targetFrame?.isMainFrame == true && (!local || navigationAction.navigationType != .other)) {
            decisionHandler(.cancel)
        } else { decisionHandler(.allow) }
    }

    private func armTimeout(_ token: UUID) {
        timeout?.cancel()
        timeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(20)) } catch { return }
            guard let self, generation == token else { return }
            fail("播放器加载超时，仍可阅读、重试或打开原视频。")
        }
    }
    private func fail(_ text: String) { timeout?.cancel(); ready = false; showActions(retry: true); setStatus(text) }
    private func showActions(retry showsRetry: Bool, external showsExternal: Bool? = nil) {
        retry.isHidden = !showsRetry
        external.isHidden = !(showsExternal ?? (source.flatMap(SourcePlayback.externalURL) != nil))
        buttons.isHidden = retry.isHidden && external.isHidden
        updateVisibility()
    }
    private func setStatus(_ value: String) {
        statusText = value
        message.text = value
        message.isHidden = value.isEmpty
        updateVisibility()
    }
    private static func time(_ seconds: Double) -> String { String(format: "%02d:%02d", Int(seconds) / 60, Int(seconds) % 60) }
    @objc func openSource() {
        guard let source, let url = SourcePlayback.externalURL(source) else { return }
        UIApplication.shared.open(url, options: [:]) { [weak self] success in
            if !success { self?.setStatus("无法打开原视频，请稍后重试。") }
        }
    }
}
