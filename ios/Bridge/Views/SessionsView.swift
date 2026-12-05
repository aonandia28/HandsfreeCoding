import SwiftUI

struct SessionsView: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            List {
                if model.sessions.isEmpty {
                    Text("No Claude Code sessions seen yet. Start one on your PC, or say \"start a session in\" and a project name.")
                        .foregroundStyle(.secondary)
                }
                ForEach(model.sessions) { s in
                    VStack(alignment: .leading, spacing: 6) {
                        HStack {
                            Text(s.label).font(.headline)
                            if s.label == model.focus {
                                Text("FOCUS").font(.caption2.weight(.bold)).foregroundStyle(Color.accentColor)
                            }
                            Spacer()
                            StatusChip(status: s.status)
                        }
                        Text(s.location).font(.caption).foregroundStyle(.secondary)
                        if !s.summary.isEmpty {
                            Text(s.summary).font(.subheadline).lineLimit(3)
                        }
                        Text(Date(timeIntervalSince1970: s.updatedAt), style: .relative)
                            .font(.caption2).foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 4)
                }
            }
            .refreshable { model.refreshState() }
            .navigationTitle("Sessions")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } }
            }
            .onAppear { model.refreshState() }
        }
    }
}

struct StatusChip: View {
    let status: String

    var body: some View {
        Text(status)
            .font(.caption.weight(.semibold))
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(Capsule().fill(color.opacity(0.25)))
            .foregroundStyle(color)
    }

    private var color: Color {
        switch status {
        case "busy": return .yellow
        case "waiting": return .orange
        case "idle": return .green
        default: return .gray
        }
    }
}
