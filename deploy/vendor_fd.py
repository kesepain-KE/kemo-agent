"""Vendor pinned fd release assets for offline file-space search."""
from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import tarfile
import urllib.request
import zipfile


VERSION = "10.5.2"
PREFIX = "run/infra/fd_assets"
DESTINATION = Path(__file__).resolve().parents[1] / PREFIX
ASSETS = {
    "windows-x64": ("x86_64-pc-windows-msvc.zip", "7edac75ef96b7e9a01ebb251a21ee86ea365a09adcfb865f1ec3346a906153b6"),
    "windows-x86": ("i686-pc-windows-msvc.zip", "71f6a859426fa23807d3c962114ceef3e57a20db0b85669c3c5c1a514cd67651"),
    "windows-arm64": ("aarch64-pc-windows-msvc.zip", "0ee570ad513e6e1909642dbd79bf7177cf3457652e912c27726582c0f49df86e"),
    "linux-x64": ("x86_64-unknown-linux-musl.tar.gz", "7e2d07fa2b8807642aaec67b7e2972a9fbe4db26fcb340a7372392db42b26694"),
    "linux-arm64": ("aarch64-unknown-linux-musl.tar.gz", "63ea52cb31586e6d98efa2f06d73d542f16c7d0c4af0f07b579aaf9714cf907a"),
    "darwin-x64": ("x86_64-apple-darwin.tar.gz", "0f02e6000a8c896cd254cf4dccc7da1e604e77a32c6783609eed5e4cb07785e3"),
    "darwin-arm64": ("aarch64-apple-darwin.tar.gz", "81bf98a16d3d7230e4a9123fcede243d71ea31a577113476ed43f1cdf4773162"),
}
LICENSES = ("LICENSE-MIT", "LICENSE-APACHE")
EXECUTABLES = tuple(f"{PREFIX}/{target}/fd" for target in ASSETS if not target.startswith("windows-"))
REQUIRED = frozenset(EXECUTABLES) | {
    *(f"{PREFIX}/{target}/fd.exe" for target in ASSETS if target.startswith("windows-")),
    *(f"{PREFIX}/{name}" for name in (*LICENSES, "README.md")),
}


def vendor(target: str) -> None:
    suffix, checksum = ASSETS[target]
    asset = f"fd-v{VERSION}-{suffix}"
    url = f"https://github.com/sharkdp/fd/releases/download/v{VERSION}/{asset}"
    with urllib.request.urlopen(url, timeout=60) as response:
        raw = response.read()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError(f"fd release checksum mismatch: {target}")

    is_zip = suffix.endswith(".zip")
    name = "fd.exe" if is_zip else "fd"
    if is_zip:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            prefix = asset.removesuffix(".zip")
            binary = archive.read(f"{prefix}/{name}")
            licenses = {item: archive.read(f"{prefix}/{item}") for item in LICENSES}
    else:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            prefix = asset.removesuffix(".tar.gz")
            member = archive.getmember(f"{prefix}/{name}")
            executable = archive.extractfile(member) if member.isfile() else None
            if executable is None:
                raise ValueError(f"fd release is missing the executable: {target}")
            with executable:
                binary = executable.read()
            licenses = {}

    path = DESTINATION / target / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(binary)
    if os.name != "nt" and not is_zip:
        path.chmod(0o755)
    for filename, content in licenses.items():
        (DESTINATION / filename).write_bytes(content.replace(b"\r\n", b"\n"))
    print(f"Vendored fd {VERSION}: {target}", flush=True)


if __name__ == "__main__":
    for target in ASSETS:
        vendor(target)
