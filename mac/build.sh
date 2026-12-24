#!/bin/bash
# Builds dist/skillctl.app and dist/skillctl-mac.zip. Runs on macOS and needs the Xcode command line tools.
# Usage: mac/build.sh [version]
set -euo pipefail
cd "$(dirname "$0")/.."
version=${1:-0.0.0}
app=dist/skillctl.app
inside=$app/Contents/Resources
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
rm -rf dist
mkdir -p "$app/Contents/MacOS" "$inside/skillctl"

# --- the window, for both kinds of Mac
for arch in arm64 x86_64; do
  swiftc -O -swift-version 5 -target "$arch-apple-macos13.0" -o "$work/skillctl-$arch" mac/main.swift
done
lipo -create "$work"/skillctl-* -output "$app/Contents/MacOS/skillctl"

# --- a Python of its own, so that nothing has to be installed: https://github.com/astral-sh/python-build-standalone
python=3.13.14 release=20260718
fetch() {   # architecture, sha256
  local name="cpython-$python+$release-$1-apple-darwin-install_only_stripped.tar.gz"
  curl -fsSL --retry 5 -o "$work/$1.tgz" "https://github.com/astral-sh/python-build-standalone/releases/download/$release/${name/+/%2B}"
  echo "$2  $work/$1.tgz" | shasum -a 256 -c - >/dev/null
  mkdir "$work/$1"
  tar xzf "$work/$1.tgz" -C "$work/$1"
}
fetch aarch64 06469835e1b0f73bcdb6c498a1d60ce579cc43a980754490a6f1e30062f43850
fetch x86_64 93ec3863e3265ed87382a9216d2e973b47ab7ef330b496c0249bfc2bfc164cee
mkdir -p "$inside/python/bin"
lipo -create "$work/aarch64/python/bin/python3.13" "$work/x86_64/python/bin/python3.13" -output "$inside/python/bin/python3.13"
mkdir -p "$inside/python/lib"
cp -R "$work/aarch64/python/lib/python3.13" "$inside/python/lib/"
(   # what the panel does not need
  cd "$inside/python/lib/python3.13"
  rm -rf test idlelib tkinter turtledemo turtle.py ensurepip pydoc_data site-packages/* config-3.13-darwin
  rm -f lib-dynload/_tkinter.* lib-dynload/_dbm.*   # the only parts that exist for one kind of Mac only
  find . -name __pycache__ -prune -exec rm -rf {} +
)

# --- skillctl itself
cp skillctl.py panel.html "$inside/skillctl/"
# compiled in advance: the app must not change itself, and starts faster
"$inside/python/bin/python3.13" -I -m compileall -q --invalidation-mode unchecked-hash "$inside/python/lib/python3.13" "$inside/skillctl"

# --- icon, version, signature
mkdir "$work/icon.iconset"
for size in 16 32 128 256 512; do
  sips -z $size $size mac/icon.png --out "$work/icon.iconset/icon_${size}x$size.png" >/dev/null
  sips -z $((size * 2)) $((size * 2)) mac/icon.png --out "$work/icon.iconset/icon_${size}x$size@2x.png" >/dev/null
done
iconutil -c icns "$work/icon.iconset" -o "$inside/icon.icns"
cp mac/Info.plist "$app/Contents/Info.plist"
plutil -replace CFBundleShortVersionString -string "$version" "$app/Contents/Info.plist"
plutil -replace CFBundleVersion -string "$version" "$app/Contents/Info.plist"
# Without a paid Apple developer account this is not a name that macOS knows, but it shows that nothing was changed later on
codesign --force --sign - "$inside/python/bin/python3.13"
codesign --force --sign - "$app"
codesign --verify --deep --strict "$app"
ditto -c -k --keepParent "$app" dist/skillctl-mac.zip
du -sh "$app" dist/skillctl-mac.zip
