import SwiftUI

struct RootListView: View {
    @EnvironmentObject var client: MediaServeClient
    @State private var showServerSheet = false
    @State private var mountTarget: RootSummary?
    @State private var mountPassphrase = ""
    @State private var mountMessage: String?

    private let columns = [GridItem(.adaptive(minimum: 420), spacing: 40)]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 36) {
                HStack {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("MediaServe")
                            .font(.largeTitle.bold())
                        Text(client.cleanBase)
                            .font(.callout)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("Refresh") {
                        Task { await client.fetchRoots() }
                    }
                    Button("Server URL") {
                        showServerSheet = true
                    }
                }

                if let err = client.lastError {
                    Text(err)
                        .foregroundStyle(.red)
                        .padding()
                }

                if client.isLoadingRoots && client.roots.isEmpty {
                    ProgressView("Connecting to MediaServe…")
                        .frame(maxWidth: .infinity, minHeight: 300)
                } else if client.roots.isEmpty {
                    Text("No roots found. Check Server URL and ensure Tailscale is connected on Apple TV.")
                        .foregroundStyle(.secondary)
                        .padding(.top, 40)
                } else {
                    LazyVGrid(columns: columns, spacing: 40) {
                        ForEach(client.roots) { root in
                            if root.status.mounted {
                                NavigationLink(value: root) {
                                    RootCard(root: root)
                                }
                                .buttonStyle(.card)
                            } else {
                                Button {
                                    mountPassphrase = ""
                                    mountMessage = nil
                                    mountTarget = root
                                } label: {
                                    RootCard(root: root)
                                }
                                .buttonStyle(.card)
                            }
                        }
                    }
                }
            }
            .padding(60)
        }
        .navigationDestination(for: RootSummary.self) { root in
            BrowseView(root: root, dirPath: "/")
        }
        .task {
            await client.fetchRoots()
        }
        .sheet(isPresented: $showServerSheet) {
            VStack(spacing: 30) {
                Text("MediaServe Server URL")
                    .font(.title2.bold())
                TextField("https://your-host.ts.net/ms", text: $client.baseURLString)
                    .frame(maxWidth: 700)
                Button("Save & Connect") {
                    showServerSheet = false
                    Task { await client.fetchRoots() }
                }
            }
            .padding(60)
        }
        .sheet(item: $mountTarget) { root in
            VStack(spacing: 28) {
                Text("Mount \(root.label)")
                    .font(.title2.bold())
                Text(root.status.message)
                    .foregroundStyle(.secondary)
                if root.status.needs_passphrase {
                    SecureField("Passphrase", text: $mountPassphrase)
                        .frame(maxWidth: 560)
                }
                if let msg = mountMessage {
                    Text(msg).foregroundStyle(.red)
                }
                HStack(spacing: 24) {
                    Button("Cancel") { mountTarget = nil }
                    if root.status.can_mount {
                        Button("Mount Volume") {
                            Task {
                                do {
                                    _ = try await client.postJSON(slug: root.slug, endpoint: "mount", body: ["passphrase": mountPassphrase])
                                    mountTarget = nil
                                    await client.fetchRoots()
                                } catch {
                                    mountMessage = error.localizedDescription
                                }
                            }
                        }
                    }
                }
            }
            .padding(60)
        }
    }
}

private struct RootCard: View {
    let root: RootSummary

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Image(systemName: root.status.mounted ? "folder.fill" : "lock.fill")
                    .font(.title)
                Spacer()
                Text(root.status.mounted ? "Mounted" : root.status.state.capitalized)
                    .font(.caption.bold())
                    .padding(.horizontal, 12)
                    .padding(.vertical, 6)
                    .background(root.status.mounted ? Color.green.opacity(0.25) : Color.orange.opacity(0.25))
                    .clipShape(Capsule())
            }
            Text(root.label)
                .font(.title3.bold())
            Text("/\(root.slug)/")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(28)
        .frame(maxWidth: .infinity, minHeight: 180, alignment: .leading)
    }
}
