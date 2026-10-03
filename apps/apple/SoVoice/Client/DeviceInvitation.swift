import Foundation

struct DeviceInvitation: Sendable {
    let endpoint: HubEndpoint
    let token: String

    init(_ value: String) throws {
        guard let parts = URLComponents(string: value.trimmingCharacters(in: .whitespacesAndNewlines)),
              parts.scheme == "io.github.soso-li.sovoice", parts.host == "connect",
              parts.path.isEmpty, parts.user == nil, parts.password == nil, parts.port == nil,
              let items = parts.queryItems, items.count == 1, items[0].name == "hub",
              let hub = items[0].value, let token = parts.fragment,
              token.count == 56, token.hasPrefix("sovoice_pair_"),
              token.utf8.allSatisfy({ (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 95 })
        else { throw HubClientError.invalidInvitation }
        endpoint = try HubEndpoint(hub)
        self.token = token
    }

    func redeem(using transport: any HubTransport) async throws -> String {
        var url = URLComponents(url: endpoint.url, resolvingAgainstBaseURL: false)!
        url.path = "/client/v1/pair"
        var request = URLRequest(url: url.url!, timeoutInterval: 30)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["invitation": token])
        let response: HubResponse
        do { response = try await transport.send(request) }
        catch is CancellationError { throw CancellationError() }
        catch { throw HubClientError.networkUnavailable }
        if response.statusCode == 410 { throw HubClientError.invitationUnavailable }
        guard response.statusCode == 201 else {
            throw HubClientError.server(status: response.statusCode, code: "pairing_failed")
        }
        struct Result: Decodable { let credential: String }
        guard let credential = try? JSONDecoder().decode(Result.self, from: response.data).credential,
              credential.hasPrefix("sovoice_client_"), credential.count <= 200
        else { throw HubClientError.invalidResponse }
        return credential
    }
}
