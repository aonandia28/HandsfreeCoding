import Foundation
import UIKit
import UserNotifications

/// Lock-screen copies of updates (silent; the voice already spoke them), with a
/// Reply action so you can also answer by typing or from your Watch.
final class Notifier: NSObject, UNUserNotificationCenterDelegate {
    static let category = "BRIDGE_UPDATE"
    static let replyAction = "REPLY"

    var onReply: ((String) -> Void)?

    override init() {
        super.init()
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        let reply = UNTextInputNotificationAction(identifier: Notifier.replyAction, title: "Reply",
                                                  options: [], textInputButtonTitle: "Send",
                                                  textInputPlaceholder: "Tell Claude…")
        center.setNotificationCategories([
            UNNotificationCategory(identifier: Notifier.category, actions: [reply], intentIdentifiers: [], options: [])
        ])
    }

    func requestAuthorization() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert]) { _, _ in }
    }

    func post(title: String, body: String) {
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.categoryIdentifier = Notifier.category
        content.sound = nil
        content.threadIdentifier = title
        let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        UNUserNotificationCenter.current().add(request) { _ in }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        if response.actionIdentifier == Notifier.replyAction,
           let text = (response as? UNTextInputNotificationResponse)?.userText,
           !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            DispatchQueue.main.async { self.onReply?(text) }
        }
        completionHandler()
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([])  // the app is open; the feed shows it
    }
}
