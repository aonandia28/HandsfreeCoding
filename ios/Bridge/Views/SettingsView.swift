import AVFoundation
import SwiftUI

struct SettingsView: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var server = ""
    @State private var token = ""
    @State private var pairError: String?
    @State private var confirmUnpair = false
    @State private var voices: [AVSpeechSynthesisVoice] = []

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    LabeledContent("Status", value: model.client.status.label)
                    TextField("https://your-pc.tailnet.ts.net", text: $server)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                    SecureField("Token from `ccvb pair`", text: $token)
                    if let pairError = pairError {
                        Text(pairError).font(.footnote).foregroundStyle(.red)
                    }
                    Button("Save and reconnect") {
                        pairError = model.pair(server: server, token: token)
                    }
                } header: {
                    Text("Your PC")
                } footer: {
                    Text("Easiest: run `ccvb pair` on the PC and scan the QR code with the Camera app.")
                }

                Section {
                    Picker("Voice", selection: $model.settings.voiceIdentifier) {
                        Text("Best available").tag("")
                        ForEach(voices, id: \.identifier) { v in
                            Text(voiceLabel(v)).tag(v.identifier)
                        }
                    }
                    VStack(alignment: .leading) {
                        Text("Speed")
                        Slider(value: $model.settings.speechRate, in: 0.4...0.62)
                    }
                    Button("Test voice") { testVoice() }
                } header: {
                    Text("Voice")
                } footer: {
                    Text("Download better voices in iOS Settings, Accessibility, Spoken Content, Voices. Enhanced and Premium voices sound far more natural.")
                }

                Section {
                    Stepper(value: $model.settings.listenWindow, in: 4...20, step: 1) {
                        LabeledContent("Wait for you to start", value: "\(Int(model.settings.listenWindow)) s")
                    }
                    Stepper(value: $model.settings.endSilence, in: 0.8...3.0, step: 0.1) {
                        LabeledContent("Pause that ends your reply", value: String(format: "%.1f s", model.settings.endSilence))
                    }
                } header: {
                    Text("Listening")
                }

                Section {
                    Toggle("Let music and podcasts keep playing", isOn: $model.settings.mixWithOthers)
                    Toggle("Wake phrase", isOn: $model.settings.wakePhraseEnabled)
                    if model.settings.wakePhraseEnabled {
                        TextField("hey bridge", text: $model.settings.wakePhrase)
                            .textInputAutocapitalization(.never)
                    }
                    Toggle("Lock screen notifications", isOn: $model.settings.notificationsEnabled)
                } header: {
                    Text("Away mode")
                } footer: {
                    Text("With music allowed, Bridge talks over it. Turn it off to squeeze an AirPod stem to talk at any time; other audio pauses while away mode is on. The wake phrase lets you start talking without touching anything, but uses more battery. Changes apply the next time away mode starts.")
                }

                Section {
                    Button("Unpair this phone", role: .destructive) { confirmUnpair = true }
                } footer: {
                    Text("Bridge only talks to your PC over Tailscale, using the pairing token. Run `ccvb rotate-token` on the PC to revoke it.")
                }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        model.applyVoiceSettings()
                        dismiss()
                    }
                }
            }
            .onAppear {
                server = model.settings.serverURL
                token = model.settings.token
                voices = VoiceEngine.availableVoices()
            }
            .confirmationDialog("Unpair this phone?", isPresented: $confirmUnpair, titleVisibility: .visible) {
                Button("Unpair", role: .destructive) {
                    model.unpair()
                    dismiss()
                }
            }
        }
    }

    private func voiceLabel(_ v: AVSpeechSynthesisVoice) -> String {
        let quality: String
        switch v.quality {
        case .premium: quality = " (Premium)"
        case .enhanced: quality = " (Enhanced)"
        default: quality = ""
        }
        return "\(v.name) \(v.language)\(quality)"
    }

    private func testVoice() {
        let synth = SpeechTester.shared
        synth.say("api: Added rate limiting to the login route. Tests pass. Claude asks whether signup should get it too.",
                  voiceId: model.settings.voiceIdentifier, rate: Float(model.settings.speechRate))
    }
}

/// Plays a sample with the chosen voice even when away mode is off.
final class SpeechTester {
    static let shared = SpeechTester()
    private let synth = AVSpeechSynthesizer()

    func say(_ text: String, voiceId: String, rate: Float) {
        synth.stopSpeaking(at: .immediate)
        let u = AVSpeechUtterance(string: text)
        u.voice = voiceId.isEmpty ? VoiceEngine.bestVoice() : AVSpeechSynthesisVoice(identifier: voiceId)
        u.rate = rate
        synth.speak(u)
    }
}
