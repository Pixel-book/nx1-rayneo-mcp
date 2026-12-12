# Public snapshot validation

Verified on 2026-12-13 (Asia/Shanghai). These results refer to the parameterized public sources, not to unmodified private deployment files.

| Check | Actual result | Limit |
| --- | --- | --- |
| Android compilation | Module 0.3.4-public and companion 0.5.1-public compiled, dexed and ZIP-aligned | Unsigned, placeholder endpoints/trust pins; not installed |
| Android configuration | 5 Python configuration checks passed | Not runtime OAuth enrollment |
| Android core behavior | 1,796 distinct assertions across voice lock/context/navigation, contact/read/inbox/protocol/state, and issue logging | Synthetic model/API shapes and local message fixtures, no real contacts, sends, Bluetooth or lens |
| Android core platforms | Windows 1,255 assertions including 27 logger payload checks; Ubuntu full logger 568 assertions | Count above avoids double-counting those 27 logger checks; Windows skips POSIX filesystem suite |
| Server on Ubuntu | 232 tests executed; 231 passed, 1 optional MCP SDK test skipped | Isolated temp directory, no production data or device operations |
| Device readers on Ubuntu | 75 tests passed | Synthetic caches and files; native libmdbx public C rebuild not repeated here |
| Server on Windows | 232 tests executed; 229 passed, 3 environment-dependent skips | Ubuntu result above covers POSIX behavior |
| Device readers on Windows | 75 tests executed; 74 passed, 1 Linux-only skip | Ubuntu result above covers the skipped test |
| Secret/privacy review | Gitleaks v8.30.1 plus known-personal-value/file-type review; no unreviewed findings | Six scanner matches were verified source/dependency SHA256 values or a recomputed synthetic-account digest |

See `android/PUBLIC_BUILD_VERIFICATION.json`, `android/PUBLIC_CORE_TEST_VERIFICATION.json`, `device/PUBLIC_DEVICE_VERIFICATION.json` and `server/verification.json` for component detail. CI runs the public Python suites without device credentials. Android core tests require the documented local SDK, JDK and digest-verified JSON test dependency.

The private deployment separately demonstrated authenticated ChatGPT reads of incidents and lifelog, and private issue creation/annotation/readback. Private receipts, account IDs and content are intentionally not published. That does not prove a new installation works before enrollment and hardware testing.

Remaining hardware acceptance includes loading the latest module after the official app can safely restart, current-build previous-page/contact-selection voice flows on the lens, a continuous three-hour class, whole-device reboot, and a week of mobile-network use. The earlier successful lens first-page/next-page checks do not establish those cases. Recording or all-day capture must not be interrupted merely to load an update.
