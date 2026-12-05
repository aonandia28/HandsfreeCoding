import SwiftUI

struct ContentView: View {
    @EnvironmentObject var model: AppModel
    @State private var showSettings = false
    @State private var showSessions = false

    var body: some View {
        NavigationStack {
            Group {
                if model.settings.isPaired {
                    VStack(spacing: 0) {
                        AwayCard()
                            .padding(.horizontal)
                            .padding(.top, 8)
                        FeedView()
                        InputBar()
                    }
                } else {
                    PairView()
                }
            }
            .background(Color.black.ignoresSafeArea())
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    ConnectionPill(status: model.client.status)
                }
                ToolbarItemGroup(placement: .topBarTrailing) {
                    if model.settings.isPaired {
                        Button { showSessions = true } label: { Image(systemName: "rectangle.stack") }
                            .accessibilityLabel("Sessions")
                    }
                    Button { showSettings = true } label: { Image(systemName: "gearshape") }
                        .accessibilityLabel("Settings")
                }
            }
            .navigationBarTitleDisplayMode(.inline)
            .sheet(isPresented: $showSettings) { SettingsView() }
            .sheet(isPresented: $showSessions) { SessionsView() }
        }
    }
}

struct ConnectionPill: View {
    let status: BridgeClient.Status

    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(color).frame(width: 8, height: 8)
            Text(short).font(.caption.weight(.medium)).lineLimit(1)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 5)
        .background(Capsule().fill(Color.white.opacity(0.08)))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(status.label)
        .accessibilityIdentifier("connectionPill")
    }

    private var color: Color {
        switch status {
        case .connected: return .green
        case .connecting: return .yellow
        case .notPaired: return .gray
        case .disconnected: return .red
        }
    }

    private var short: String {
        switch status {
        case .connected: return "PC connected"
        case .connecting: return "Connecting"
        case .notPaired: return "Not paired"
        case .disconnected: return "Offline"
        }
    }
}

/// The big switch you hit when leaving the desk, plus what the voice is doing.
struct AwayCard: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        let on = model.awayActive
        Button {
            model.setAway(!on)
        } label: {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Image(systemName: on ? "airpodspro" : "desktopcomputer")
                        .font(.title2)
                    Text(on ? "Away mode on" : "At the desk")
                        .font(.title3.weight(.semibold))
                    Spacer()
                    Text(on ? "Tap to stop" : "Tap when you leave")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                StatusLine()
            }
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .fill(on ? Color.accentColor.opacity(0.22) : Color.white.opacity(0.06))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .stroke(on ? Color.accentColor.opacity(0.7) : Color.white.opacity(0.1), lineWidth: 1)
            )
        }
        .buttonStyle(.plain)
        .accessibilityHint(on ? "Stops spoken updates" : "Starts spoken updates through your AirPods")
        if case .disconnected(let why) = model.client.status {
            Text(why)
                .font(.footnote)
                .foregroundStyle(.red)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.top, 6)
        }
    }
}

struct StatusLine: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        HStack(spacing: 8) {
            switch model.voice.state {
            case .off:
                Image(systemName: "speaker.slash")
                Text("No spoken updates")
            case .idle:
                Image(systemName: model.waitingForReply ? "ellipsis.bubble" : "ear")
                Text(model.waitingForReply ? "Thinking…" : idleText)
            case .speaking:
                Image(systemName: "waveform")
                Text("Speaking")
            case .listening:
                LevelDot(level: model.voice.level)
                Text(model.voice.partial.isEmpty ? "Listening…" : model.voice.partial)
                    .lineLimit(2)
            }
        }
        .font(.subheadline)
        .foregroundStyle(.secondary)
    }

    private var idleText: String {
        if model.settings.wakePhraseEnabled { return "Waiting. Say \"\(model.settings.wakePhrase)\" to talk" }
        if !model.settings.mixWithOthers { return "Waiting. Squeeze an AirPod to talk" }
        return "Waiting for updates"
    }
}

struct LevelDot: View {
    let level: Float

    var body: some View {
        let scale = 1 + min(CGFloat(level) * 12, 1.2)
        Circle()
            .fill(Color.red)
            .frame(width: 10, height: 10)
            .scaleEffect(scale)
            .animation(.easeOut(duration: 0.1), value: level)
    }
}

struct InputBar: View {
    @EnvironmentObject var model: AppModel
    @State private var draft = ""
    @FocusState private var focused: Bool

    var body: some View {
        HStack(spacing: 10) {
            TextField("Type to the relay", text: $draft)
                .focused($focused)
                .padding(.horizontal, 12)
                .padding(.vertical, 9)
                .background(RoundedRectangle(cornerRadius: 18).fill(Color.white.opacity(0.08)))
                .submitLabel(.send)
                .onSubmit(send)
            if draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                Button { model.pushToTalk() } label: {
                    Image(systemName: model.voice.state == .listening ? "stop.circle.fill" : "mic.circle.fill")
                        .font(.system(size: 34))
                }
                .accessibilityLabel(model.voice.state == .listening ? "Stop listening" : "Talk")
            } else {
                Button(action: send) {
                    Image(systemName: "arrow.up.circle.fill").font(.system(size: 34))
                }
                .accessibilityLabel("Send")
            }
        }
        .padding(.horizontal)
        .padding(.vertical, 8)
        .background(Color.black)
    }

    private func send() {
        let text = draft
        draft = ""
        model.send(text)
    }
}
