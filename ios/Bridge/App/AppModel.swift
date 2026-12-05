import Combine
import Foundation
import UIKit

/// Glue between the connection, the voice engine and the UI.
///
/// Loop: update arrives -> spoken -> mic opens -> your words go to the relay ->
/// relay's answer is spoken -> (mic opens again if it asked you something).
final class AppModel: ObservableObject {
    // var (not let) so SwiftUI can build bindings like $model.settings.speechRate
    var settings = SettingsStore()
    let client = BridgeClient()
    let voice = VoiceEngine()
    let notifier = Notifier()

    @Published var feed: [FeedItem] = []
    @Published var serverAway = false
    @Published var sessions: [SessionInfo] = []
    @Published var focus = ""
    @Published var waitingForReply = false

    private var queue: [BridgeMessage] = []
    private var speakingMessage = false
    private var lastSpokenText = ""
    private var pendingAway: Bool?
    private var lastLocalToggle = Date.distantPast
    private var stopWhenIdle = false
    private var replyTimeout: DispatchWorkItem?
    // Outage announcements: say it once if the PC stays unreachable for a while.
    private var outageWork: DispatchWorkItem?
    private var announcedOutage = false
    private var lastDropReason = ""
    static let outageGrace: TimeInterval = 20
    private var bag = Set<AnyCancellable>()

    var awayActive: Bool { voice.isRunning }

    init() {
        for publisher in [settings.objectWillChange, client.objectWillChange, voice.objectWillChange] {
            publisher.sink { [weak self] _ in self?.objectWillChange.send() }.store(in: &bag)
        }
        client.onIncoming = { [weak self] incoming in self?.handle(incoming) }
        client.lastSeenId = { [weak self] in self?.settings.lastSeenId ?? 0 }
        client.onConnected = { [weak self] in self?.connected() }
        client.$status
            .receive(on: DispatchQueue.main)
            .sink { [weak self] status in self?.connectionChanged(status) }
            .store(in: &bag)
        voice.onPushToTalk = { [weak self] in self?.pushToTalk() }
        voice.onWake = { [weak self] words in self?.heard(words) }
        voice.onProblem = { [weak self] message in self?.problem(message, speak: true) }
        notifier.onReply = { [weak self] text in self?.send(text) }
        if settings.isPaired { connect() }
    }

    // MARK: - Connection

    func connect() {
        client.configure(serverURL: settings.serverURL, token: settings.token)
        client.connect()
    }

    private func connected() {
        if let away = pendingAway {
            client.send(["type": "away", "on": away])
            pendingAway = nil
        }
    }

    /// Never leave you in silence: if the PC is unreachable for a while during away
    /// mode, say so once, and say when it's back.
    private func connectionChanged(_ status: BridgeClient.Status) {
        switch status {
        case .connected:
            outageWork?.cancel()
            outageWork = nil
            if announcedOutage {
                announcedOutage = false
                say("Reconnected to the PC.")
            }
        case .disconnected(let why):
            lastDropReason = why
            guard outageWork == nil, !announcedOutage, why != "Disconnected" else { return }
            let work = DispatchWorkItem { [weak self] in
                guard let self = self else { return }
                self.outageWork = nil
                guard self.client.status != .connected, self.voice.isRunning else { return }
                self.announcedOutage = true
                self.problem("Lost the PC. \(self.lastDropReason)", speak: true)
            }
            outageWork = work
            DispatchQueue.main.asyncAfter(deadline: .now() + AppModel.outageGrace, execute: work)
        case .connecting:
            break  // reconnect attempts flip between connecting and disconnected; keep the timer
        case .notPaired:
            outageWork?.cancel()
            outageWork = nil
            announcedOutage = false
        }
    }

    func becameActive() {
        client.ensureConnected()
        if serverAway && !voice.isRunning && settings.isPaired {
            startAwayLocally()
        }
    }

    func refreshState() {
        client.send(["type": "state"])
    }

    // MARK: - Pairing

    func handleURL(_ url: URL) {
        if let error = settings.applyPairingLink(url) {
            problem(error, speak: false)
            return
        }
        repair()
    }

