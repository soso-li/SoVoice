import Foundation
import OSLog
import Security

enum HubClientError: LocalizedError, Equatable {
    case invalidHubURL
    case invalidInvitation
    case invitationUnavailable
    case invalidCredential
    case invalidMediaURL
    case invalidResponse
    case unsupportedAPIVersion
    case unauthenticated
    case forbidden
    case invalidIdempotencyKey
    case credentialCleanupFailed
    case sessionBusy
    case conflict(code: String)
    case server(status: Int, code: String)
    case networkUnavailable
    case untrustedHTTPS

    var errorDescription: String? {
        switch self {
        case .invalidInvitation:
            "连接邀请无效，请在网页版「我的设备」重新获取"
        case .invitationUnavailable:
            "连接邀请已过期或已使用，请重新添加设备"
        case .invalidHubURL:
            "Hub 地址必须是没有路径、参数或账号信息的 HTTPS 地址"
        case .invalidMediaURL:
            "请输入单个 YouTube 或 Bilibili HTTPS 链接"
        case .invalidCredential:
            "请输入设备凭据"
        case .invalidResponse:
            "Hub 返回了无法识别的数据"
        case .unsupportedAPIVersion:
            "当前 App 不支持此 Hub API 版本"
        case .unauthenticated:
            "设备凭据已失效，请重新认证"
        case .forbidden:
            "设备凭据权限不足，请在 Hub Web 检查设备权限"
        case .invalidIdempotencyKey:
            "无法创建安全的操作标识"
        case .credentialCleanupFailed:
            "本地设备凭据未能清除，请重试"
        case .sessionBusy:
            "正在更新连接，请稍后重试"
        case .conflict:
            "操作状态已变化，请刷新后重试"
        case .server:
            "Hub 暂时无法完成请求，请稍后重试"
        case .networkUnavailable:
            "无法连接 Hub，请检查网络后重试"
        case .untrustedHTTPS:
            "无法建立受信任的 Hub HTTPS 连接"
        }
    }
}

enum KeychainError: LocalizedError, Equatable {
    case status(OSStatus)
    case invalidData

    var errorDescription: String? {
        "无法安全访问设备凭据"
    }
}

struct HubEndpoint: Equatable, Sendable {
    let url: URL

    init(_ value: String) throws {
        guard
            var components = URLComponents(
                string: value.trimmingCharacters(in: .whitespacesAndNewlines)
            ),
            components.scheme?.lowercased() == "https",
            let host = components.host,
            !host.isEmpty,
            components.user == nil,
            components.password == nil,
            components.query == nil,
            components.fragment == nil,
            components.path.isEmpty || components.path == "/"
        else {
            throw HubClientError.invalidHubURL
        }
        components.scheme = "https"
        components.host = host.lowercased()
        components.path = ""
        guard let url = components.url else { throw HubClientError.invalidHubURL }
        self.url = url
    }
}

protocol CredentialStore: Sendable {
    func load() async throws -> String?
    func save(_ credential: String) async throws
    func delete() async throws
}

struct KeychainCredentialStore: CredentialStore {
    private let service: String
    private let account: String

    init(
        service: String = "io.github.soso-li.sovoice.client-credential",
        account: String = "device"
    ) {
        self.service = service
        self.account = account
    }

    func load() async throws -> String? {
        var query = baseQuery
        query[kSecReturnData] = true
        query[kSecMatchLimit] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess else { throw KeychainError.status(status) }
        guard
            let data = result as? Data,
            let credential = String(data: data, encoding: .utf8)
        else {
            throw KeychainError.invalidData
        }
        return credential
    }

