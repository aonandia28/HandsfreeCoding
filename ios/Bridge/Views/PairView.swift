import SwiftUI

struct PairView: View {
    @EnvironmentObject var model: AppModel
    @State private var server = ""
    @State private var token = ""
    @State private var error: String?

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                VStack(alignment: .leading, spacing: 8) {
                    Image(systemName: "waveform.badge.mic")
                        .font(.system(size: 44))
                        .foregroundStyle(Color.accentColor)
                    Text("Steer Claude Code by voice")
                        .font(.title2.weight(.bold))
                    Text("Bridge reads you what your Claude Code sessions did and sends your spoken replies back to the same session on your PC.")
                        .foregroundStyle(.secondary)
                }

                VStack(alignment: .leading, spacing: 10) {
                    Step(n: 1, text: "Install Tailscale on this iPhone and your PC, signed in to the same account.")
                    Step(n: 2, text: "On the PC, run `ccvb pair`.")
                    Step(n: 3, text: "Scan the QR code with the iPhone Camera app and tap Open in Bridge.")
                }

                VStack(alignment: .leading, spacing: 10) {
                    Text("Or paste them").font(.headline)
                    TextField("https://your-pc.tailnet.ts.net", text: $server)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("serverField")
                    SecureField("Token", text: $token)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("tokenField")
                    if let error = error {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                    Button {
                        error = model.pair(server: server, token: token)
                    } label: {
                        Text("Connect").frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .accessibilityIdentifier("connectButton")
                }
            }
            .padding(24)
        }
    }
}

private struct Step: View {
    let n: Int
    let text: String

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Text("\(n)")
                .font(.headline)
                .frame(width: 28, height: 28)
                .background(Circle().fill(Color.accentColor.opacity(0.3)))
            Text(.init(text))
        }
    }
}