    /// Manual pairing from the settings screen. Returns an error message or nil.
    func pair(server: String, token: String) -> String? {
        let server = server.trimmingCharacters(in: .whitespacesAndNewlines)
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard BridgeClient.webSocketURL(from: server) != nil else {
            return "Server should look like https://your-pc.your-tailnet.ts.net"
        }
        guard !token.isEmpty else { return "Paste the token from `ccvb pair`." }
        settings.serverURL = server
        settings.token = token
        settings.lastSeenId = 0
        settings.lastSpokenId = 0
        repair()
        return nil
    }

    private func repair() {
        feed.removeAll()
        client.disconnect()
        connect()
        append(.info, "Paired with \(settings.serverURL).")
    }

    func unpair() {
        stopAwayLocally()
        client.disconnect()
        settings.unpair()
        feed.removeAll()
        sessions = []
    }

    // MARK: - Away mode

    func setAway(_ on: Bool) {
        lastLocalToggle = Date()
        if on {
            VoiceEngine.requestPermissions { [weak self] problem in
                guard let self = self else { return }
                if let problem = problem {
                    self.problem(problem, speak: false)
                    return
                }
                if self.settings.notificationsEnabled { self.notifier.requestAuthorization() }
                self.startAwayLocally()
                self.sendAway(true)
            }
        } else {
            stopAwayLocally()
            sendAway(false)
        }
    }

    private func sendAway(_ on: Bool) {
        if !client.send(["type": "away", "on": on]) { pendingAway = on }
    }

    private func startAwayLocally() {
        guard !voice.isRunning else { return }
        voice.voiceIdentifier = settings.voiceIdentifier
        voice.rate = Float(settings.speechRate)
        do {
            try voice.start(mixWithOthers: settings.mixWithOthers,
                            wakePhrase: settings.wakePhraseEnabled ? settings.wakePhrase : nil,
                            contextual: contextualStrings())
            // Don't read out old history when you switch on.
            settings.lastSpokenId = max(settings.lastSpokenId, settings.lastSeenId)
            stopWhenIdle = false
        } catch {
            problem("Couldn't start audio: \(error.localizedDescription)", speak: false)
        }
    }

    private func stopAwayLocally() {
        queue.removeAll()
        speakingMessage = false
        stopWhenIdle = false
        if voice.isRunning { voice.stop() }
    }

    /// Restart audio so changed voice settings take effect.
    func applyVoiceSettings() {
        guard voice.isRunning else { return }
        voice.stop()
        startAwayLocally()
    }

    // MARK: - Incoming

    private func handle(_ incoming: Incoming) {
        switch incoming {
        case .message(let m): receive(m)
        case .state(let s): apply(s)
        case .hello, .pong, .unknown: break
        }
    }

    private func receive(_ m: BridgeMessage) {
        if m.id > 0 {
            if feed.contains(where: { $0.serverId == m.id }) { return }
            settings.lastSeenId = max(settings.lastSeenId, m.id)
        }
        feed.append(FeedItem.from(m))
        if feed.count > 300 { feed.removeFirst(feed.count - 300) }
        if m.kind != "update" {
            waitingForReply = false
            replyTimeout?.cancel()
        }
        let fresh = !m.replay || Date().timeIntervalSince(m.date) < 15 * 60
        if voice.isRunning && m.id > settings.lastSpokenId && fresh {
            queue.append(m)
            pump()
        }
        if !m.replay && m.kind != "info" && settings.notificationsEnabled &&
            UIApplication.shared.applicationState != .active {
            notifier.post(title: m.session.isEmpty ? "Bridge" : m.session, body: m.text)
        }
    }

    private func apply(_ s: BridgeState) {
        serverAway = s.away
        sessions = s.sessions
        focus = s.focus
        voice.updateContextualStrings(contextualStrings())
        guard Date().timeIntervalSince(lastLocalToggle) > 3, pendingAway == nil else { return }
        if s.away && !voice.isRunning && UIApplication.shared.applicationState == .active {
            startAwayLocally()
        } else if !s.away && voice.isRunning {
            // Turned off elsewhere (CLI, or you typed at the desk): finish talking, then stop.
            stopWhenIdle = true
            pump()
        }
    }

