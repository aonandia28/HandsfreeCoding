import Foundation
import Security

/// Tiny Keychain wrapper for the pairing token.
enum Keychain {
    private static let service = "dev.ccvb.bridge"

    static func get(_ account: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var out: AnyObject?
        guard SecItemCopyMatching(query as CFDictionary, &out) == errSecSuccess,
              let data = out as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func set(_ value: String, for account: String) {
        let base: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(base as CFDictionary)
        guard !value.isEmpty else { return }
        var add = base
        add[kSecValueData as String] = Data(value.utf8)
        // Readable in the background once the phone has been unlocked after boot.
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(add as CFDictionary, nil)
    }
}

final class SettingsStore: ObservableObject {
    private let defaults = UserDefaults.standard

    @Published var serverURL: String { didSet { defaults.set(serverURL, forKey: "serverURL") } }
    @Published var token: String { didSet { Keychain.set(token, for: "token") } }
    @Published var voiceIdentifier: String { didSet { defaults.set(voiceIdentifier, forKey: "voiceIdentifier") } }
    /// AVSpeechUtterance rate, 0.0 to 1.0 (0.5 is normal).
    @Published var speechRate: Double { didSet { defaults.set(speechRate, forKey: "speechRate") } }
    /// Seconds to wait for you to start talking after an update.
    @Published var listenWindow: Double { didSet { defaults.set(listenWindow, forKey: "listenWindow") } }
    /// Seconds of silence that end your reply.
    @Published var endSilence: Double { didSet { defaults.set(endSilence, forKey: "endSilence") } }
    /// Let music and podcasts keep playing. Off: other audio pauses, AirPods squeeze-to-talk works.
    @Published var mixWithOthers: Bool { didSet { defaults.set(mixWithOthers, forKey: "mixWithOthers") } }
    @Published var wakePhraseEnabled: Bool { didSet { defaults.set(wakePhraseEnabled, forKey: "wakePhraseEnabled") } }
    @Published var wakePhrase: String { didSet { defaults.set(wakePhrase, forKey: "wakePhrase") } }
    @Published var notificationsEnabled: Bool { didSet { defaults.set(notificationsEnabled, forKey: "notificationsEnabled") } }

    var lastSeenId: Int {
        get { defaults.integer(forKey: "lastSeenId") }
        set { defaults.set(newValue, forKey: "lastSeenId") }
    }

    var lastSpokenId: Int {
        get { defaults.integer(forKey: "lastSpokenId") }
        set { defaults.set(newValue, forKey: "lastSpokenId") }
    }

    var isPaired: Bool { !serverURL.isEmpty && !token.isEmpty }

    init() {
        // Use a local: `self` can't be touched until every stored property is set.
        let d = UserDefaults.standard
        d.register(defaults: [
            "speechRate": 0.52,
            "listenWindow": 8.0,
            "endSilence": 1.5,
            "mixWithOthers": true,
            "wakePhraseEnabled": false,
            "wakePhrase": "hey bridge",
            "notificationsEnabled": true,
        ])
        serverURL = d.string(forKey: "serverURL") ?? ""
        token = Keychain.get("token") ?? ""
        voiceIdentifier = d.string(forKey: "voiceIdentifier") ?? ""
        speechRate = d.double(forKey: "speechRate")
        listenWindow = d.double(forKey: "listenWindow")
        endSilence = d.double(forKey: "endSilence")
        mixWithOthers = d.bool(forKey: "mixWithOthers")
        wakePhraseEnabled = d.bool(forKey: "wakePhraseEnabled")
        wakePhrase = d.string(forKey: "wakePhrase") ?? "hey bridge"
        notificationsEnabled = d.bool(forKey: "notificationsEnabled")
    }

    /// Apply a `ccvb://pair?url=...&token=...` link. Returns an error message or nil.
    func applyPairingLink(_ url: URL) -> String? {
        guard url.scheme == "ccvb", url.host == "pair",
              let comps = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return "That isn't a Bridge pairing link."
        }
        let items = comps.queryItems ?? []
        guard let server = items.first(where: { $0.name == "url" })?.value, !server.isEmpty,
              let tok = items.first(where: { $0.name == "token" })?.value, !tok.isEmpty else {
            return "Pairing link is missing the server or token."
        }
        guard let parsed = URL(string: server), let scheme = parsed.scheme,
              ["https", "http"].contains(scheme), parsed.host != nil else {
            return "Pairing link has a bad server address."
        }
        serverURL = server
        token = tok
        lastSeenId = 0
        lastSpokenId = 0
        return nil
    }

    func unpair() {
        token = ""
        serverURL = ""
        lastSeenId = 0
        lastSpokenId = 0
    }
}
