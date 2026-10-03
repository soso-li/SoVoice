import Foundation

@MainActor
final class InboxStore {
    private let reader: any MediaReading
    private let pollInterval: Duration
    private let pollLimit: Int
    private var listGeneration = UUID()
    private var detailGeneration = UUID()
    private var transcriptGeneration = UUID()
    private var pollTask: Task<Void, Never>?
    private var selectionTask: Task<Void, Never>?
    private var transcriptTask: Task<Void, Never>?
    private(set) var items: [MediaListItem] = []
    private(set) var selectedID: String?
    private(set) var detail: MediaDetail?
    private(set) var transcript: MediaTranscript?
    private(set) var isRefreshing = false
    private(set) var isLoadingDetail = false
    private(set) var isLoadingTranscript = false
    private(set) var listError: String?
    private(set) var detailError: String?
    private(set) var transcriptError: String?
    private(set) var pollingPaused = false
    private(set) var isForeground = true
    private var detailVisible = false
    private var pendingMutations: [(MediaMutation, IdempotencyKey)] = []
    private(set) var isMutating = false
    private(set) var mutationError: String?
    // The action behind `mutationError`, kept so it can be retried with the same key.
    private(set) var failedMutation: MediaMutation?
    // The latest item completed here while its undo is still offered.
    private(set) var undoableCompletion: MediaListItem?
    private(set) var notice: String?
    var onOpenSelection: (() -> Void)?
    var onCompletionNavigation: ((String?) -> Void)?
    var onChange: (() -> Void)?

    var completed = false { didSet { reconcileSelection(); changed() } }
    var filter: MediaState? { didSet { reconcileSelection(); changed() } }
    var search = "" { didSet { reconcileSelection(); changed() } }
    var section: ReadingSection = .retelling {
        didSet {
            if section == .transcript { requestTranscript() }
            changed()
        }
    }

    init(reader: any MediaReading, pollInterval: Duration = .seconds(3), pollLimit: Int = 20) {
        self.reader = reader
        self.pollInterval = pollInterval
        self.pollLimit = pollLimit
    }

    var visibleItems: [MediaListItem] {
        let query = search.trimmingCharacters(in: .whitespacesAndNewlines)
        return items.filter {
            $0.isCompleted == completed && (filter == nil || $0.state == filter)
                && (query.isEmpty || $0.title.localizedStandardContains(query)
                    || ($0.creator?.localizedStandardContains(query) ?? false))
        }
    }

    func refresh() async {
        guard isForeground else { return }
        let generation = UUID()
        listGeneration = generation
        isRefreshing = true
        listError = nil
        changed()
        do {
            let result = try await reader.mediaList()
            try Task.checkCancellation()
            guard generation == listGeneration, isForeground else { return }
            items = result
            isRefreshing = false
            let previousID = selectedID
            reconcileSelection()
            changed()
            if detailVisible, previousID == selectedID { await refreshDetail() }
        } catch {
            guard generation == listGeneration else { return }
            isRefreshing = false
            if !(error is CancellationError) { listError = safeMessage(error) }
            changed()
        }
    }

    func select(_ id: String?) {
        guard selectedID != id else { return }
        selectedID = id
        cancelDetail()
        detail = nil
        transcript = nil
        detailError = nil
        transcriptError = nil
        mutationError = nil
        failedMutation = nil
        section = Self.defaultSection(for: items.first { $0.mediaID == id })
        changed()
        if detailVisible { requestDetail() }
    }

    // Opens the first result that already has content instead of an empty one.
    static func defaultSection(for item: MediaListItem?) -> ReadingSection {
        let available = Set(item?.availableResults ?? [])
        return ReadingSection.allCases.first { available.contains($0.rawValue) } ?? .retelling
    }

    func setDetailVisible(_ visible: Bool) {
        guard detailVisible != visible else { return }
        detailVisible = visible
        if visible { requestDetail() }
        else { cancelDetail() }
    }

    func setForeground(_ foreground: Bool) {
        guard foreground != isForeground else { return }
        isForeground = foreground
        if foreground {
            if detailVisible { requestDetail() }
        } else {
            listGeneration = UUID()
            isRefreshing = false
            cancelDetail()
            changed()
        }
    }

    func refreshDetail() async {
        pollTask?.cancel()
        pollTask = nil
        pollingPaused = false
        if await loadDetail(), detail?.isActive == true { startPolling() }
    }

    func requestDetail() {
        selectionTask?.cancel()
        selectionTask = Task { [weak self] in await self?.refreshDetail() }
    }

