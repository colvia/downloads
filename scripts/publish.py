"""Publish one pre-approved Colvia Preview bundle. Local validation never uses GitHub."""
import argparse
from datetime import datetime, timezone
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

REPO = "colvia/downloads"
BASE = "https://colvia.github.io/downloads/"
MARKER = "preview/publication.json"
APPROVAL = "preview/publish-manifest.json"
FRESHNESS = "preview/timestamp-publication.json"
MANIFEST = "publish-manifest.json"
ARCHIVE = "publish-input.zip"
PLATFORMS = {"macos-arm64": "install.sh", "windows-x64": "install.ps1",
             "windows-arm64": "install.ps1"}
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*)?")
SHA = re.compile(r"[0-9a-f]{64}")
SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
CHANNEL = "preview"
MAC_ASSET = "install-macos-arm64.sh"
MAC_INSTALLER = "preview/macos-arm64/install.sh"
ROLE = re.compile(r"(?:[1-9][0-9]*\.(?:root|snapshot|targets)|timestamp)\.json")
FILE_LIMIT = 950_000_000
PAGES_LIMIT = 1_000_000_000  # Published site files, including generated metadata.
STAGING_ZIP_LIMIT = 1_000_000_000  # Local transfer budget for the complete ZIP.
JSON_LIMIT = 256 * 1024
CHUNK = 1024 * 1024
BRIDGE = "0.7.2"
BRIDGE_TAG = "v" + BRIDGE

# One approved transition. Each retired ZIP remains available on its GitHub Release.
V063_RETIREMENT = (
    "v0.6.2",
    "5c8067a3dd3642d57109be1cfa3e09d01bf2454ec8cca20f15013ed7963631c4",
    "v0.6.3",
    "a5dadf0f13d89c570d0b149cd703098c0350b69e",
)
V063_RETIRED_TARGETS = {
    f"preview/{platform}/targets/{digest}.colvia-{platform}.zip": {"bytes": size, "sha256": digest}
    for platform, digest, size in (
        # v0.1.0
        ("macos-arm64", "ac488e5818664d84c2c909307f7e1a0cb5cab059786610435efa7c58b5c82379", 52_145_773),
        ("windows-arm64", "fb178ecc928339a18002a7bb9ebd1103f1012274840e3529ec04360e8ee9009a", 19_321_613),
        ("windows-x64", "58250bef8fc3ff8747dd28a9a347bbca093355daf38f31b4f56b10c77553f8d5", 20_894_942),
        # v0.1.1
        ("macos-arm64", "3fd9646a53892a796fdd0a100e4f2bb4437d7bd6487b837f3cd3a0d4409a3b7d", 52_206_289),
        ("windows-arm64", "d8093509500e611d70e80a1c4f240d63257c501e29ba2f6145b974106e0684a9", 19_382_136),
        ("windows-x64", "e6cc7bb845e02ca4f48f9a09381f95283d8c7f5e1af6b83e9524d2adafaa6e47", 20_955_468),
        # v0.2.0
        ("macos-arm64", "c65f7b88b854b705a929a2aa46fe1751b7821baf31c15e32992ac55d9c32e6bd", 52_226_510),
        ("windows-arm64", "dabf3a37fabdc9c37a1db38b2199681bfcf03edc14e640560dd3b817c8d84198", 19_402_371),
        ("windows-x64", "0500bb5652729b1ebf0d85d6f672d4c56ea63532fd30c325f7327a56ff9f0340", 20_975_689),
        # v0.3.0
        ("macos-arm64", "7f51d22cd51eece1fb823016fe31313f6a7f84f9a31795266a33dede7cc92798", 52_248_103),
        ("windows-arm64", "e07b96c2defa6057baf79f2df6a8e6edea9dd94dda3309031201c1d5245555dd", 19_423_984),
        ("windows-x64", "1a4f75cf58b68c6e88b7d02ee3fe7b28009bfc7414edd97a0d195d9bd5bd4d50", 20_997_306),
        # v0.4.0
        ("macos-arm64", "07e38e4b8f60a4fa7558cc342f21abebb41002241e253df6671a83aaaa82d341", 50_919_874),
        ("windows-arm64", "b72615f6ba21663be6489d0dc36486fd169aca0a628c8d6dc59606fbf14f1e90", 19_480_216),
        ("windows-x64", "fedc01ff13921c8fcf01dd6f6321dade134997d2f8581aef62674f9adc738fcc", 21_115_852),
        # v0.5.0
        ("macos-arm64", "2e4bc771546d6ca1def1712724b0d212039e36d4add1c748b8a39d0dbdc2c3c3", 50_942_348),
        ("windows-arm64", "340a67adae616949e407833d6b94b0cf2c74f3eaad4eee9ae5c262cfa838a64e", 19_502_680),
        ("windows-x64", "ed39d24f16164c8fa4e1117a07f23621db02d75a46e78ab989681d2c6bf4ce0b", 21_138_333),
    )
}

# Candidates only. Bind a separate, reviewed source, manifest and current refresh
# record before allowing this one transition. Never take those pins from a dispatch.
V070_MANIFEST = "53208e3be7ee47aed479fb1e6405ce2d6fdad6c7a93a7f0fbac0f7aa09fab3ea"
V070_MARKER = "1c53cb23be07b9ff58ecad29d23f8f028b6a6493eeb4d5ef342d9ae08015244c"
V071_RETIRED_TARGETS = {
    f"preview/{platform}/targets/{digest}.colvia-{platform}.zip": (
        {"bytes": size, "sha256": digest},
        f"https://github.com/{REPO}/releases/download/{tag}/colvia-{tag}-{platform}.zip",
    )
    for tag, platform, digest, size in (
        ("v0.6.0", "macos-arm64", "0db1f0926a17eb64fd8945ca643558e68ddfa4cb01625fb022692367b7389170", 50_996_081),
        ("v0.6.0", "windows-arm64", "b5bb7e6ab709c80a47ff12af2219a17a2f8b796e178420d0917a9b838ea76a31", 19_556_410),
        ("v0.6.0", "windows-x64", "e89086199069636318dd53acf706c4e3fd76d2c4f540e292e69c1245a01a3a81", 25_699_570),
        ("v0.6.1", "windows-x64", "71aadea731e52c8d7597ae79f220d0db081873eaf39f77c65325c12deb363b21", 25_721_521),
        ("v0.6.2", "macos-arm64", "77963e30ff1b996d39d3115a443f7fc0f9990d5df81e78824c1de89350fc6d13", 51_047_344),
        ("v0.6.2", "windows-arm64", "74f644fc84afe6b9b25898da8097b80759d66fb945c7ca74f996aa280be922c4", 19_607_688),
        ("v0.6.2", "windows-x64", "48b5f9dc0c96708187eb9bd7d7f53214fd0a3a062fd4a2b2a7c37348fa28650e", 25_750_839),
    )
}


@dataclass(frozen=True)
class RetirementApproval:
    source_commit: str
    manifest_sha256: str
    refresh_sha256: str


V071_APPROVAL: RetirementApproval | None = RetirementApproval(
    source_commit="bcf094d5dc76c71bd47725e5e19d9d646fefed25",
    manifest_sha256="227b1265a3ea23d756d1f26bc687167f9649e67dfb74b18df817d45a2bc78f1c",
    refresh_sha256="337459257a1bf9a1ba7a5df6573ab03fb9bceae0a02d3e5fb5556f6b78f577e1",
)


# Candidate paths only. The first three historical bootstrap copies stay on Pages.
# A separate review must bind the final manifest, source and predecessor refresh.
V071_MARKER = "2eec4799983f56b7a510ea2dfddbcd200c06627a0dd1db495ccd35a8137d5e32"
V072_APPROVAL: RetirementApproval | None = RetirementApproval(
    source_commit="ce6abe812ffba212c356b7b7f3fd76d4da48191c",
    manifest_sha256="e065812a3992fa6a490e6b0fd8d618cd57563fa680f77573057f059dd1fc868f",
    refresh_sha256="90d66b2e8117c4f6409827fb6f881b11e2ba724d9f3718a6b69d0b75d0fd065f",
)
V072_RETIRED_TARGETS = {
    f"preview/{platform}/targets/{digest}.colvia-{platform}.zip": (
        {"bytes": size, "sha256": digest},
        (f"{BASE}preview/{platform}/bootstrap/{digest}.zip" if tag is None
         else f"https://github.com/{REPO}/releases/download/{tag}/colvia-{tag}-{platform}.zip"),
    )
    for tag, platform, digest, size in (
        ("v0.6.3", "macos-arm64", "e3153aca71e8378bec16a3cb222e9d9d3041bb758775655296a70f1720b84d66", 51_054_529),
        ("v0.6.3", "windows-arm64", "2c0de2f82e3d8c428dde52206fb8328c4828265bab5a6c20a19202223fac0efd", 19_614_871),
        ("v0.6.3", "windows-x64", "373c972363e0879279e9d584acac5ad5d74570908ace0c9b7ff5878b79fc5218", 25_758_029),
        ("v0.6.4", "macos-arm64", "92999b4cfdb8046c9a3d5313a481f5a69312990b3cec9eca55d68318b8fe6833", 51_054_925),
        ("v0.6.4", "windows-arm64", "50e06083a38b094c02fbaaf113657ffc5a9ec6c6e78b9843671ca569bfde0b72", 19_615_264),
        ("v0.6.4", "windows-x64", "e9ca2674a6a05a0315e04116c9bd68cfca9b77502133128d75be94c1a3a50f6f", 25_758_423),
        (None, "macos-arm64", "1ffd4fd8123d98ffe6d04af968e0a46a5b68833539054b6aa6d8889ecc8e3969", 52_145_444),
        (None, "windows-arm64", "d3893e3622e8b6bf9702aaed1a76f2bb99a085a6544b28fc057072c1b35e6e84", 19_321_281),
        (None, "windows-x64", "0e979d429153d1d88d1ca446ab980b305df8456311e0f84cb44832ed6fda4710", 20_894_616),
    )
}


