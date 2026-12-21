class Mediaserve < Formula
  desc "Multi-root macOS web media browser with labels, Finder tags, fast search, WebDAV & tvOS backend"
  homepage "https://github.com/marqueymarc/mediaserve"
  url "https://github.com/marqueymarc/mediaserve/archive/refs/tags/v0.9.0.tar.gz"
  sha256 "REPLACE_WITH_RELEASE_SHA256"
  license "MIT"

  depends_on :macos
  depends_on "ffmpeg" => :recommended

  def install
    libexec.install "mediaserve", "assets", "scripts", "contrib", "VERSION"
    (bin/"mediaserve").write <<~EOS
      #!/usr/bin/env bash
      set -euo pipefail
      export PYTHONPATH="#{libexec}${PYTHONPATH:+:$PYTHONPATH}"
      exec /usr/bin/python3 -m mediaserve "$@"
    EOS
    chmod 0755, bin/"mediaserve"
  end

  service do
    run [opt_bin/"mediaserve", "serve"]
    keep_alive true
    working_dir var
    log_path var/"log/mediaserve.log"
    error_log_path var/"log/mediaserve.log"
  end

  def caveats
    <<~EOS
      Start the background server at login with:
        brew services start mediaserve

      Or build the native macOS menu-bar/Dock app (/Applications/MediaServe.app):
        #{opt_libexec}/scripts/build-app.sh

      Open the localhost Admin UI at:
        http://127.0.0.1:8770/_admin
    EOS
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/mediaserve --version")
  end
end
