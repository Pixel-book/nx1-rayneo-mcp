# Android third-party provenance

| Component | Use | License/source | Included here |
|---|---|---|---|
| OpenMinis/scrcpy-skilled `UiDump` and `UiService` | Adapted display selection, accessibility traversal and service lifecycle in `companion/.../SnapshotReceiver.java` and `UiService.java` | MIT; local upstream revision `94fbf7dfcc15bbe4e636117bc140709f2babf4ba`; [repository license](https://github.com/OpenMinis/scrcpy-skilled/blob/94fbf7dfcc15bbe4e636117bc140709f2babf4ba/LICENSE) | Adapted portions with attribution; [complete MIT notice](third_party/scrcpy-skilled-MIT.txt). No upstream binaries. |
| Xposed API 82 | Module compilation only; loaded framework supplies it at runtime | Apache-2.0; [upstream notice](https://github.com/rovo89/XposedBridge/blob/master/NOTICE.txt), [API usage](https://github.com/rovo89/XposedBridge/wiki/Using-the-Xposed-Framework-API) | Public download URL and checksum in `dependencies.json`; JAR not vendored or packaged into APK. |
| Android SDK platform 35 | Android and `org.json` compile API; runtime classes come from Android | [Android SDK terms](https://developer.android.com/studio/terms) and applicable component notices | User-supplied toolchain only; no Android framework implementation copied. |
| Android Build Tools 36.0.0 | AAPT2, D8, ZIP alignment; user's APK signer | [Android SDK terms](https://developer.android.com/studio/terms) and applicable component notices | User-supplied tools only. |
| JDK 17 | Java compiler and D8 execution | License of the user's JDK distribution | User-supplied toolchain only. |
| `org.json:json:20250517` | JSON implementation for host JVM tests only | [Public Domain](https://github.com/stleary/JSON-java/blob/20250517/LICENSE) | User-supplied, digest-verified JAR; not vendored or packaged in APK. Android runtime supplies its own platform JSON API. |

The original RayNeo app and firmware are separate proprietary products and are not included. Public package names, certificate fingerprints and compatibility symbols identify the independently installed target; they are not copies of its implementations. No proprietary SDK, original APK, native library or decompilation output is required to build these sources.

ARC MCP, OpenRayneo, Whisper and scrcpy binaries are not dependencies of these two Android builds and are not included. This file describes only the Android subtree; the repository's other components have their own dependency notices.