    private func loadDetail() async -> Bool {
        guard isForeground, detailVisible, !isMutating, let id = selectedID else { return false }
        let generation = UUID()
        detailGeneration = generation
        isLoadingDetail = true
        detailError = nil
        changed()
        do {
            let result = try await reader.mediaDetail(id: id)
            try Task.checkCancellation()
            guard generation == detailGeneration, selectedID == id, isForeground else { return false }
            let previousItem = items.first { $0.mediaID == id }
            if previousItem?.state != result.item.state || previousItem?.completedAt != result.item.completedAt {
                // Only the Hub may change ordering after a processing/completion transition.
                let latest = try await reader.mediaList()
                try Task.checkCancellation()
                guard generation == detailGeneration, selectedID == id, isForeground else { return false }
                items = latest
            }
            let transcriptChanged = detail?.transcript.updatedAt != result.transcript.updatedAt
                || detail?.transcript.available != result.transcript.available
            detail = result
            isLoadingDetail = false
            if let index = items.firstIndex(where: { $0.mediaID == id }) { items[index] = result.item }
            if !visibleItems.contains(where: { $0.mediaID == id }) {
                reconcileSelection()
                changed()
                return false
            }
            if transcriptChanged {
                transcript = nil
                transcriptError = nil
                transcriptGeneration = UUID()
                transcriptTask?.cancel()
                isLoadingTranscript = false
            }
            if section == .transcript { requestTranscript() }
            changed()
            return true
        } catch {
            guard generation == detailGeneration else { return false }
            isLoadingDetail = false
            if case HubClientError.server(status: 404, code: _) = error {
                items.removeAll { $0.mediaID == id }
                reconcileSelection()
            } else if !(error is CancellationError) {
                detailError = safeMessage(error)
            }
            changed()
            return false
        }
    }

    func requestTranscript(force: Bool = false) {
        guard isForeground, detailVisible, detail?.transcript.available == true,
              let id = selectedID, !isLoadingTranscript, force || transcript == nil,
              force || transcriptError == nil else { return }
        let generation = UUID()
        transcriptGeneration = generation
        isLoadingTranscript = true
        transcriptError = nil
        changed()
        transcriptTask = Task { [weak self, reader] in
            do {
                let result = try await reader.mediaTranscript(id: id)
                try Task.checkCancellation()
                guard let self, generation == transcriptGeneration, id == selectedID else { return }
                transcript = result
                isLoadingTranscript = false
                changed()
            } catch {
                guard let self, generation == transcriptGeneration else { return }
                isLoadingTranscript = false
                if !(error is CancellationError) { transcriptError = safeMessage(error) }
                changed()
            }
        }
    }

    func perform(_ mutation: MediaMutation) async {
        guard !isMutating, isForeground, let writer = reader as? any MediaWriting,
              let current = detail, current.item.mediaID == selectedID else { return }
        let id = current.item.mediaID
        switch mutation {
        case let .summary(target, kind):
            guard target == id, current.item.allowedActions.contains("request_" + kind) else { return }
        case let .recover(target, action, option):
            guard target == id else { return }
            if let recovery = current.item.attention?.recoveryAction {
                guard recovery.action == action,
                      (recovery.options.isEmpty ? option == nil : recovery.options.contains { $0.id == option }) else { return }
                if action == "retry", !current.item.allowedActions.contains("retry") { return }
            } else {
                guard action == "retry", option == nil, current.item.allowedActions.contains("retry") else { return }
            }
        case let .complete(target):
            guard target == id, current.item.allowedActions.contains("complete") else { return }
        case let .uncomplete(target):
            guard target == id, current.item.canUncomplete else { return }
        case .importURL: return
        }
        let key = pendingMutations.first { $0.0 == mutation }?.1 ?? IdempotencyKey()
        if !pendingMutations.contains(where: { $0.0 == mutation }) { pendingMutations.append((mutation, key)) }
        let orderedIDs = visibleItems.filter { $0.isCompleted == current.item.isCompleted }.map(\.mediaID)
        let next = orderedIDs.firstIndex(of: id).flatMap { orderedIDs.dropFirst($0 + 1).first }
        isMutating = true
        mutationError = nil
        failedMutation = nil
        notice = nil
        cancelDetail()
        changed()
        defer { isMutating = false; changed() }
        do {
            let result = try await writer.mutate(mutation, key: key)
            if case .complete = mutation, !result.media.item.isCompleted { throw HubClientError.invalidResponse }
            if case .uncomplete = mutation, result.media.item.isCompleted { throw HubClientError.invalidResponse }
            pendingMutations.removeAll { $0.0 == mutation }
            if let index = items.firstIndex(where: { $0.mediaID == id }) { items[index] = result.media.item }
            switch mutation {
            case .complete: undoableCompletion = result.media.item.canUncomplete ? result.media.item : nil
            case .uncomplete:
                if undoableCompletion?.mediaID == id { undoableCompletion = nil }
                notice = "已移回未完成"
            default: break
            }
            guard selectedID == id else { changed(); return }
            switch mutation {
            case .complete, .uncomplete:
                // Either way the item leaves this list, so reading moves on as with “完成并下一条”.
                select(next.flatMap { candidate in visibleItems.contains { $0.mediaID == candidate } ? candidate : nil })
                if selectedID == nil { completed = false }
                // Do not reconcile back to the first item at the end of the list.
                if next == nil { select(nil) }
                onCompletionNavigation?(selectedID)
            default:
                detail = result.media
            }
            isMutating = false
            if selectedID != nil, detailVisible { requestDetail() }
        } catch {
            if case HubClientError.forbidden = error { pendingMutations.removeAll { $0.0 == mutation } }
            if case HubClientError.unauthenticated = error { pendingMutations.removeAll() }
            if case HubClientError.conflict = error { pendingMutations.removeAll { $0.0 == mutation } }
            if selectedID == id {
                mutationError = safeMessage(error)
                failedMutation = mutation
            }
        }
    }