class Stop(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Stop(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def bounded_bytes(path, limit=JSON_LIMIT):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"file too large: {path.name}")
    return data


def load_json(raw):
    def distinct(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(raw.decode("utf-8"), object_pairs_hook=distinct)


def is_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def is_tag(value):
    return isinstance(value, str) and TAG.fullmatch(value) is not None and len(value) <= 80


def uses_071_layout(tag):
    require(is_tag(tag), "invalid release tag")
    return tuple(map(int, tag[1:].partition("-")[0].split("."))) >= (0, 7, 1)


def supports_mac_asset(tag):
    return uses_071_layout(tag)


def tag_version(tag):
    return tuple(map(int, tag[1:].partition("-")[0].split(".")))


def is_prerelease(tag):
    require(is_tag(tag), "invalid release tag")
    return "-" in tag or tag_version(tag) < tag_version(BRIDGE_TAG)


def safe_path(path):
    return isinstance(path, str) and all(SEGMENT.fullmatch(part) and not part.endswith(".")
                                        for part in path.split("/"))


def pin(stream, limit, output=None):
    size = 0
    digest = hashlib.sha256()
    while chunk := stream.read(CHUNK):
        size += len(chunk)
        require(size <= limit, "file exceeds its approved size")
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


def file_pin(path, limit=FILE_LIMIT):
    with path.open("rb") as stream:
        return pin(stream, limit)


def valid_pin(row):
    return (isinstance(row, dict) and set(row) == {"bytes", "sha256"} and
            type(row["bytes"]) is int and 0 < row["bytes"] <= FILE_LIMIT and is_sha(row["sha256"]))


def check_071_retirement_paths(tag, pages):
    if tag != "v0.7.1":
        return
    # A retained candidate can occupy only its original path. On retirement,
    # no other Pages entry may carry those bytes, even under a different name.
    originals = {pin["sha256"]: path for path, (pin, _) in V071_RETIRED_TARGETS.items()}
    for path, pin in pages.items():
        original = originals.get(pin["sha256"])
        require(original is None or original == path, "v0.7.1 retirement ZIP at another Pages path")


def site_files(value):
    require(isinstance(value, dict) and 0 < len(value) <= 4096, "invalid Pages file list")
    require(len({p.casefold() for p in value}) == len(value), "case collision in Pages files")
    for path, row in value.items():
        require(safe_path(path) and path != MARKER and valid_pin(row), f"invalid Pages file: {path}")
        if path in ("index.html", "privacy/index.html"):
            require(row["bytes"] <= JSON_LIMIT, f"oversized Pages document: {path}")
            continue
        parts = path.split("/")
        require(len(parts) in (3, 4) and parts[0] == "preview" and parts[1] in PLATFORMS,
                f"unexpected Pages path: {path}")
        if len(parts) == 3:
            require(parts[2] == PLATFORMS[parts[1]], f"unexpected installer: {path}")
            continue
        folder, name = parts[2:]
        require(
            (folder == "bootstrap" and name == row["sha256"] + ".zip") or
            (folder == "metadata" and ROLE.fullmatch(name)) or
            (folder == "targets" and name.startswith(row["sha256"] + ".") and name.endswith(".zip")
             and not name[65:].casefold().startswith(("winget-", "release-colvia-"))
             and (not parts[1].startswith("windows-") or name[65:] == f"colvia-{parts[1]}.zip")),
            f"unexpected or unpinned Pages file: {path}",
        )
    require(sum(row["bytes"] for row in value.values()) <= PAGES_LIMIT, "Pages files exceed site limit")


@dataclass(frozen=True)
class Plan:
    tag: str
    digest: str
    data: dict
    raw: bytes = b""

    @property
    def marker(self):
        return encode({"tag": self.tag, "manifest_sha256": self.digest,
                       "root_sha256": self.data["root_sha256"], "pages": self.data["pages"]})

    def platform_zip(self, platform):
        cfg = self.data["platforms"][platform]
        if "retained_zip" in cfg:
            return cfg["retained_zip"]
        return self.data["release_zips"][f"colvia-{self.tag}-{platform}.zip"]

    @property
    def asset_pins(self):
        pages = self.data["pages"]
        paths = self.data["release_zips"] | self.data.get("release_scripts", {})
        return {**{name: pages[path] for name, path in paths.items()}, **self.data.get("release_exes", {})}

    @property
    def release_pins(self):
        return {**self.asset_pins, "SHA256SUMS.txt": self.data["checksums"]}

    def checksum_bytes(self):
        return "".join(f"{row['sha256']}  {name}\n" for name, row in sorted(self.asset_pins.items())).encode()

    def release_path(self, name):
        if name in self.data.get("release_exes", {}):
            return "release-assets/" + name
        if name in self.data.get("release_scripts", {}):
            return self.data["release_scripts"][name]
        return self.data["release_zips"].get(name, name)

    @property
    def archive_pins(self):
        return {**self.data["pages"],
                **{"release-assets/" + name: pin for name, pin in self.data.get("release_exes", {}).items()},
                "RELEASE-NOTES.md": self.data["notes"], "SHA256SUMS.txt": self.data["checksums"]}


def read_plan(raw, tag, digest):
    require(is_tag(tag) and is_sha(digest), "invalid release tag or approval digest")
    require(len(raw) <= JSON_LIMIT and sha(raw) == digest, "manifest differs from approval")
    data = load_json(raw)
    fields = {"schema", "tag", "channel", "source_commit", "base_url", "previous_manifest_sha256",
              "root_sha256", "pages", "platforms", "release_zips", "checksums", "notes"}
    require(isinstance(data, dict) and type(data.get("schema")) is int, "invalid manifest fields")
    schema = data["schema"]
    if schema in (3, 4):
        fields.add("release_exes")
    if schema == 4:
        fields.add("release_scripts")
    require(set(data) == fields, "invalid manifest fields")
    require(schema in (1, 2, 3, 4) and data["tag"] == tag and
            data["channel"] == CHANNEL and data["base_url"] == BASE and
            isinstance(data["source_commit"], str) and
            re.fullmatch(r"[0-9a-f]{40}", data["source_commit"]), "invalid release identity")
    uses_winget_alias(tag[1:])  # Reject noncanonical future releases, including partial publications.
    require(tuple(map(int, tag[1:].partition("-")[0].split("."))) <= (0, 7, 2),
            "later releases require the separate asset delivery workflow")
    previous = data["previous_manifest_sha256"]
    require(previous is None or (is_sha(previous) and previous != digest), "invalid prior manifest")
    require(is_sha(data["root_sha256"]), "invalid trust root pin")
    pages = data["pages"]
    site_files(pages)
    check_071_retirement_paths(tag, pages)
    require("index.html" in pages and pages["index.html"]["bytes"] <= JSON_LIMIT, "missing Pages entry")
    require(isinstance(data["platforms"], dict) and set(data["platforms"]) == set(PLATFORMS),
            "expected all three platform configurations")
    expected_zips = {}
    zips = data["release_zips"]
    require(isinstance(zips, dict) and zips, "expected at least one Release ZIP")
    # Keep historical and platform-only publications readable. A full release
    # from v0.7.1 must include both Windows setups and the direct Mac installer.
    if tag == BRIDGE_TAG:
        require(previous and schema == 4 and len(zips) == len(PLATFORMS),
                "the transition requires a full release and the preceding manifest")
    if tag == "v0.7.1" or len(zips) == len(PLATFORMS):
        require((schema == 4) == supports_mac_asset(tag), "wrong installer schema for release")
    if schema == 4:
        require(data["release_scripts"] == {MAC_ASSET: MAC_INSTALLER}, "invalid macOS setup attachment")
    if schema in (3, 4):
        exes = data["release_exes"]
        expected_exes = {f"colvia-{tag[1:]}-{p}-setup.exe" for p in PLATFORMS if p.startswith("windows-")}
        require(isinstance(exes, dict) and set(exes) == expected_exes and
                all(valid_pin(pin) for pin in exes.values()), "invalid Windows setup attachments")
        require("privacy/index.html" in pages, "missing privacy page for setup attachments")
    for platform, entry_name in PLATFORMS.items():
        prefix = f"preview/{platform}/"
        cfg = data["platforms"][platform]
        fields = {"bootstrap", "target"}
        require(isinstance(cfg, dict) and (set(cfg) == fields or
                (data["schema"] == 2 and set(cfg) == fields | {"retained_zip"})),
                f"invalid {platform} configuration")
        bootstrap, target = cfg["bootstrap"], cfg["target"]
        require(isinstance(bootstrap, str) and bootstrap in pages and
                target == f"colvia-{platform}.zip",
                f"invalid {platform} bootstrap or target")
        script = prefix + entry_name
        timestamp = prefix + "metadata/timestamp.json"
        require(script in pages and pages[script]["bytes"] <= JSON_LIMIT and
                timestamp in pages and pages[timestamp]["bytes"] <= JSON_LIMIT,
                f"missing {platform} script or timestamp")
        found = [path for path in pages if path.startswith(prefix + "targets/") and
                 path == prefix + "targets/" + pages[path]["sha256"] + "." + target]
        # The selected target is explicit in the release map when older target bytes are retained.
        asset_name = f"colvia-{tag}-{platform}.zip"
        if "retained_zip" in cfg:
            selected = cfg["retained_zip"]
            require(previous is not None and selected in found,
                    f"invalid {platform} retained ZIP or missing predecessor")
        else:
            selected = zips.get(asset_name)
            require(selected in found, f"invalid {platform} release ZIP")
            expected_zips[asset_name] = selected
        if tag == BRIDGE_TAG:
            require(bootstrap == selected and sum(pin["sha256"] == pages[selected]["sha256"]
                                                   for pin in pages.values()) == 1,
                    f"{platform}: the transition requires one physical ZIP")
        if schema == 4 and platform == "macos-arm64":
            require(bootstrap == selected and target == "colvia-macos-arm64.zip",
                    "macOS installer must use the selected direct target")
        # New installers download the signed target directly; legacy installers keep their bootstrap.
        require(bootstrap.startswith(prefix + "bootstrap/") or bootstrap == selected,
                f"invalid {platform} installer bundle")
    require(data["release_zips"] == expected_zips, "unexpected Release attachments")
    plan = Plan(tag, digest, data, raw)
    marker_size = len(plan.marker)
    require(marker_size <= JSON_LIMIT, "publication marker is too large")
    original_timestamps = sum(pages[timestamp_path(p)]["bytes"] for p in PLATFORMS)
    site_size = sum(row["bytes"] for row in pages.values()) + len(raw) + marker_size + original_timestamps
    require(site_size <= PAGES_LIMIT, "final Pages site exceeds size limit")
    for name in ("notes", "checksums"):
        require(valid_pin(data[name]) and data[name]["bytes"] <= JSON_LIMIT, f"invalid {name}")
    if schema == 4:
        sums = plan.checksum_bytes()
        require(data["checksums"] == {"bytes": len(sums), "sha256": sha(sums)},
                "release checksums do not bind all approved attachments")
    return plan


def unpack(plan, archive, work):
    payload = extract_members(archive, plan.archive_pins, work)
    return validate_payload(plan, payload)


def extract_members(archive, expected, work):
    """Read only members from the caller's validated inventory."""
    require(archive.stat().st_size <= STAGING_ZIP_LIMIT, "staged archive exceeds size limit")
    payload = work / "payload"
    payload.mkdir()
    with zipfile.ZipFile(archive) as z:
        members = z.infolist()
        require(len(members) == len(expected) and {m.filename for m in members} == set(expected),
                "staged archive file list differs from manifest")
        for member in members:
            name = member.filename
            mode = stat.S_IFMT(member.external_attr >> 16)
            require(not member.is_dir() and member.orig_filename == name and
                    mode in (0, stat.S_IFREG) and not member.flag_bits & 1 and
                    member.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED),
                    f"invalid archive member: {name}")
            expected_pin = expected[name]
            require(member.file_size == expected_pin["bytes"], f"archive size differs: {name}")
            dest = payload / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(member) as source, dest.open("xb") as output:
                require(pin(source, expected_pin["bytes"], output) == expected_pin, f"archive hash differs: {name}")
    return payload


def validate_payload(plan, payload):
    require(bounded_bytes(payload / "SHA256SUMS.txt") == plan.checksum_bytes(),
            "SHA256SUMS.txt differs from approved release assets")
    if plan.data["schema"] == 4:
        script = bounded_bytes(payload / MAC_INSTALLER)
        url = (BASE + plan.platform_zip("macos-arm64")).encode("ascii")
        expected = b"""--write-out '%{http_code}' --output "$bundle_path" '""" + url + b"'"
        downloads = [line.strip() for line in script.splitlines() if b"--write-out" in line]
        require(script.startswith(b"#!/bin/sh\n") and downloads == [expected]
                and re.findall(rb"https?://[^'\s]+", script) == [url],
                "macOS installer must fetch the approved target from the official origin")
    notes = bounded_bytes(payload / "RELEASE-NOTES.md").decode("utf-8")
    require(notes.strip() and "\x00" not in notes, "invalid release notes")
    return payload


def input_plan(spec_path, source, output):
    spec = load_json(bounded_bytes(spec_path))
    require(isinstance(spec, dict) and set(spec) == {
        "tag", "source_commit", "previous_manifest_sha256", "root_sha256", "platforms", "release_zips",
    }, "invalid local input specification")
    require(source.is_dir() and not source.is_symlink() and not output.exists(), "expected input tree and new output")
    paths = list(source.rglob("*"))
    require(all(not p.is_symlink() and (p.is_dir() or p.is_file()) for p in paths),
            "input tree contains a symlink or special file")
    files = {p.relative_to(source).as_posix(): p for p in paths if p.is_file()}
    require("RELEASE-NOTES.md" in files and "SHA256SUMS.txt" not in files, "expected release notes and generated checksums")
    notes = files.pop("RELEASE-NOTES.md")
    extras = {name[len("release-assets/"):]: file_pin(path)
              for name, path in files.items() if name.startswith("release-assets/")}
    pages = {name: file_pin(path) for name, path in files.items() if not name.startswith("release-assets/")}
    require(isinstance(spec["release_zips"], dict), "invalid release ZIP mapping")
    schema = 3 if extras else 2 if any("retained_zip" in cfg for cfg in spec["platforms"].values()) else 1
    data = dict(spec, schema=schema, channel=CHANNEL, base_url=BASE, pages=pages,
                notes=file_pin(notes, JSON_LIMIT))
    if extras:
        data["release_exes"] = extras
        if supports_mac_asset(spec["tag"]):
            # Alias the approved Pages bytes. Never accept a second installer from release-assets/.
            require(MAC_INSTALLER in pages, "missing macOS installer")
            data.update(schema=4, release_scripts={MAC_ASSET: MAC_INSTALLER})
    sums = Plan(spec["tag"], "", data).checksum_bytes()
    data["checksums"] = {"bytes": len(sums), "sha256": sha(sums)}
    raw = encode(data)
    return read_plan(raw, spec["tag"], sha(raw)), files, notes


def make_input(spec_path, source, output, work):
    plan, files, notes = input_plan(spec_path, source, output)
    output.mkdir()
    archive = output / ARCHIVE
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_STORED) as z:
        for name, path in sorted(files.items()):
            z.write(path, name)
        z.write(notes, "RELEASE-NOTES.md")
        z.writestr("SHA256SUMS.txt", plan.checksum_bytes())
    work.mkdir()
    payload = unpack(plan, archive, work)
    verify_trust(plan, payload, work)
    (output / MANIFEST).write_bytes(plan.raw)
    print(f"Prepared {plan.tag} for review, manifest SHA-256 {plan.digest}")


