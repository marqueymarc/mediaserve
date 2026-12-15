#!/usr/bin/env bash
set -euo pipefail

# Builds a signed (ad-hoc) macOS MediaServe.app bundle so macOS grants TCC
# permissions (Files & Folders / Removable Volumes / Full Disk Access) cleanly
# under a dedicated "MediaServe" app identity instead of generic python3.
#
# Usage:
#   ./scripts/build-app.sh [--bundle-ffmpeg] [OUT_DIR]

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(cat "$REPO_DIR/VERSION" | tr -d '[:space:]')"
BUNDLE_FFMPEG=0
OUT_DIR="/Applications"
if [[ ! -w "$OUT_DIR" ]]; then
  OUT_DIR="$HOME/Applications"
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle-ffmpeg) BUNDLE_FFMPEG=1; shift ;;
    -h|--help)
      echo "Usage: $0 [--bundle-ffmpeg] [OUT_DIR]"
      exit 0
      ;;
    *) OUT_DIR="$1"; shift ;;
  esac
done

APP_DIR="$OUT_DIR/MediaServe.app"
CONTENTS="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS/MacOS"
RES_DIR="$CONTENTS/Resources"

mkdir -p "$MACOS_DIR" "$RES_DIR"
rm -rf "$RES_DIR/mediaserve" "$RES_DIR/assets" "$RES_DIR/bin"
cp -R "$REPO_DIR/mediaserve" "$RES_DIR/mediaserve"
cp "$REPO_DIR/VERSION" "$RES_DIR/VERSION"

if [[ -d "$REPO_DIR/assets" ]]; then
  mkdir -p "$RES_DIR/assets"
  [[ -f "$REPO_DIR/assets/favicon.png" ]] && cp "$REPO_DIR/assets/favicon.png" "$RES_DIR/assets/"
  [[ -f "$REPO_DIR/assets/mediaserve.svg" ]] && cp "$REPO_DIR/assets/mediaserve.svg" "$RES_DIR/assets/"
  [[ -f "$REPO_DIR/assets/apple-touch-icon.png" ]] && cp "$REPO_DIR/assets/apple-touch-icon.png" "$RES_DIR/assets/"
  [[ -f "$REPO_DIR/assets/MediaServe.icns" ]] && cp "$REPO_DIR/assets/MediaServe.icns" "$RES_DIR/MediaServe.icns"
fi

if [[ "$BUNDLE_FFMPEG" -eq 1 ]]; then
  FF_SRC="$(command -v ffmpeg || true)"
  if [[ -z "$FF_SRC" && -x /opt/homebrew/bin/ffmpeg ]]; then
    FF_SRC="/opt/homebrew/bin/ffmpeg"
  fi
  if [[ -n "$FF_SRC" && -x "$FF_SRC" ]]; then
    mkdir -p "$RES_DIR/bin"
    cp "$FF_SRC" "$RES_DIR/bin/ffmpeg"
    chmod +x "$RES_DIR/bin/ffmpeg"
    echo "Bundled ffmpeg from $FF_SRC"
  else
    echo "Warning: --bundle-ffmpeg requested, but ffmpeg was not found on this Mac." >&2
  fi
fi

cat > "$CONTENTS/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleDisplayName</key>
  <string>MediaServe</string>
  <key>CFBundleExecutable</key>
  <string>MediaServe</string>
  <key>CFBundleIconFile</key>
  <string>MediaServe</string>
  <key>CFBundleIdentifier</key>
  <string>dev.mediaserve.app</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>MediaServe</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSDocumentsFolderUsageDescription</key>
  <string>MediaServe needs permission to browse folders you add as roots.</string>
  <key>NSDesktopFolderUsageDescription</key>
  <string>MediaServe needs permission to browse Desktop folders you add as roots.</string>
  <key>NSDownloadsFolderUsageDescription</key>
  <string>MediaServe needs permission to browse Downloads folders you add as roots.</string>
  <key>NSRemovableVolumesUsageDescription</key>
  <string>MediaServe needs permission to browse removable and mounted volumes you configure.</string>
</dict>
</plist>
EOF

if command -v clang >/dev/null 2>&1; then
  TMP_M="$(mktemp /tmp/mediaserve-launcher.XXXXXX.m)"
  cat > "$TMP_M" <<'EOF'
#import <Cocoa/Cocoa.h>
#import <mach-o/dyld.h>
#include <libgen.h>
#include <limits.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static NSString *gResDir = nil;
static NSTask *gServerTask = nil;

static void forwardChildSignal(int sig) {
    (void)sig;
    if (gServerTask && gServerTask.isRunning) {
        [gServerTask terminate];
    }
}