    // Undo restores the item completed here and reopens it when it is still in the list.
    func undoCompletion() async {
        guard let item = undoableCompletion, !isMutating, isForeground,
              let writer = reader as? any MediaWriting else { return }
        let mutation = MediaMutation.uncomplete(id: item.mediaID)
        let key = pendingMutations.first { $0.0 == mutation }?.1 ?? IdempotencyKey()
        if !pendingMutations.contains(where: { $0.0 == mutation }) { pendingMutations.append((mutation, key)) }
        isMutating = true
        mutationError = nil
        failedMutation = nil
        changed()
        defer { isMutating = false; changed() }
        do {
            let result = try await writer.mutate(mutation, key: key)
            if result.media.item.isCompleted { throw HubClientError.invalidResponse }
            pendingMutations.removeAll { $0.0 == mutation }
            undoableCompletion = nil
            if let index = items.firstIndex(where: { $0.mediaID == item.mediaID }) { items[index] = result.media.item }
            guard visibleItems.contains(where: { $0.mediaID == item.mediaID }) else { return }
            isMutating = false
            select(item.mediaID)
            onOpenSelection?()
        } catch {
            if case HubClientError.forbidden = error { pendingMutations.removeAll { $0.0 == mutation } }
            if case HubClientError.unauthenticated = error { pendingMutations.removeAll() }
            if case HubClientError.conflict = error { pendingMutations.removeAll { $0.0 == mutation } }
            mutationError = safeMessage(error)
            failedMutation = mutation
        }
    }

    func retryMutation() async {
        guard let mutation = failedMutation else { return }
        if case let .uncomplete(id) = mutation, undoableCompletion?.mediaID == id { await undoCompletion() }
        else { await perform(mutation) }
    }

    func dismissUndo() {
        // An undo in flight or awaiting retry keeps its item so it can still restore it.
        guard let item = undoableCompletion, !isMutating, failedMutation != .uncomplete(id: item.mediaID) else { return }
        undoableCompletion = nil
        changed()
    }

    func dismissNotice() {
        guard notice != nil else { return }
        notice = nil
        changed()
    }

    func retryRead() {
        if section == .transcript, transcriptError != nil { requestTranscript(force: true) }
        else { requestDetail() }
    }

    func openImported(_ result: MediaMutationResult) {
        completed = result.media.item.isCompleted
        filter = nil
        search = ""
        if let index = items.firstIndex(where: { $0.mediaID == result.media.item.mediaID }) { items[index] = result.media.item }
        else { items.insert(result.media.item, at: 0) }
        select(result.media.item.mediaID)
        detail = result.media
        changed()
        onOpenSelection?()
        Task { await refresh() }
    }

    private func startPolling() {
        pollTask?.cancel()
        pollTask = Task { [weak self] in
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .seconds(90))
            guard let self else { return }
            for _ in 0..<pollLimit {
                do { try await Task.sleep(for: pollInterval) }
                catch { return }
                guard !Task.isCancelled, isForeground, detailVisible, detail?.isActive == true else { return }
                guard clock.now < deadline else { break }
                guard await loadDetail() else { return }
            }
            if !Task.isCancelled, detail?.isActive == true {
                pollingPaused = true
                changed()
            }
        }
    }

    private func reconcileSelection() {
        if !visibleItems.contains(where: { $0.mediaID == selectedID }) {
            select(visibleItems.first?.mediaID)
        }
    }

    private func cancelDetail() {
        detailGeneration = UUID()
        transcriptGeneration = UUID()
        pollTask?.cancel()
        selectionTask?.cancel()
        transcriptTask?.cancel()
        pollTask = nil
        selectionTask = nil
        transcriptTask = nil
        isLoadingDetail = false
        isLoadingTranscript = false
        pollingPaused = false
    }

    private func safeMessage(_ error: Error) -> String {
        (error as? HubClientError)?.errorDescription ?? "无法读取内容，请稍后刷新"
    }
    private func changed() { onChange?() }
}
