"""Command-line interface for mediaserve."""
from __future__ import annotations

import argparse
import getpass
import json
import plistlib
import signal
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

from . import __version__
from . import cache as cache_mod
from .cache import FFMPEG_INSTALL_HINT
from .config import (
    MountConfig,
    RootConfig,
    default_config_path,
    default_log_dir,
    load_config,
    save_config,
)
from .mounts import create_mount_provider, inspect_path
from .privacy import hash_passcode, normalize_hidden_path
from .server import MediaServeHTTPServer


def _write_launch_agent(
    program_args: list[str],
    label: str = "dev.mediaserve.agent",
    working_dir: Path | None = None,
) -> Path:
    log_dir = default_log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = str(log_dir / "mediaserve.log")
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_data: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": program_args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": log_file,
        "StandardErrorPath": log_file,
    }
    if working_dir is not None:
        plist_data["WorkingDirectory"] = str(working_dir)
    with plist_path.open("wb") as fh:
        plistlib.dump(plist_data, fh)
    return plist_path


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    host = args.host or cfg.host or "127.0.0.1"
    port = args.port or cfg.port or 8770
    try:
        server = MediaServeHTTPServer((host, port), config_path=cfg_path)
    except OSError as exc:
        if args.open_admin:
            webbrowser.open(f"http://{host}:{port}/_admin")
            return 0
        sys.stderr.write(f"[mediaserve] could not bind http://{host}:{port}: {exc}\n")
        return 1

    def handle_signal(signum, _frame):
        if signum == signal.SIGHUP:
            sys.stderr.write("[mediaserve] reloading config (SIGHUP)\n")
            sys.stderr.flush()
            server.reload_config()
            return
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, handle_signal)

    sys.stderr.write(
        f"[mediaserve v{__version__}] listening on http://{host}:{port} "
        f"(admin: http://{host}:{port}/_admin, roots={len(server.list_runtimes())}, config={cfg_path})\n"
    )
    if not cache_mod.FFMPEG_BIN:
        sys.stderr.write(
            f"[mediaserve] NOTE: ffmpeg not found — video thumbnails and legacy video transcoding (.wmv/.rm/.avi) "
            f"are paused. Install with `{FFMPEG_INSTALL_HINT}` and restart MediaServe to enable them.\n"
        )
    sys.stderr.flush()
    if args.open_admin:
        webbrowser.open(f"http://{host}:{port}/_admin")
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    if args.json:
        out = []
        for r in cfg.roots:
            st = create_mount_provider(r).status()
            out.append({"config": r.to_dict(), "status": st})
        print(json.dumps({
            "config_path": str(cfg_path),
            "host": cfg.host,
            "port": cfg.port,
            "ffmpeg_available": bool(cache_mod.refresh_ffmpeg()),
            "roots": out,
        }, indent=2))
        return 0
    if not cfg.roots:
        print(f"No roots configured in {cfg_path}. Use `mediaserve add <slug> <path>` or open /_admin.")
        return 0
    for r in cfg.roots:
        st = create_mount_provider(r).status()
        enc = " (enc)" if r.mount.encrypted else ""
        print(f"{r.slug:16} [{st['state']:17}] cache={r.cache_mode:9} {r.mount.type}{enc:6} {r.path}")
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    detected = inspect_path(args.path)
    mount_dict = detected["mount"]
    if args.image:
        mount_dict["image_path"] = args.image

    rc = RootConfig(
        slug=args.slug,
        label=args.label or detected["suggested_label"] or args.slug,
        path=args.mount_point or detected["path"],
        cache_mode=args.cache_mode or detected["cache_mode"],
        thumbs_enabled=not args.no_thumbs,
        show_hidden_default=args.show_hidden,
        allowed_users=[u.strip() for u in (args.allow_user or []) if u.strip()],
        mount=MountConfig.from_dict(mount_dict),
    )
    cfg.upsert_root(rc)
    save_config(cfg, cfg_path)
    enc = ", encrypted" if rc.mount.encrypted else ""
    print(f"Saved root {rc.slug!r} (deduced: {rc.mount.type}{enc}, cache={rc.cache_mode}) -> {rc.path}")
    print(f"Config: {cfg_path}")
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    if not cfg.remove_root(args.slug):
        sys.stderr.write(f"Root {args.slug!r} not found.\n")
        return 1
    save_config(cfg, cfg_path)
    print(f"Removed root {args.slug!r} from {cfg_path}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    targets = [cfg.get_root(args.slug)] if args.slug else cfg.roots
    if args.slug and targets[0] is None:
        sys.stderr.write(f"Root {args.slug!r} not found.\n")
        return 1
    for r in targets:
        assert r is not None
        st = create_mount_provider(r).status()
        print(f"{r.slug}: {st['state']} — {st['message']}")
    return 0


def _cmd_mount(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    rc = cfg.get_root(args.slug)
    if rc is None:
        sys.stderr.write(f"Root {args.slug!r} not found.\n")
        return 1
    prov = create_mount_provider(rc)
    pw = ""
    if rc.mount.encrypted and not prov.is_available():
        pw = getpass.getpass(f"Passphrase for {rc.slug}: ")
    code, payload = prov.mount(pw)
    print(json.dumps(payload))
    return 0 if code == 200 else 1


def _cmd_unmount(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    rc = cfg.get_root(args.slug)
    if rc is None:
        sys.stderr.write(f"Root {args.slug!r} not found.\n")
        return 1
    code, payload = create_mount_provider(rc).unmount()
    print(json.dumps(payload))
    return 0 if code == 200 else 1


def _cmd_inspect(args: argparse.Namespace) -> int:
    print(json.dumps(inspect_path(args.path), indent=2))
    return 0


def _cmd_reset_passcode(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    rc = cfg.get_root(args.slug)
    if rc is None:
        sys.stderr.write(f"Root {args.slug!r} not found.\n")
        return 1
    if args.clear:
        rc.hidden_passcode_hash = ""
        save_config(cfg, cfg_path)
        print(f"Cleared hidden-items passcode for {rc.slug!r}.")
        return 0
    pw1 = getpass.getpass(f"New hidden-items passcode for {rc.slug} (min 4 chars, empty to clear): ")
    if not pw1:
        rc.hidden_passcode_hash = ""
        save_config(cfg, cfg_path)
        print(f"Cleared hidden-items passcode for {rc.slug!r}.")
        return 0
    if len(pw1) < 4:
        sys.stderr.write("Passcode must be at least 4 characters.\n")
        return 1
    pw2 = getpass.getpass("Confirm passcode: ")
    if pw1 != pw2:
        sys.stderr.write("Passcodes do not match.\n")
        return 1
    rc.hidden_passcode_hash = hash_passcode(pw1)
    save_config(cfg, cfg_path)
    print(f"Updated hidden-items passcode for {rc.slug!r}.")
    return 0


def _cmd_hide(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    cfg = load_config(cfg_path)
    rc = cfg.get_root(args.slug)
    if rc is None:
        sys.stderr.write(f"Root {args.slug!r} not found.\n")
        return 1
    norm = normalize_hidden_path(args.rel_path)
    if not norm:
        sys.stderr.write("Invalid relative path.\n")
        return 1
    cur = [normalize_hidden_path(x) for x in rc.hidden_paths if normalize_hidden_path(x)]
    if args.command == "hide":
        if norm not in cur:
            cur.append(norm)
        action = "Hidden"
    else:
        cur = [x for x in cur if x != norm]
        action = "Unhidden"
    rc.hidden_paths = sorted(cur)
    save_config(cfg, cfg_path)
    print(f"{action} {norm!r} in root {rc.slug!r}.")
    return 0


def _cmd_install_agent(args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    sys_app = Path("/Applications/MediaServe.app/Contents/MacOS/MediaServe")
    usr_app = Path.home() / "Applications" / "MediaServe.app" / "Contents" / "MacOS" / "MediaServe"
    app_exec = sys_app if sys_app.is_file() else usr_app
    if args.use_app and app_exec.is_file():
        prog = [str(app_exec), "serve"]
    else:
        prog = ["/usr/bin/python3", "-m", "mediaserve", "serve"]
    plist = _write_launch_agent(prog, label=args.label, working_dir=repo_root)
    print(f"Wrote LaunchAgent: {plist}")
    print(f"Load with: launchctl bootstrap gui/$(id -u) {plist}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mediaserve", description="Multi-root read-only web media & file browser.")
    p.add_argument("--version", action="version", version=f"mediaserve {__version__}")
    p.add_argument("--config", help="Override path to config.json")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("serve", help="Run the HTTP server on localhost")
    sp.add_argument("--host", default=None)
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--open-admin", action="store_true", help="Open localhost Admin UI in browser")
    sp.set_defaults(func=_cmd_serve)

    sp = sub.add_parser("list", help="List configured roots and live status")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=_cmd_list)

    sp = sub.add_parser("add", help="Add or update a root (auto-deduces local / sparsebundle / APFS & encryption)")
    sp.add_argument("slug", help="URL slug (e.g. ext, photos)")
    sp.add_argument("path", help="Folder, mounted volume, or .sparsebundle/.dmg path")
    sp.add_argument("--label", help="Display label")
    sp.add_argument("--mount-point", help="Override mount point path")
    sp.add_argument("--image", help="Override backing .sparsebundle/.dmg path")
    sp.add_argument("--cache-mode", choices=["on_root", "ephemeral", "local"])
    sp.add_argument("--allow-user", action="append", help="Allow specific proxy auth user (repeatable)")
    sp.add_argument("--no-thumbs", action="store_true")
    sp.add_argument("--show-hidden", action="store_true")
    sp.set_defaults(func=_cmd_add)

    sp = sub.add_parser("remove", help="Remove a root from config.json")
    sp.add_argument("slug")
    sp.set_defaults(func=_cmd_remove)

    sp = sub.add_parser("status", help="Show mount status for all roots or one root")
    sp.add_argument("slug", nargs="?")
    sp.set_defaults(func=_cmd_status)

    sp = sub.add_parser("mount", help="Mount a root from the CLI")
    sp.add_argument("slug")
    sp.set_defaults(func=_cmd_mount)

    sp = sub.add_parser("unmount", help="Unmount a root from the CLI")
    sp.add_argument("slug")
    sp.set_defaults(func=_cmd_unmount)

    sp = sub.add_parser("inspect", help="Auto-deduce storage type, encryption, and UUIDs for a path")
    sp.add_argument("path")
    sp.set_defaults(func=_cmd_inspect)

    sp = sub.add_parser("reset-passcode", help="Set or clear the hidden-items passcode for a root from Terminal")
    sp.add_argument("slug")
    sp.add_argument("--clear", action="store_true", help="Clear the passcode without prompting")
    sp.set_defaults(func=_cmd_reset_passcode)

    sp = sub.add_parser("hide", help="Hide a relative file or folder path in MediaServe")
    sp.add_argument("slug")
    sp.add_argument("rel_path")
    sp.set_defaults(func=_cmd_hide)

    sp = sub.add_parser("unhide", help="Unhide a relative file or folder path in MediaServe")
    sp.add_argument("slug")
    sp.add_argument("rel_path")
    sp.set_defaults(func=_cmd_hide)

    sp = sub.add_parser("install-agent", help="Write a macOS LaunchAgent plist")
    sp.add_argument("--label", default="dev.mediaserve.agent")
    sp.add_argument("--use-app", action="store_true", help="Point LaunchAgent at ~/Applications/MediaServe.app")
    sp.set_defaults(func=_cmd_install_agent)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
