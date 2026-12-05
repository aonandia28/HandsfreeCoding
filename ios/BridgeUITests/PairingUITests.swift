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

        let pill = app.descendants(matching: .any)["connectionPill"]
        XCTAssertTrue(pill.waitForExistence(timeout: 5))
        XCTAssertEqual(pill.label, "Connected")

        // The away card is there and the settings sheet opens.
        XCTAssertTrue(app.staticTexts["At the desk"].exists)
        app.buttons["Settings"].tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 5))
    }
}