    func save(_ credential: String) async throws {
        guard let data = credential.data(using: .utf8) else {
            throw KeychainError.invalidData
        }
        var item = baseQuery
        item[kSecValueData] = data
        item[kSecAttrAccessible] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        let status = SecItemAdd(item as CFDictionary, nil)
        if status == errSecDuplicateItem {
            let update = [
                kSecValueData: data,
                kSecAttrAccessible: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            ] as CFDictionary
            let updateStatus = SecItemUpdate(baseQuery as CFDictionary, update)
            guard updateStatus == errSecSuccess else { throw KeychainError.status(updateStatus) }
            return
        }
        guard status == errSecSuccess else { throw KeychainError.status(status) }
    }

    func delete() async throws {
        let status = SecItemDelete(baseQuery as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainError.status(status)
        }
    }

    private var baseQuery: [CFString: Any] {
        var query: [CFString: Any] = [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: account,
        ]
        #if targetEnvironment(macCatalyst)
        query[kSecUseDataProtectionKeychain] = true
        #endif
        return query
    }
}

struct Identity: Codable, Equatable, Sendable {
    let identityID: String
    let name: String
    let scopes: [String]

    private enum CodingKeys: String, CodingKey {
        case identityID = "identity_id"
        case name
        case scopes
    }
}

private struct IdentityEnvelope: Decodable {
    let apiVersion: String
    let identity: Identity

    private enum CodingKeys: String, CodingKey {
        case apiVersion = "api_version"
        case identity
    }
}

struct HubResponse: Sendable {
    let data: Data
    let statusCode: Int
}

struct HubLogEntry: CustomStringConvertible, Sendable {
    let method: String
    let pathTemplate: String
    let statusCode: Int?
    let errorCode: String?
    let durationMilliseconds: UInt64

    var description: String {
        var fields = [method, pathTemplate]
        if let statusCode { fields.append("status=\(statusCode)") }
        if let errorCode { fields.append("error=\(errorCode)") }
        fields.append("duration_ms=\(durationMilliseconds)")
        return fields.joined(separator: " ")
    }
}

struct IdempotencyKey: Equatable, Sendable {
    let rawValue: String

    init() {
        rawValue = UUID().uuidString.lowercased()
    }

    init(_ rawValue: String) throws {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-._"))
        guard
            !rawValue.isEmpty,
            rawValue.utf8.count <= 128,
            rawValue.unicodeScalars.allSatisfy(allowed.contains)
        else {
            throw HubClientError.invalidIdempotencyKey
        }
        self.rawValue = rawValue
    }
}

protocol HubTransport: Sendable {
    func send(_ request: URLRequest) async throws -> HubResponse
}

private final class RedirectRejectingDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

struct URLSessionTransport: HubTransport {
    private let session: URLSession

    init(configuration: URLSessionConfiguration = .default) {
        configuration.httpAdditionalHeaders = ["Accept": "application/json"]
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        session = URLSession(
            configuration: configuration,
            delegate: RedirectRejectingDelegate(),
            delegateQueue: nil
        )
    }

    func send(_ request: URLRequest) async throws -> HubResponse {
        let (data, response) = try await session.data(for: request)
        guard let response = response as? HTTPURLResponse else {
            throw HubClientError.invalidResponse
        }
        return HubResponse(data: data, statusCode: response.statusCode)
    }
}

private let systemHubLogger = Logger(
    subsystem: "io.github.soso-li.sovoice",
    category: "client"
)

typealias HubLogSink = @Sendable (HubLogEntry) async -> Void

private struct HubErrorEnvelope: Decodable {
    let code: String
}

struct HubClient: MediaReading, MediaWriting {
    private static let requiredScopes: Set<String> = [
        "media:read",
        "media:import",
        "media:summarize",
        "media:retry",
        "media:complete",
    ]

    private let endpoint: HubEndpoint
    private let credential: String
    private let transport: any HubTransport
    private let log: HubLogSink

    init(
        endpoint: HubEndpoint,
        credential: String,
        transport: any HubTransport = URLSessionTransport(),
        log: @escaping HubLogSink = { entry in
            systemHubLogger.info("\(entry.description, privacy: .public)")
        }
    ) throws {
        let credential = credential.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !credential.isEmpty else { throw HubClientError.invalidCredential }
        self.endpoint = endpoint
        self.credential = credential
        self.transport = transport
        self.log = log
    }

