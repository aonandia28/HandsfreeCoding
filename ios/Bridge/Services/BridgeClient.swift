import Foundation
import Network

/// WebSocket connection to the ccvb daemon over Tailscale.
/// Reconnects on its own with backoff, and immediately when the network comes back.
final class BridgeClient: NSObject, ObservableObject, URLSessionWebSocketDelegate {
    enum Status: Equatable {
        case notPaired
        case connecting
        case connected
        case disconnected(String)

        var label: String {
            switch self {
            case .notPaired: return "Not paired"
            case .connecting: return "Connecting…"
            case .connected: return "Connected"
            case .disconnected(let why): return why
            }
        }
    }

    @Published private(set) var status: Status = .notPaired

    var onIncoming: ((Incoming) -> Void)?
    var onConnected: (() -> Void)?
    var lastSeenId: () -> Int = { 0 }

    private var urlSession: URLSession!
    private var task: URLSessionWebSocketTask?
    private var wsURL: URL?
    private var token = ""
    private var wantConnection = false
    private var backoff: TimeInterval = 1
    private var reconnectWork: DispatchWorkItem?
    private var pingTimer: Timer?
    private let pathMonitor = NWPathMonitor()
    private var pending: [(dict: [String: Any], at: Date)] = []

    override init() {
        super.init()
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 20
        cfg.waitsForConnectivity = false
        urlSession = URLSession(configuration: cfg, delegate: self, delegateQueue: OperationQueue.main)
        pathMonitor.pathUpdateHandler = { [weak self] path in
            DispatchQueue.main.async {
                guard let self = self, self.wantConnection else { return }
                if path.status == .satisfied && self.status != .connected {
                    self.reconnect(after: 0.3)
                }
            }
        }
        pathMonitor.start(queue: DispatchQueue(label: "ccvb.path"))
    }

    /// Accepts "https://pc.tailnet.ts.net" (or http:// for testing) and derives the ws URL.
    func configure(serverURL: String, token: String) {
        self.token = token
        wsURL = BridgeClient.webSocketURL(from: serverURL)
        if wsURL == nil || token.isEmpty { status = .notPaired }
    }

    static func webSocketURL(from server: String) -> URL? {
        guard var comps = URLComponents(string: server.trimmingCharacters(in: .whitespacesAndNewlines)),
              let scheme = comps.scheme?.lowercased(), comps.host != nil else { return nil }
        switch scheme {
        case "https", "wss": comps.scheme = "wss"
        case "http", "ws": comps.scheme = "ws"
        default: return nil
        }
        var path = comps.path
        while path.hasSuffix("/") { path.removeLast() }
        comps.path = path + "/v1/ws"
        comps.query = nil
        return comps.url
    }

    func connect() {
        wantConnection = true
        open()
    }

    func disconnect() {
        wantConnection = false
        reconnectWork?.cancel()
        stopPing()
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        status = wsURL == nil ? .notPaired : .disconnected("Disconnected")
    }

    /// Reconnect now if we're not connected (e.g. app came to the foreground).
    func ensureConnected() {
        guard wantConnection else { return }
        if status != .connected && status != .connecting { reconnect(after: 0) }
    }

    /// Send a message. Text you said is queued for up to two minutes if the connection is down.
    @discardableResult
    func send(_ dict: [String: Any], queueIfOffline: Bool = false) -> Bool {
        guard status == .connected, let task = task,
              let data = try? JSONSerialization.data(withJSONObject: dict),
              let text = String(data: data, encoding: .utf8) else {
            if queueIfOffline {
                pending.append((dict, Date()))
                if pending.count > 5 { pending.removeFirst() }
            }
            return false
        }
        task.send(.string(text)) { [weak self] error in
            guard let error = error else { return }
            DispatchQueue.main.async {
                if queueIfOffline { self?.pending.append((dict, Date())) }
                self?.dropped(error.localizedDescription)
            }
        }
        return true
    }

    // MARK: - Connection lifecycle

