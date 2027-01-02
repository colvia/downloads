"""Offline signed publication chains using the verifier dependencies in scripts/."""
import copy
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from securesystemslib.signer import CryptoSigner
from tuf.api.metadata import Metadata, MetaFile, Root, Snapshot, TargetFile, Targets, Timestamp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import external_release as split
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
            release, version = f"0.7.{minor}", (1, 7, 9)[minor]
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
                command = ("--write-out '%{http_code}' --output \"$bundle_path\" '" + pub.BASE + path + "'")
                files[prefix + script] = ("#!/bin/sh\n" + command + "\n" + str(len(raw))).encode()
                zips[f"colvia-{tag}-{platform}.zip"] = path
                cfgs[platform] = dict(bootstrap=path, target=name)
                row = dict(length=len(raw), hashes=dict(sha256=pub.sha(raw)), custom=dict(
                    colvia=dict(product, channel="preview", manifest_sha256=pub.sha(pub.encode(product)), version=1)))
                if minor and os_name == "windows":
                    inventory[platform][f"winget-{release}-{name}"] = copy.deepcopy(row)
                rows = copy.deepcopy(inventory[platform]) | {name: row}
                if minor == 2:
                    rows["release-" + name] = copy.deepcopy(row)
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
        for minor in range(3):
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
        plan, files = self.build(2)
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
                        rows["winget-0.7.2-" + name] = rows[name]
                    return
                if platform != "windows-arm64":
                    return
                alias = "winget-0.7.2-" + name
                if case == "legacy":
                    rows["winget-0.7.0-" + name] = rows[name]
                elif case == "no-current":
                    del rows[alias]
                elif case == "lost":
                    del rows["winget-0.7.1-" + name]
                elif case == "new-extra":
                    rows["winget-0.7.3-" + name] = rows[name]
                elif case == "old-altered":
                    rows["winget-0.7.1-" + name]["custom"]["colvia"]["sequence"] += 1
                elif case == "wrong-os":
                    rows[alias]["custom"]["colvia"]["architecture"] = "x64"
                elif case == "wrong-version":
                    rows[alias]["custom"]["colvia"]["release"] = "0.7.3"
                elif case == "extra-field":
                    rows[alias]["flag"] = True
                elif case == "wrong-length":
                    rows[alias]["length"] += 1
                elif case == "wrong-hash":
                    rows[alias]["hashes"]["sha256"] = "b" * 64
                else:
                    rows[alias]["custom"]["colvia"]["version"] = True

            with self.subTest(case=case):
                plan, files = self.build(0 if case == "legacy" else 2, change)
                root = self.tree(files)
                with self.assertRaises(pub.Stop):
                    pub.verify_trust(plan, root, root)
                with self.assertRaises(pub.Stop):
                    self.check_refresh(plan, files)

    def test_unsigned_previous_role_or_missing_prior_bytes_fail(self):
        for mode in ("signature", "missing-file", "changed-pin"):
            with self.subTest(mode=mode):
                plan, files = self.build(2)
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
        old, previous = self.build(0)
        plan, files = self.build(2)
        self.check_refresh(plan, files)
        with self.assertRaises(pub.Stop):
            self.check_progress(old, previous, plan, self.tree(files))

    def use_fixture_history(self, old):
        # This chain starts at 0.7.0. Its three older targets must all survive.
        current = set(old.data["release_zips"].values())
        historical = {path: (pin, pub.BASE + path) for path, pin in old.data["pages"].items()
                      if "/targets/" in path and path not in current}
        self.assertEqual(len(historical), len(pub.PLATFORMS))
        self.enterContext(patch.object(pub, "V072_RETIRED_TARGETS", historical))

    def test_transition_pack_site_and_interrupted_publication(self):
        old, previous = self.build(1)
        self.use_fixture_history(old)
        plan, files = self.build(2)
        source = {p: files[p] for p in plan.data["pages"]}
        source.update({"release-assets/" + name: b"exe" for name in plan.data["release_exes"]})
        source["RELEASE-NOTES.md"] = b"notes"
        root = self.tree({})
        spec = root / "release.json"
        fields = ("tag", "source_commit", "previous_manifest_sha256", "root_sha256", "platforms", "release_zips")
        spec.write_bytes(pub.encode({f: plan.data[f] for f in fields}))
        stage = root / "stage"
        work = root / "verified"
        pub.make_input(spec, self.tree(source), stage, work)
        self.assertEqual((stage / pub.MANIFEST).read_bytes(), plan.raw)
        with zipfile.ZipFile(stage / pub.ARCHIVE) as zip_file:
            self.assertEqual(set(zip_file.namelist()), plan.archive_pins.keys())
            self.assertEqual(len(zip_file.namelist()), len(plan.archive_pins))
        pub.render_pages(plan, work / "payload", work)
        site = work / "site"
        self.assertEqual((site / pub.APPROVAL).read_bytes(), plan.raw)
        self.assertEqual((site / pub.MARKER).read_bytes(), plan.marker)
        self.assertTrue(pub.decide_pages(plan, old.marker, lambda: False,
                                         lambda _: self.check_progress(old, previous, plan, site)))
        self.assertFalse(pub.decide_pages(plan, plan.marker, lambda: False, None))
        for platform in pub.PLATFORMS:
            altered = copy.deepcopy(plan.data)
            del altered["pages"][old.platform_zip(platform)]
            with self.assertRaises(pub.Stop):
                pub.decide_pages(parse(altered), old.marker, lambda: False, lambda _: None)
        with self.assertRaises(pub.Stop):
            pub.decide_pages(plan, None, lambda: True, None)

    def split_source(self):
        plan, files = self.build(2)
        source = {k: files[k] for k in plan.data["pages"]}
        source.update({"release-assets/" + name: b"exe" for name in plan.data["release_exes"]})
        source["RELEASE-NOTES.md"] = b"notes"
        fields = ("tag", "source_commit", "previous_manifest_sha256", "root_sha256", "platforms", "release_zips")
        spec = pub.encode({k: plan.data[k] for k in fields})
        return plan, self.tree({"spec.json": spec}), self.tree(source)

    def test_split_staging_release_and_anonymous_readback(self):
        old, previous = self.build(1)
        self.use_fixture_history(old)
        plan, root, source = self.split_source()
        stage = root / "separate"
        generated = split.pack_bridge(root / "spec.json", source, stage)
        self.assertEqual(generated, plan)
        self.assertEqual({f.name for f in stage.iterdir()},
                         {pub.MANIFEST, split.BRIDGE_CONTROL, *plan.release_pins})
        with zipfile.ZipFile(stage / split.BRIDGE_CONTROL) as control:
            external = {plan.release_path(k) for k in plan.release_pins}
            self.assertEqual(set(control.namelist()), set(plan.archive_pins) - external)
        # The same manifest exceeds the single archive budget but fits in split form.
        limit = (stage / split.BRIDGE_CONTROL).stat().st_size
        with patch.object(pub, "STAGING_ZIP_LIMIT", limit):
            with self.assertRaisesRegex(pub.Stop, "archive exceeds size limit"):
                pub.make_input(root / "spec.json", source, root / "combined", root / "legacy")
            verified, payload = split.verify_bridge(stage, plan.digest, root / "checked")
        self.assertEqual(verified, plan)
        self.assertEqual({p.relative_to(payload).as_posix(): pub.file_pin(p)
                          for p in payload.rglob("*") if p.is_file()}, plan.archive_pins)
        self.assertTrue(pub.decide_pages(plan, old.marker, lambda: False,
                                         lambda _: self.check_progress(old, previous, plan, payload)))
        pub.render_pages(plan, payload, payload.parent)
        site = payload.parent / "site"
        self.assertEqual((site / pub.APPROVAL).read_bytes(), plan.raw)
        self.assertEqual((site / pub.MARKER).read_bytes(), plan.marker)
        self.assertEqual(len(self.check_refresh(plan, {f.relative_to(site).as_posix(): f.read_bytes()
                                                      for f in site.rglob("*") if f.is_file()})), 3)
        # Resume a partial draft from three already-present assets, then re-read all seven.
        github = Mock(commit="1" * 40)
        draft = dict(tag_name=plan.tag, name=plan.tag, body="notes", draft=True, prerelease=False,
                     target_commitish=github.commit, id=7)
        github.release.return_value = draft
        github.tag_commit.side_effect = [None, github.commit]
        published = {name: (stage / name).read_bytes() for name in sorted(plan.release_pins)[:3]}

        def asset(name):
            row = pin(published[name])
            url = f"https://github.com/{pub.REPO}/releases/download/{plan.tag}/{name}"
            return dict(name=name, size=row["bytes"], digest="sha256:" + row["sha256"],
                        state="uploaded", browser_download_url=url)

        def upload(_, name, path):
            self.assertNotIn(name, published)
            self.assertEqual(path, payload / plan.release_path(name))
            published[name] = path.read_bytes()
            return asset(name)

        def fetch(url, *, release):
            self.assertTrue(release)
            stream = BytesIO(published[url.rsplit("/", 1)[1]])
            stream.status = 200
            return stream

        github.upload.side_effect = upload
        github.assets.side_effect = lambda _: [asset(name) for name in published]
        github.publish.return_value = dict(draft, draft=False)
        github.latest_release.return_value = github.publish.return_value
        with patch.object(pub, "open_public", side_effect=fetch) as read:
            pub.complete_release(github, plan, payload, verify_pages=lambda p:
                                 self.assertEqual((site / pub.MARKER).read_bytes(), p.marker))
        self.assertEqual(github.upload.call_count, 4)
        self.assertEqual(read.call_count, 7)
        self.assertEqual({k: pin(v) for k, v in published.items()}, plan.release_pins)

    def test_split_receiver_rejects_missing_extra_or_mismatched_components(self):
        plan, root, source = self.split_source()
        stage = root / "stage"
        split.pack_bridge(root / "spec.json", source, stage)
        with self.assertRaisesRegex(pub.Stop, "manifest differs"):
            split.verify_bridge(stage, "a" * 64, root / "unapproved")
        with patch.object(pub, "STAGING_ZIP_LIMIT", (stage / split.BRIDGE_CONTROL).stat().st_size - 1):
            with self.assertRaisesRegex(pub.Stop, "archive exceeds size limit"):
                split.verify_bridge(stage, plan.digest, root / "overflow")
        for number, name in enumerate(plan.release_pins):
            with self.subTest(name=name):
                item = stage / name
                raw = item.read_bytes()
                item.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
                with self.assertRaisesRegex(pub.Stop, "asset differs"):
                    split.verify_bridge(stage, plan.digest, root / f"changed-{number}")
                item.unlink()
                with self.assertRaisesRegex(pub.Stop, "wrong split staging inventory"):
                    split.verify_bridge(stage, plan.digest, root / f"missing-{number}")
                item.write_bytes(raw)
        other = stage / "extra"
        other.write_bytes(b"x")
        with self.assertRaisesRegex(pub.Stop, "wrong split staging inventory"):
            split.verify_bridge(stage, plan.digest, root / "extra")
        other.unlink()
        with zipfile.ZipFile(stage / split.BRIDGE_CONTROL, "a") as z:
            z.writestr(pub.MAC_INSTALLER, (stage / pub.MAC_ASSET).read_bytes())
        with self.assertRaisesRegex(pub.Stop, "archive file list differs"):
            split.verify_bridge(stage, plan.digest, root / "duplicate")

    def test_split_cannot_change_the_publication_contract(self):
        plan, root, source = self.split_source()
        old, _ = self.build(1)
        self.use_fixture_history(old)
        with self.assertRaisesRegex(pub.Stop, "requires the bridge"):
            split._control_pins(old)
        with patch.object(pub, "PAGES_LIMIT", sum(p["bytes"] for p in plan.data["pages"].values())):
            with self.assertRaisesRegex(pub.Stop, "final Pages site exceeds size limit"):
                split.pack_bridge(root / "spec.json", source, root / "too-large")
        (source / old.platform_zip("windows-x64")).unlink()
        stage = root / "partial"
        altered = split.pack_bridge(root / "spec.json", source, stage)
        with self.assertRaisesRegex(pub.Stop, "missing or changed canonical ZIP for 0.7.1"):
            split.verify_bridge(stage, altered.digest, root / "lost-prior")
        with self.assertRaisesRegex(pub.Stop, "previous Pages file lost"):
            pub.decide_pages(altered, old.marker, lambda: False, lambda _: None)

    def test_malformed_bridge_name_fails_even_when_the_role_is_signed(self):
        for selected in pub.PLATFORMS:
            for issue in ("missing", "length", "boolean", "delivery", "new-blob", "sequence", "size"):
                def mutate(platform, name, rows):
                    if selected != platform:
                        return
                    latest = "release-" + name
                    if issue == "missing":
                        del rows[latest]
                    elif issue == "length":
                        rows[latest]["length"] += 1
                    elif issue == "boolean":
                        rows[latest]["custom"]["colvia"]["version"] = True
                    elif issue == "delivery":
                        rows[latest]["colvia_delivery"] = {"version": 1}
                    elif issue == "new-blob":
                        rows[name]["hashes"]["sha256"] = "2" * 64
                    else:
                        for target in rows.values():
                            if target["custom"]["colvia"]["release"] == "0.7.2":
                                if issue == "size":
                                    target["length"] = 512 * 1024**2 + 1
                                else:
                                    target["custom"]["colvia"]["sequence"] = 7

                with self.subTest(platform=selected, issue=issue):
                    plan, files = self.build(2, mutate)
                    root = self.tree(files)
                    with self.assertRaises(pub.Stop):
                        pub.verify_trust(plan, root, root)
                    with self.assertRaises(pub.Stop):
                        self.check_refresh(plan, files)

    def test_bridge_rejects_physical_copies_and_partial_delivery(self):
        plan, _ = self.build(2)
        for platform in pub.PLATFORMS:
            path = plan.platform_zip(platform)
            digest = plan.data["pages"][path]["sha256"]
            for alias in (path.replace(".colvia-", ".release-colvia-"),
                          f"preview/{platform}/bootstrap/{digest}.zip"):
                with self.subTest(platform=platform, alias=alias), self.assertRaises(pub.Stop):
                    parse(dict(plan.data, pages=plan.data["pages"] | {alias: plan.data["pages"][path]}))
        for changes in ({"previous_manifest_sha256": None}, {"tag": "v0.7.3"},
                        {"release_zips": dict(list(plan.data["release_zips"].items())[:2])}):
            with self.subTest(changes=changes.keys()), self.assertRaises(pub.Stop):
                parse(dict(plan.data, **changes))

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
        _, previous = self.build(1)
        current, files = self.build(2)
        for platform in ("windows-x64", "windows-arm64"):
            role = f"preview/{platform}/metadata/9.targets.json"
            signed = pub.load_json(files[role])["signed"]
            name = f"colvia-{platform}.zip"
            prior = pub.load_json(previous[role.replace("9.", "7.")])["signed"]["targets"]
            retained = {key: value for key, value in prior.items() if key != name}
            signed["targets"] = {name: signed["targets"][name]}
            signed["targets"][name]["custom"]["colvia"]["release"] = "0.7.0-preview.1"
            with self.subTest(platform=platform), self.assertRaises(pub.Stop):
                pub.target_step(platform, signed, retained, current.data["pages"])