    func currentIdentity() async throws -> Identity {
        let response = try await send(method: "GET", path: "/client/v1/me")
        try requireStatus(response, expected: 200)
        let envelope: IdentityEnvelope
        do {
            envelope = try JSONDecoder().decode(IdentityEnvelope.self, from: response.data)
        } catch {
            throw HubClientError.invalidResponse
        }
        guard envelope.apiVersion == "1" else { throw HubClientError.unsupportedAPIVersion }
        guard !envelope.identity.identityID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw HubClientError.invalidResponse
        }
        guard Self.requiredScopes.isSubset(of: Set(envelope.identity.scopes)) else {
            throw HubClientError.forbidden
        }
        return envelope.identity
    }

    func revokeCurrentIdentity(idempotencyKey: IdempotencyKey) async throws {
        let response = try await send(
            method: "DELETE",
            path: "/client/v1/me",
            idempotencyKey: idempotencyKey
        )
        try requireStatus(response, expected: 204)
    }

    func mediaList() async throws -> [MediaListItem] {
        let envelope: MediaListEnvelope = try await read(path: "/client/v1/media", template: "/client/v1/media")
        guard Set(envelope.media.map(\.mediaID)).count == envelope.media.count,
              envelope.media.allSatisfy({ !$0.mediaID.isEmpty }) else {
            throw HubClientError.invalidResponse
        }
        return envelope.media
    }

    func mediaDetail(id: String) async throws -> MediaDetail {
        let envelope: MediaDetailEnvelope = try await read(
            path: mediaPath(id), template: "/client/v1/media/{media_id}"
        )
        guard envelope.media.item.mediaID == id,
              envelope.media.summaries.count == 3,
              Set(envelope.media.summaries.map(\.kind)) == ["retelling", "standard", "chapter"] else {
            throw HubClientError.invalidResponse
        }
        return envelope.media
    }

    func mediaTranscript(id: String) async throws -> MediaTranscript {
        let envelope: TranscriptEnvelope = try await read(
            path: mediaPath(id) + "/transcript", template: "/client/v1/media/{media_id}/transcript"
        )
        guard envelope.transcript.mediaID == id else { throw HubClientError.invalidResponse }
        return envelope.transcript
    }

    func mutate(_ mutation: MediaMutation, key: IdempotencyKey) async throws -> MediaMutationResult {
        let path: String
        let template: String
        var body: Data?
        var expectedID: String?
        switch mutation {
        case let .importURL(value):
            let value = value.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let url = URLComponents(string: value), url.scheme?.lowercased() == "https",
                  url.user == nil, url.password == nil,
                  ["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"].contains(url.host?.lowercased() ?? ""),
                  !value.contains(where: { $0.isWhitespace }) else { throw HubClientError.invalidMediaURL }
            path = "/client/v1/imports/url"
            template = path
            body = try JSONSerialization.data(withJSONObject: ["url": value])
        case let .summary(id, kind):
            guard ["retelling", "standard", "chapter"].contains(kind) else { throw HubClientError.invalidResponse }
            path = try mediaPath(id) + "/summaries/" + kind
            template = "/client/v1/media/{media_id}/summaries/{kind}"
            expectedID = id
        case let .recover(id, action, optionID):
            guard ["retry", "choose_source", "use_local_transcript", "confirm_source_identity"].contains(action) else { throw HubClientError.invalidResponse }
            path = try mediaPath(id) + "/retry"
            template = "/client/v1/media/{media_id}/retry"
            body = try JSONSerialization.data(withJSONObject: ["action": action, "option_id": optionID as Any? ?? NSNull()])
            expectedID = id
        case let .complete(id):
            path = try mediaPath(id) + "/complete"
            template = "/client/v1/media/{media_id}/complete"
            expectedID = id
        case let .uncomplete(id):
            path = try mediaPath(id) + "/uncomplete"
            template = "/client/v1/media/{media_id}/uncomplete"
            expectedID = id
        }
        let response = try await send(method: "POST", path: path, pathTemplate: template, idempotencyKey: key, body: body)
        return try mutationResult(response, expectedID: expectedID)
    }

    func createUpload(filename: String, size: Int, contentType: String?, key: IdempotencyKey) async throws -> UploadSession {
        guard size > 0, !filename.isEmpty else { throw HubClientError.invalidResponse }
        let body = try JSONSerialization.data(withJSONObject: ["filename": filename, "total_size": size, "content_type": contentType as Any? ?? NSNull()])
        let response = try await send(method: "POST", path: "/client/v1/uploads", idempotencyKey: key, body: body)
        return try uploadResult(response, total: size)
    }

    func uploadChunk(id: String, data: Data, offset: Int, total: Int, key: IdempotencyKey) async throws -> UploadSession {
        guard offset >= 0, total > offset, !data.isEmpty, data.count <= total - offset else { throw HubClientError.invalidResponse }
        let response = try await send(method: "PUT", path: uploadPath(id), pathTemplate: "/client/v1/uploads/{upload_id}",
            idempotencyKey: key, body: data, contentType: "application/octet-stream", contentRange: "bytes \(offset)-\(offset + data.count - 1)/\(total)")
        let upload = try uploadResult(response, total: total)
        guard upload.uploadID == id, upload.nextOffset >= offset + data.count else { throw HubClientError.invalidResponse }
        return upload
    }

    func completeUpload(id: String, key: IdempotencyKey) async throws -> MediaMutationResult {
        try mutationResult(await send(method: "POST", path: uploadPath(id) + "/complete", pathTemplate: "/client/v1/uploads/{upload_id}/complete", idempotencyKey: key))
    }

    func cancelUpload(id: String, key: IdempotencyKey) async throws {
        let response = try await send(method: "DELETE", path: uploadPath(id), pathTemplate: "/client/v1/uploads/{upload_id}", idempotencyKey: key)
        try requireStatus(response, expected: 204)
    }

    private func uploadPath(_ id: String) throws -> String {
        try mediaPath(id).replacingOccurrences(of: "/client/v1/media/", with: "/client/v1/uploads/")
    }

    private func uploadResult(_ response: HubResponse, total: Int) throws -> UploadSession {
        try requireStatus(response, expected: 200)
        let fractionalDate = ISO8601DateFormatter()
        fractionalDate.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let value = try? JSONDecoder().decode(UploadEnvelope.self, from: response.data).upload,
              !value.uploadID.isEmpty, value.chunkSize > 0, value.nextOffset >= 0, value.nextOffset <= total,
              (fractionalDate.date(from: value.expiresAt) ?? ISO8601DateFormatter().date(from: value.expiresAt)) != nil else { throw HubClientError.invalidResponse }
        return value
    }

    private func mutationResult(_ response: HubResponse, expectedID: String? = nil) throws -> MediaMutationResult {
        try requireStatus(response, expected: 200)
        guard let value = try? JSONDecoder().decode(MediaMutationResult.self, from: response.data),
              !value.media.item.mediaID.isEmpty, expectedID == nil || value.media.item.mediaID == expectedID,
              value.media.summaries.count == 3,
              Set(value.media.summaries.map(\.kind)) == ["retelling", "standard", "chapter"] else { throw HubClientError.invalidResponse }
        return value
    }

    private func mediaPath(_ id: String) throws -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_~"))
        guard !id.isEmpty, let encoded = id.addingPercentEncoding(withAllowedCharacters: allowed) else {
            throw HubClientError.invalidResponse
        }
        return "/client/v1/media/" + encoded
    }

    private func read<T: Decodable>(path: String, template: String) async throws -> T {
        let response = try await send(method: "GET", path: path, pathTemplate: template)
        try requireStatus(response, expected: 200)
        do { return try JSONDecoder().decode(T.self, from: response.data) }
        catch { throw HubClientError.invalidResponse }
    }

    private func send(
        method: String,
        path: String,
        pathTemplate: String? = nil,
        idempotencyKey: IdempotencyKey? = nil,
        body: Data? = nil,
        contentType: String = "application/json",
        contentRange: String? = nil
    ) async throws -> HubResponse {
        var components = URLComponents(url: endpoint.url, resolvingAgainstBaseURL: false)!
        components.percentEncodedPath = path
        guard let url = components.url else { throw HubClientError.invalidResponse }
        var request = URLRequest(url: url, timeoutInterval: 30)
        request.httpMethod = method
        request.httpBody = body
        if body != nil { request.setValue(contentType, forHTTPHeaderField: "Content-Type") }
        if let contentRange { request.setValue(contentRange, forHTTPHeaderField: "Content-Range") }
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
        if let idempotencyKey {
            request.setValue(idempotencyKey.rawValue, forHTTPHeaderField: "Idempotency-Key")
        }
        let startedAt = DispatchTime.now().uptimeNanoseconds
        do {
            let response = try await transport.send(request)
            await log(HubLogEntry(
                method: method,
                pathTemplate: pathTemplate ?? path,
                statusCode: response.statusCode,
                errorCode: nil,
                durationMilliseconds: elapsedMilliseconds(since: startedAt)
            ))
            return response
        } catch {
            if Task.isCancelled || (error as? URLError)?.code == .cancelled { throw CancellationError() }
            let mapped = mapTransportError(error)
            await log(HubLogEntry(
                method: method,
                pathTemplate: pathTemplate ?? path,
                statusCode: nil,
                errorCode: mapped == .untrustedHTTPS ? "untrusted_https" : "network_unavailable",
                durationMilliseconds: elapsedMilliseconds(since: startedAt)
            ))
            throw mapped
        }
    }

    private func requireStatus(_ response: HubResponse, expected: Int) throws {
        guard response.statusCode == expected else {
            if response.statusCode == 401 { throw HubClientError.unauthenticated }
            if response.statusCode == 403 { throw HubClientError.forbidden }
            let code = (try? JSONDecoder().decode(HubErrorEnvelope.self, from: response.data).code)
                ?? "http_\(response.statusCode)"
            if response.statusCode == 409 { throw HubClientError.conflict(code: code) }
            throw HubClientError.server(status: response.statusCode, code: code)
        }
    }

    private func mapTransportError(_ error: Error) -> HubClientError {
        guard let error = error as? URLError else { return .networkUnavailable }
        switch error.code {
        case .secureConnectionFailed,
             .serverCertificateHasBadDate,
             .serverCertificateHasUnknownRoot,
             .serverCertificateNotYetValid,
             .serverCertificateUntrusted:
            return .untrustedHTTPS
        default:
            return .networkUnavailable
        }
    }

    private func elapsedMilliseconds(since start: UInt64) -> UInt64 {
        (DispatchTime.now().uptimeNanoseconds - start) / 1_000_000
    }
}

