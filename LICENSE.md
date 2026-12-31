# Licensing Notice (Multi-Component Repository)

This repository is a multi-component Docker image build collection and is **not** governed by a single repository-wide open-source license. Different directories and bundled components are subject to different licenses and upstream notices as specified below.

## Per-Directory Licensing Summary

| Path / Scope | License | Notes & Notices |
|---|---|---|
| Aiursoft-authored Dockerfiles, build scripts, and first-party services (`AsrApi`, `ClickHouseAppLogErrorMonitor`, `CloudflareAnalyticsCollector`, `FolderAgent`, `Gateway`, `MarkItDown`, `PySyncer`, `SwarmWatchDog`, `WhisperX`, and root build configs) | **MIT License** (text below) | Copyright (c) 2026 Aiursoft |
| `Shepherd140Fixed/` | **MIT License** | Copyright (c) 2017 Martin Honermeyer; see [`Shepherd140Fixed/LICENSE`](Shepherd140Fixed/LICENSE) |
| `RmsScanner/` | **Excluded from MIT — see [`RmsScanner/SOURCE-NOTICES.md`](RmsScanner/SOURCE-NOTICES.md)** | Contains imported code referencing upstream academic work (<https://github.com/zhenngbolun/Learnbale_Bandpass_Filter>) without an upstream open-source license. Explicitly **excluded** from the MIT grant below; **no redistribution authorization is granted** by this repository. |
| Container base image layers and runtime packages installed during `docker build` | Respective upstream licenses | Each built container image includes third-party OS, Python, Node.js, Go, and ML runtime packages governed by their own upstream licenses. |

---

## MIT License (Aiursoft First-Party Files Only — `RmsScanner/` Excluded)

The following MIT License applies **solely** to Aiursoft's original Dockerfiles, scripts, and first-party service code authored by Aiursoft in this repository. It explicitly **excludes** `RmsScanner/` (governed by [`RmsScanner/SOURCE-NOTICES.md`](RmsScanner/SOURCE-NOTICES.md)) and does **not** supersede or relicense any third-party components (`Shepherd140Fixed/`), upstream models/weights, or base image layers.

Copyright (c) 2026 Aiursoft

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
