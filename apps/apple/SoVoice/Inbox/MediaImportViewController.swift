import UIKit
import UniformTypeIdentifiers

@MainActor
final class MediaImportViewController: UIViewController, UIDocumentPickerDelegate {
    private let writer: any MediaWriting
    private let onImported: (MediaMutationResult) -> Void
    private let urlField = UITextField()
    private let message = UILabel()
    private let submit = UIButton.styled()
    private let choose = UIButton.styled()
    private let progress = UIProgressView(progressViewStyle: .default)
    private let stop = UIButton.styled()
    private let linkSection = UIStackView()
    private let fileSection = UIStackView()
    private let fileLabel = UILabel()
    private let podcastSection = UIStackView()
    var onListenPodcast: (() -> Void)?
    private var task: Task<Void, Never>?
    private var urlOperation: (String, IdempotencyKey)?
    private var file: URL?
    private var hasScope = false
    private var upload: UploadSession?
    private var createKey = IdempotencyKey()
    private var finishKey = IdempotencyKey()
    private var cancelKey = IdempotencyKey()
    private var chunk: (Data, Int, IdempotencyKey)?
    private var completing = false
    private var started = false
    private var closing = false

    init(writer: any MediaWriting, onImported: @escaping (MediaMutationResult) -> Void) {
        self.writer = writer
        self.onImported = onImported
        super.init(nibName: nil, bundle: nil)
    }
    deinit { Self.releasePickedCopy(file, scoped: hasScope) }
    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override func viewDidLoad() {
        super.viewDidLoad()
        title = "导入媒体"
        view.backgroundColor = WebPalette.background
        view.tintColor = WebPalette.accentText
        isModalInPresentation = true
        navigationItem.leftBarButtonItem = UIBarButtonItem(title: "关闭", style: .plain, target: self, action: #selector(close))
        urlField.placeholder = "单个 YouTube / Bilibili HTTPS 链接"
        urlField.applyFieldStyle()
        urlField.font = Typography.ui(.body)
        urlField.adjustsFontForContentSizeCategory = true
        urlField.keyboardType = .URL
        urlField.autocapitalizationType = .none
        urlField.autocorrectionType = .no
        urlField.clearButtonMode = .whileEditing
        urlField.accessibilityIdentifier = "import-url"
        urlField.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target + 4).isActive = true
        for label in [message, fileLabel] {
            label.font = Typography.ui(.body)
            label.adjustsFontForContentSizeCategory = true
            label.numberOfLines = 0
        }
        message.accessibilityIdentifier = "import-status"
        fileLabel.accessibilityIdentifier = "import-file-name"
        fileLabel.isHidden = true
        // Each part has one clear action: the filled button submits, the bordered one only picks a file.
        submit.configuration = .primaryAction("导入链接")
        choose.configuration = .secondaryAction("选择文件…")
        stop.configuration = .plain()
        stop.configuration?.title = "停止等待"
        for (button, selector) in [(submit, #selector(start)), (choose, #selector(pickFile)), (stop, #selector(stopWaiting))] {
            button.addTarget(self, action: selector, for: .touchUpInside)
            button.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        }
        submit.accessibilityIdentifier = "import-submit"
        choose.accessibilityIdentifier = "import-file"
        stop.accessibilityIdentifier = "import-stop"
        stop.isHidden = true
        progress.isHidden = true
        progress.progressTintColor = WebPalette.accent
        for (section, heading, views) in [
            (linkSection, "链接", [urlField, submit]),
            (fileSection, "文件", [note("音频或视频文件，上传后会自动转写。"), fileLabel, choose]),
        ] {
            let label = UILabel()
            label.text = heading
            label.font = Typography.ui(.headline)
            label.adjustsFontForContentSizeCategory = true
            label.accessibilityTraits = .header
            ([label] + views).forEach(section.addArrangedSubview)
            section.axis = .vertical
            section.spacing = 10
        }
        let listen = UIButton.styled()
        listen.configuration = .plain()
        listen.configuration?.title = "收听小宇宙单集…"
        listen.configuration?.contentInsets = .zero
        listen.contentHorizontalAlignment = .leading
        listen.accessibilityIdentifier = "listen-podcast"
        listen.heightAnchor.constraint(greaterThanOrEqualToConstant: Metrics.target).isActive = true
        listen.addAction(UIAction { [weak self] _ in self?.onListenPodcast?() }, for: .touchUpInside)
        [note("小宇宙单集暂时不能导入，可以先在原网页收听。"), listen].forEach(podcastSection.addArrangedSubview)
        podcastSection.axis = .vertical
        podcastSection.spacing = 2
        let stack = UIStackView(arrangedSubviews: [linkSection, fileSection, progress, message, stop, podcastSection])
        stack.axis = .vertical
        stack.spacing = 16
        stack.setCustomSpacing(28, after: linkSection)
        stack.setCustomSpacing(28, after: stop)
        let scroll = UIScrollView()
        view.addSubview(scroll)
        scroll.addSubview(stack)
        scroll.translatesAutoresizingMaskIntoConstraints = false
        stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            scroll.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor),
            scroll.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
            scroll.bottomAnchor.constraint(equalTo: view.keyboardLayoutGuide.topAnchor),
            stack.leadingAnchor.constraint(equalTo: scroll.contentLayoutGuide.leadingAnchor, constant: 20),
            stack.trailingAnchor.constraint(equalTo: scroll.contentLayoutGuide.trailingAnchor, constant: -20),
            stack.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor, constant: 20),
            stack.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor, constant: -20),
            stack.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor, constant: -40),
        ])
        NotificationCenter.default.addObserver(self, selector: #selector(stopWaiting), name: UIApplication.didEnterBackgroundNotification, object: nil)
    }

    private func note(_ text: String) -> UILabel {
        let label = UILabel()
        label.text = text
        label.font = Typography.ui(.footnote)
        label.textColor = WebPalette.secondary
        label.adjustsFontForContentSizeCategory = true
        label.numberOfLines = 0
        return label
    }

    @objc private func pickFile() {
        guard task == nil, !started else { return }
        let picker = UIDocumentPickerViewController(forOpeningContentTypes: [.audio, .movie], asCopy: true)
        picker.allowsMultipleSelection = false
        picker.delegate = self
        present(picker, animated: true)
    }

    func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) {
        guard let url = urls.first else { return }
        file = url
        hasScope = url.startAccessingSecurityScopedResource()
        let size = (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize).map {
            ByteCountFormatter.string(fromByteCount: Int64($0), countStyle: .file)
        }
        fileLabel.text = [url.lastPathComponent, size].compactMap { $0 }.joined(separator: " · ")
        fileLabel.isHidden = false
        linkSection.isHidden = true
        podcastSection.isHidden = true
        choose.isHidden = true
        // The upload button takes the link button's place, under the chosen file.
        fileSection.addArrangedSubview(submit)
        submit.configuration?.title = "上传文件"
        message.text = "仅在本次运行内支持断点续传。"
    }

    @objc private func start() {
        guard task == nil, !closing else { return }
        if file == nil, urlOperation == nil {
            let value = (urlField.text ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            guard !value.isEmpty else { message.text = "请输入单个链接"; return }
            urlOperation = (value, IdempotencyKey())
        }
        started = true
        urlField.isEnabled = false
        submit.isEnabled = false
        choose.isEnabled = false
        stop.isHidden = false
        podcastSection.isHidden = true
        progress.isHidden = file == nil
        message.text = "正在提交…"
        view.endEditing(true)
        task = Task { [weak self] in
            guard let self else { return }
            defer { task = nil; submit.isEnabled = true }
            do {
                let result: MediaMutationResult
                if let file { result = try await sendFile(file) }
                else if let (value, key) = urlOperation { result = try await writer.mutate(.importURL(value), key: key) }
                else { return }
                try Task.checkCancellation()
                releaseFile()
                dismiss(animated: true) { self.onImported(result) }
            } catch is CancellationError {
                message.text = "已停止等待，服务端可能已接收。可重试同一操作确认结果。"
                submit.configuration?.title = "重试同一操作"
            } catch {
                message.text = describe(error)
                if file == nil, ![.networkUnavailable, .untrustedHTTPS].contains(error as? HubClientError) {
                    // Hub answered and refused the link, so it can be corrected and sent as a new import.
                    urlOperation = nil
                    started = false
                    urlField.isEnabled = true
                    choose.isEnabled = true
                    stop.isHidden = true
                    podcastSection.isHidden = false
                    submit.configuration?.title = "导入链接"
                } else {
                    submit.configuration?.title = "重试同一操作"
                }
            }
        }
    }

    // Hub error codes become specific reasons; the raw server text is never shown.
    private func describe(_ error: Error) -> String {
        switch error {
        case HubClientError.server(status: 413, code: _): "文件过大，请关闭后选择较小的文件。"
        case HubClientError.server(status: 404, code: _): "上传已过期或不可用，请关闭后重新选择。"
        case HubClientError.server(status: 400, code: "invalid_request") where file == nil:
            "Hub 无法导入这个链接。请换成单个 YouTube 或 Bilibili 视频链接。"
        case HubClientError.server(status: 400, code: "invalid_request"): "Hub 不接受这个文件，请关闭后换一个音频或视频文件。"
        case HubClientError.server(status: 503, code: "upload_unavailable"): "Hub 暂时无法接收上传，请稍后重试。"
        case HubClientError.server(status: 503, code: "temporarily_unavailable"): "Hub 暂时无法导入，请稍后重试。"
        case let error as HubClientError: error.errorDescription ?? "导入没有完成，请重试。"
        default: "文件无法读取，请重新选择。"
        }
    }

    func sendFile(_ url: URL) async throws -> MediaMutationResult {
        let values = try url.resourceValues(forKeys: [.fileSizeKey, .contentTypeKey, .isRegularFileKey])
        guard values.isRegularFile == true, let total = values.fileSize, total > 0 else { throw HubClientError.invalidResponse }
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        if upload == nil {
            upload = try await writer.createUpload(filename: url.lastPathComponent, size: total, contentType: values.contentType?.preferredMIMEType, key: createKey)
        }
        while let current = upload, current.nextOffset < total {
            try Task.checkCancellation()
            if chunk == nil {
                try handle.seek(toOffset: UInt64(current.nextOffset))
                let length = min(current.chunkSize, total - current.nextOffset)
                let bytes = try handle.read(upToCount: length) ?? Data()
                guard bytes.count == length else { throw HubClientError.invalidResponse }
                chunk = (bytes, current.nextOffset, IdempotencyKey())
            }
            guard let (bytes, offset, key) = chunk else { throw HubClientError.invalidResponse }
            upload = try await writer.uploadChunk(id: current.uploadID, data: bytes, offset: offset, total: total, key: key)
            chunk = nil
            progress.progress = Float(upload!.nextOffset) / Float(total)
            message.text = "已上传 \(Int(progress.progress * 100))%"
        }
        try Task.checkCancellation()
        guard let upload else { throw HubClientError.invalidResponse }
        completing = true
        return try await writer.completeUpload(id: upload.uploadID, key: finishKey)
    }

    @objc private func stopWaiting() { task?.cancel() }

    @objc private func close() {
        if !started { releaseFile(); dismiss(animated: true); return }
        let alert = UIAlertController(title: "结束本次导入？", message: completing || file == nil
            ? "只停止等待，不撤销服务端已接收的导入。刷新资料库后可能看到该媒体。"
            : "将停止上传并请求取消上传会话；取消失败会保留页面供重试。", preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "继续等待", style: .cancel))
        alert.addAction(UIAlertAction(title: "结束导入", style: .destructive) { [weak self] _ in
            guard let self else { return }
            closing = true
            submit.isEnabled = false
            let pending = task
            pending?.cancel()
            Task {
                await pending?.value
                submit.isEnabled = false
                defer { closing = false; submit.isEnabled = true }
                do {
                    if let file, !completing {
                        if upload == nil {
                            // A lost create response is resolved with the original key before cancellation.
                            let values = try file.resourceValues(forKeys: [.fileSizeKey, .contentTypeKey])
                            upload = try await writer.createUpload(filename: file.lastPathComponent, size: values.fileSize ?? 0, contentType: values.contentType?.preferredMIMEType, key: createKey)
                        }
                        if let upload {
                            do { try await writer.cancelUpload(id: upload.uploadID, key: cancelKey) }
                            catch HubClientError.server(status: 404, code: _) { /* Already expired. */ }
                        }
                    }
                    releaseFile()
                    dismiss(animated: true)
                } catch { message.text = "取消未确认，可再次关闭重试；服务端会话也会自动过期。" }
            }
        })
        if file != nil {
            alert.addAction(UIAlertAction(title: "直接关闭", style: .default) { [weak self] _ in
                guard let self else { return }
                closing = true
                let pending = task
                pending?.cancel()
                Task {
                    await pending?.value
                    releaseFile()
                    dismiss(animated: true)
                }
            })
        }
        present(alert, animated: true)
    }

    private func releaseFile() {
        Self.releasePickedCopy(file, scoped: hasScope)
        hasScope = false
        file = nil
        chunk = nil
    }

    private nonisolated static func releasePickedCopy(_ file: URL?, scoped: Bool) {
        guard let file else { return }
        // Only remove the picker-created copy inside this app, never the user's source.
        let roots = [FileManager.default.temporaryDirectory] + FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).map { $0.appendingPathComponent("Inbox") }
        let components = file.standardizedFileURL.pathComponents
        if roots.contains(where: { components.count > $0.standardizedFileURL.pathComponents.count && components.starts(with: $0.standardizedFileURL.pathComponents) }) {
            try? FileManager.default.removeItem(at: file)
        }
        if scoped { file.stopAccessingSecurityScopedResource() }
    }
}