enum HubConfigurationReason: Equatable, Sendable {
    case firstRun
    case invalidCredential
    case insufficientScope
    case offline
    case invalidStoredConfiguration
    case credentialCleanupFailed
}

enum HubSessionState: Equatable, Sendable {
    case loading
    case configuration(reason: HubConfigurationReason, hubURL: String)
    case authenticated(Identity)
}

@MainActor
final class HubSession: MediaReading, MediaWriting {
    static let hubURLKey = "sovoice.hub-url"

    private let defaults: UserDefaults
    private let credentialStore: any CredentialStore
    private let transport: any HubTransport
    private let log: HubLogSink

    private var operationInProgress = false
    private var authenticatedClient: HubClient?
    private var readGeneration = UUID()
    private(set) var state: HubSessionState = .configuration(reason: .firstRun, hubURL: "") {
        didSet { onStateChange?(state) }
    }
    var onStateChange: ((HubSessionState) -> Void)?

    init(
        defaults: UserDefaults = .standard,
        credentialStore: any CredentialStore = KeychainCredentialStore(),
        transport: any HubTransport = URLSessionTransport(),
        log: @escaping HubLogSink = { entry in
            systemHubLogger.info("\(entry.description, privacy: .public)")
        }
    ) {
        self.defaults = defaults
        self.credentialStore = credentialStore
        self.transport = transport
        self.log = log
    }