def zip_json(path, name, limit=JSON_LIMIT):
    with zipfile.ZipFile(path) as z:
        require(z.namelist().count(name) == 1 and z.getinfo(name).file_size <= limit,
                f"missing or oversized ZIP metadata: {name}")
        raw = z.read(name)
    return load_json(raw), raw


def platform_url(platform):
    return BASE + f"preview/{platform}/"


def uses_winget_alias(release):
    require(isinstance(release, str) and is_tag("v" + release), "invalid target release")
    if not uses_071_layout("v" + release):
        return False
    require(re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", release),
            "WinGet releases require a canonical numeric X.Y.Z version")
    return True


def validate_target(platform, row, release, *, external=False):
    """Validate every field, including integer types, before comparing signed rows."""
    keys = {"custom", "length", "hashes"}
    if external:
        keys.add("colvia_delivery")
    require(isinstance(row, dict) and set(row) == keys and type(row["length"]) is int
            and 0 < row["length"] <= (2**31 - 1 if external else 512 * 1024**2)
            and isinstance(row["hashes"], dict) and set(row["hashes"]) == {"sha256"}
            and is_sha(row["hashes"]["sha256"]) and isinstance(row["custom"], dict)
            and set(row["custom"]) == {"colvia"}, f"{platform}: invalid target")
    descriptor = row["custom"]["colvia"]
    os_name, arch = platform.split("-")
    require(isinstance(descriptor, dict) and set(descriptor) == {
                "architecture", "channel", "manifest_sha256", "os", "release", "sequence", "version"}
            and descriptor["os"] == os_name and descriptor["architecture"] == arch
            and descriptor["release"] == release and descriptor["channel"] == CHANNEL
            and is_sha(descriptor["manifest_sha256"])
            and type(descriptor["sequence"]) is int and descriptor["sequence"] > 0
            and type(descriptor["version"]) is int and descriptor["version"] == 1,
            f"{platform}: invalid target descriptor")
    return descriptor


