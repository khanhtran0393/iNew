# Private VieNeu v3 Turbo CPU implementation

Pinned official source and Apache 2.0 LICENSE are recorded in UPSTREAM-MANIFEST.json.
Upstream model math, prompt layout, sampling and decoding are unchanged. Local
adaptations scope helper imports, bridge the installed real Rust G2P wrapper's
return shape, and forward an explicit local codec directory. GPU services,
legacy modes and model weights are not included. The outer iNew compatibility
facade preserves the existing API and applies requested speed using FFmpeg.