    func restore() async {
        guard !operationInProgress else { return }
        operationInProgress = true
        defer { operationInProgress = false }
        state = .loading
        authenticatedClient = nil
        readGeneration = UUID()
        guard let hubURL = defaults.string(forKey: Self.hubURLKey) else {
            state = .configuration(reason: .firstRun, hubURL: "")
            return
        }
        let credential: String
        do {
            guard let storedCredential = try await credentialStore.load() else {
                state = .configuration(reason: .invalidCredential, hubURL: hubURL)
                return
            }
            credential = storedCredential
        } catch {
            state = .configuration(reason: .invalidStoredConfiguration, hubURL: hubURL)
            return
        }
        let endpoint: HubEndpoint
        do {
            endpoint = try HubEndpoint(hubURL)
        } catch {
            state = .configuration(reason: .invalidStoredConfiguration, hubURL: hubURL)
            return
        }
        do {
            let client = try HubClient(
                endpoint: endpoint,
                credential: credential,
                transport: transport,
                log: log
            )
            let identity = try await client.currentIdentity()
            authenticatedClient = client
            state = .authenticated(identity)
        } catch HubClientError.unauthenticated {
            do {
                try await credentialStore.delete()
                state = .configuration(reason: .invalidCredential, hubURL: endpoint.url.absoluteString)
            } catch {
                state = .configuration(reason: .credentialCleanupFailed, hubURL: endpoint.url.absoluteString)
            }
        } catch HubClientError.forbidden {
            state = .configuration(reason: .insufficientScope, hubURL: endpoint.url.absoluteString)
        } catch HubClientError.networkUnavailable, HubClientError.untrustedHTTPS {
            state = .configuration(reason: .offline, hubURL: endpoint.url.absoluteString)
        } catch {
            state = .configuration(reason: .offline, hubURL: endpoint.url.absoluteString)
        }
    }