def bridge_step(platform, targets, previous, pages):
    """Only the signed 0.7.1 role may introduce the two names for one bridge."""
    name = f"colvia-{platform}.zip"
    require(isinstance(previous, dict) and name in previous and name in targets,
            f"{platform}: missing transition predecessor")
    old, new = previous[name], targets[name]
    before = validate_target(platform, old, "0.7.1")
    after = validate_target(platform, new, BRIDGE)
    require(after["sequence"] > before["sequence"]
            and after["manifest_sha256"] != before["manifest_sha256"]
            and new["hashes"] != old["hashes"], f"{platform}: transition did not advance")
    expected_old = {name: old}
    expected = {name: new, "release-" + name: new}
    aliases = {}
    if platform.startswith("windows-"):
        expected_old["winget-0.7.1-" + name] = old
        aliases = {"winget-0.7.1-" + name: old, f"winget-{BRIDGE}-{name}": new}
        expected.update(aliases)
    require(encode(previous) == encode(expected_old) and encode(targets) == encode(expected),
            f"{platform}: transition name, alias or target differs")
    for row in (old, new):
        digest = row["hashes"]["sha256"]
        path = f"preview/{platform}/targets/{digest}.{name}"
        require(pages.get(path) == {"bytes": row["length"], "sha256": digest},
                f"{platform}: missing transition or predecessor bytes")
    return aliases


def target_step(platform, signed, retained, pages, expected_release=None, *, previous=None):
    """A published role may add only its own alias. It cannot rewrite an older one."""
    name = f"colvia-{platform}.zip"
    targets = signed.get("targets")
    require("delegations" not in signed and isinstance(targets, dict) and name in targets,
            f"{platform}: expected top-level canonical target")
    current = targets[name]
    require(isinstance(current, dict) and isinstance(current.get("custom"), dict)
            and isinstance(current["custom"].get("colvia"), dict), "invalid Colvia target data")
    descriptor = current["custom"]["colvia"]
    release = descriptor.get("release")
    require(expected_release is None or release == expected_release, "signed target release differs")
    if release == BRIDGE:
        return bridge_step(platform, targets, previous, pages)
    if not platform.startswith("windows-") or not uses_winget_alias(release):
        require(not retained and set(targets) == {name}, f"{platform}: unexpected target or lost aliases")
        return {}

    require(set(current) == {"custom", "length", "hashes"} and type(current["length"]) is int
            and isinstance(current["hashes"], dict) and set(current["hashes"]) == {"sha256"}
            and is_sha(current["hashes"]["sha256"]) and set(current["custom"]) == {"colvia"}
            and set(descriptor) == {"architecture", "channel", "manifest_sha256", "os",
                                    "release", "sequence", "version"}
            and descriptor["os"] == "windows" and descriptor["architecture"] == platform.split("-")[1]
            and descriptor["channel"] == CHANNEL and is_sha(descriptor["manifest_sha256"])
            and type(descriptor["sequence"]) is int and descriptor["sequence"] > 0
            and type(descriptor["version"]) is int and descriptor["version"] == 1,
            f"{platform}: invalid WinGet target data")
    digest = current["hashes"]["sha256"]
    path = f"preview/{platform}/targets/{digest}.{name}"
    require(pages.get(path) == {"bytes": current["length"], "sha256": digest},
            f"{platform}: missing or changed canonical ZIP for {release}")
    alias = f"winget-{release}-{name}"
    aliases = dict(retained)
    require(encode(aliases.setdefault(alias, current)) == encode(current)
            and encode(targets) == encode({name: current, **aliases}),
            f"{platform}: WinGet alias missing, changed or not previously approved")
    return aliases


# The last pre-alias roles are immutable public bytes. Counters need not be consecutive.
V070_TARGETS = {
    "macos-arm64": (35, "77836c0bcf3275c28c8f532becac5411039fa993494d968b5e6c6a0f9c94ebfe"),
    "windows-arm64": (36, "8fc31686e5c996b2ed76291a8aa84e46bde11b9c19f9cb544732376d18efe1d6"),
    "windows-x64": (49, "0db9aeaad822b1d1eba409069c00ac039d40aafffd6f7ff3f2999ae0f25c9e60"),
}


def check_target_history(plan, platform, signed, read, verify):
    """Rebuild the alias inventory from pinned, signed roles, also during refresh."""
    cfg = plan.data["platforms"][platform]
    pages = plan.data["pages"]
    expected = None if "retained_zip" in cfg else plan.tag[1:]
    aliases = {}
    prior = None
    if plan.tag == BRIDGE_TAG or (platform.startswith("windows-") and uses_winget_alias(plan.tag[1:])):
        prefix = f"preview/{platform}/metadata/"
        first, digest = V070_TARGETS[platform]
        if pages.get(prefix + f"{first}.targets.json", {}).get("sha256") != digest:
            first = 0
        versions = sorted(int(p[len(prefix):].split(".")[0]) for p in pages
                          if p.startswith(prefix) and p.endswith(".targets.json"))
        require(versions and versions[-1] == signed["version"], "unselected targets role")
        for version in versions[:-1]:
            if version <= first:
                continue
            path = prefix + f"{version}.targets.json"
            raw = read(path, pages[path])
            require({"bytes": len(raw), "sha256": sha(raw)} == pages[path], "prior targets pin differs")
            old = metadata(raw, "targets")
            require(old.signed.version == version, "wrong prior targets version")
            verify("targets", old.signed_bytes, old.signatures)
            previous_role = load_json(raw)["signed"]
            aliases = target_step(platform, previous_role, aliases, pages, previous=prior)
            prior = previous_role["targets"]
    target_step(platform, signed, aliases, pages, expected, previous=prior)


