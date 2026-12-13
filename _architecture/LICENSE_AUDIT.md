# License Audit

Default policy: clean-room implementation only until every referenced file license is reviewed locally.

## Bundled third-party native components

| Component | Licence | Pinned build | Where the pin lives | Licence text in the app |
| --- | --- | --- | --- | --- |
| llama.cpp (`llama-server` and its shared libraries), ggml-org/llama.cpp | MIT, "Copyright (c) 2023-2026 The ggml authors" | `b12774`, upstream release archive for macOS arm64, sha256 `70311c4751ed3221e63f47769327dd088d7400f76dcfb81c66ec843db165814d` | `packaging/engine/llama-cpp.json` (archive and per-file sha256) | `runtime/bin/LICENSE.llama-cpp`, copied unchanged from the archive |

Reviewed 2026-12-09 from the licence file inside the pinned archive. The binaries are used as built upstream;
Mucaro does not modify or relink them. The Linux x86-64 archive pinned in the same file is used only by the
engine certification job and is not distributed. No model weights are bundled.
