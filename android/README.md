# Android module and companion

This directory contains the project-owned module based on 0.3.4 and study companion based on 0.5.3. It retains the original RayNeo application, firmware and pairing. The module recognizes only application builds 554 and 579 with the expected vendor signing certificate; other builds fail the compatibility check.

The study companion disables every WeChat send path, including explicit voice requests, draft submission and the final MCP/HTTPS tool allowlist. There is no runtime switch to enable sending. Queries, contact selection, paging and local drafts remain available. New OAuth authorization requests read-only scope; existing broader grants remain usable for reads, without enabling write tools. The UI and denied requests explicitly explain this restriction.

The public copy has no personal gateway, account, device identifier, signing key, captured conversation, vendor APK, or decompiled vendor implementation. Default endpoints use reserved `.invalid` domains. Default peer certificate fingerprints are zero placeholders, so local cross-app calls fail until configured. Source compilation does not establish an authorized account or a working glasses connection.

See [network checks and recovery](../docs/NETWORK.md) for the mobile network monitor, its HTTPS probes and manual FlClash controls.

## Build

Install Python 3.10+, JDK 17, Android SDK platform 35 and Android Build Tools 36.0.0 through their normal distribution channels. Set `ANDROID_HOME` and `JAVA_HOME`, or pass `--sdk` and `--jdk` explicitly.

```sh
python build.py --output build
```

The build compiles Java, creates DEX files, packages and verifies aligned **unsigned** APKs. It does not install anything, sign with a shared key, contact a private service, or access a device. It downloads only the public Xposed API 82 compile dependency and validates its fixed SHA256; use `--xposed-api /path/to/api-82.jar` for an existing verified copy. Third-party JAR classes are not included in the APK.

Outputs:

- `build/nx1-module-0.3.4-public-unsigned.apk`
- `build/nx1-companion-0.5.3-public-unsigned.apk`
- `build/build-verification.json`

The module minimum Android API is 33; the companion minimum is 30. Both target API 34 and compile against API 35. Windows compilation has been verified; the same Python entry point has platform-neutral tool paths, but Linux/macOS cross-compilation was not separately validated for this public snapshot.

## Configure and sign your own build

Copy `config.example.json` to ignored `config.local.json`. Configure your own HTTPS gateway and WeChat MCP origin. Do not put tokens, usernames, passwords or URL query credentials in this file. The existing OAuth and device enrollment flows obtain credentials at runtime.

Create your own signing key **outside the repository**, for example:

```sh
keytool -genkeypair -alias nx1-local -keystore /private/keys/nx1-local.p12 \
  -storetype PKCS12 -keyalg RSA -keysize 3072 -validity 3650 \
  -dname "CN=NX1 Local Build"
keytool -list -v -keystore /private/keys/nx1-local.p12 -alias nx1-local
```

Take the SHA256 certificate fingerprint, remove colons, and convert to lowercase. Put it into `module_signer_sha256` and `companion_signer_sha256` if using the same local certificate for both APKs. Separate keys are also supported: each field must match the corresponding installed package. These are public certificate fingerprints, not private keys.

```sh
python build.py --config config.local.json --output build
apksigner sign --ks /private/keys/nx1-local.p12 --ks-key-alias nx1-local \
  --out build/module-signed.apk build/nx1-module-0.3.4-public-unsigned.apk
apksigner sign --ks /private/keys/nx1-local.p12 --ks-key-alias nx1-local \
  --out build/companion-signed.apk build/nx1-companion-0.5.3-public-unsigned.apk
apksigner verify --verbose --print-certs build/module-signed.apk
apksigner verify --verbose --print-certs build/companion-signed.apk
```

`apksigner` is in the SDK Build Tools directory. The sample commands prompt locally for the keystore password. A new certificate cannot update a differently signed installed application. Existing private deployments should keep their existing packages and credentials; these public candidates have not been installed over them.

After signing, runtime use still requires a compatible LSPosed/Xposed environment, module scope selection, local permissions, user-approved OAuth, and a compatible self-hosted MCP backend. It does not expose ADB or root shell. The fixed diagnostic receiver is permission-gated and does not send messages.

## Public-copy differences and validation

`PUBLIC_SOURCE_PROVENANCE.json` identifies every allowlisted source/resource and its original/public digest. Only public copies changed:

- Gateway endpoints and WeChat origin are generated from build configuration.
- Module/companion trust pins come from the user's own signing certificates.
- Diagnostic names and demonstration messages are synthetic, explicitly labelled examples.
- The build has no production keystore path, prior signed APK dependency, private release host, or automatic device operation.

`PUBLIC_BUILD_VERIFICATION.json` records the public default build. It proves compilation, package metadata and ZIP alignment, not model quality, Bluetooth delivery, authorized WeChat sending, or mirror display behavior. Production validation and private device logs are deliberately not bundled.

Run the public configuration checks with:

```sh
python -m unittest discover -s tests -v
```

Core JVM regressions compile the actual public module/companion source against synthetic callback and API fixtures. They cover lock inversion, callback order, stale rounds, context sanitization, global page numbers, contact matching, account-bound drafts and failure logging:

```sh
python tests/run_core.py --json-jar /path/to/json-20250517.jar
```

Set `JAVA_HOME` and `ANDROID_HOME`, or add `--jdk` and `--sdk`. The test-only JSON JAR must match the checksum in `dependencies.json`; obtain it from the [fixed Maven Central artifact](https://repo.maven.apache.org/maven2/org/json/json/20250517/json-20250517.jar). The runner verifies its bytes and does not download dependencies. Use `--suite semantic`, `--suite wechat`, `--suite study`, or `--suite logger` for a focused run. The study suite tests actual send rejection at the Provider, conversation, draft, service, MCP and final HTTP boundaries, and read-only/legacy OAuth scope compatibility. Semantic/logger tests do not require the Android SDK. Logs and compiled fixtures use temporary directories; only a non-content result JSON is retained under `build/core-tests`.

The real logger's private filesystem, symlink and full queue tests require a POSIX filesystem. Windows runs its payload tests and explicitly reports the POSIX group skipped. Run `--suite logger` on Linux/macOS to exercise those checks. This snapshot was tested on Windows for all suites and Ubuntu for the POSIX logger. `PUBLIC_CORE_TEST_VERIFICATION.json` contains fresh public-source results, not copied device reports. No test logs into an account, sends a message, wakes a device, queries a model or contains real contact/message data. See [tests/README.md](tests/README.md) for fixture boundaries.

Project-owned code uses the repository root Apache-2.0 license. Preserve the MIT notice for the adapted accessibility portions and see [THIRD_PARTY.md](THIRD_PARTY.md).
