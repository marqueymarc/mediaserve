import AVKit
import SwiftUI

struct MediaViewerView: View {
    @EnvironmentObject var client: MediaServeClient
    @Environment(\.dismiss) private var dismiss

    let slug: String
    let items: [MediaItem]
    let autoSlide: Bool

    @State private var index: Int
    @State private var isPlayingSlide: Bool
    @State private var player: AVPlayer?
    @State private var videoMessage: String?
    @State private var slideTimer: Timer?
    @State private var toastText: String?

    private let slideSteps: [Double] = [1, 1.5, 2, 3, 4, 6, 8, 12, 20]

    init(slug: String, items: [MediaItem], startIndex: Int, autoSlide: Bool) {
        self.slug = slug
        self.items = items
        self.autoSlide = autoSlide
        self._index = State(initialValue: max(0, min(startIndex, max(0, items.count - 1))))
        self._isPlayingSlide = State(initialValue: autoSlide)
    }

    var currentItem: MediaItem? {
        guard !items.isEmpty, index >= 0, index < items.count else { return nil }
        return items[index]
    }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            if let item = currentItem {
                if item.isImage, let url = client.imageURL(slug: slug, item: item) {
                    AsyncImage(url: url) { phase in
                        switch phase {
                        case .success(let img):
                            img.resizable()
                                .scaledToFit()
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                        case .failure:
                            Text("Could not load \(item.name)")
                                .foregroundStyle(.white)
                        default:
                            ProgressView()
                        }
                    }
                    .id(item.id)
                } else if item.isVideo {
                    if let avPlayer = player {
                        VideoPlayer(player: avPlayer)
                            .ignoresSafeArea()
                    } else {
                        VStack(spacing: 16) {
                            ProgressView()
                            Text(videoMessage ?? "Loading video…")
                                .foregroundStyle(.white)
                        }
                    }
                }
            }

            if let toast = toastText {
                VStack {
                    Spacer()
                    Text(toast)
                        .font(.callout.bold())
                        .padding(.horizontal, 24)
                        .padding(.vertical, 12)
                        .background(Color.black.opacity(0.75))
                        .foregroundStyle(.white)
                        .clipShape(Capsule())
                        .padding(.bottom, 50)
                }
            }
        }
        .onAppear {
            loadCurrentVideoIfNeeded()
            if isPlayingSlide { startTimer() }
        }
        .onDisappear {
            stopTimer()
            player?.pause()
        }
        .onChange(of: index) { _, _ in
            loadCurrentVideoIfNeeded()
        }
        .onPlayPauseCommand {
            guard let item = currentItem, item.isImage else { return }
            isPlayingSlide.toggle()
            if isPlayingSlide {
                startTimer()
                showToast("Slideshow \(Int(client.slideSeconds))s")
            } else {
                stopTimer()
                showToast("Slideshow paused")
            }
        }
        .onMoveCommand { dir in
            guard !items.isEmpty else { return }
            switch dir {
            case .right:
                index = (index + 1) % items.count
                if isPlayingSlide { startTimer() }
            case .left:
                index = (index - 1 + items.count) % items.count
                if isPlayingSlide { startTimer() }
            case .up:
                stepSlideSpeed(faster: true)
            case .down:
                stepSlideSpeed(faster: false)
            @unknown default:
                break
            }
        }
        .onExitCommand {
            dismiss()
        }
    }

    private func loadCurrentVideoIfNeeded() {
        player?.pause()
        player = nil
        videoMessage = nil
        guard let item = currentItem, item.isVideo else { return }
        stopTimer()
        isPlayingSlide = false
        if item.kind == "video", let url = client.rawFileURL(slug: slug, path: item.path) {
            let av = AVPlayer(url: url)
            player = av
            av.play()
        } else {
            videoMessage = "Transcoding \(item.name) to H.264…"
            Task {
                do {
                    let streamURL = try await client.prepareLegacyVideo(slug: slug, item: item)
                    let av = AVPlayer(url: streamURL)
                    player = av
                    av.play()
                } catch {
                    videoMessage = "Could not play video: \(error.localizedDescription)"
                }
            }
        }
    }

    private func startTimer() {
        stopTimer()
        slideTimer = Timer.scheduledTimer(withTimeInterval: client.slideSeconds, repeats: true) { _ in
            Task { @MainActor in
                guard !items.isEmpty else { return }
                for step in 1...items.count {
                    let cand = (index + step) % items.count
                    if items[cand].isImage {
                        index = cand
                        return
                    }
                }
            }
        }
    }

    private func stopTimer() {
        slideTimer?.invalidate()
        slideTimer = nil
    }

    private func stepSlideSpeed(faster: Bool) {
        let cur = slideSteps.firstIndex(of: client.slideSeconds) ?? 4
        let next = faster ? max(0, cur - 1) : min(slideSteps.count - 1, cur + 1)
        client.slideSeconds = slideSteps[next]
        if isPlayingSlide { startTimer() }
        let label = client.slideSeconds.truncatingRemainder(dividingBy: 1) == 0
            ? "\(Int(client.slideSeconds))s"
            : String(format: "%.1fs", client.slideSeconds)
        showToast("Slide speed: \(label)")
    }

    private func showToast(_ text: String) {
        toastText = text
        Task {
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            if toastText == text { toastText = nil }
        }
    }
}