def verify_trust(plan, payload, work, *, channel=CHANNEL, timestamps=None):
    from tuf.api.exceptions import DownloadError, DownloadHTTPError, RepositoryError
    from tuf.ngclient import Updater
    from tuf.ngclient.fetcher import FetcherInterface

    class LocalFetcher(FetcherInterface):
        def _fetch(self, url):
            origin = platform_url(platform)
            require(url.startswith(origin), "TUF fetch outside the approved platform origin")
            path = prefix + url[len(origin):]
            if path not in plan.data["pages"]:
                raise DownloadHTTPError("absent from approved Pages snapshot", 404)
            if timestamps and path in timestamps:
                yield timestamps[path]
            else:
                with (payload / path).open("rb") as stream:
                    yield from iter(lambda: stream.read(CHUNK), b"")

    for platform, cfg in plan.data["platforms"].items():
        prefix = f"preview/{platform}/"
        bootstrap = cfg["bootstrap"]
        script = bounded_bytes(payload / (prefix + PLATFORMS[platform])).decode("utf-8")
        bootstrap_pin = plan.data["pages"][bootstrap]
        require(platform_url(platform) + bootstrap[len(prefix):] in script and bootstrap_pin["sha256"] in script and
                str(bootstrap_pin["bytes"]) in script and "\x00" not in script,
                f"{platform} installer does not pin the approved bootstrap")
        bundle = payload / bootstrap
        installation, _ = zip_json(bundle, "installation.json")
        _, anchor = zip_json(bundle, "trust/root.json")
        target_path = plan.platform_zip(platform)
        target_config, _ = zip_json(payload / target_path, "installation.json")
        _, target_root = zip_json(payload / target_path, "trust/root.json")
        target_manifest, target_manifest_raw = zip_json(payload / target_path, "manifest.json", 4 * 1024 * 1024)
        require(sha(anchor) == plan.data["root_sha256"] and target_root == anchor, f"{platform} embedded root differs")
        metadata_url = platform_url(platform) + "metadata/"
        target_url = platform_url(platform) + "targets/"
        expected = {"channel": channel, "metadata_url": metadata_url,
                    "target_url": target_url, "target": cfg["target"]}
        for installed in (installation, target_config):
            require(isinstance(installed, dict) and all(installed.get(key) == value for key, value in expected.items()),
                    f"{platform} bundle configuration differs")
        os_name, architecture = platform.split("-", 1)
        require(target_manifest.get("os") == os_name and target_manifest.get("architecture") == architecture
                and type(target_manifest.get("sequence")) is int and target_manifest["sequence"] > 0
                and isinstance(target_manifest.get("release"), str) and target_manifest["release"],
                f"{platform} target identity differs")
        if plan.data["schema"] >= 2 and "retained_zip" not in cfg:
            require(target_manifest["release"] == plan.tag[1:], f"{platform} release version differs from tag")
        expected_custom = {"colvia": {
            "version": 1, "channel": channel, "os": os_name, "architecture": architecture,
            "release": target_manifest["release"], "sequence": target_manifest["sequence"],
            "manifest_sha256": sha(target_manifest_raw),
        }}
        metadata_dir = work / ("tuf-" + platform)
        metadata_dir.mkdir()
        updater = Updater(metadata_dir=str(metadata_dir), metadata_base_url=metadata_url,
                          target_base_url=target_url, fetcher=LocalFetcher(), bootstrap=anchor)
        try:
            updater.refresh()
            info = updater.get_targetinfo(cfg["target"])
        except (DownloadError, RepositoryError) as error:
            raise Stop(f"{platform} TUF verification failed: {error}") from error
        # Require a top-level target so the layout matches the installed Colvia verifier.
        signed = load_json(bounded_bytes(metadata_dir / "targets.json"))["signed"]
        try:
            check_target_history(plan, platform, signed, lambda path, _: bounded_bytes(payload / path),
                                 metadata(anchor, "root").signed.verify_delegate)
        except (ValueError, KeyError, TypeError, RepositoryError) as error:
            raise Stop(f"{platform} target history verification failed: {error}") from error
        trusted_targets = signed["targets"]
        expected_pin = plan.data["pages"][target_path]
        require(info is not None and cfg["target"] in trusted_targets and
                info.length == expected_pin["bytes"] and info.hashes == {"sha256": expected_pin["sha256"]} and
                info.unrecognized_fields.get("custom") == expected_custom,
                f"{platform} signed target does not match the approved ZIP")
        require((payload / target_path).name == info.hashes["sha256"] + "." + cfg["target"],
                f"{platform} signed target path differs")
        # Use the actual TUF client's download path, which also checks consistent snapshots.
        verified = metadata_dir / "verified.zip"
        try:
            updater.download_target(info, filepath=str(verified))
        except (DownloadError, RepositoryError) as error:
            raise Stop(f"{platform} TUF target verification failed: {error}") from error
        require(file_pin(verified, expected_pin["bytes"]) == expected_pin, f"{platform} verified target differs")
        verified.unlink()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        value = urllib.parse.urlsplit(newurl)
        require(value.scheme == "https" and value.netloc in {
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"
        }, "unexpected Release download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_public(url, *, release=False):
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"})
    return urllib.request.build_opener(ReleaseRedirect() if release else NoRedirect()).open(request, timeout=25)


def read_marker():
    try:
        with open_public(BASE + MARKER) as response:
            require(response.status == 200, "unexpected Pages marker status")
            data = response.read(JSON_LIMIT + 1)
            require(len(data) <= JSON_LIMIT, "oversized Pages marker")
            return data
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def first_pages_is_empty():
    for path in ("", *(f"preview/{p}/{script}" for p, script in PLATFORMS.items()),
                 *(f"preview/{p}/metadata/timestamp.json" for p in PLATFORMS)):
        try:
            with open_public(BASE + path):
                return False
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
    return True


def retirement_071(plan):
    pages = plan.data["pages"]
    check_071_retirement_paths(plan.tag, pages)
    if plan.tag != "v0.7.1" or V071_RETIRED_TARGETS.keys() <= pages.keys():
        return None
    approval = V071_APPROVAL
    require(approval is not None and plan.data["previous_manifest_sha256"] == V070_MANIFEST
            and plan.data["source_commit"] == approval.source_commit
            and plan.digest == approval.manifest_sha256 and is_sha(approval.refresh_sha256),
            "v0.7.1 Pages retirement is not approved for this publication")
    require(not ({path.casefold() for path in pages} & {path.casefold() for path in V071_RETIRED_TARGETS}),
            "partial or renamed v0.7.1 retirement")
    return approval


def bridge_retirement(pages, digest):
    candidates = V072_RETIRED_TARGETS
    if candidates.keys() <= pages.keys():
        return None
    approval = V072_APPROVAL
    require(approval is not None and is_sha(digest) and digest == approval.manifest_sha256
            and is_sha(approval.refresh_sha256), "unapproved v0.7.2 retirement")
    require(not ({p.casefold() for p in candidates} & {p.casefold() for p in pages}),
            "partial v0.7.2 retirement")
    retained = {}
    for target, (expected, url) in candidates.items():
        if url.startswith(BASE):
            platform = target.split("/")[1]
            path = f"preview/{platform}/bootstrap/{expected['sha256']}.zip"
            require(url == BASE + path and pages.get(path) == expected,
                    f"missing or changed bootstrap replacement: {path}")
            retained[path] = expected
    hashes = {pin["sha256"] for pin, _ in candidates.values()}
    for path, pin in pages.items():
        if pin["sha256"] in hashes:
            require(retained.get(path) == pin, "unexpected copy of a retired ZIP")
    return approval


def retirement_for(plan):
    if plan.tag != BRIDGE_TAG:
        return retirement_071(plan)
    approval = bridge_retirement(plan.data["pages"], plan.digest)
    if approval:
        require(V071_APPROVAL is not None and
                plan.data["previous_manifest_sha256"] == V071_APPROVAL.manifest_sha256 and
                plan.data["source_commit"] == approval.source_commit,
                "v0.7.2 retirement requires the reviewed predecessor and source")
    return approval


def decide_pages(plan, live, is_empty, verify_progress):
    approval = retirement_for(plan)
    previous = plan.data["previous_manifest_sha256"]
    if live == plan.marker:
        return False
    if live is None:
        require(previous is None and is_empty(), "missing marker on a non-empty or previously published site")
        return True
    marker = load_json(live)
    require(isinstance(marker, dict) and set(marker) == {"tag", "manifest_sha256", "root_sha256", "pages"} and
            previous is not None and marker["manifest_sha256"] == previous and marker["tag"] != plan.tag,
            "live Pages does not match the approved predecessor")
    require(marker["root_sha256"] == plan.data["root_sha256"], "bootstrap root changed; use a reviewed root transition")
    if plan.tag == BRIDGE_TAG:
        require(marker["tag"] == "v0.7.1", "transition requires the live 0.7.1 predecessor")
    site_files(marker["pages"])
    successor_pages = plan.data["pages"]
    predecessor_pages = marker["pages"]
    transition = (marker["tag"], previous, plan.tag, plan.data["source_commit"])
    retired = (
        V063_RETIRED_TARGETS
        if transition == V063_RETIREMENT
        and all(predecessor_pages.get(path) == expected and path not in successor_pages
                for path, expected in V063_RETIRED_TARGETS.items())
        else {}
    )
    if approval and plan.tag == BRIDGE_TAG:
        require(sha(live) == V071_MARKER and
                predecessor_pages.keys() - successor_pages.keys() == V072_RETIRED_TARGETS.keys() and
                all(predecessor_pages[path] == pin for path, (pin, _) in V072_RETIRED_TARGETS.items()),
                "expected exactly nine reviewed targets from the v0.7.1 site")
        retired = V072_RETIRED_TARGETS
    elif approval:
        require(marker["tag"] == "v0.7.0" and sha(live) == V070_MARKER
                and predecessor_pages.keys() - successor_pages.keys() == V071_RETIRED_TARGETS.keys()
                and all(predecessor_pages[path] == expected
                        for path, (expected, _) in V071_RETIRED_TARGETS.items()),
                "expected exactly seven pinned targets from the approved v0.7.0 site")
        retired = V071_RETIRED_TARGETS
    for path, old in predecessor_pages.items():
        if path in retired:
            continue
        new = successor_pages.get(path)
        mutable = path in ("index.html", "privacy/index.html") or path.endswith(("/install.sh", "/install.ps1", "/metadata/timestamp.json"))
        require(new is not None and (mutable or new == old), f"previous Pages file lost or replaced: {path}")
    verify_progress(marker["pages"])
    return True


def timestamp_version(raw):
    value = load_json(raw)["signed"]
    version = value["version"]
    require(value["_type"] == "timestamp" and type(version) is int and version > 0, "invalid timestamp")
    return version


def live_pinned_json(path, expected):
    require(expected["bytes"] <= JSON_LIMIT, f"oversized prior metadata: {path}")
    with open_public(BASE + path) as response:
        raw = response.read(expected["bytes"] + 1)
        require(response.status == 200 and {"bytes": len(raw), "sha256": sha(raw)} == expected,
                f"live metadata does not match the predecessor: {path}")
    return raw


def timestamp_path(platform):
    return f"preview/{platform}/metadata/timestamp.json"


def original_timestamp_path(platform):
    return f"preview/{platform}/approved-timestamp.json"


def public_document(path, *, missing=False):
    try:
        with open_public(BASE + path) as response:
            require(response.status == 200, f"unexpected response for {path}")
            raw = response.read(JSON_LIMIT + 1)
            require(len(raw) <= JSON_LIMIT, f"oversized Pages document: {path}")
            return raw
    except urllib.error.HTTPError as error:
        if missing and error.code == 404:
            error.close()
            return None
        raise


def approved_live_plan(marker, raw, digest):
    require(marker is not None and raw is not None, "no approved Pages publication")
    head = load_json(marker)
    require(isinstance(head, dict), "invalid publication marker")
    plan = read_plan(raw, head.get("tag"), digest)
    require(marker == plan.marker, "live approval differs from the approved manifest")
    return plan


def freshness_pins(plan, record_raw):
    pages = dict(plan.data["pages"])
    if record_raw is not None:
        record = load_json(record_raw)
        require(isinstance(record, dict) and set(record) == {"schema", "manifest_sha256", "timestamps"}
                and type(record["schema"]) is int and record["schema"] == 1
                and record["manifest_sha256"] == plan.digest, "timestamp record belongs to a different approval")
        rows = record["timestamps"]
        require(isinstance(rows, dict) and rows.keys() == {timestamp_path(p) for p in PLATFORMS},
                "timestamp record must include all three platforms")
        for path, row in rows.items():
            require(isinstance(row, dict) and set(row) == {"bytes", "sha256", "version", "expires"},
                    f"invalid timestamp record entry: {path}")
            file = {name: row[name] for name in ("bytes", "sha256")}
            require(valid_pin(file) and file["bytes"] <= JSON_LIMIT, f"invalid timestamp pin: {path}")
            pages[path] = file
    return pages


def metadata(raw, role):
    from tuf.api.metadata import Metadata
    load_json(raw)  # Reject ambiguous JSON before TUF parses the same bytes.
    value = Metadata.from_bytes(raw)
    require(value.signed.type == role and type(value.signed.version) is int and value.signed.version > 0,
            f"wrong or invalid metadata role: {role}")
    return value


def timestamp_row(raw, value):
    return {"bytes": len(raw), "sha256": sha(raw), "version": value.signed.version,
            "expires": value.signed.expires.isoformat()}


@dataclass(frozen=True)
class TimestampState:
    current: object
    root: object
    upstream_expires: datetime
    raw: bytes


def referenced_metadata(read, pages, prefix, role, reference):
    path = prefix + f"{reference.version}.{role}.json"
    require(path in pages and reference.length == pages[path]["bytes"]
            and reference.hashes == {"sha256": pages[path]["sha256"]}, f"{role} differs from approval")
    raw = read(path, pages[path])
    reference.verify_length_and_hashes(raw)
    value = metadata(raw, role)
    require(value.signed.version == reference.version, f"wrong {role} version")
    return value


def check_timestamp_state(plan, record_raw, read, *, at, upstream_fresh):
    """Verify approval, exact snapshot lineage and the current timestamp, including after its expiry."""
    from tuf.api.exceptions import RepositoryError

    pages = freshness_pins(plan, record_raw)
    expected_rows = load_json(record_raw)["timestamps"] if record_raw is not None else {}
    states = {}
    for platform in PLATFORMS:
        try:
            prefix = f"preview/{platform}/metadata/"
            path = timestamp_path(platform)
            root_pin = plan.data["pages"].get(prefix + "1.root.json")
            require(root_pin is not None and root_pin["sha256"] == plan.data["root_sha256"],
                    "public root does not match the approved root")
            trusted = metadata(read(prefix + "1.root.json", root_pin), "root")
            require(trusted.signed.version == 1 and trusted.signed.consistent_snapshot is True,
                    "expected the approved initial consistent-snapshot root")
            verify = trusted.signed.verify_delegate
            verify("root", trusted.signed_bytes, trusted.signatures)
            approved = metadata(read(original_timestamp_path(platform), plan.data["pages"][path]), "timestamp")
            live_raw = read(path, pages[path])
            live = metadata(live_raw, "timestamp")
            verify("timestamp", approved.signed_bytes, approved.signatures)
            verify("timestamp", live.signed_bytes, live.signatures)
            require(live.signed.snapshot_meta.to_dict() == approved.signed.snapshot_meta.to_dict(),
                    "timestamp selects a different snapshot")
            if record_raw is not None:
                require(live.signed.version > approved.signed.version
                        and expected_rows[path] == timestamp_row(live_raw, live),
                        "timestamp version or record differs")
            snapshot = referenced_metadata(read, pages, prefix, "snapshot", approved.signed.snapshot_meta)
            verify("snapshot", snapshot.signed_bytes, snapshot.signatures)
            targets = referenced_metadata(read, pages, prefix, "targets", snapshot.signed.meta["targets.json"])
            verify("targets", targets.signed_bytes, targets.signatures)
            check_target_history(plan, platform, targets.signed.to_dict(), read, verify)
            selected = targets.signed.targets[plan.data["platforms"][platform]["target"]]
            zip_path = plan.platform_zip(platform)
            zip_pin = plan.data["pages"][zip_path]
            require(selected.length == zip_pin["bytes"] and selected.hashes == {"sha256": zip_pin["sha256"]},
                    "targets selects a different ZIP")
            upstream_expires = min(trusted.signed.expires, snapshot.signed.expires, targets.signed.expires)
            require(not upstream_fresh or at < upstream_expires, "root, snapshot or targets has expired")
            states[path] = TimestampState(live, trusted, upstream_expires, live_raw)
        except (Stop, ValueError, KeyError, TypeError, RepositoryError) as error:
            raise Stop(f"{platform}: {error}") from error
    return states


def live_freshness(marker, digest, *, upstream_fresh=True, require_approval=False, retirement=None):
    record = public_document(FRESHNESS, missing=True)
    if retirement:
        require(record is not None and sha(record) == retirement.refresh_sha256,
                "live refresh record differs from retirement approval")
    raw = public_document(APPROVAL, missing=True) if record is not None or require_approval else None
    if record is None:
        if require_approval:
            approved_live_plan(marker, raw, digest)
        return record, {}, None
    plan = approved_live_plan(marker, raw, digest)
    states = check_timestamp_state(plan, record, live_pinned_json, at=datetime.now(timezone.utc),
                                   upstream_fresh=upstream_fresh)
    if retirement:
        now = datetime.now(timezone.utc)
        require(all(now < state.current.signed.expires for state in states.values()),
                "live timestamp expired before retirement")
    return record, {path: state.raw for path, state in states.items()}, freshness_pins(plan, record)


def verify_retained_platforms(plan, old_pages):
    for platform, cfg in plan.data["platforms"].items():
        if "retained_zip" in cfg:
            prefix = f"preview/{platform}/"
            before = {p: v for p, v in old_pages.items() if p.startswith(prefix)}
            after = {p: v for p, v in plan.data["pages"].items() if p.startswith(prefix)}
            require(before == after, f"retained platform files changed: {platform}")


def verify_timestamp_progress(old_pages, payload, plan):
    for platform in PLATFORMS:
        path = f"preview/{platform}/metadata/timestamp.json"
        raw = live_pinned_json(path, old_pages[path])
        new = bounded_bytes(payload / path)
        require(new == raw or timestamp_version(new) > timestamp_version(raw),
                f"timestamp version would go backward or be reused: {platform}")
        old_snapshot = load_json(raw)["signed"]["meta"]["snapshot.json"]["version"]
        new_snapshot = load_json(new)["signed"]["meta"]["snapshot.json"]["version"]
        require(type(old_snapshot) is int and type(new_snapshot) is int and
                0 < old_snapshot <= new_snapshot, f"snapshot version would go backward: {platform}")
        parent = f"preview/{platform}/metadata/"
        old_snap_path = parent + f"{old_snapshot}.snapshot.json"
        old_snap = live_pinned_json(old_snap_path, old_pages[old_snap_path])
        new_snap = bounded_bytes(payload / (parent + f"{new_snapshot}.snapshot.json"))
        old_ref = load_json(old_snap)["signed"]["meta"]["targets.json"]
        old_targets = old_ref["version"]
        new_targets = load_json(new_snap)["signed"]["meta"]["targets.json"]["version"]
        require(type(old_targets) is int and type(new_targets) is int and
                0 < old_targets <= new_targets, f"targets version would go backward: {platform}")
        if platform.startswith("windows-") or plan.tag == BRIDGE_TAG:
            # The predecessor's selected role, not a role inserted in the incoming tree,
            # determines the exact aliases which the successor must carry forward.
            old_path = parent + f"{old_targets}.targets.json"
            old_pin = old_pages.get(old_path)
            require(old_pin and old_ref.get("length") == old_pin["bytes"]
                    and old_ref.get("hashes") == {"sha256": old_pin["sha256"]},
                    f"{platform}: predecessor targets differ from the approved snapshot")
            prior = load_json(live_pinned_json(old_path, old_pin))["signed"]["targets"]
            retained = {name: row for name, row in prior.items() if name != f"colvia-{platform}.zip"}
            selected = load_json(bounded_bytes(payload / parent / f"{new_targets}.targets.json"))["signed"]
            expected = BRIDGE if plan.tag == BRIDGE_TAG else None
            target_step(platform, selected, retained, plan.data["pages"], expected, previous=prior)


def verify_retirement_files(*, deployed, bridge=False):
    targets = V072_RETIRED_TARGETS if bridge else V071_RETIRED_TARGETS
    for path, (expected, replacement) in targets.items():
        if deployed:
            try:
                with open_public(BASE + path):
                    raise Stop(f"retired Pages path still available: {path}")
            except urllib.error.HTTPError as error:
                error.close()
                require(error.code == 404, f"cannot verify retired Pages path: {path}")
        else:
            with open_public(BASE + path) as response:
                require(response.status == 200 and pin(response, expected["bytes"]) == expected,
                        f"retirement Pages bytes differ: {path}")
        with open_public(replacement, release=not replacement.startswith(BASE)) as response:
            require(response.status == 200 and pin(response, expected["bytes"]) == expected,
                    f"retirement replacement bytes differ: {path}")


def verify_predecessor(plan, live, old, payload):
    previous = plan.data["previous_manifest_sha256"]
    approval = retirement_for(plan)
    if approval:
        require(os.environ.get("COLVIA_APPROVED_MANIFEST_SHA256") == previous,
                "repository approval differs from the reviewed predecessor")
    retiring_legacy_targets = any(
        path in old and path not in plan.data["pages"] for path in V063_RETIRED_TARGETS
    )
    record, _, effective = live_freshness(
        live, previous, upstream_fresh=bool(approval),
        require_approval=retiring_legacy_targets or uses_winget_alias(plan.tag[1:]),
        retirement=approval)
    verify_retained_platforms(plan, effective or old)
    verify_timestamp_progress(effective or old, payload, plan)
    if approval:
        if plan.tag == BRIDGE_TAG:
            verify_retirement_files(deployed=False, bridge=True)
        else:
            verify_retirement_files(deployed=False)
        require(sha(public_document(APPROVAL)) == previous, "Pages approval changed during retirement checks")
    require(read_marker() == live and public_document(FRESHNESS, missing=True) == record,
            "Pages changed during predecessor verification")


def verify_live(plan):
    return verify_live_marker(plan.tag, plan.digest, sha(plan.marker))


def verify_live_marker(tag, manifest_digest, marker_digest, *, require_approval=False):
    live = read_marker()
    require(live is not None and is_sha(marker_digest) and sha(live) == marker_digest,
            "Pages is not serving the approved publication marker")
    marker = load_json(live)
    require(marker["tag"] == tag and marker["manifest_sha256"] == manifest_digest, "Pages publication identity differs")
    site_files(marker["pages"])
    check_071_retirement_paths(tag, marker["pages"])
    if tag == BRIDGE_TAG and bridge_retirement(marker["pages"], manifest_digest) and require_approval:
        verify_retirement_files(deployed=True, bridge=True)
    record, stamps, effective = live_freshness(live, manifest_digest, require_approval=require_approval)
    if tag == "v0.7.1" and not V071_RETIRED_TARGETS.keys() <= marker["pages"].keys():
        require(V071_APPROVAL is not None and manifest_digest == V071_APPROVAL.manifest_sha256
                and not V071_RETIRED_TARGETS.keys() & marker["pages"].keys(),
                "unexpected v0.7.1 publication without retained targets")
        if require_approval:
            verify_retirement_files(deployed=True)
    if require_approval and record is None:
        for platform in PLATFORMS:
            live_pinned_json(original_timestamp_path(platform), marker["pages"][timestamp_path(platform)])
    for path, expected in sorted((effective or marker["pages"]).items()):
        with open_public(BASE + path) as response:
            require(response.status == 200 and pin(response, expected["bytes"]) == expected,
                    f"Pages bytes differ: {path}")
    require(read_marker() == live and public_document(FRESHNESS, missing=True) == record,
            "Pages changed during verification")
    return stamps


def seed_timestamp_baseline(plan, verified_timestamps):
    expected = {APPROVAL: {"bytes": len(plan.raw), "sha256": plan.digest}}
    expected.update({original_timestamp_path(platform): plan.data["pages"][timestamp_path(platform)]
                     for platform in PLATFORMS})
    documents = {path: public_document(path, missing=True) for path in expected}
    require(read_marker() == plan.marker, "Pages changed during timestamp baseline verification")
    if all(raw is None for raw in documents.values()):
        require(not verified_timestamps and public_document(FRESHNESS, missing=True) is None,
                "cannot seed a timestamp baseline over a refresh record")
        return True
    for path, raw in documents.items():
        require(raw is not None and {"bytes": len(raw), "sha256": sha(raw)} == expected[path],
                f"timestamp baseline is partial or differs from approval: {path}")
    return False


def check_site_size(site):
    total = sum(path.stat().st_size for path in site.rglob("*") if path.is_file())
    require(total <= PAGES_LIMIT, f"final Pages site exceeds size limit: {total} bytes")


def render_pages(plan, payload, work):
    site = work / "site"
    site.mkdir()
    for path in plan.data["pages"]:
        target = site / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(payload / path, target)
    (site / MARKER).write_bytes(plan.marker)
    require(sha(plan.raw) == plan.digest, "missing original approved manifest")
    (site / APPROVAL).write_bytes(plan.raw)
    for platform in PLATFORMS:
        shutil.copyfile(site / timestamp_path(platform), site / original_timestamp_path(platform))
    check_site_size(site)


class GitHub:
    def __init__(self):
        require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REPOSITORY") == REPO and
                os.environ.get("GITHUB_REF") == "refs/heads/main" and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch",
                "publishing steps run only in the approved repository's manual workflow")
        self.commit = os.environ.get("GITHUB_SHA", "")
        require(re.fullmatch(r"[0-9a-f]{40}", self.commit), "missing downloads checkout commit")
        self.api_path = f"repos/{REPO}"

    def gh(self, args, *, data=None):
        args = ["gh", "api", "--hostname", "github.com", *args]
        return subprocess.run(args, input=data, stdout=subprocess.PIPE,
                              check=True, timeout=240).stdout

    def api(self, path, *, method=None, data=None, paginate=False):
        args = [path]
        if paginate:
            args += ["--paginate", "--slurp"]
        if method:
            args += ["--method", method]
        if data is not None:
            args += ["--input", "-"]
        return load_json(self.gh(args, data=encode(data) if data is not None else None))

    def releases(self):
        pages = self.api(self.api_path + "/releases?per_page=100", paginate=True)
        return [row for page in pages for row in page]

    def release(self, tag):
        found = [row for row in self.releases() if row["tag_name"] == tag]
        require(len(found) <= 1, f"multiple Releases for {tag}")
        return found[0] if found else None

    def latest_release(self):
        return self.api(f"{self.api_path}/releases/latest")

    def assets(self, release):
        pages = self.api(f"{self.api_path}/releases/{release['id']}/assets?per_page=100", paginate=True)
        return [row for page in pages for row in page]

    def download(self, asset, destination, limit):
        require(type(asset["id"]) is int and asset["state"] == "uploaded" and
                0 < asset["size"] <= limit, f"invalid staged asset: {asset['name']}")
        # GitHub's asset API may redirect this authenticated request to its storage.
        command = ["gh", "api", "--hostname", "github.com",
                   f"{self.api_path}/releases/assets/{asset['id']}",
                   "-H", "Accept: application/octet-stream"]
        # Limit the transfer to the advertised size and retain a partial file on failure.
        with destination.open("xb") as output, subprocess.Popen(command, stdout=subprocess.PIPE) as job:
            try:
                result = pin(job.stdout, asset["size"], output)
                require(job.wait(timeout=240) == 0 and result["bytes"] == asset["size"],
                        f"incomplete staged asset: {asset['name']}")
            except BaseException:
                if job.poll() is None:
                    job.kill()
                raise

    def create(self, plan, notes):
        return self.api(f"{self.api_path}/releases", method="POST", data={
            "tag_name": plan.tag, "target_commitish": self.commit, "name": plan.tag,
            "body": notes, "draft": True, "prerelease": is_prerelease(plan.tag),
        })

    def upload(self, release, name, path):
        url = f"https://uploads.github.com/{self.api_path}/releases/{release['id']}/assets"
        url += "?name=" + urllib.parse.quote(name, safe="")
        return load_json(self.gh([url, "--method", "POST", "--input", str(path),
                                  "-H", "Content-Type: application/octet-stream"]))

    def publish(self, release):
        tag = release["tag_name"]
        prerelease = is_prerelease(tag)
        make_latest = False
        if not prerelease:
            version = tag_version(tag)
            make_latest = not any(
                not (row["draft"] or row["prerelease"])
                and is_tag(row["tag_name"])
                and not is_prerelease(row["tag_name"])
                and tag_version(row["tag_name"]) > version
                for row in self.releases()
            )
        return self.api(f"{self.api_path}/releases/{release['id']}", method="PATCH",
                        data={"draft": False, "prerelease": prerelease,
                              "make_latest": str(make_latest).lower()})

    def require_release_review(self):
        env = self.api(f"{self.api_path}/environments/release-publication")
        require(any(rule["type"] == "required_reviewers" and rule.get("reviewers")
                    for rule in env["protection_rules"]),
                "configure a required reviewer on release-publication before deploying Pages")

    def tag_commit(self, tag):
        rows = self.api(f"{self.api_path}/git/matching-refs/tags/{tag}")
        exact = [row["object"] for row in rows if row["ref"] == f"refs/tags/{tag}"]
        require(len(exact) <= 1, "ambiguous published Git tag")
        if exact:
            require(exact[0]["type"] == "commit", "unexpected non-lightweight release tag")
            return exact[0]["sha"]
        return None


