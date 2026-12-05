import XCTest

/// End to end in the Simulator: CI starts the real Python daemon on localhost:8765
/// (token "ci-token") and queues a test message. The app pairs, connects over the
/// WebSocket, and must show that message from the replayed history.
final class PairingUITests: XCTestCase {
    override func setUp() {
        continueAfterFailure = false
    }

    func testPairConnectAndReceiveReplay() throws {
        let app = XCUIApplication()
        app.launchArguments = ["-uitest-reset"]
        app.launch()

        let server = app.textFields["serverField"]
        XCTAssertTrue(server.waitForExistence(timeout: 10), "pairing screen didn't show")
        server.tap()
        server.typeText("http://localhost:8765")

        let token = app.secureTextFields["tokenField"]
        token.tap()
        token.typeText("ci-token")

        app.buttons["connectButton"].tap()

        let message = app.staticTexts["hello from ci"]
        XCTAssertTrue(message.waitForExistence(timeout: 30), "replayed daemon message never arrived")

        let pill = app.descendants(matching: .any).matching(identifier: "connectionPill").firstMatch
        XCTAssertTrue(pill.waitForExistence(timeout: 5))
        XCTAssertEqual(pill.label, "Connected")

        // The away card is there.
        let away = app.buttons.matching(NSPredicate(format: "label CONTAINS 'At the desk'")).firstMatch
        XCTAssertTrue(away.exists, "away mode card missing")

        // Typed text goes to the relay. CI has no Claude API key, so the daemon must answer
        // with its one-line credentials error instead of staying silent.
        let input = app.textFields["Type to the relay"].firstMatch
        XCTAssertTrue(input.waitForExistence(timeout: 5))
        input.tap()
        input.typeText("status check from ci\n")
        XCTAssertTrue(app.staticTexts["status check from ci"].waitForExistence(timeout: 10), "your message isn't in the feed")
        let relayError = app.descendants(matching: .any)
            .matching(NSPredicate(format: "label CONTAINS 'no Claude API credentials'")).firstMatch
        XCTAssertTrue(relayError.waitForExistence(timeout: 30), "relay error never came back")

        // Settings opens.
        app.buttons.matching(identifier: "Settings").firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 5))
    }
}
