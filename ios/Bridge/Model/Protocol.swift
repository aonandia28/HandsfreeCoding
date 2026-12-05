import Foundation

/// A message from the bridge daemon (update, relay reply, error or info).
struct BridgeMessage: Decodable, Equatable {
    var id: Int
    var kind: String
    var text: String
    var session: String
    var sessionId: String
    var listen: Bool
    var ts: Double
    var replay: Bool

    enum CodingKeys: String, CodingKey {
        case id, kind, text, session, listen, ts, replay
        case sessionId = "session_id"
    }

    init(id: Int, kind: String, text: String, session: String = "", sessionId: String = "",
         listen: Bool = false, ts: Double = Date().timeIntervalSince1970, replay: Bool = false) {
        self.id = id
        self.kind = kind
        self.text = text
        self.session = session
        self.sessionId = sessionId
        self.listen = listen
        self.ts = ts
        self.replay = replay
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decodeIfPresent(Int.self, forKey: .id) ?? 0
        kind = try c.decodeIfPresent(String.self, forKey: .kind) ?? "info"
        text = try c.decodeIfPresent(String.self, forKey: .text) ?? ""
        session = try c.decodeIfPresent(String.self, forKey: .session) ?? ""
        sessionId = try c.decodeIfPresent(String.self, forKey: .sessionId) ?? ""
        listen = try c.decodeIfPresent(Bool.self, forKey: .listen) ?? false
        ts = try c.decodeIfPresent(Double.self, forKey: .ts) ?? Date().timeIntervalSince1970
        replay = try c.decodeIfPresent(Bool.self, forKey: .replay) ?? false
    }

    var date: Date { Date(timeIntervalSince1970: ts) }
}

struct SessionInfo: Decodable, Identifiable, Equatable {
    var id: String
    var label: String
    var status: String
    var location: String
    var project: String
    var updatedAt: Double
    var summary: String

    enum CodingKeys: String, CodingKey {
        case id, label, status, project, summary
        case location = "where"
        case updatedAt = "updated_at"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        label = try c.decodeIfPresent(String.self, forKey: .label) ?? id
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "idle"
        location = try c.decodeIfPresent(String.self, forKey: .location) ?? ""
        project = try c.decodeIfPresent(String.self, forKey: .project) ?? ""
        updatedAt = try c.decodeIfPresent(Double.self, forKey: .updatedAt) ?? 0
        summary = try c.decodeIfPresent(String.self, forKey: .summary) ?? ""
    }
}

struct BridgeState: Decodable, Equatable {
    var away: Bool
    var focus: String
    var sessions: [SessionInfo]

    init(from decoder: Decoder) throws {
        enum K: String, CodingKey { case away, focus, sessions }
        let c = try decoder.container(keyedBy: K.self)
        away = try c.decodeIfPresent(Bool.self, forKey: .away) ?? false
        focus = try c.decodeIfPresent(String.self, forKey: .focus) ?? ""
        sessions = try c.decodeIfPresent([SessionInfo].self, forKey: .sessions) ?? []
    }
}

enum Incoming {
    case message(BridgeMessage)
    case state(BridgeState)
    case hello(Int)
    case pong
    case unknown
}

func decodeIncoming(_ data: Data) -> Incoming {
    struct Envelope: Decodable {
        let type: String
        let proto: Int?
        enum CodingKeys: String, CodingKey {
            case type
            case proto = "protocol"
        }
    }
    let decoder = JSONDecoder()
    guard let env = try? decoder.decode(Envelope.self, from: data) else { return .unknown }
    switch env.type {
    case "message":
        if let m = try? decoder.decode(BridgeMessage.self, from: data) { return .message(m) }
    case "state":
        if let s = try? decoder.decode(BridgeState.self, from: data) { return .state(s) }
    case "hello":
        return .hello(env.proto ?? 0)
    case "pong":
        return .pong
    default:
        break
    }
    return .unknown
}

/// One row in the conversation feed.
struct FeedItem: Identifiable, Equatable {
    enum Role: Equatable { case update, reply, error, info, you }

    let id = UUID()
    let serverId: Int?
    let role: Role
    let text: String
    let session: String
    let date: Date

    static func from(_ m: BridgeMessage) -> FeedItem {
        let role: Role
        switch m.kind {
        case "update": role = .update
        case "reply": role = .reply
        case "error": role = .error
        default: role = .info
        }
        return FeedItem(serverId: m.id, role: role, text: m.text, session: m.session, date: m.date)
    }
}