static NSString *configFilePath(void) {
    return [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/MediaServe/config.json"];
}

static NSDictionary *readConfigDict(void) {
    NSData *data = [NSData dataWithContentsOfFile:configFilePath()];
    if (!data) return nil;
    id obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
    return [obj isKindOfClass:[NSDictionary class]] ? (NSDictionary *)obj : nil;
}

static NSInteger readConfiguredPort(void) {
    NSDictionary *obj = readConfigDict();
    if (obj && [obj[@"port"] isKindOfClass:[NSNumber class]]) {
        NSInteger p = [obj[@"port"] integerValue];
        if (p >= 1 && p <= 65535) return p;
    }
    return 8770;
}

static BOOL readShowDockIcon(void) {
    NSDictionary *obj = readConfigDict();
    if (obj && [obj[@"show_dock_icon"] isKindOfClass:[NSNumber class]]) {
        return [obj[@"show_dock_icon"] boolValue];
    }
    return YES;
}

@interface MediaServeDelegate : NSObject <NSApplicationDelegate>
@property (strong) NSStatusItem *statusItem;
@property (strong) NSMenuItem *dockMenuItem;
@property (assign) BOOL showingDock;
@end

@implementation MediaServeDelegate

- (void)applyDockPolicy:(BOOL)show {
    self.showingDock = show;
    NSApplicationActivationPolicy target = show
        ? NSApplicationActivationPolicyRegular
        : NSApplicationActivationPolicyAccessory;
    if (NSApp.activationPolicy != target) {
        [NSApp setActivationPolicy:target];
    }
    if (self.dockMenuItem) {
        self.dockMenuItem.state = show ? NSControlStateValueOn : NSControlStateValueOff;
    }
}

- (void)syncDockFromConfig {
    BOOL want = readShowDockIcon();
    if (want != self.showingDock) {
        [self applyDockPolicy:want];
    }
}

- (void)toggleDock:(id)sender {
    BOOL next = !self.showingDock;
    [self applyDockPolicy:next];
    NSInteger port = readConfiguredPort();
    NSURL *url = [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%ld/_admin/api/settings", (long)port]];
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.HTTPMethod = @"POST";
    [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
    req.HTTPBody = [NSJSONSerialization dataWithJSONObject:@{@"show_dock_icon": @(next)} options:0 error:nil];
    [[[NSURLSession sharedSession] dataTaskWithRequest:req] resume];
}

- (void)startServer {
    NSMutableDictionary *env = [NSProcessInfo.processInfo.environment mutableCopy];
    NSString *oldPP = env[@"PYTHONPATH"];
    env[@"PYTHONPATH"] = (oldPP && oldPP.length > 0)
        ? [NSString stringWithFormat:@"%@:%@", gResDir, oldPP]
        : gResDir;

    gServerTask = [[NSTask alloc] init];
    gServerTask.executableURL = [NSURL fileURLWithPath:@"/usr/bin/python3"];
    gServerTask.arguments = @[@"-m", @"mediaserve", @"serve"];
    gServerTask.environment = env;
    [gServerTask launchAndReturnError:nil];
}

- (void)openHome:(id)sender {
    NSInteger port = readConfiguredPort();
    NSURL *url = [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%ld/", (long)port]];
    [[NSWorkspace sharedWorkspace] openURL:url];
}

- (void)openAdmin:(id)sender {
    NSInteger port = readConfiguredPort();
    NSURL *url = [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%ld/_admin", (long)port]];
    [[NSWorkspace sharedWorkspace] openURL:url];
}

- (void)openBrowse:(id)sender {
    NSInteger port = readConfiguredPort();
    NSURL *url = [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%ld/?roots=1", (long)port]];
    [[NSWorkspace sharedWorkspace] openURL:url];
}

- (void)quitApp:(id)sender {
    [NSApp terminate:nil];
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    [self startServer];

    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSSquareStatusItemLength];
    NSImage *img = [NSImage imageWithSystemSymbolName:@"folder.fill.badge.play" accessibilityDescription:@"MediaServe"];
    if (!img) {
        self.statusItem.button.title = @"MS";
    } else {
        img.template = YES;
        self.statusItem.button.image = img;
    }

    NSMenu *menu = [[NSMenu alloc] init];
    [menu addItemWithTitle:@"Open MediaServe…" action:@selector(openHome:) keyEquivalent:@"o"];
    [menu addItemWithTitle:@"Browse Roots…" action:@selector(openBrowse:) keyEquivalent:@"r"];
    [menu addItemWithTitle:@"Admin Settings…" action:@selector(openAdmin:) keyEquivalent:@","];
    [menu addItem:[NSMenuItem separatorItem]];
    self.dockMenuItem = [menu addItemWithTitle:@"Show in Dock" action:@selector(toggleDock:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"Quit MediaServe" action:@selector(quitApp:) keyEquivalent:@"q"];
    for (NSMenuItem *item in menu.itemArray) {
        item.target = self;
    }
    self.statusItem.menu = menu;

    [self applyDockPolicy:readShowDockIcon()];
    [NSTimer scheduledTimerWithTimeInterval:2.0 target:self selector:@selector(syncDockFromConfig) userInfo:nil repeats:YES];

    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.6 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        [self openHome:nil];
    });
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    [self openHome:nil];
    return YES;
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    if (gServerTask && gServerTask.isRunning) {
        [gServerTask terminate];
        [gServerTask waitUntilExit];
    }
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        char exe[PATH_MAX];
        uint32_t sz = sizeof(exe);
        if (_NSGetExecutablePath(exe, &sz) != 0) return 1;
        char real_exe[PATH_MAX];
        if (!realpath(exe, real_exe)) return 1;
        char *macos_dir = dirname(real_exe);
        char res_dir[PATH_MAX];
        snprintf(res_dir, sizeof(res_dir), "%s/../Resources", macos_dir);
        gResDir = [NSString stringWithUTF8String:res_dir];

        /* If invoked with explicit CLI subcommand arguments, run python as a child
           process so MediaServe.app retains its macOS TCC identity (no execv handoff). */
        int user_args = 0;
        for (int i = 1; i < argc; i++) {
            if (strncmp(argv[i], "-psn_", 5) != 0) user_args++;
        }
        if (user_args > 0) {
            NSMutableDictionary *env = [NSProcessInfo.processInfo.environment mutableCopy];
            NSString *oldPP = env[@"PYTHONPATH"];
            env[@"PYTHONPATH"] = (oldPP && oldPP.length > 0)
                ? [NSString stringWithFormat:@"%@:%@", gResDir, oldPP]
                : gResDir;
            NSMutableArray<NSString *> *pyArgs = [NSMutableArray arrayWithObjects:@"-m", @"mediaserve", nil];
            for (int i = 1; i < argc; i++) {
                if (strncmp(argv[i], "-psn_", 5) != 0) {
                    [pyArgs addObject:[NSString stringWithUTF8String:argv[i]]];
                }
            }
            NSTask *task = [[NSTask alloc] init];
            task.executableURL = [NSURL fileURLWithPath:@"/usr/bin/python3"];
            task.arguments = pyArgs;
            task.environment = env;
            gServerTask = task;
            signal(SIGTERM, forwardChildSignal);
            signal(SIGINT, forwardChildSignal);
            NSError *err = nil;
            if (![task launchAndReturnError:&err]) {
                fprintf(stderr, "Failed to launch python3: %s\n", [[err localizedDescription] UTF8String]);
                return 1;
            }
            [task waitUntilExit];
            return task.terminationStatus;
        }

        NSApplication *app = [NSApplication sharedApplication];
        app.activationPolicy = readShowDockIcon()
            ? NSApplicationActivationPolicyRegular
            : NSApplicationActivationPolicyAccessory;
        MediaServeDelegate *delegate = [[MediaServeDelegate alloc] init];
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
EOF
  clang -O2 -fobjc-arc -framework Cocoa -o "$MACOS_DIR/MediaServe" "$TMP_M"
  rm -f "$TMP_M"

  TMP_AUTH="$(mktemp /tmp/mediaserve-auth.XXXXXX.m)"
  cat > "$TMP_AUTH" <<'EOF'
#import <Foundation/Foundation.h>
#import <LocalAuthentication/LocalAuthentication.h>

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        LAContext *ctx = [[LAContext alloc] init];
        NSString *reason = argc > 1 ? [NSString stringWithUTF8String:argv[1]] : @"authenticate for MediaServe";
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        __block BOOL ok = NO;
        __block NSString *errMsg = @"Authentication cancelled.";
        [ctx evaluatePolicy:LAPolicyDeviceOwnerAuthentication localizedReason:reason reply:^(BOOL success, NSError *error) {
            ok = success;
            if (error) errMsg = error.localizedDescription ?: errMsg;
            dispatch_semaphore_signal(sem);
        }];
        dispatch_semaphore_wait(sem, DISPATCH_TIME_FOREVER);
        if (!ok) {
            fprintf(stderr, "%s\n", [errMsg UTF8String]);
            return 1;
        }
    }
    return 0;
}
EOF
  clang -O2 -fobjc-arc -framework Foundation -framework LocalAuthentication -o "$MACOS_DIR/MediaServeAuth" "$TMP_AUTH"
  chmod +x "$MACOS_DIR/MediaServeAuth"
  rm -f "$TMP_AUTH"
else
  cat > "$MACOS_DIR/MediaServe" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
CONTENTS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$CONTENTS_DIR/Resources${PYTHONPATH:+:$PYTHONPATH}"
if [[ $# -eq 0 ]]; then
  exec /usr/bin/python3 -m mediaserve serve --open-admin
else
  exec /usr/bin/python3 -m mediaserve "$@"
fi
EOF
fi
chmod +x "$MACOS_DIR/MediaServe"

if command -v codesign >/dev/null 2>&1; then
  SIGN_ID="${CODESIGN_IDENTITY:-}"
  if [[ -z "$SIGN_ID" ]] && command -v security >/dev/null 2>&1; then
    SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Apple Development:/{print $2; exit}' || true)"
  fi
  if [[ -n "$SIGN_ID" ]]; then
    codesign --force --deep --sign "$SIGN_ID" "$APP_DIR" >/dev/null 2>&1 && echo "Signed with $SIGN_ID (stable TCC identity)" || codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1 || true
  else
    codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1 || true
  fi
fi

echo "Built $APP_DIR (v${VERSION})"
echo "Launch with: open \"$APP_DIR\"  (opens localhost Admin UI)"
echo "Or run headless: \"$MACOS_DIR/MediaServe\" serve"
