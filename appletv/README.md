# MediaServe for Apple TV (tvOS)

Native SwiftUI Apple TV client for MediaServe — supports browsing all roots, remote mount/unlock of encrypted volumes, hidden-item passcode unlock, `Recursive` mode, full-screen photos, looping variable-speed slideshows (Siri Remote Play/Pause, Left/Right, Up/Down speed), and native + transcoded video playback.

## What You Need to Sideload to Apple TV

1. **Xcode on this Mac** (already installed: Xcode 27.2 + tvOS SDK).
2. **An Apple ID signed into Xcode** (`Xcode → Settings → Accounts`):
   - **Free Apple ID:** Works wirelessly, expires after **7 days** (re-run from Xcode to refresh).
   - **Paid Apple Developer account (\$99/yr):** Lasts **1 year** (or distribute via TestFlight).
3. **Tailscale on Apple TV (optional, for remote access):** Install the free **Tailscale** app from the Apple TV App Store and sign into your tailnet so the Apple TV can reach `https://your-host.your-tailnet.ts.net/ms`. (On your home LAN, you can also point directly at a local reverse proxy.)
4. **One-time Wireless Pairing:**
   - On Apple TV: **Settings → Remotes and Devices → Remote App and Devices** (leave this screen open).
   - On your Mac (same Wi-Fi/LAN): open **Xcode → Window → Devices and Simulators → Devices**, select your Apple TV, and enter the 6-digit PIN shown on the TV.
5. **Build & Run:**
   - Open `MediaServeTV.xcodeproj` in Xcode.
   - Select the `MediaServeTV` target → **Signing & Capabilities** → pick your **Team** (your Apple ID).
   - Select your paired **Apple TV** as the run destination and press **`⌘R`**!

## Siri Remote Controls (Photo / Slideshow Viewer)
- **Left / Right:** Previous / Next (loops cleanly; resets slideshow timer without stopping playback)
- **Play / Pause:** Toggle looping slideshow
- **Up / Down:** Faster / Slower slideshow speed (`1s` – `20s`)
- **Menu / Back:** Return to grid
