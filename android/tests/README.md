# Public core tests

`test_public_config.py` uses Python's standard `unittest` library. `run_core.py` compiles the actual public Android Java sources with JDK 17 and runs synthetic Java harnesses. Neither entry point accesses a phone, an account or a remote service.

| Group | Actual project code exercised | Fixture boundary |
|---|---|---|
| Semantic | `VoiceSemantic`, `VoiceIntent`, `TypedIntent` | Synthetic host callbacks/loopers and fake model results. Real JVM locks, same-thread re-entry and thread deadlock inspection. Includes original reply replay, stale completion, page context and numeric selection. |
| WeChat | `WechatConversationState`, `ReplyInbox`, `WechatReadAdapter`, `WechatContactCandidates`, `WechatProjection`, `WechatWire` | Generated messages/contact names, fake MCP responses, explicit injected phonetic keys. Exercises first/next page, partial coverage, identity verification, candidate confirmation, draft preservation, wrong account, time budgets and disabled concurrent submissions. No send API is called. |
| Study read-only | `WechatVoiceProvider`, `ConversationVoice`, `WechatVoice`, `WechatConversationState`, `WechatWritePolicy`, `WechatWire` | Synthetic Android/store/grant doubles; every sending entry must return `not_sent` without API/storage submission. A JVM URL handler captures HTTP locally, proving final transport denial without opening real sockets. Checks preserved reads and legacy grants, read-only new scopes and immutable allowlists. |
| Logger | `VoiceIssueLog` | Real temporary files plus an Android `Context` test double. Covers redaction, bounded output, event deduplication, retention and writer failure isolation. POSIX-only tests additionally cover 0700/0600, symlink rejection and queue saturation. |

`fixtures/semantic/com/rayneo/...` and `fixtures/semantic/de/robv/...` contain independently implemented **test shapes**, not vendor/Xposed implementations. They are not compiled into either APK. `fixtures/logger/android/content/Context.java` is likewise a test double. These files only expose the methods the test needs and have no Android framework behavior outside the fixture.

The WeChat and study groups compile against SDK 35. Host JVM execution uses injected phonetic functions; it does not prove Android ICU behavior on a physical phone. Source fixtures make explicit that every name, ID and conversation body is synthetic. Study builds must not produce submission snapshots, including concurrent explicit requests. `fixtures/study/android` contains minimal framework test doubles, never packaged into the app.

The runner accepts a local `org.json:json:20250517` JAR and requires SHA256 `3ea61b2a06e31edf1c91134fe9106b0ebb16628be169f3db75bc7a2b06b45796`. This test-only dependency is [Public Domain](https://github.com/stleary/JSON-java/blob/20250517/LICENSE). No JAR or test environment is vendored. See `../README.md` for invocation.

Passing tests establish the stated local logic. They do not claim real model semantic accuracy, a live OAuth grant, Bluetooth delivery, vendor compatibility outside builds 554/579, or an answer displayed on the glasses.