def get_staging(github, tag):
    staging = github.release("staging-" + tag)
    require(staging and staging["draft"], "approved staging Release must be an unpublished draft")
    assets = github.assets(staging)
    require(len(assets) == 2 and {row["name"] for row in assets} == {MANIFEST, ARCHIVE},
            "staging draft must contain exactly the manifest and input archive")
    return {row["name"]: row for row in assets}


def check_asset(asset, name, expected):
    require(asset["name"] == name and asset["state"] == "uploaded" and
            asset["size"] == expected["bytes"] and asset.get("digest") == "sha256:" + expected["sha256"],
            f"Release attachment differs: {name}")


def verify_public_asset(plan, asset, name, expected):
    expected_url = f"https://github.com/{REPO}/releases/download/{plan.tag}/{name}"
    require(asset.get("browser_download_url") == expected_url, f"unexpected Release URL: {name}")
    with open_public(expected_url, release=True) as response:
        require(response.status == 200 and pin(response, expected["bytes"]) == expected,
                f"public Release bytes differ: {name}")


def complete_release(github, plan, payload, verify_pages=verify_live, verify_asset=verify_public_asset):
    notes = bounded_bytes(payload / "RELEASE-NOTES.md").decode("utf-8")
    prerelease = is_prerelease(plan.tag)
    release = github.release(plan.tag)
    tag_commit = github.tag_commit(plan.tag)
    require(tag_commit is None or tag_commit == github.commit, "existing Git tag points to a different downloads commit")
    if release is None:
        require(tag_commit is None, "Git tag exists without its expected release")
        release = github.create(plan, notes)
    require(release["tag_name"] == plan.tag and release["name"] == plan.tag and
            release["body"] == notes and release["prerelease"] is prerelease and
            (not release["draft"] or not release.get("immutable")), "existing Release identity, type or notes differ")
    if release["draft"] and tag_commit is None:
        require(release["target_commitish"] == github.commit, "Release draft targets a different downloads commit")
    assets = github.assets(release)
    by_name = {item["name"]: item for item in assets}
    require(len(assets) == len(by_name) and set(by_name) <= set(plan.release_pins),
            "unexpected or duplicate Release attachments")
    for name, asset in by_name.items():
        check_asset(asset, name, plan.release_pins[name])
    if release["draft"]:
        for name, expected in sorted(plan.release_pins.items()):
            if name not in by_name:
                relative = plan.release_path(name)
                by_name[name] = github.upload(release, name, payload / relative)
                check_asset(by_name[name], name, expected)
        verify_pages(plan)
        release = github.publish(release)
        published_assets = github.assets(release)
        by_name = {item["name"]: item for item in published_assets}
        require(len(by_name) == len(published_assets), "duplicate public Release attachments")
        for name, expected in plan.release_pins.items():
            if name in by_name:
                check_asset(by_name[name], name, expected)
    require(not release["draft"] and release["prerelease"] is prerelease and
            github.tag_commit(plan.tag) == github.commit, "Release publication or tag could not be verified")
    require(set(by_name) == set(plan.release_pins), "public Release is missing attachments")
    for name, expected in sorted(plan.release_pins.items()):
        verify_asset(plan, by_name[name], name, expected)
    if not prerelease:
        latest = github.latest_release()
        require(isinstance(latest, dict), "invalid GitHub Latest response")
        latest_tag = latest.get("tag_name")
        require(latest.get("draft") is False and latest.get("prerelease") is False
                and is_tag(latest_tag) and not is_prerelease(latest_tag)
                and (latest_tag == plan.tag or tag_version(latest_tag) > tag_version(plan.tag)),
                f"GitHub Latest does not identify {plan.tag} or a newer regular release")
        print(f"Verified GitHub Latest release {latest_tag}")
    print(f"Verified Release ID {release['id']}, tag {plan.tag}, and all public attachments")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("pack", "local", "prepare", "verify", "release"))
    parser.add_argument("--work", type=Path, required=True, help="new work directory")
    parser.add_argument("--manifest", type=Path, help="local check: approved manifest")
    parser.add_argument("--archive", type=Path, help="local check: staged input archive")
    parser.add_argument("--spec", type=Path, help="pack: release identity and platform mappings")
    parser.add_argument("--source", type=Path, help="pack: approved Pages tree plus RELEASE-NOTES.md")
    parser.add_argument("--output", type=Path, help="pack: new directory for the two staging assets")
    args = parser.parse_args()
    pack_fields = (args.spec, args.source, args.output)
    if args.step == "pack":
        require(all(pack_fields) and args.manifest is None and args.archive is None,
                "pack needs --spec, --source, and --output")
        make_input(args.spec, args.source, args.output, args.work)
        return
    require(not any(pack_fields), "pack options apply only to pack")
    tag = os.environ.get("RELEASE_TAG", "")
    digest = os.environ.get("MANIFEST_SHA256", "")
    require(is_tag(tag) and is_sha(digest), "set RELEASE_TAG and the approved MANIFEST_SHA256")
    if args.step == "local":
        require(args.manifest is not None and args.archive is not None, "local needs --manifest and --archive")
        plan = read_plan(bounded_bytes(args.manifest), tag, digest)
        args.work.mkdir()
        payload = unpack(plan, args.archive, args.work)
        verify_trust(plan, payload, args.work)
        render_pages(plan, payload, args.work)
        print(f"Local validation passed for {plan.tag}, {plan.digest}")
        return
    require(args.manifest is None and args.archive is None, "workflow reads inputs from its staging draft")
    if args.step == "verify":
        verify_live_marker(tag, digest, os.environ.get("PAGES_MARKER_SHA256", ""), require_approval=True)
        print("Verified anonymous Pages responses")
        return
    seed = os.environ.get("SEED_TIMESTAMP_BASELINE", "false")
    require(seed in ("true", "false"), "invalid timestamp baseline selection")
    seed = seed == "true"
    if seed:
        require(args.step == "prepare" and tag == "v0.1.1" and os.environ.get("PAGES_ONLY") == "true",
                "timestamp baseline seeding requires v0.1.1 and a Pages-only run")
    github = GitHub()
    args.work.mkdir()
    staging = get_staging(github, tag)
    manifest_path = args.work / MANIFEST
    github.download(staging[MANIFEST], manifest_path, JSON_LIMIT)
    plan = read_plan(bounded_bytes(manifest_path), tag, digest)
    retirement_for(plan)  # Reject unbound staging inputs before fetching the archive.
    print(f"Approved publication: {plan.tag}, {plan.digest}, source {plan.data['source_commit']}")
    timestamps = verify_live(plan) if args.step == "release" else None
    archive_path = args.work / ARCHIVE
    github.download(staging[ARCHIVE], archive_path, STAGING_ZIP_LIMIT)
    payload = unpack(plan, archive_path, args.work)
    if args.step == "prepare":
        live = read_marker()
        if seed:
            require(live == plan.marker, "live Pages does not match the approved v0.1.1 publication")
        timestamps = verify_live(plan) if live == plan.marker else None
        verify_trust(plan, payload, args.work, timestamps=timestamps)
        review_requested = os.environ.get("REVIEW_INSTALLATION", "false")
        require(review_requested in ("true", "false"), "invalid installation review selection")
        review = plan.data["previous_manifest_sha256"] is None or review_requested == "true"
        if review:
            github.require_release_review()

        if seed:
            deploy = seed_timestamp_baseline(plan, timestamps)
            print("Adding the four approved timestamp baseline files" if deploy
                  else "Approved timestamp baseline already live; skipping deployment")
        else:
            deploy = decide_pages(plan, live, first_pages_is_empty,
                                  lambda old: verify_predecessor(plan, live, old, payload))
            if not deploy:
                print("Approved Pages snapshot already live; skipping deployment")
        if deploy:
            render_pages(plan, payload, args.work)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"deploy={str(deploy).lower()}\nmarker_sha256={sha(plan.marker)}\n")
            output.write(f"environment={'release-publication' if review else 'preview-release'}\n")
    else:
        verify_trust(plan, payload, args.work, timestamps=timestamps)
        complete_release(github, plan, payload)


if __name__ == "__main__":
    try:
        main()
    except (Stop, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f"Publication stopped: {error}", file=sys.stderr)
        sys.exit(1)
