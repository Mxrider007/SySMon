#!/usr/bin/env python3
"""Verify a built SysMon APK or AAB before anyone installs or uploads it.

Checks, for an APK and for an AAB (the Play upload bundle) alike:
  1. No android.permission.INTERNET: the app's core privacy promise.
  2. Every requested permission is on ALLOWED_PERMISSIONS below. A new
     permission has to be added to that list on purpose (and explained in the
     README and the privacy policy); a library update can't add one unnoticed.
  3. --package / --version-name, when given, match the manifest.
  4. With --release: not debuggable and not testOnly.
  5. With --cert-sha256: the signature verifies and there is exactly one
     signer, whose certificate has that SHA-256 (apksigner for an APK,
     jarsigner + keytool from the JDK for an AAB). Without it, the output says
     that the signature was not checked.
For an APK only:
  6. Native libraries are 16 KB page-aligned (zipalign -c -P 16), as devices
     with 16 KB memory pages require.
An AAB's manifest is read from its base module.

The Android tools come from the newest build-tools in $ANDROID_HOME,
$ANDROID_SDK_ROOT or local.properties (or --build-tools DIR).
With --github-output, facts about the file (version, minimum Android version,
SHA-256, size) are appended to $GITHUB_OUTPUT for later workflow steps.
Exit 0 only when every check passes.
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PERMISSIONS = {"android.permission.INTERNET"}

# Everything SysMon may request. "{package}" stands for the APK's own package.
ALLOWED_PERMISSIONS = {
    # Usage access (special access the user grants): Processes, App history.
    "android.permission.PACKAGE_USAGE_STATS",
    # End task.
    "android.permission.KILL_BACKGROUND_PROCESSES",
    # Network panel and readouts.
    "android.permission.ACCESS_NETWORK_STATE",
    # Readout notifications, floating monitor and performance logging
    # (all off until the user turns them on).
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.FOREGROUND_SERVICE_SPECIAL_USE",
    # Floating monitor.
    "android.permission.SYSTEM_ALERT_WINDOW",
    # Added by androidx.work, which the Glance home-screen widget runs on.
    "android.permission.WAKE_LOCK",
    "android.permission.RECEIVE_BOOT_COMPLETED",
    # Added by androidx.core: signature-level, keeps internal broadcasts private.
    "{package}.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION",
}

ANDROID_VERSIONS = {
    21: "5.0", 22: "5.1", 23: "6.0", 24: "7.0", 25: "7.1", 26: "8.0",
    27: "8.1", 28: "9", 29: "10", 30: "11", 31: "12", 32: "12L", 33: "13",
    34: "14", 35: "15", 36: "16",
}

IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


class Checker:
    def __init__(self, path):
        self.path = path
        self.failures = 0

    def ok(self, msg):
        print(f"  ok    {msg}")

    def note(self, msg):
        print(f"  note  {msg}")

    def fail(self, msg):
        self.failures += 1
        print(f"  FAIL  {msg}")
        if IN_ACTIONS:
            print(f"::error title={self.path.name}::{msg}")


def run(cmd):
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True)


def version_key(name):
    # "35.0.0" > "35.0.0-rc3" > "34.0.0"
    nums = [int(n) for n in re.findall(r"\d+", name.split("-")[0])]
    return nums, "-" not in name


def sdk_dirs():
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(var):
            yield Path(os.environ[var])
    props = ROOT / "local.properties"
    if props.exists():
        for line in props.read_text(encoding="utf-8").splitlines():
            if line.startswith("sdk.dir="):
                yield Path(line.split("=", 1)[1].strip())


def find_build_tools(explicit):
    if explicit:
        return Path(explicit)
    for sdk in sdk_dirs():
        candidates = [d for d in (sdk / "build-tools").glob("*")
                      if all((d / t).exists() for t in ("aapt2", "apksigner", "zipalign"))]
        if candidates:
            return max(candidates, key=lambda d: version_key(d.name))
    sys.exit("No Android build-tools found: set ANDROID_HOME or pass --build-tools DIR.")


def jdk_tool(name):
    home = os.environ.get("JAVA_HOME")
    if home and (Path(home) / "bin" / name).exists():
        return Path(home) / "bin" / name
    found = shutil.which(name)
    if not found:
        sys.exit(f"{name} not found: set JAVA_HOME or put the JDK on PATH.")
    return found


def normalize_digest(d):
    return d.replace(":", "").strip().lower()


def check_signers(c, digests, expected):
    expected = normalize_digest(expected)
    if len(digests) != 1:
        c.fail(f"expected exactly one signer, found {len(digests)}")
    elif digests[0] != expected:
        c.fail(f"signed with certificate {digests[0]}, expected {expected}")
    else:
        c.ok(f"signature verifies; certificate SHA-256 {expected[:16]}…")


def check_signature_apk(c, tools, expected):
    r = run([tools / "apksigner", "verify", "--print-certs", c.path])
    if r.returncode != 0:
        c.fail(f"apksigner verify failed: {(r.stderr or r.stdout).strip()[:300]}")
        return
    digests = re.findall(r"Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F:]+)", r.stdout)
    check_signers(c, [normalize_digest(d) for d in digests], expected)


def check_signature_aab(c, expected):
    r = run([jdk_tool("jarsigner"), "-verify", c.path])
    if r.returncode != 0 or "jar verified" not in r.stdout:
        c.fail(f"jarsigner -verify failed: {(r.stdout + r.stderr).strip()[:300]}")
        return
    r = run([jdk_tool("keytool"), "-printcert", "-jarfile", c.path])
    digests = re.findall(r"SHA256:\s*([0-9A-Fa-f:]+)", r.stdout)
    check_signers(c, [normalize_digest(d) for d in digests], expected)


def check_manifest(c, tools, apk, args):
    """Checks 1-4, on aapt2's badging of `apk` (an APK, or an AAB's base module)."""
    r = run([tools / "aapt2", "dump", "badging", apk])
    if r.returncode != 0:
        c.fail(f"aapt2 dump badging failed: {r.stderr.strip()[:300]}")
        return {}
    badging = r.stdout
    pkg = re.search(r"^package: name='([^']+)' versionCode='([^']*)' versionName='([^']*)'",
                    badging, re.M)
    if not pkg:
        c.fail("could not read the package line from aapt2 badging")
        return {}
    package, version_code, version_name = pkg.groups()
    min_sdk = re.search(r"^(?:minSdkVersion|sdkVersion):'(\d+)'", badging, re.M)
    min_sdk = int(min_sdk.group(1)) if min_sdk else None
    print(f"  {package} {version_name} (versionCode {version_code}), minSdk {min_sdk}")

    requested = set(re.findall(r"^uses-permission(?:-sdk-23)?: name='([^']+)'", badging, re.M))
    allowed = {p.replace("{package}", package) for p in ALLOWED_PERMISSIONS}
    bad = requested & FORBIDDEN_PERMISSIONS
    if bad:
        c.fail(f"requests {', '.join(sorted(bad))}: SysMon must never have network access")
    else:
        c.ok("no INTERNET permission")
    extra = requested - allowed - FORBIDDEN_PERMISSIONS
    if extra:
        c.fail("permissions not on the allowlist in tools/check_apk.py: "
               + ", ".join(sorted(extra)))
    else:
        c.ok(f"all {len(requested)} permissions are on the allowlist")

    if args.package:
        if package != args.package:
            c.fail(f"package is {package}, expected {args.package}")
        else:
            c.ok(f"package {package}")
    if args.version_name:
        if version_name != args.version_name:
            c.fail(f"versionName is {version_name}, expected {args.version_name}")
        else:
            c.ok(f"versionName {version_name}")

    if args.release:
        if re.search(r"^application-debuggable", badging, re.M):
            c.fail("release build is debuggable")
        else:
            c.ok("not debuggable")
        # aapt2 prints testOnly='-1' when android:testOnly="true".
        if re.search(r"^testOnly='-?[1-9]", badging, re.M):
            c.fail("release build is marked testOnly")
        else:
            c.ok("not testOnly")

    return {
        "package": package,
        "version_name": version_name,
        "version_code": version_code,
        "min_sdk": min_sdk,
        "min_android": ANDROID_VERSIONS.get(min_sdk, f"API {min_sdk}"),
    }


def check_apk(c, tools, args):
    facts = check_manifest(c, tools, c.path, args)
    r = run([tools / "zipalign", "-c", "-P", "16", "-v", "4", c.path])
    if r.returncode != 0:
        bad_lines = [l.strip() for l in r.stdout.splitlines() if "BAD" in l]
        c.fail("not 16 KB page-aligned: " + ("; ".join(bad_lines[:5]) or r.stderr.strip()[:300]))
    else:
        libs = sum(1 for l in r.stdout.splitlines() if l.strip().endswith("(OK)") and ".so" in l)
        c.ok(f"16 KB page-aligned ({libs} native libraries)")
    if args.cert_sha256:
        check_signature_apk(c, tools, args.cert_sha256)
    else:
        c.note("signature not checked (no --cert-sha256)")
    return facts


def check_aab(c, tools, args):
    # aapt2 reads the base module's protobuf manifest when it is packed into a
    # zip next to resources.pb, the way it appears in a proto-format APK.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "base.apk"
        try:
            with zipfile.ZipFile(c.path) as z, zipfile.ZipFile(base, "w", zipfile.ZIP_DEFLATED) as o:
                o.writestr("AndroidManifest.xml", z.read("base/manifest/AndroidManifest.xml"))
                o.writestr("resources.pb", z.read("base/resources.pb"))
        except (KeyError, zipfile.BadZipFile) as e:
            c.fail(f"not a readable app bundle: {e}")
            return {}
        facts = check_manifest(c, tools, base, args)
    if args.cert_sha256:
        check_signature_aab(c, args.cert_sha256)
    else:
        c.note("signature not checked (no --cert-sha256)")
    return facts


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", type=Path, help="the .apk or .aab to check")
    parser.add_argument("--package", help="expected applicationId")
    parser.add_argument("--version-name", help="expected versionName")
    parser.add_argument("--release", action="store_true",
                        help="also require not debuggable and not testOnly")
    parser.add_argument("--cert-sha256", help="expected signing-certificate SHA-256")
    parser.add_argument("--build-tools", help="build-tools directory to use")
    parser.add_argument("--github-output", action="store_true",
                        help="append facts about the file to $GITHUB_OUTPUT")
    args = parser.parse_args()

    if not args.file.is_file():
        sys.exit(f"{args.file}: no such file")
    c = Checker(args.file)
    print(f"{args.file}")
    tools = find_build_tools(args.build_tools)
    if args.file.suffix == ".aab":
        facts = check_aab(c, tools, args)
    else:
        facts = check_apk(c, tools, args)

    data = args.file.read_bytes()
    facts["sha256"] = hashlib.sha256(data).hexdigest()
    facts["size_bytes"] = len(data)
    facts["size_mb"] = f"{len(data) / 1048576:.1f} MB"
    if args.github_output and os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            for k, v in facts.items():
                out.write(f"{k}={v}\n")

    if c.failures:
        print(f"{c.failures} check(s) failed.")
        return 1
    print("All checks pass.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
