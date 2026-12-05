import SwiftUI

struct FeedView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    if model.feed.isEmpty {
                        EmptyFeed()
                    }
                    ForEach(model.feed) { item in
                        FeedRow(item: item).id(item.id)
                    }
                }
                .padding(.horizontal)
                .padding(.vertical, 12)
            }
            .scrollDismissesKeyboard(.interactively)
            .onChange(of: model.feed.count) { _, _ in
                if let last = model.feed.last {
                    withAnimation(.easeOut(duration: 0.2)) { proxy.scrollTo(last.id, anchor: .bottom) }
                }
            }
            .onAppear {
                if let last = model.feed.last { proxy.scrollTo(last.id, anchor: .bottom) }
            }
        }
    }
}

struct EmptyFeed: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Nothing yet").font(.headline)
            Text("Turn on away mode when you leave the desk. When a Claude Code session finishes a turn or needs you, you'll hear a short summary, then the mic opens for your reply.")
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
        .padding(.top, 24)
    }
}

struct FeedRow: View {
    let item: FeedItem

    var body: some View {
        switch item.role {
        case .you:
            HStack {
                Spacer(minLength: 40)
                Text(item.text)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 16).fill(Color.accentColor.opacity(0.85)))
                    .foregroundStyle(.white)
            }
        case .update:
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 6) {
                    if !item.session.isEmpty {
                        Text(item.session)
                            .font(.caption.weight(.bold))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 3)
                            .background(Capsule().fill(Color.accentColor.opacity(0.3)))
                    }
                    Text(item.date, style: .time).font(.caption2).foregroundStyle(.secondary)
                }
                Text(item.text)
            }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 14).fill(Color.white.opacity(0.07)))
        case .reply:
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: "person.wave.2").foregroundStyle(.secondary)
                Text(item.text)
                Spacer(minLength: 20)
            }
            .padding(.vertical, 2)
        case .error:
            Label(item.text, systemImage: "exclamationmark.triangle.fill")
                .font(.subheadline)
                .foregroundStyle(.red)
        case .info:
            Text(item.text)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .center)
        }
    }
}
