"""Offline signed publication chains using the verifier dependencies in scripts/."""
import copy
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import Metadata, MetaFile, Root, Snapshot, TargetFile, Targets, Timestamp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish as pub
import refresh_timestamp as refresh


def pin(raw):
    return dict(bytes=len(raw), sha256=pub.sha(raw))


def parse(data):
    raw = pub.encode(data)
    return pub.read_plan(raw, data["tag"], pub.sha(raw))


class WinGetTargets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.now = datetime.now(timezone.utc)
        cls.expires = cls.now + timedelta(days=14)
        cls.signer = CryptoSigner.generate_ed25519()
        root = Root(expires=cls.expires)
        for role in root.roles:
            root.add_key(cls.signer.public_key, role)
        cls.root = cls.signed(root)

    @classmethod
    def signed(cls, value):
        document = Metadata(value)
        document.sign(cls.signer)
        return document.to_bytes()

    def build(self, last, mutate=None):
        files = {"index.html": b"site", "privacy/index.html": b"privacy"}
        inventory = {p: {} for p in pub.PLATFORMS}
        prior = "a" * 64
        for minor in range(last + 1):
            release, version = f"0.7.{minor}", (1, 7, 9, 13)[minor]
            tag = "v" + release
            zips, cfgs = {}, {}
            for platform, script in pub.PLATFORMS.items():
                os_name, arch = platform.split("-")
                name = f"colvia-{platform}.zip"
                prefix = f"preview/{platform}/"
                directory = prefix + "metadata/"
                url = pub.platform_url(platform)
                config = dict(target=name, metadata_url=url + "metadata/", target_url=url + "targets/",
                              channel="preview")
                product = dict(os=os_name, architecture=arch, release=release, sequence=version)
                archive = BytesIO()
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr(zipfile.ZipInfo("installation.json"), pub.encode(config))
                    z.writestr(zipfile.ZipInfo("manifest.json"), pub.encode(product))
                    z.writestr(zipfile.ZipInfo("trust/root.json"), self.root)
                raw = archive.getvalue()
                path = prefix + "targets/" + pub.sha(raw) + "." + name
                files[path] = raw
                files[prefix + script] = (pub.BASE + path + " " + str(len(raw))).encode()
                zips[f"colvia-{tag}-{platform}.zip"] = path
                cfgs[platform] = dict(bootstrap=path, target=name)
                row = dict(length=len(raw), hashes=dict(sha256=pub.sha(raw)), custom=dict(
                    colvia=dict(product, channel="preview", manifest_sha256=pub.sha(pub.encode(product)), version=1)))
                if minor and os_name == "windows":
                    inventory[platform][f"winget-{release}-{name}"] = copy.deepcopy(row)
                rows = copy.deepcopy(inventory[platform]) | {name: row}
                if mutate and minor == last:
                    mutate(platform, name, rows)
                targets = self.signed(Targets(version=version, expires=self.expires, targets={
                    key: TargetFile.from_dict(copy.deepcopy(value), key) for key, value in rows.items()}))
                snapshot = self.signed(Snapshot(version=version, expires=self.expires, meta={
                    "targets.json": MetaFile.from_data(version, targets, ["sha256"])}))
                stamp = self.signed(Timestamp(version=version, expires=self.expires,
                    snapshot_meta=MetaFile.from_data(version, snapshot, ["sha256"])))
                files[directory + "1.root.json"] = self.root
                files[directory + f"{version}.targets.json"] = targets
                files[directory + f"{version}.snapshot.json"] = snapshot
                files[directory + "timestamp.json"] = stamp
            data = dict(tag=tag, channel="preview", source_commit="f" * 40, previous_manifest_sha256=prior,
                        base_url=pub.BASE, root_sha256=pub.sha(self.root), schema=4 if minor else 3,
                        platforms=cfgs, pages={k: pin(v) for k, v in files.items()}, release_zips=zips,
                        release_exes={f"colvia-{release}-windows-{arch}-setup.exe": pin(b"exe")
                                      for arch in ("arm64", "x64")}, notes=pin(b"notes"))
            if minor:
                data["release_scripts"] = {pub.MAC_ASSET: pub.MAC_INSTALLER}
            data["checksums"] = pin(pub.Plan(tag, "", data).checksum_bytes())
            plan = parse(data)
            prior = plan.digest
        for platform in pub.PLATFORMS:
            files[pub.original_timestamp_path(platform)] = files[pub.timestamp_path(platform)]
        return plan, files

    def tree(self, files):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, raw in files.items():
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(raw)
        return root

    def check_refresh(self, plan, files):
        return pub.check_timestamp_state(plan, None, lambda name, _: files[name], at=self.now, upstream_fresh=True)

    def check_progress(self, old, files, plan, root):
        def read(path, expected):
            self.assertEqual(pin(files[path]), expected)
            return files[path]

        with patch.object(pub, "live_pinned_json", side_effect=read):
            pub.verify_timestamp_progress(old.data["pages"], root, plan)

    def test_signed_chain_downloads_only_canonical_files_and_preserves_history(self):
        for minor in range(4):
            plan, files = self.build(minor)
            root = self.tree(files)
            self.assertFalse(any(".winget-" in path for path in files))
            self.assertEqual(3 * (minor + 1), sum(path.endswith(".zip") for path in files))
            pub.verify_trust(plan, root, root)
            self.assertEqual(len(self.check_refresh(plan, files)), 3)
            if minor:
                self.assertEqual(plan.data["previous_manifest_sha256"], old.digest)
                self.check_progress(old, previous, plan, root)
            old, previous = plan, files

    def test_weekly_refresh_keeps_all_aliases_and_canonical_files(self):
        plan, files = self.build(3)
        files.update({pub.MARKER: plan.marker, pub.APPROVAL: plan.raw})

        def fetch(url):
            stream = BytesIO(files[url.removeprefix(pub.BASE)])
            stream.status = 200
            return stream

        work = self.tree({}) / "refresh"
        with patch.object(pub, "open_public", side_effect=fetch), patch.object(
                pub, "public_document", side_effect=lambda path, **_: files.get(path)):
            refresh.prepare(work, plan.digest, lambda: self.signer, at=self.now)
        site = work / "site"
        for path in files:
            if not path.endswith("/timestamp.json"):
                self.assertEqual((site / path).read_bytes(), files[path])
        self.assertTrue((site / pub.FRESHNESS).exists())

    def test_signed_but_wrong_aliases_fail_during_pack_and_refresh(self):
        for case in ("no-current", "lost", "new-extra", "old-altered", "wrong-os", "wrong-version",
                     "extra-field", "wrong-length", "wrong-hash", "legacy", "mac", "wrong-type"):
            def change(platform, name, rows):
                if case == "mac":
                    if platform == "macos-arm64":
                        rows["winget-0.7.3-" + name] = rows[name]
                    return
                if platform != "windows-arm64":
                    return
                alias = "winget-0.7.3-" + name
                if case == "legacy":
                    rows["winget-0.7.0-" + name] = rows[name]
                elif case == "no-current":
                    del rows[alias]
                elif case == "lost":
                    del rows["winget-0.7.1-" + name]
                elif case == "new-extra":
                    rows["winget-0.7.4-" + name] = rows[name]
                elif case == "old-altered":
                    rows["winget-0.7.1-" + name]["custom"]["colvia"]["sequence"] += 1
                elif case == "wrong-os":
                    rows[alias]["custom"]["colvia"]["architecture"] = "x64"
                elif case == "wrong-version":
                    rows[alias]["custom"]["colvia"]["release"] = "0.7.2"
                elif case == "extra-field":
                    rows[alias]["flag"] = True
                elif case == "wrong-length":
                    rows[alias]["length"] += 1
                elif case == "wrong-hash":
                    rows[alias]["hashes"]["sha256"] = "b" * 64
                else:
                    rows[alias]["custom"]["colvia"]["version"] = True

            with self.subTest(case=case):
                plan, files = self.build(0 if case == "legacy" else 3, change)
                root = self.tree(files)
                with self.assertRaises(pub.Stop):
                    pub.verify_trust(plan, root, root)
                with self.assertRaises(pub.Stop):
                    self.check_refresh(plan, files)

    def test_unsigned_previous_role_or_missing_prior_bytes_fail(self):
        for mode in ("signature", "missing-file", "changed-pin"):
            with self.subTest(mode=mode):
                plan, files = self.build(3)
                old, _ = self.build(1)
                if mode == "signature":
                    path = "preview/windows-x64/metadata/7.targets.json"
                    doc = pub.load_json(files[path])
                    doc["signatures"][0]["sig"] = "0" * 128
                    files[path] = pub.encode(doc)
                    plan.data["pages"][path] = pin(files[path])
                else:
                    path = old.platform_zip("windows-x64")
                    if mode == "missing-file":
                        del plan.data["pages"][path]
                        del files[path]
                    else:
                        plan.data["pages"][path]["bytes"] += 1
                plan = parse(plan.data)
                root = self.tree(files)
                with self.assertRaises(pub.Stop):
                    pub.verify_trust(plan, root, root)
                with self.assertRaises(pub.Stop):
                    self.check_refresh(plan, files)

    def test_only_the_actual_predecessor_can_supply_old_aliases(self):
        old, previous = self.build(1)
        plan, files = self.build(3)
        self.check_refresh(plan, files)
        with self.assertRaises(pub.Stop):
            self.check_progress(old, previous, plan, self.tree(files))

    def test_no_alias_blob_or_noncanonical_new_version(self):
        plan, _ = self.build(1)
        for version in ("0.7.1-preview.1", "0.07.1", "00.7.2", "0.7.01"):
            with self.subTest(version=version), self.assertRaises(pub.Stop):
                parse(dict(plan.data, tag="v" + version))
        path = plan.platform_zip("windows-x64")
        for other in (".winget-0.7.1-colvia-", ".mirror-colvia-"):
            pages = plan.data["pages"] | {path.replace(".colvia-", other): plan.data["pages"][path]}
            with self.subTest(alias=other), self.assertRaises(pub.Stop):
                parse(dict(plan.data, pages=pages))

    def test_a_pre_alias_release_cannot_drop_approved_aliases(self):
        _, previous = self.build(2)
        current, files = self.build(3)
        for platform in ("windows-x64", "windows-arm64"):
            role = f"preview/{platform}/metadata/13.targets.json"
            signed = pub.load_json(files[role])["signed"]
            name = f"colvia-{platform}.zip"
            prior = pub.load_json(previous[role.replace("13.", "9.")])["signed"]["targets"]
            retained = {key: value for key, value in prior.items() if key != name}
            signed["targets"] = {name: signed["targets"][name]}
            signed["targets"][name]["custom"]["colvia"]["release"] = "0.7.0-preview.1"
            with self.subTest(platform=platform), self.assertRaises(pub.Stop):
                pub.target_step(platform, signed, retained, current.data["pages"])
