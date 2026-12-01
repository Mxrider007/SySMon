#!/usr/bin/env python3
"""Check that the app version is the same everywhere it is written down.

The version lives in three places, and they drift apart silently: the
About card would then show a different version than the one installed.
  1. app/build.gradle.kts: versionName (and versionCode, which must be a
     positive integer).
  2. app/src/main/res/values/strings_settings.xml:
     settings_about_name_version = "SysMon <versionName>".
  3. app/src/supporter/res/values/strings.xml:
     settings_about_name_version = "SysMon Supporter <versionName>".
Any other copy of settings_about_name_version under app/src fails the check.

Options:
  --tag vX.Y.Z  also require the git tag to be "v" + versionName (the
                Release workflow passes the tag it was started from).
  --previous-ref REF
                also require versionCode to be higher than at git ref REF
                (the previous release tag): Google Play rejects an upload
                whose versionCode was used before.
  --print       print versionName and nothing else (for scripts).

Exit 0 only when everything agrees.
"""
import argparse
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GRADLE = ROOT / "app/build.gradle.kts"
ABOUT_KEY = "settings_about_name_version"
# Every file allowed to define the About string, with the text that must
# come before the version number.
ABOUT_FILES = {
    ROOT / "app/src/main/res/values/strings_settings.xml": "SysMon",
    ROOT / "app/src/supporter/res/values/strings.xml": "SysMon Supporter",
}


def gradle_version(text=None):
    if text is None:
        text = GRADLE.read_text(encoding="utf-8")
    names = re.findall(r'\bversionName\s*=\s*"([^"]*)"', text)
    codes = re.findall(r"\bversionCode\s*=\s*(\S+)", text)
    errors = []
    if len(names) != 1:
        errors.append(f"{GRADLE.relative_to(ROOT)}: expected exactly one "
                      f"versionName, found {len(names)}")
    if len(codes) != 1:
        errors.append(f"{GRADLE.relative_to(ROOT)}: expected exactly one "
                      f"versionCode, found {len(codes)}")
    elif not codes[0].isdigit() or int(codes[0]) < 1:
        errors.append(f"{GRADLE.relative_to(ROOT)}: versionCode "
                      f"{codes[0]!r} is not a positive integer")
    name = names[0] if len(names) == 1 else None
    code = codes[0] if len(codes) == 1 else None
    return name, code, errors


def about_strings():
    """Map every file under app/src that defines ABOUT_KEY to its text."""
    found = {}
    for f in sorted((ROOT / "app/src").glob("*/res/values*/*.xml")):
        try:
            root = ET.parse(f).getroot()
        except ET.ParseError as e:
            print(f"{f.relative_to(ROOT)}: cannot parse XML ({e})")
            continue
        for el in root.iter("string"):
            if el.attrib.get("name") == ABOUT_KEY:
                found[f] = "".join(el.itertext()).strip()
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", help='git tag that must equal "v" + versionName')
    parser.add_argument("--previous-ref",
                        help="git ref whose versionCode the current one must exceed")
    parser.add_argument("--print", action="store_true", dest="print_only",
                        help="print versionName only")
    args = parser.parse_args()

    name, code, errors = gradle_version()
    if args.previous_ref and code is not None and code.isdigit():
        gradle_path = GRADLE.relative_to(ROOT).as_posix()
        r = subprocess.run(["git", "-C", str(ROOT), "show",
                            f"{args.previous_ref}:{gradle_path}"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            errors.append(f"cannot read {gradle_path} at {args.previous_ref}: "
                          f"{r.stderr.strip()}")
        else:
            _, prev_code, prev_errors = gradle_version(r.stdout)
            if prev_errors or prev_code is None:
                errors.append(f"cannot read versionCode at {args.previous_ref}")
            elif int(code) <= int(prev_code):
                errors.append(f"versionCode {code} is not higher than "
                              f"{prev_code} at {args.previous_ref}; bump it in "
                              f"{gradle_path}")
    found = about_strings()
    if name is not None:
        for f, prefix in ABOUT_FILES.items():
            want = f"{prefix} {name}"
            if f not in found:
                errors.append(f"{f.relative_to(ROOT)}: {ABOUT_KEY} is missing "
                              f"(expected {want!r})")
            elif found[f] != want:
                errors.append(f"{f.relative_to(ROOT)}: {ABOUT_KEY} is "
                              f"{found[f]!r}, expected {want!r}")
        for f in found.keys() - ABOUT_FILES.keys():
            errors.append(f"{f.relative_to(ROOT)}: unexpected copy of "
                          f"{ABOUT_KEY} ({found[f]!r})")
        if args.tag is not None and args.tag != f"v{name}":
            errors.append(f"tag {args.tag!r} does not match versionName "
                          f"{name!r} (expected 'v{name}')")

    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        return 1
    if args.print_only:
        print(name)
    else:
        tag = f", tag {args.tag}" if args.tag else ""
        prev = f"; versionCode is higher than at {args.previous_ref}" if args.previous_ref else ""
        print(f"Version {name} (versionCode {code}) matches in "
              f"{len(ABOUT_FILES) + 1} places{tag}{prev}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
