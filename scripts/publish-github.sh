#!/usr/bin/env bash
set -euo pipefail

# Publishes MediaServe to GitHub (public repo + tagged release) and creates/updates
# a public Homebrew tap repo (`homebrew-mediaserve`) with the exact release sha256.
#
# Prerequisites:
#   gh auth login
#
# Usage:
#   ./scripts/publish-github.sh [GITHUB_USER]

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(cat "$REPO_DIR/VERSION" | tr -d '[:space:]')"
TAG="v${VERSION}"

if ! gh auth status >/dev/null 2>&1; then
  echo "Error: GitHub CLI is not authenticated. Run 'gh auth login' first." >&2
  exit 1
fi

OWNER="${1:-$(gh api user --jq .login)}"
if [[ -z "$OWNER" ]]; then
  echo "Error: Could not determine GitHub username." >&2
  exit 1
fi

echo "==> Publishing ${OWNER}/mediaserve (${TAG})..."
cd "$REPO_DIR"

if ! gh repo view "${OWNER}/mediaserve" >/dev/null 2>&1; then
  gh repo create "${OWNER}/mediaserve" --public \
    --description "Read-only multi-root macOS web media browser, WebDAV server, and Apple TV client" \
    --source="$REPO_DIR" --remote=origin --push
else
  git remote get-url origin >/dev/null 2>&1 || git remote add origin "https://github.com/${OWNER}/mediaserve.git"
  git push -u origin main
fi

git push origin "$TAG"
if ! gh release view "$TAG" --repo "${OWNER}/mediaserve" >/dev/null 2>&1; then
  gh release create "$TAG" --repo "${OWNER}/mediaserve" --title "MediaServe ${TAG}" --notes-file "$REPO_DIR/CHANGELOG.md"
fi

TARBALL_URL="https://github.com/${OWNER}/mediaserve/archive/refs/tags/${TAG}.tar.gz"
echo "==> Fetching release tarball to compute sha256: $TARBALL_URL"
TMP_TGZ="$(mktemp /tmp/mediaserve-release.XXXXXX.tar.gz)"
curl -fsSL "$TARBALL_URL" -o "$TMP_TGZ"
SHA256="$(shasum -a 256 "$TMP_TGZ" | awk '{print $1}')"
rm -f "$TMP_TGZ"
echo "==> sha256: $SHA256"

TAP_REPO="${OWNER}/homebrew-mediaserve"
echo "==> Creating/updating Homebrew tap ${TAP_REPO}..."
TMP_TAP="$(mktemp -d /tmp/homebrew-mediaserve.XXXXXX)"
trap 'rm -rf "$TMP_TAP"' EXIT

if ! gh repo view "$TAP_REPO" >/dev/null 2>&1; then
  gh repo create "$TAP_REPO" --public --description "Homebrew tap for MediaServe"
  git -C "$TMP_TAP" init -b main
  git -C "$TMP_TAP" remote add origin "https://github.com/${TAP_REPO}.git"
else
  git clone "https://github.com/${TAP_REPO}.git" "$TMP_TAP"
fi

mkdir -p "$TMP_TAP/Formula"
sed \
  -e "s|https://github.com/OWNER/mediaserve|https://github.com/${OWNER}/mediaserve|g" \
  -e "s|v0\\.6\\.0|${TAG}|g" \
  -e "s|REPLACE_WITH_RELEASE_SHA256|${SHA256}|g" \
  "$REPO_DIR/Formula/mediaserve.rb" > "$TMP_TAP/Formula/mediaserve.rb"

cat > "$TMP_TAP/README.md" <<EOF
# Homebrew Tap for MediaServe

\`\`\`bash
brew tap ${OWNER}/mediaserve
brew install mediaserve
\`\`\`
EOF

git -C "$TMP_TAP" add -A
if ! git -C "$TMP_TAP" diff --cached --quiet; then
  git -C "$TMP_TAP" commit -m "mediaserve ${VERSION}"
  git -C "$TMP_TAP" push -u origin main
fi

echo ""
echo "Published!"
echo "  Repo:     https://github.com/${OWNER}/mediaserve"
echo "  Release:  https://github.com/${OWNER}/mediaserve/releases/tag/${TAG}"
echo "  Tap:      https://github.com/${TAP_REPO}"
echo "  Install:  brew tap ${OWNER}/mediaserve && brew install mediaserve"