    func connect(invitation: DeviceInvitation) async throws {
        guard !operationInProgress else { throw HubClientError.sessionBusy }
        operationInProgress = true
        let credential: String
        do { credential = try await invitation.redeem(using: transport) }
        catch { operationInProgress = false; throw error }
        operationInProgress = false
        try await connect(hubURL: invitation.endpoint.url.absoluteString, credential: credential)
    }

    func connect(hubURL: String, credential: String) async throws {
        guard !operationInProgress else { throw HubClientError.sessionBusy }
        operationInProgress = true
        defer { operationInProgress = false }
        let endpoint = try HubEndpoint(hubURL)
        let client = try HubClient(
            endpoint: endpoint,
            credential: credential,
            transport: transport,
            log: log
        )
        let identity = try await client.currentIdentity()
        try await credentialStore.save(credential.trimmingCharacters(in: .whitespacesAndNewlines))
        defaults.set(endpoint.url.absoluteString, forKey: Self.hubURLKey)
        readGeneration = UUID()
        authenticatedClient = client
        state = .authenticated(identity)
    }

    func mediaList() async throws -> [MediaListItem] {
        try await performAuthenticated { try await $0.mediaList() }
    }

    func mediaDetail(id: String) async throws -> MediaDetail {
        try await performAuthenticated { try await $0.mediaDetail(id: id) }
    }

    func mediaTranscript(id: String) async throws -> MediaTranscript {
        try await performAuthenticated { try await $0.mediaTranscript(id: id) }
    }

