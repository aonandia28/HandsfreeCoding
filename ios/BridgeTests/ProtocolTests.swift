import XCTest
@testable import Bridge

/// JSON below is copied from what the Python daemon actually emits
/// (Outbound.to_dict() and Bridge.state_dict()).
final class ProtocolTests: XCTestCase {
    func testDecodesDaemonMessage() throws {
        let json = #"{"kind": "update", "text": "api: Added rate limiting. Tests pass. Should signup get it too?", "session": "api", "session_id": "0b1c2d3e-aaaa", "listen": true, "id": 42, "ts": 1796460000.5, "type": "message", "replay": true}"#
        guard case .message(let m) = decodeIncoming(Data(json.utf8)) else { return XCTFail("not a message") }
        XCTAssertEqual(m.id, 42)
        XCTAssertEqual(m.kind, "update")
        XCTAssertEqual(m.session, "api")
        XCTAssertEqual(m.sessionId, "0b1c2d3e-aaaa")
        XCTAssertTrue(m.listen)
        XCTAssertTrue(m.replay)
        XCTAssertEqual(FeedItem.from(m).role, .update)
    }

    func testDecodesLiveMessageWithoutReplayField() throws {
        let json = #"{"type": "message", "kind": "error", "text": "api: claude failed: x", "listen": false, "id": 3, "ts": 1.0, "session": "", "session_id": ""}"#
        guard case .message(let m) = decodeIncoming(Data(json.utf8)) else { return XCTFail("not a message") }
        XCTAssertFalse(m.replay)
        XCTAssertEqual(FeedItem.from(m).role, .error)
    }

    func testDecodesPartialServerErrorMessage() throws {
        // The server's "bad message from app" reply has no id or ts.
        let json = #"{"type": "message", "kind": "error", "text": "bad message from app", "listen": false}"#
        guard case .message(let m) = decodeIncoming(Data(json.utf8)) else { return XCTFail("not a message") }
        XCTAssertEqual(m.id, 0)
        XCTAssertEqual(m.text, "bad message from app")
    }

    func testDecodesState() throws {
        let json = #"{"type": "state", "away": true, "focus": "api", "sessions": [{"id": "0b1c2d3e-aaaa", "label": "api", "status": "idle", "where": "not open anywhere", "project": "api", "updated_at": 1796459738.3480968, "summary": "api: Added rate limiting."}]}"#
        guard case .state(let s) = decodeIncoming(Data(json.utf8)) else { return XCTFail("not state") }
        XCTAssertTrue(s.away)
        XCTAssertEqual(s.focus, "api")
        XCTAssertEqual(s.sessions.first?.location, "not open anywhere")
        XCTAssertEqual(s.sessions.first?.label, "api")
    }

    func testOtherTypes() {
        if case .hello(let v) = decodeIncoming(Data(#"{"type":"hello","protocol":1}"#.utf8)) {
            XCTAssertEqual(v, 1)
        } else { XCTFail("hello") }
        if case .pong = decodeIncoming(Data(#"{"type":"pong"}"#.utf8)) {} else { XCTFail("pong") }
        if case .unknown = decodeIncoming(Data("garbage".utf8)) {} else { XCTFail("garbage") }
        if case .unknown = decodeIncoming(Data(#"{"type":"future_thing"}"#.utf8)) {} else { XCTFail("future") }
    }

    func testWebSocketURL() {
        XCTAssertEqual(BridgeClient.webSocketURL(from: "https://pc.tail1234.ts.net")?.absoluteString,
                       "wss://pc.tail1234.ts.net/v1/ws")
        XCTAssertEqual(BridgeClient.webSocketURL(from: " https://pc.tail1234.ts.net/ ")?.absoluteString,
                       "wss://pc.tail1234.ts.net/v1/ws")
        XCTAssertEqual(BridgeClient.webSocketURL(from: "http://localhost:8765")?.absoluteString,
                       "ws://localhost:8765/v1/ws")
        XCTAssertNil(BridgeClient.webSocketURL(from: "pc.tail1234.ts.net"))
        XCTAssertNil(BridgeClient.webSocketURL(from: "ftp://pc"))
    }

    func testPairingLink() {
        let store = SettingsStore()
        let saved = (store.serverURL, store.token)
        defer { store.serverURL = saved.0; store.token = saved.1 }
        let link = URL(string: "ccvb://pair?url=https%3A%2F%2Fpc.tail1234.ts.net&token=abc123")!
        XCTAssertNil(store.applyPairingLink(link))
        XCTAssertEqual(store.serverURL, "https://pc.tail1234.ts.net")
        XCTAssertEqual(store.token, "abc123")
        // Unsigned Simulator builds (CI) have no keychain access; signed builds do.
        if Keychain.get("token") != nil { XCTAssertEqual(Keychain.get("token"), "abc123") }
        XCTAssertNotNil(store.applyPairingLink(URL(string: "ccvb://pair?url=https%3A%2F%2Fpc")!))
        XCTAssertNotNil(store.applyPairingLink(URL(string: "https://evil.example/pair?token=x")!))
        XCTAssertNotNil(store.applyPairingLink(URL(string: "ccvb://pair?url=javascript%3Aalert(1)&token=x")!))
    }
}
