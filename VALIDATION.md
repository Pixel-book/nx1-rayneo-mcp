# Public snapshot validation

Verified the parameterized public sources on 2026-12-13 (Asia/Shanghai).

| Check | Actual result | Limit |
| --- | --- | --- |
| Android compilation | 0.5.3-public companion built and ZIP-aligned. Unchanged module 0.3.4-public checked by hash | Unsigned and unconfigured |
| Android configuration | 5 Python configuration checks passed | Not runtime OAuth enrollment |
| Android core behavior | 1,924 distinct checks of voice, read-only messaging, state and diagnostics | Includes the unchanged logger suite. No real messages or glasses interaction |
| Network decisions | 50 JVM checks, two-host failure policy, cooldown, network changes and restricted routes | No live radio switching |
| Server on Ubuntu | 257 tests, 256 passed, 1 optional MCP SDK test skipped | Pre-local-todo-sync Ubuntu baseline; re-run pending for new local-first relay test |
| Device readers on Ubuntu | 113 tests passed | Pre-local-todo-sync Ubuntu baseline; re-run pending for new local todo hub tests |
| Server on Windows | 259 tests, 256 passed, 3 skipped | Includes `local_first`/`auto_local_first` relay coordination and unbound pre-write retry; POSIX and optional SDK checks skipped |
| Device readers on Windows | 121 tests, 116 passed, 5 skipped | Includes phone-local bidirectional todo hub, binding adoption/reconcile & loopback auth; POSIX checks skipped |
| Publication | Gitleaks and checks for personal data and private artifacts | Review scope limited to public source files |

See `android/PUBLIC_BUILD_VERIFICATION.json`, `android/PUBLIC_CORE_TEST_VERIFICATION.json`, `device/PUBLIC_OFFLINE_VERIFICATION.json` and `device/PUBLIC_NETWORK_DIAGNOSTICS_VERIFICATION.json` and `server/verification.json` for component detail. CI runs the public Python suites without device credentials. Android core tests require the documented local SDK, JDK and digest-verified JSON test dependency.

The private deployment separately demonstrated authenticated ChatGPT reads of incidents and lifelog, and private issue creation/annotation/readback. Private receipts, account IDs and content are intentionally not published. That does not prove a new installation works before enrollment and hardware testing.

Real mobile stalls, a full three-hour class, manual VPN reconnect, overnight standby and whole-device reboot still require field validation. The public build does not include private deployment credentials.
