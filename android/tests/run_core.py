#!/usr/bin/env python3
"""Run public-source JVM regressions with synthetic API shapes and no device.

The digest-pinned JSON JAR is test-only. No dependency download occurs here.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
JSON_DIGEST = "3ea61b2a06e31edf1c91134fe9106b0ebb16628be169f3db75bc7a2b06b45796"
MODULE = ROOT / "module/src/io/seagull/nx1/rayneobridge"
COMPANION = ROOT / "companion/src/io/seagull/nx1/display"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(args):
    result = subprocess.run([str(a) for a in args], capture_output=True, timeout=60)
    output = (result.stdout + result.stderr).decode("utf8", "replace").strip()
    if result.returncode:
        raise RuntimeError(output)
    return output


def compile_suite(javac, stage, sources, fixtures, classpath):
    stage.mkdir()
    run([javac, "--release", "8", "-encoding", "UTF-8", "-cp", os.pathsep.join(map(str, classpath)),
         "-d", stage, *sources, *fixtures])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jdk", default=os.environ.get("JAVA_HOME"))
    parser.add_argument("--sdk", default=os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"))
    parser.add_argument("--json-jar", type=Path, default=os.environ.get("NX1_JSON_JAR"), required=not os.environ.get("NX1_JSON_JAR"))
    parser.add_argument("--suite", choices=("all", "semantic", "wechat", "study", "logger"), default="all")
    parser.add_argument("--output", type=Path, default=ROOT / "build/core-tests")
    args = parser.parse_args()
    if args.jdk:
        binary = Path(args.jdk).resolve() / "bin"
    else:
        detected = shutil.which("javac")
        if not detected:
            parser.error("JDK 17 is required; set JAVA_HOME or pass --jdk")
        binary = Path(detected).resolve().parent
    extension = ".exe" if os.name == "nt" else ""
    javac = binary / ("javac" + extension); java = binary / ("java" + extension)
    version = run([javac, "-version"])
    if not re.fullmatch(r"javac 17(?:\.[^\s]+)?", version):
        parser.error("These fixtures require JDK 17")
    jar = args.json_jar.resolve()
    if sha(jar) != JSON_DIGEST:
        parser.error("Use the exact org.json:json:20250517 JAR listed in dependencies.json")
    suites = ("semantic", "wechat", "study", "logger") if args.suite == "all" else (args.suite,)
    android = None
    if "wechat" in suites or "study" in suites:
        if not args.sdk:
            parser.error("The WeChat fixture needs SDK platform 35 via --sdk or ANDROID_HOME")
        android = Path(args.sdk).resolve() / "platforms/android-35/android.jar"
        if not android.is_file():
            parser.error("SDK platform 35 android.jar is missing")
    args.output.mkdir(parents=True, exist_ok=True)
    reports = []
    with tempfile.TemporaryDirectory(prefix="nx1-public-jvm-") as folder:
        temp = Path(folder)
        for suite in suites:
            classpath = [jar]
            fixtures = sorted((FIXTURES / suite).rglob("*.java"))
            if suite == "semantic":
                sources = [MODULE / n for n in ("VoiceSemantic.java", "VoiceIntent.java", "TypedIntent.java")]
                executions = [("io.seagull.nx1.rayneobridge.VoiceSemanticLockTest", scenario) for scenario in
                    ("deadlock_fixed", "context", "render", "stale", "command", "completion", "cleanup", "navigation", "natural")]
            elif suite in ("wechat", "study"):
                sources = [COMPANION / (name + ".java") for name in
                    ("WechatWire", "ReplyInbox", "WechatProjection", "WechatReadAdapter", "WechatContactCandidates", "WechatConversationState", "WechatWritePolicy")]
                if suite == "study":
                    sources += [COMPANION / (name + ".java") for name in
                        ("ConversationVoice", "WechatVoiceProvider", "WechatVoice", "WechatSendEvidence", "WechatReadDiagnostics")]
                    sources += [ROOT / "companion/src/io/seagull/nx1/rayneobridge" / name for name in ("VoiceIntent.java", "TypedIntent.java")]
                generated = temp / "PublicConfig.java"
                settings = json.loads((ROOT / "config.example.json").read_text("utf8"))
                generated.write_text("package io.seagull.nx1.config; public final class PublicConfig {public static final String WECHAT_ORIGIN="
                    + json.dumps(settings["wechat_origin"]) + ";}\n", "utf8")
                fixtures.append(generated)
                classpath.append(android)
                executions = [("io.seagull.nx1.display." + name,) for name in
                    (("StudyReadOnlyTest",) if suite == "study" else
                     ("WechatConversationStateTest", "WechatReadAdapterTest", "WechatContactAggregateTest", "WechatAggregateTest", "WechatAggregateWireTest"))]
            else:
                sources = [MODULE / "VoiceIssueLog.java"]
                executions = [("io.seagull.nx1.rayneobridge.VoiceIssueLogTest",)]
            hashes = {p.relative_to(ROOT).as_posix(): sha(p) for p in sources}
            test_hashes = {p.relative_to(ROOT).as_posix(): sha(p) for p in fixtures if p.is_relative_to(ROOT)}
            stage = temp / suite
            compile_suite(javac, stage, sources, fixtures, classpath)
            outputs = []
            for execution in executions:
                output = run([java, "-cp", os.pathsep.join(map(str, [stage, *classpath])), *execution])
                print(output, flush=True)
                outputs.append(output)
            if any(sha(ROOT / name) != digest for name, digest in hashes.items()):
                raise RuntimeError("Public production source changed during test")
            checks = sum(int(value) for output in outputs for value in re.findall(r"checks=(\d+)", output))
            # The state test names its final assertion count differently.
            checks += sum(int(value) for output in outputs for value in re.findall(r"checks_passed=(\d+)", output))
            checks += sum(int(value) for output in outputs for value in re.findall(r"PASS (\d+) assertions;", output))
            reports.append({"suite": suite, "checks": checks, "outputs": outputs,
                            "production_source_sha256": hashes, "test_source_sha256": test_hashes})
    report = {"jdk": version, "json_test_dependency_digest": JSON_DIGEST, "checks": sum(item["checks"] for item in reports),
              "platform": os.name, "device_operations": 0, "network_calls": 0, "wechat_sends": 0,
              "scope": "Actual public project classes with synthetic API shapes, model callbacks and local message/contact fixtures. No vendor implementation, APK, live account or real model accuracy is tested.",
              "suites": reports}
    (args.output / "core-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf8")
    print(json.dumps({"checks": report["checks"], "suites": len(reports), "device_operations": 0, "network_calls": 0}))


if __name__ == "__main__":
    main()
