#!/bin/bash
# Build "Media Preview Node.app", the menu bar icon of the macOS nodes, and zip it, on an Apple silicon Mac with Swift.
#
# Usage: nodes/macos/icon/build-icon.sh [<version>] [<output folder>]
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
# A development version like 5.8.0.dev3 is shown as 5.8.0: a bundle version is numbers only.
version="$(printf '%s' "${1:-}" | grep -oE '^[0-9]+\.[0-9]+\.[0-9]+' || echo 0.0.0)"
out="${2:-$here/../../../dist}"
mkdir -p "$out"
out="$(cd "$out" && pwd)"
app="$out/Media Preview Node.app"
zip="$out/media-preview-node-icon-macos.zip"

build=(swift build -c release --arch arm64 --package-path "$here")
"${build[@]}"
binary="$("${build[@]}" --show-bin-path)/MediaPreviewNode"

rm -rf "$app" "$zip"
mkdir -p "$app/Contents/MacOS"
cp "$binary" "$app/Contents/MacOS/MediaPreviewNode"
cp "$here/Info.plist" "$app/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$version" "$app/Contents/Info.plist"
plutil -replace CFBundleVersion -string "$version" "$app/Contents/Info.plist"
# Ad hoc, over the whole bundle: Apple silicon runs nothing unsigned.
codesign --force --sign - "$app"
codesign --verify --strict "$app"
ditto -c -k --keepParent "$app" "$zip"
echo "Built $zip (version $version)."
