import Foundation
import SwiftUI

struct RootStatusInfo: Codable, Hashable {
    let state: String
    let mounted: Bool
    let can_mount: Bool
    let can_unmount: Bool
    let needs_passphrase: Bool
    let message: String
}

struct RootSummary: Codable, Identifiable, Hashable {
    let slug: String
    let label: String
    let has_passcode: Bool
    let status: RootStatusInfo
    var id: String { slug }
}

struct RootsResponse: Codable {
    let version: String
    let roots: [RootSummary]
}

struct MediaItem: Codable, Identifiable, Hashable {
    let name: String
    let rel: String
    let path: String
    let is_dir: Bool
    let kind: String
    let size: Int64
    let mtime: String
    let mtime_ns: Int64
    let has_thumb: Bool
    let needs_view: Bool
    let is_hidden: Bool?

    var id: String { path }
    var isVideo: Bool { kind == "video" || kind == "legacy-video" }
    var isImage: Bool { kind == "image" }
    var isMedia: Bool { isImage || isVideo }
}

struct ListResponse: Codable {
    let dir: String
    let unlocked: Bool
    let has_passcode: Bool
    let items: [MediaItem]
}

struct SearchResponse: Codable {
    let results: [MediaItem]
    let truncated: Bool
}

struct PrepareResponse: Codable {
    let status: String?
    let stream: String?
    let error: String?
}

struct SimpleResponse: Codable {
    let status: String?
    let error: String?
    let unlocked: Bool?
    let mounted: Bool?
}

@MainActor
final class MediaServeClient: ObservableObject {
    @AppStorage("mediaserve.baseURL") var baseURLString: String = "http://127.0.0.1:8770"
    @AppStorage("mediaserve.slideSec") var slideSeconds: Double = 4.0

    @Published var roots: [RootSummary] = []
    @Published var isLoadingRoots = false
    @Published var lastError: String?

    private let session: URLSession

    init() {
        let cfg = URLSessionConfiguration.default
        cfg.httpCookieAcceptPolicy = .always
        cfg.httpShouldSetCookies = true
        cfg.timeoutIntervalForRequest = 20
        self.session = URLSession(configuration: cfg)
    }

    var cleanBase: String {
        baseURLString.trimmingCharacters(in: .whitespacesAndNewlines).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
    }

    func fetchRoots() async {
        isLoadingRoots = true
        lastError = nil
        defer { isLoadingRoots = false }
        guard let url = URL(string: "\(cleanBase)/_api/roots") else {
            lastError = "Invalid server URL."
            return
        }
        do {
            let (data, resp) = try await session.data(from: url)
            if let http = resp as? HTTPURLResponse, http.statusCode != 200 {
                lastError = "Server returned HTTP \(http.statusCode)."
                return
            }
            let decoded = try JSONDecoder().decode(RootsResponse.self, from: data)
            self.roots = decoded.roots
        } catch {
            lastError = error.localizedDescription
        }
    }

    func fetchList(slug: String, dir: String) async throws -> ListResponse {
        var comps = URLComponents(string: "\(cleanBase)/\(slug)/_api/list")!
        comps.queryItems = [URLQueryItem(name: "dir", value: dir)]
        let (data, resp) = try await session.data(from: comps.url!)
        if let http = resp as? HTTPURLResponse, http.statusCode != 200 {
            throw NSError(domain: "MediaServe", code: http.statusCode, userInfo: [NSLocalizedDescriptionKey: "HTTP \(http.statusCode)"])
        }
        return try JSONDecoder().decode(ListResponse.self, from: data)
    }

    func fetchRecursive(slug: String, dir: String, typeFilter: String, query: String = "") async throws -> SearchResponse {
        var comps = URLComponents(string: "\(cleanBase)/\(slug)/_api/search")!
        comps.queryItems = [
            URLQueryItem(name: "dir", value: dir),
            URLQueryItem(name: "type", value: typeFilter),
            URLQueryItem(name: "q", value: query),
        ]
        let (data, resp) = try await session.data(from: comps.url!)
        if let http = resp as? HTTPURLResponse, http.statusCode != 200 {
            throw NSError(domain: "MediaServe", code: http.statusCode, userInfo: [NSLocalizedDescriptionKey: "HTTP \(http.statusCode)"])
        }
        return try JSONDecoder().decode(SearchResponse.self, from: data)
    }

    func thumbURL(slug: String, item: MediaItem) -> URL? {
        guard item.has_thumb else { return nil }
        var comps = URLComponents(string: "\(cleanBase)/\(slug)/_thumb")
        comps?.queryItems = [
            URLQueryItem(name: "p", value: item.path),
            URLQueryItem(name: "v", value: "\(item.mtime_ns)_\(item.size)"),
        ]
        return comps?.url
    }

    func imageURL(slug: String, item: MediaItem) -> URL? {
        if item.needs_view {
            var comps = URLComponents(string: "\(cleanBase)/\(slug)/_view")
            comps?.queryItems = [
                URLQueryItem(name: "p", value: item.path),
                URLQueryItem(name: "v", value: "\(item.mtime_ns)_\(item.size)"),
            ]
            return comps?.url
        }
        return rawFileURL(slug: slug, path: item.path)
    }

    func rawFileURL(slug: String, path: String) -> URL? {
        let trimmed = path.hasPrefix("/") ? String(path.dropFirst()) : path
        let encoded = trimmed.split(separator: "/").map { seg in
            String(seg).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String(seg)
        }.joined(separator: "/")
        return URL(string: "\(cleanBase)/\(slug)/\(encoded)")
    }

    func prepareLegacyVideo(slug: String, item: MediaItem) async throws -> URL {
        var comps = URLComponents(string: "\(cleanBase)/\(slug)/_api/prepare")!
        comps.queryItems = [URLQueryItem(name: "p", value: item.path)]
        let (data, _) = try await session.data(from: comps.url!)
        let decoded = try JSONDecoder().decode(PrepareResponse.self, from: data)
        guard let streamPath = decoded.stream else {
            throw NSError(domain: "MediaServe", code: 500, userInfo: [NSLocalizedDescriptionKey: decoded.error ?? "Transcode failed"])
        }
        if streamPath.hasPrefix("http") {
            return URL(string: streamPath)!
        }
        guard let origin = URL(string: cleanBase), let scheme = origin.scheme, let host = origin.host else {
            throw NSError(domain: "MediaServe", code: 500, userInfo: [NSLocalizedDescriptionKey: "Invalid base URL"])
        }
        let portPart = origin.port.map { ":\($0)" } ?? ""
        return URL(string: "\(scheme)://\(host)\(portPart)\(streamPath)")!
    }

    func postJSON(slug: String, endpoint: String, body: [String: String]) async throws -> SimpleResponse {
        let url = URL(string: "\(cleanBase)/\(slug)/_api/\(endpoint)")!
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, resp) = try await session.data(for: req)
        let decoded = (try? JSONDecoder().decode(SimpleResponse.self, from: data)) ?? SimpleResponse(status: nil, error: nil, unlocked: nil, mounted: nil)
        if let http = resp as? HTTPURLResponse, !(200...299).contains(http.statusCode) {
            throw NSError(domain: "MediaServe", code: http.statusCode, userInfo: [NSLocalizedDescriptionKey: decoded.error ?? "HTTP \(http.statusCode)"])
        }
        return decoded
    }
}
