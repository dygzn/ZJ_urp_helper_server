#!/usr/bin/env bash
# Build off-server. Only the reviewed protocol sources enter this module.
set -euo pipefail
cd "$(dirname "$0")"
revision=f0171e6e07453574a837054819e4123b3a856f78
dest=${OUT_DIR:-"$PWD/dist"}
mkdir -p "$dest"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
src=${V5_SOURCE:-"$tmp/upstream"}
if [[ ! -d "$src" ]]; then
    git init -q "$src"
    git -C "$src" fetch --depth=1 https://github.com/hygkui/v5vpn-rea-client.git "$revision"
fi
mkdir -p "$tmp/build/internal/protocol"
for file in auth client cookie_transport models text; do
    git -C "$src" show "$revision:internal/protocol/$file.go" > "$tmp/build/internal/protocol/$file.go"
done
for file in NOTICE LICENSE DISCLAIMER.md; do
    git -C "$src" show "$revision:$file" > "$dest/$file"
done
cp tls.go.in "$tmp/build/internal/protocol/tls.go"
cp go.mod go.sum ./*.go "$tmp/build/"
export GOWORK=off CGO_ENABLED=0
(
    cd "$tmp/build"
    go mod download golang.org/x/text
    go mod verify
    go test ./...
    GOOS=linux GOARCH=amd64 go vet ./...
    GOOS=linux GOARCH=amd64 go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w' -o "$dest/urp-v5vpn" .
    install -m 0644 "$(go list -m -f '{{.Dir}}' golang.org/x/text)/LICENSE" "$dest/LICENSE-x-text"
    install -m 0644 "$(go env GOROOT)/LICENSE" "$dest/LICENSE-Go"
)
cp urp-v5vpn.service "$dest/"
