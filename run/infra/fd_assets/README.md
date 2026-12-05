# Bundled fd

This directory contains `fd` v10.5.2 by sharkdp and contributors for offline
file-space search. The upstream source and matching binaries are published at
https://github.com/sharkdp/fd/releases/tag/v10.5.2 under MIT or Apache-2.0.

`python -B deploy/vendor_fd.py` reproduces the binaries and licenses using the
upstream archive checksums. Unix binaries are shipped with mode `0755`.