    private func open() {
        reconnectWork?.cancel()
        guard let url = wsURL, !token.isEmpty else {
            status = .notPaired
            return
        }
        task?.cancel(with: .goingAway, reason: nil)
        var req = URLRequest(url: url)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.timeoutInterval = 15
        let t = urlSession.webSocketTask(with: req)
        t.maximumMessageSize = 1 << 20
        task = t
        status = .connecting
        t.resume()
        receive(on: t)
    }

    private func receive(on t: URLSessionWebSocketTask) {
        t.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self = self, t === self.task else { return }
                switch result {
                case .failure(let error):
                    self.dropped(self.describe(error, task: t))
                case .success(let message):
                    switch message {
                    case .string(let s): self.onIncoming?(decodeIncoming(Data(s.utf8)))
                    case .data(let d): self.onIncoming?(decodeIncoming(d))
                    @unknown default: break
                    }
                    self.receive(on: t)
                }
            }
        }
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didOpenWithProtocol proto: String?) {
        guard webSocketTask === task else { return }
        status = .connected
        backoff = 1
        send(["type": "hello", "since": lastSeenId()])
        let fresh = pending.filter { Date().timeIntervalSince($0.at) < 120 }
        pending.removeAll()
        for item in fresh { send(item.dict, queueIfOffline: true) }
        startPing()
        onConnected?()
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        guard webSocketTask === task else { return }
        dropped("Connection closed")
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let t = task as? URLSessionWebSocketTask, t === self.task else { return }
        dropped(describe(error, task: t))
    }

    private func describe(_ error: Error?, task t: URLSessionTask) -> String {
        if let http = t.response as? HTTPURLResponse {
            if http.statusCode == 401 { return "Token rejected. Run `ccvb pair` and scan again." }
            if http.statusCode == 404 { return "Server answered but isn't the bridge (404)." }
            if http.statusCode >= 500 { return "Bridge error \(http.statusCode)." }
        }
        guard let error = error as NSError? else { return "Connection lost" }
        if error.domain == NSURLErrorDomain {
            switch error.code {
            case NSURLErrorCannotFindHost, NSURLErrorDNSLookupFailed:
                return "Can't find your PC. Is Tailscale on?"
            case NSURLErrorCannotConnectToHost:
                return "PC refused. Is ccvb running and `tailscale serve` set?"
            case NSURLErrorTimedOut:
                return "PC didn't answer. Is it awake and on Tailscale?"
            case NSURLErrorNotConnectedToInternet, NSURLErrorNetworkConnectionLost:
                return "No network"
            case NSURLErrorSecureConnectionFailed, NSURLErrorServerCertificateUntrusted,
                 NSURLErrorServerCertificateHasBadDate:
                return "TLS failed. Enable HTTPS certificates in Tailscale."
            default:
                break
            }
        }
        return error.localizedDescription
    }

    private func dropped(_ why: String) {
        stopPing()
        task?.cancel(with: .goingAway, reason: nil)
        task = nil
        guard wantConnection else { return }
        status = .disconnected(why)
        let rejected = why.hasPrefix("Token rejected")
        reconnect(after: rejected ? 60 : backoff)
        backoff = min(backoff * 2, 30)
    }

    private func reconnect(after delay: TimeInterval) {
        reconnectWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self = self, self.wantConnection else { return }
            self.open()
        }
        reconnectWork = work
        let jitter = delay > 0 ? Double.random(in: 0...0.3) : 0
        DispatchQueue.main.asyncAfter(deadline: .now() + delay + jitter, execute: work)
    }

    private func startPing() {
        stopPing()
        pingTimer = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
            guard let self = self, let t = self.task else { return }
            t.sendPing { error in
                guard let error = error else { return }
                DispatchQueue.main.async {
                    guard t === self.task else { return }
                    self.dropped("Ping failed: \(error.localizedDescription)")
                }
            }
        }
    }

    private func stopPing() {
        pingTimer?.invalidate()
        pingTimer = nil
    }
}