    func mutate(_ mutation: MediaMutation, key: IdempotencyKey) async throws -> MediaMutationResult {
        try await performAuthenticated { try await $0.mutate(mutation, key: key) }
    }
    func createUpload(filename: String, size: Int, contentType: String?, key: IdempotencyKey) async throws -> UploadSession {
        try await performAuthenticated { try await $0.createUpload(filename: filename, size: size, contentType: contentType, key: key) }
    }
    func uploadChunk(id: String, data: Data, offset: Int, total: Int, key: IdempotencyKey) async throws -> UploadSession {
        try await performAuthenticated { try await $0.uploadChunk(id: id, data: data, offset: offset, total: total, key: key) }
    }
    func completeUpload(id: String, key: IdempotencyKey) async throws -> MediaMutationResult {
        try await performAuthenticated { try await $0.completeUpload(id: id, key: key) }
    }
    func cancelUpload(id: String, key: IdempotencyKey) async throws {
        try await performAuthenticated { try await $0.cancelUpload(id: id, key: key) }
    }

    private func performAuthenticated<T: Sendable>(
        _ operation: @Sendable (HubClient) async throws -> T
    ) async throws -> T {
        guard !operationInProgress else { throw HubClientError.sessionBusy }
        guard let authenticatedClient else { throw HubClientError.unauthenticated }
        let generation = readGeneration
        do {
            let result = try await operation(authenticatedClient)
            try Task.checkCancellation()
            guard generation == readGeneration else { throw CancellationError() }
            return result
        } catch HubClientError.unauthenticated {
            guard generation == readGeneration else { throw CancellationError() }
            operationInProgress = true
            defer { operationInProgress = false }
            self.authenticatedClient = nil
            readGeneration = UUID()
            let hubURL = defaults.string(forKey: Self.hubURLKey) ?? ""
            // Stop all protected reads before awaiting Keychain cleanup.
            state = .configuration(reason: .invalidCredential, hubURL: hubURL)
            do { try await credentialStore.delete() }
            catch { state = .configuration(reason: .credentialCleanupFailed, hubURL: hubURL) }
            throw HubClientError.unauthenticated
        }
    }

    func signOut(idempotencyKey: IdempotencyKey) async throws {
        guard !operationInProgress else { throw HubClientError.sessionBusy }
        operationInProgress = true
        readGeneration = UUID()
        defer { operationInProgress = false }
        guard
            let hubURL = defaults.string(forKey: Self.hubURLKey),
            let credential = try await credentialStore.load()
        else {
            throw HubClientError.invalidCredential
        }
        let endpoint = try HubEndpoint(hubURL)
        let client = try HubClient(
            endpoint: endpoint,
            credential: credential,
            transport: transport,
            log: log
        )
        do {
            try await client.revokeCurrentIdentity(idempotencyKey: idempotencyKey)
        } catch HubClientError.unauthenticated {
            authenticatedClient = nil
            readGeneration = UUID()
            do {
                try await credentialStore.delete()
            } catch {
                throw HubClientError.credentialCleanupFailed
            }
            state = .configuration(reason: .invalidCredential, hubURL: endpoint.url.absoluteString)
            return
        }
        _ = try await clearLocalState()
    }

    @discardableResult
    func clearLocallyAfterUnconfirmedRevocation() async throws -> URL? {
        guard !operationInProgress else { throw HubClientError.sessionBusy }
        operationInProgress = true
        defer { operationInProgress = false }
        return try await clearLocalState()
    }

    private func clearLocalState() async throws -> URL? {
        let hubURL = defaults.string(forKey: Self.hubURLKey)
            .flatMap { try? HubEndpoint($0).url }
        do {
            try await credentialStore.delete()
        } catch {
            throw HubClientError.credentialCleanupFailed
        }
        defaults.removeObject(forKey: Self.hubURLKey)
        authenticatedClient = nil
        readGeneration = UUID()
        state = .configuration(reason: .firstRun, hubURL: "")
        return hubURL
    }
}
