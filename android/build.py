#!/usr/bin/env python3
"""Build the public Android sources without production credentials or signing.

Python 3.10+, JDK 17, SDK platform 35 and Build Tools 36.0.0 are required.
Only the public, digest-pinned Xposed API may be downloaded automatically.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
XPOSED_DIGEST = "f48c635f1c7469fdec0e00ad2ea0b7a6b2f5b55065784a35b7ca3a84615e8e25"
API_URL = "https://api.xposed.info/de/robv/android/xposed/api/82/api-82.jar"
CONFIG = {
    "phone_school_endpoint": "PHONE_SCHOOL_ENDPOINT",
    "voice_observation_endpoint": "VOICE_OBSERVATION_ENDPOINT",
    "wechat_origin": "WECHAT_ORIGIN",
    "module_signer_sha256": "MODULE_SIGNER_SHA256",
    "companion_signer_sha256": "COMPANION_SIGNER_SHA256",
}


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(args):
    result = subprocess.run([str(a) for a in args], capture_output=True, timeout=180)
    if result.returncode:
        raise RuntimeError(Path(str(args[0])).name + " failed:\n" + result.stderr.decode("utf8", "replace")[-12000:])
    return result.stdout.decode("utf8", "replace").strip()


def executable(folder, name):
    path = folder / (name + (".exe" if os.name == "nt" else ""))
    if not path.is_file():
        raise ValueError("Required tool missing: " + name)
    return path


def configuration(path):
    settings = json.loads(path.read_text("utf8"))
    if not isinstance(settings, dict) or set(settings) != set(CONFIG):
        raise ValueError("Config must contain exactly the public endpoint and signer fields")
    for key, value in settings.items():
        if not isinstance(value, str):
            raise ValueError("Config values must be strings")
        if key.endswith("sha256"):
            if not re.fullmatch(r"[a-f0-9]{64}", value):
                raise ValueError("Signer fingerprints must be 64 lowercase hex characters")
        else:
            uri = urllib.parse.urlsplit(value)
            if (len(value) > 500 or uri.scheme != "https" or not uri.hostname
                    or uri.username is not None or uri.password is not None or uri.query or uri.fragment
                    or any(ord(c) < 33 or ord(c) > 126 for c in value)):
                raise ValueError("Endpoint must be an ASCII HTTPS URL without credentials, query or fragment")
            if uri.port == 0:
                raise ValueError("Invalid port")
            if key == "wechat_origin" and uri.path:
                raise ValueError("wechat_origin must have no path or trailing slash")
    school = urllib.parse.urlsplit(settings["phone_school_endpoint"])
    observation = urllib.parse.urlsplit(settings["voice_observation_endpoint"])
    if (school.scheme, school.netloc) != (observation.scheme, observation.netloc):
        raise ValueError("School and voice observation endpoints must share the same HTTPS origin")
    return settings


def public_api(output, supplied):
    if supplied:
        api = Path(supplied).resolve()
    else:
        api = output / ".deps" / "xposed-api-82.jar"
        if not api.is_file():
            api.parent.mkdir(parents=True, exist_ok=True)
            with urllib.request.urlopen(API_URL, timeout=30) as response:
                data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != XPOSED_DIGEST:
                raise ValueError("Xposed API download failed digest validation")
            api.write_bytes(data)
    if sha(api) != XPOSED_DIGEST:
        raise ValueError("Xposed API must match the pinned version-82 SHA256")
    return api


def build(kind, args, settings, output, tools, java, javac, platform, api):
    source = ROOT / kind
    sources = sorted((source / "src").rglob("*.java"))
    hashes = {p.relative_to(ROOT).as_posix(): sha(p) for p in source.rglob("*") if p.is_file()}
    version, code, min_sdk = ("0.3.4-public", 25, 33) if kind == "module" else ("0.5.1-public", 18, 30)
    print("Building " + kind + " " + version, flush=True)
    with tempfile.TemporaryDirectory(prefix="nx1-public-" + kind + "-", dir=output) as temp:
        stage = Path(temp)
        classes = stage / "classes"; classes.mkdir()
        dex = stage / "dex"; dex.mkdir()
        generated = stage / "PublicConfig.java"
        body = ["package io.seagull.nx1.config;", "public final class PublicConfig {", " private PublicConfig() {}"]
        body += [" public static final String " + CONFIG[k] + " = " + json.dumps(v) + ";" for k, v in settings.items()]
        body += ["}"]
        generated.write_text("\n".join(body) + "\n", "utf8")
        run([tools / executable(tools, "aapt2").name, "compile", "--dir", source / "res", "-o", stage / "res.zip"])
        link = [executable(tools, "aapt2"), "link", "-I", platform, "--manifest", source / "AndroidManifest.xml",
                "--min-sdk-version", min_sdk, "--target-sdk-version", 34, "--version-code", code,
                "--version-name", version, "-o", stage / "unsigned.apk"]
        if (source / "assets").is_dir():
            link += ["-A", source / "assets"]
        run(link + [stage / "res.zip"])
        classpath = str(platform) + (os.pathsep + str(api) if kind == "module" else "")
        run([javac, "--release", "8", "-encoding", "UTF-8", "-cp", classpath, "-d", classes, *sources, generated])
        with zipfile.ZipFile(stage / "classes.jar", "w", zipfile.ZIP_DEFLATED) as archive:
            for item in sorted(classes.rglob("*.class")):
                archive.write(item, item.relative_to(classes).as_posix())
        command = [java, "-cp", tools / "lib/d8.jar", "com.android.tools.r8.D8", "--min-api", min_sdk, "--lib", platform,
                   "--output", dex]
        if kind == "module":
            command += ["--lib", api]
        run(command + [stage / "classes.jar"])
        with zipfile.ZipFile(stage / "unsigned.apk", "a", zipfile.ZIP_DEFLATED) as archive:
            for item in sorted(dex.glob("*.dex")):
                archive.write(item, item.name)
        candidate = stage / "aligned.apk"
        run([executable(tools, "zipalign"), "-f", "4", stage / "unsigned.apk", candidate])
        run([executable(tools, "zipalign"), "-c", "4", candidate])
        package = "io.seagull.nx1.rayneobridge" if kind == "module" else "io.seagull.nx1.display"
        badging = run([executable(tools, "aapt"), "dump", "badging", candidate])
        if not re.search(r"package: name='" + re.escape(package) + r"' versionCode='" + str(code) + r"' versionName='" + re.escape(version) + r"'", badging):
            raise RuntimeError("Package metadata did not match the requested public variant")
        with zipfile.ZipFile(candidate) as archive:
            if archive.testzip() is not None or "classes.dex" not in archive.namelist():
                raise RuntimeError("Invalid APK archive")
            if any(n.startswith("META-INF/") and n.endswith((".RSA", ".DSA", ".EC")) for n in archive.namelist()):
                raise RuntimeError("Unexpected signing data")
        if any(sha(ROOT / name) != value for name, value in hashes.items()):
            raise RuntimeError("Public source changed during compilation")
        target = output / ("nx1-" + kind + "-" + version + "-unsigned.apk")
        shutil.copyfile(candidate, target)
        return {"component": kind, "version": version, "version_code": code, "min_sdk": min_sdk,
                "package": package, "apk": target.name, "apk_sha256": sha(target), "bytes": target.stat().st_size,
                "unsigned": True, "alignment_verified": True, "source_sha256": hashes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", default=os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"))
    parser.add_argument("--jdk", default=os.environ.get("JAVA_HOME"))
    parser.add_argument("--config", type=Path, default=ROOT / "config.example.json")
    parser.add_argument("--output", type=Path, default=ROOT / "build")
    parser.add_argument("--xposed-api", help="Existing digest-pinned API 82 JAR, otherwise fetched from its public origin")
    parser.add_argument("--component", choices=("all", "module", "companion"), default="all")
    args = parser.parse_args()
    if not args.sdk or not args.jdk:
        parser.error("Set ANDROID_HOME and JAVA_HOME or pass --sdk and --jdk")
    settings = configuration(args.config)
    sdk = Path(args.sdk).resolve(); jdk = Path(args.jdk).resolve()
    platform = sdk / "platforms/android-35/android.jar"; tools = sdk / "build-tools/36.0.0"
    if not platform.is_file() or not (tools / "lib/d8.jar").is_file():
        parser.error("SDK platform 35 and Build Tools 36.0.0 must already be installed")
    java = executable(jdk / "bin", "java"); javac = executable(jdk / "bin", "javac")
    java_version = subprocess.run([str(javac), "-version"], capture_output=True, text=True, check=True).stdout.strip()
    if not re.match(r"javac 17(?:\.|$)", java_version):
        parser.error("JDK 17 is required for this build entry point")
    output = args.output.resolve(); output.mkdir(parents=True, exist_ok=True)
    api = public_api(output, args.xposed_api) if args.component != "companion" else None
    components = ("module", "companion") if args.component == "all" else (args.component,)
    results = [build(kind, args, settings, output, tools, java, javac, platform, api) for kind in components]
    report = {"jdk": java_version, "android_platform": 35, "build_tools": "36.0.0", "java_release": 8,
              "xposed_api_sha256": XPOSED_DIGEST if api else None, "config_sha256": sha(args.config),
              "production_credentials_used": False, "installed": False, "device_operations": 0, "results": results}
    (output / "build-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf8")
    print(json.dumps({"built": [{k: v for k, v in item.items() if k != "source_sha256"} for item in results]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