    // MARK: - Speaking and listening

    private func pump() {
        guard voice.isRunning, !speakingMessage, voice.state != .listening else { return }
        guard !queue.isEmpty else {
            if stopWhenIdle { stopAwayLocally() }
            return
        }
        let m = queue.removeFirst()
        speakingMessage = true
        if m.id > 0 { settings.lastSpokenId = max(settings.lastSpokenId, m.id) }
        let text = spokenText(m)
        lastSpokenText = text
        voice.voiceIdentifier = settings.voiceIdentifier
        voice.rate = Float(settings.speechRate)
        if m.kind == "error" { voice.play(.error) }
        voice.speak(text) { [weak self] in
            guard let self = self else { return }
            self.speakingMessage = false
            if m.listen && self.queue.isEmpty && self.voice.isRunning && !self.stopWhenIdle {
                self.listen()
            } else {
                self.pump()
            }
        }
    }

    private func spokenText(_ m: BridgeMessage) -> String {
        var text = m.text
        if m.kind == "update", !m.session.isEmpty, !text.lowercased().hasPrefix(m.session.lowercased()) {
            text = "\(m.session): \(text)"
        }
        if m.kind == "error" { text = "Problem. \(text)" }
        return text
    }

    private func listen() {
        voice.listen(window: settings.listenWindow, endSilence: settings.endSilence) { [weak self] words in
            self?.heard(words)
        }
    }

    /// AirPods squeeze or the mic button: interrupt, start, or finish talking.
    func pushToTalk() {
        guard voice.isRunning else {
            problem("Turn on away mode to talk.", speak: false)
            return
        }
        switch voice.state {
        case .speaking:
            voice.stopSpeaking()
            speakingMessage = false
            listen()
        case .listening:
            voice.finishListeningNow()
        default:
            listen()
        }
    }

    private func heard(_ words: String?) {
        defer { pump() }
        guard let words = words?.trimmingCharacters(in: .whitespacesAndNewlines), !words.isEmpty else { return }
        let command = words.lowercased()
            .trimmingCharacters(in: CharacterSet.punctuationCharacters.union(.whitespaces))
        switch command {
        case "repeat", "repeat that", "say that again", "say again", "come again", "what":
            if !lastSpokenText.isEmpty {
                queue.insert(BridgeMessage(id: 0, kind: "info", text: lastSpokenText, listen: true), at: 0)
            }
        case "cancel", "never mind", "nevermind", "forget it", "nothing", "no thanks", "that's all", "thats all":
            append(.you, words)
            voice.play(.cancel)
        default:
            send(words)
        }
    }

    // MARK: - Outgoing

    func send(_ text: String) {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        append(.you, text)
        let sent = client.send(["type": "say", "text": text], queueIfOffline: true)
        if !sent {
            problem("Not connected. I'll send it when the PC is back.", speak: true)
        }
        waitingForReply = true
        replyTimeout?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self = self, self.waitingForReply else { return }
            self.waitingForReply = false
            self.problem("No answer from the bridge in 45 seconds.", speak: true)
        }
        replyTimeout = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 45, execute: work)
    }

    // MARK: - Helpers

    private func append(_ role: FeedItem.Role, _ text: String) {
        feed.append(FeedItem(serverId: nil, role: role, text: text, session: "", date: Date()))
    }

    /// Speak a short local status line (no mic afterwards).
    private func say(_ text: String) {
        append(.info, text)
        guard voice.isRunning else { return }
        queue.append(BridgeMessage(id: 0, kind: "info", text: text))
        pump()
    }

    private func problem(_ message: String, speak: Bool) {
        append(.error, message)
        if speak && voice.isRunning {
            queue.append(BridgeMessage(id: 0, kind: "error", text: message))
            pump()
        }
    }

    private func contextualStrings() -> [String] {
        var words = ["Claude", "Claude Code", "away mode", "tmux", "commit", "pull request", "tests", "direct"]
        for s in sessions {
            words.append(s.label)
            if !s.project.isEmpty { words.append(s.project) }
        }
        return Array(Set(words)).sorted()
    }
}
