import SwiftUI

@main
struct MediaServeTVApp: App {
    @StateObject private var client = MediaServeClient()

    var body: some Scene {
        WindowGroup {
            NavigationStack {
                RootListView()
            }
            .environmentObject(client)
        }
    }
}
