#!/usr/bin/env bash
set -euo pipefail

VERSION=1.17.2
case "$(uname -m)" in
    x86_64) ARCH=amd64 ;;
    aarch64|arm64) ARCH=arm64 ;;
    *) echo "Terraform: CPU-arkitekturen understøttes ikke." >&2; exit 1 ;;
esac
DEST="${TF_INSTALL_DIR:-/usr/local/bin}"
WORK=$(mktemp -d)
trap 'rm -f "$WORK/archive.zip" "$WORK/SHA256SUMS" "$WORK/terraform"; rmdir "$WORK"' EXIT

BASE="https://releases.hashicorp.com/terraform/$VERSION"
ARCHIVE="terraform_${VERSION}_linux_${ARCH}.zip"
curl -fsSL "$BASE/$ARCHIVE" -o "$WORK/archive.zip"
curl -fsSL "$BASE/terraform_${VERSION}_SHA256SUMS" -o "$WORK/SHA256SUMS"
python3 - "$WORK" "$ARCHIVE" <<'PY'
import hashlib
from pathlib import Path
import sys
import zipfile

work = Path(sys.argv[1])
expected = next(line.split()[0] for line in (work / "SHA256SUMS").read_text().splitlines()
                if line.split()[-1].lstrip("*") == sys.argv[2])
if hashlib.sha256((work / "archive.zip").read_bytes()).hexdigest() != expected:
    raise SystemExit("Terraform-download: SHA256 stemmer ikke.")
with zipfile.ZipFile(work / "archive.zip") as archive:
    (work / "terraform").write_bytes(archive.read("terraform"))
PY
install -d "$DEST"
install -m 0755 "$WORK/terraform" "$DEST/terraform"
"$DEST/terraform" version
