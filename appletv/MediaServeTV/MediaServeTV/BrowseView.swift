import SwiftUI

struct BrowseView: View {
    @EnvironmentObject var client: MediaServeClient
    let root: RootSummary
    let dirPath: String

    @State private var items: [MediaItem] = []
    @State private var recursive = false
    @State private var filterKind = "all" // all | images | videos
    @State private var unlocked = false
    @State private var hasPasscode = false
    @State private var loading = false
    @State private var errorMsg: String?

    @State private var showUnlockSheet = false
    @State private var passcodeInput = ""
    @State private var unlockErr: String?
    @State private var viewerSelection: ViewerLaunch?

    private let columns = [GridItem(.adaptive(minimum: 280), spacing: 32)]

    struct ViewerLaunch: Identifiable {
        let id = UUID()
        let items: [MediaItem]
        let startIndex: Int
        let autoSlide: Bool
    }

    var mediaItems: [MediaItem] {
        items.filter { $0.isMedia }
    }

    var filteredItems: [MediaItem] {
        items.filter { it in
            if filterKind == "images" { return it.isImage }
            if filterKind == "videos" { return it.isVideo }
            return true
        }
    }

    var titleText: String {
        dirPath == "/" ? root.label : (dirPath.split(separator: "/").last.map(String.init) ?? root.label)
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 28) {
                HStack(spacing: 18) {
                    Text(titleText)
                        .font(.title2.bold())
                    Spacer()
                    Picker("Filter", selection: $filterKind) {
                        Text("All").tag("all")
                        Text("Images").tag("images")
                        Text("Videos").tag("videos")
                    }
                    .pickerStyle(.segmented)
                    .frame(maxWidth: 420)

                    Button(recursive ? "Recursive: On" : "Recursive") {
                        recursive.toggle()
                        Task { await load() }
                    }

                    if !mediaItems.isEmpty {
                        Button("▶ Slideshow") {
                            let imgs = mediaItems.filter { $0.isImage }
                            if !imgs.isEmpty {
                                viewerSelection = ViewerLaunch(items: imgs, startIndex: 0, autoSlide: true)
                            }
                        }
                    }

                    if hasPasscode {
                        Button(unlocked ? "🔓 Lock" : "🔒") {
                            if unlocked {
                                Task {
                                    _ = try? await client.postJSON(slug: root.slug, endpoint: "lock", body: [:])
                                    await load()
                                }
                            } else {
                                passcodeInput = ""
                                unlockErr = nil
                                showUnlockSheet = true
                            }
                        }
                    }
                }

                if let err = errorMsg {
                    Text(err).foregroundStyle(.red)
                }

                if loading && items.isEmpty {
                    ProgressView("Loading…")
                        .frame(maxWidth: .infinity, minHeight: 300)
                } else if filteredItems.isEmpty {
                    Text("No matching media.")
                        .foregroundStyle(.secondary)
                        .padding(.top, 40)
                } else {
                    LazyVGrid(columns: columns, spacing: 36) {
                        ForEach(filteredItems) { item in
                            if item.is_dir {
                                NavigationLink {
                                    BrowseView(root: root, dirPath: item.path)
                                } label: {
                                    MediaTile(slug: root.slug, item: item)
                                }
                                .buttonStyle(.card)
                            } else if item.isMedia {
                                Button {
                                    let list = mediaItems
                                    let idx = list.firstIndex(of: item) ?? 0
                                    viewerSelection = ViewerLaunch(items: list, startIndex: idx, autoSlide: false)
                                } label: {
                                    MediaTile(slug: root.slug, item: item)
                                }
                                .buttonStyle(.card)
                            }
                        }
                    }
                }
            }
            .padding(50)
        }
        .task { await load() }
        .fullScreenCover(item: $viewerSelection) { launch in
            MediaViewerView(slug: root.slug, items: launch.items, startIndex: launch.startIndex, autoSlide: launch.autoSlide)
        }
        .sheet(isPresented: $showUnlockSheet) {
            VStack(spacing: 28) {
                Text("Unlock Hidden Items")
                    .font(.title2.bold())
                SecureField("Passcode", text: $passcodeInput)
                    .frame(maxWidth: 500)
                if let err = unlockErr {
                    Text(err).foregroundStyle(.red)
                }
                HStack(spacing: 24) {
                    Button("Cancel") { showUnlockSheet = false }
                    Button("Unlock") {
                        Task {
                            do {
                                _ = try await client.postJSON(slug: root.slug, endpoint: "unlock", body: ["passcode": passcodeInput])
                                showUnlockSheet = false
                                await load()
                            } catch {
                                unlockErr = error.localizedDescription
                            }
                        }
                    }
                }
            }
            .padding(60)
        }
    }

    private func load() async {
        loading = true
        errorMsg = nil
        defer { loading = false }
        do {
            if recursive {
                let resp = try await client.fetchRecursive(slug: root.slug, dir: dirPath, typeFilter: filterKind)
                items = resp.results
            } else {
                let resp = try await client.fetchList(slug: root.slug, dir: dirPath)
                items = resp.items
                unlocked = resp.unlocked
                hasPasscode = resp.has_passcode
            }
        } catch {
            errorMsg = error.localizedDescription
        }
    }
}

private struct MediaTile: View {
    @EnvironmentObject var client: MediaServeClient
    let slug: String
    let item: MediaItem

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ZStack(alignment: .bottomTrailing) {
                if item.is_dir {
                    Rectangle()
                        .fill(Color.secondary.opacity(0.2))
                        .overlay {
                            Image(systemName: "folder.fill")
                                .font(.system(size: 64))
                                .foregroundStyle(.tint)
                        }
                } else if let url = client.thumbURL(slug: slug, item: item) {
                    AsyncImage(url: url) { phase in
                        switch phase {
                        case .success(let img):
                            img.resizable().scaledToFill()
                        default:
                            Rectangle()
                                .fill(Color.secondary.opacity(0.18))
                                .overlay { ProgressView() }
                        }
                    }
                } else {
                    Rectangle()
                        .fill(Color.secondary.opacity(0.2))
                        .overlay {
                            Image(systemName: item.isVideo ? "film" : "photo")
                                .font(.system(size: 52))
                        }
                }

                if item.isVideo {
                    Image(systemName: "play.fill")
                        .font(.caption.bold())
                        .foregroundStyle(.white)
                        .padding(8)
                        .background(Color.black.opacity(0.72))
                        .clipShape(Circle())
                        .padding(10)
                }
            }
            .frame(height: 190)
            .clipped()

            Text(item.name)
                .font(.caption)
                .lineLimit(2)
                .padding(.horizontal, 10)
                .padding(.bottom, 10)
        }
        .frame(maxWidth: .infinity)
    }
}
