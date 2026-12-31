import copy
from io import BytesIO
from itertools import combinations
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish


def manifest():
    pin = {"bytes": 1, "sha256": "a" * 64}
    pages = {"index.html": pin}
    platforms = {}
    attachments = {}
    for platform, script in publish.PLATFORMS.items():
        prefix = f"preview/{platform}/"
        target = f"colvia-{platform}.zip"
        bootstrap = prefix + "bootstrap/" + pin["sha256"] + ".zip"
        selected = prefix + "targets/" + pin["sha256"] + "." + target
        for path in (prefix + script, bootstrap, prefix + "metadata/timestamp.json", selected):
            pages[path] = pin
        platforms[platform] = {"bootstrap": bootstrap, "target": target}
        attachments[f"colvia-v0.6.1-{platform}.zip"] = selected
    return dict(schema=1, tag="v0.6.1", channel=publish.CHANNEL, source_commit="b" * 40,
                base_url=publish.BASE, previous_manifest_sha256="c" * 64, root_sha256="d" * 64,
                pages=pages, platforms=platforms, release_zips=attachments, checksums=pin, notes=pin)


def partial():
    data = manifest()
    data["schema"] = 2
    for platform in ("macos-arm64", "windows-arm64"):
        path = data["release_zips"].pop(f"colvia-v0.6.1-{platform}.zip")
        data["platforms"][platform]["retained_zip"] = path
    return data


def parse(data):
    raw = publish.encode(data)
    return publish.read_plan(raw, data["tag"], publish.sha(raw))


class PlatformRelease(unittest.TestCase):
    def test_full_release(self):
        plan = parse(manifest())
        self.assertEqual(len(plan.release_pins), 4)
        for platform in publish.PLATFORMS:
            self.assertIn(plan.platform_zip(platform), plan.archive_pins)

    def test_partial_release(self):
        plan = parse(partial())
        self.assertEqual(set(plan.release_pins), {"colvia-v0.6.1-windows-x64.zip", "SHA256SUMS.txt"})
        for platform in publish.PLATFORMS:
            self.assertTrue(plan.platform_zip(platform).startswith(f"preview/{platform}/targets/"))
        publish.verify_retained_platforms(plan, plan.data["pages"])

    def test_invalid_release_scope(self):
        for case in ("legacy", "extra-attachment", "no-predecessor", "wrong-platform", "empty"):
            with self.subTest(case=case):
                data = partial()
                cfg = data["platforms"]["macos-arm64"]
                if case == "legacy":
                    data["schema"] = 1
                elif case == "extra-attachment":
                    data["release_zips"]["colvia-v0.6.1-macos-arm64.zip"] = cfg["retained_zip"]
                elif case == "no-predecessor":
                    data["previous_manifest_sha256"] = None
                elif case == "wrong-platform":
                    cfg["retained_zip"] = next(iter(data["release_zips"].values()))
                else:
                    data["release_zips"].clear()
                with self.assertRaises(publish.Stop):
                    parse(data)

    def test_retained_paths_equal_effective_predecessor(self):
        plan = parse(partial())
        for path in ("preview/windows-arm64/install.ps1", "preview/macos-arm64/metadata/timestamp.json"):
            with self.subTest(path=path):
                live = copy.deepcopy(plan.data["pages"])
                live[path] = {"bytes": 2, "sha256": "e" * 64}
                with self.assertRaises(publish.Stop):
                    publish.verify_retained_platforms(plan, live)

    def test_complete_site_budget_includes_generated_files(self):
        plan = parse(manifest())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            payload = root / "payload"
            for name in plan.data["pages"]:
                path = payload / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            publish.render_pages(plan, payload, root)
            site = root / "site"
            total = sum(p.stat().st_size for p in site.rglob("*") if p.is_file())
            expected = len(plan.data["pages"]) + len(plan.raw) + len(plan.marker) + len(publish.PLATFORMS)
            self.assertEqual(total, expected)
            with patch.object(publish, "PAGES_LIMIT", total):
                parse(plan.data)
                publish.check_site_size(site)
                (site / publish.FRESHNESS).write_bytes(b"x")
                with self.assertRaisesRegex(publish.Stop, "final Pages site"):
                    publish.check_site_size(site)
            with patch.object(publish, "PAGES_LIMIT", total - 1):
                with self.assertRaisesRegex(publish.Stop, "final Pages site"):
                    parse(plan.data)

    def test_staging_budget_uses_complete_zip_length(self):
        data = manifest()
        content = b"x"
        pin = {"bytes": 1, "sha256": publish.sha(content)}
        data["pages"] = {k.replace("a" * 64, pin["sha256"]): pin for k in data["pages"]}
        for cfg in data["platforms"].values():
            cfg["bootstrap"] = cfg["bootstrap"].replace("a" * 64, pin["sha256"])
        data["release_zips"] = {k: v.replace("a" * 64, pin["sha256"]) for k, v in data["release_zips"].items()}
        sums = "".join(f"{pin['sha256']}  {name}\n" for name in sorted(data["release_zips"])).encode()
        data.update(notes=pin, checksums={"bytes": len(sums), "sha256": publish.sha(sums)})
        plan = parse(data)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "input.zip"
            with zipfile.ZipFile(archive, "w") as z:
                for name in plan.archive_pins:
                    z.writestr(name, sums if name == "SHA256SUMS.txt" else content)
            size = archive.stat().st_size
            with patch.object(publish, "STAGING_ZIP_LIMIT", size - 1):
                with self.assertRaisesRegex(publish.Stop, "staged archive exceeds size limit"):
                    publish.unpack(plan, archive, root)
                self.assertFalse((root / "payload").exists())
            with patch.object(publish, "STAGING_ZIP_LIMIT", size):
                self.assertTrue(publish.unpack(plan, archive, root).is_dir())


class DirectBundlesAndSetupAttachments(unittest.TestCase):
    def modern(self):
        data = manifest()
        data["schema"] = 3
        pin = {"bytes": 1, "sha256": "e" * 64}
        data["pages"]["privacy/index.html"] = pin
        for platform, cfg in data["platforms"].items():
            cfg["bootstrap"] = data["release_zips"][f"colvia-{data['tag']}-{platform}.zip"]
        data["release_exes"] = {f"colvia-{data['tag'][1:]}-windows-{arch}-setup.exe": pin
                                for arch in ("x64", "arm64")}
        return data

    def test_direct_targets_and_setup_attachment_map(self):
        data = self.modern()
        plan = parse(data)
        self.assertEqual(len(plan.release_pins), 6)
        for name, pin in data["release_exes"].items():
            self.assertEqual(plan.release_path(name), "release-assets/" + name)
            self.assertEqual(plan.archive_pins[plan.release_path(name)], pin)
            self.assertNotIn(plan.release_path(name), plan.data["pages"])

    def test_reject_unapproved_bundle_and_setup_assets(self):
        for case in ("other-target", "missing-exe", "wrong-exe", "wrong-pin", "missing-privacy",
                     "extra-pages", "legacy-exes", "schema3-no-exes"):
            with self.subTest(case=case):
                data = self.modern()
                if case == "other-target":
                    cfg = data["platforms"]["windows-x64"]
                    extra = "preview/windows-x64/targets/" + "f" * 64 + "." + cfg["target"]
                    data["pages"][extra] = {"bytes": 1, "sha256": "f" * 64}
                    cfg["bootstrap"] = extra
                elif case == "missing-exe":
                    data["release_exes"].pop(next(iter(data["release_exes"])))
                elif case == "wrong-exe":
                    data["release_exes"]["unexpected.exe"] = data["release_exes"].pop(next(iter(data["release_exes"])))
                elif case == "wrong-pin":
                    data["release_exes"][next(iter(data["release_exes"]))] = {"bytes": 1, "sha256": "x"}
                elif case == "missing-privacy":
                    data["pages"].pop("privacy/index.html")
                elif case == "extra-pages":
                    data["pages"]["privacy/unknown.html"] = {"bytes": 1, "sha256": "a" * 64}
                elif case == "legacy-exes":
                    data["schema"] = 1
                else:
                    data.pop("release_exes")
                with self.assertRaises(publish.Stop):
                    parse(data)

    def setup_inputs(self, root, version):
        data = self.modern()
        data["tag"] = "v" + version
        for field in ("release_zips", "release_exes"):
            data[field] = {k.replace("0.6.1", version): v for k, v in data[field].items()}
        source = root / "source"
        source.mkdir()
        payload = b"x"
        digest = publish.sha(payload)
        original = "a" * 64
        data["pages"] = {name.replace(original, digest): pin for name, pin in data["pages"].items()}
        for cfg in data["platforms"].values():
            cfg["bootstrap"] = cfg["bootstrap"].replace(original, digest)
        data["release_zips"] = {name: path.replace(original, digest)
                                for name, path in data["release_zips"].items()}
        for name in data["pages"]:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        for name in data["release_exes"]:
            path = source / "release-assets" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"exe")
        (source / "RELEASE-NOTES.md").write_text("Public release notes")
        spec = {k: data[k] for k in ("tag", "source_commit", "previous_manifest_sha256",
                                    "root_sha256", "platforms", "release_zips")}
        (root / "spec.json").write_bytes(publish.encode(spec))
        return data

    def pack(self, root, tag):
        with patch.object(publish, "verify_trust"):
            publish.make_input(root / "spec.json", root / "source", root / "output", root / "work")
        raw = (root / "output" / publish.MANIFEST).read_bytes()
        return publish.read_plan(raw, tag, publish.sha(raw))

    def test_pack_and_unpack_exes_are_bound_but_not_deployed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = self.setup_inputs(root, "0.7.0")
            output = root / "output"
            work = root / "work"
            plan = self.pack(root, data["tag"])
            raw = plan.raw
            self.assertEqual(plan.data["schema"], 3)
            self.assertEqual(set(plan.release_pins) - {"SHA256SUMS.txt"},
                             set(data["release_zips"]) | set(data["release_exes"]))
            expected_sums = "".join(f"{v['sha256']}  {k}\n" for k, v in sorted(plan.release_pins.items())
                                    if k != "SHA256SUMS.txt").encode()
            self.assertEqual((work / "payload/SHA256SUMS.txt").read_bytes(), expected_sums)
            publish.render_pages(plan, work / "payload", work)
            self.assertTrue((work / "site/privacy/index.html").is_file())
            self.assertFalse((work / "site/release-assets").exists())
            live = publish.approved_live_plan(plan.marker, raw, plan.digest)
            effective = publish.freshness_pins(live, None)
            self.assertEqual(effective, plan.data["pages"])
            tampered = root / "tampered.zip"
            name = plan.release_path(next(iter(data["release_exes"])))
            with zipfile.ZipFile(output / publish.ARCHIVE) as src, zipfile.ZipFile(tampered, "w") as dst:
                for member in src.infolist():
                    dst.writestr(member.filename, b"BAD" if member.filename == name else src.read(member))
            tamper_work = root / "tamper-work"
            tamper_work.mkdir()
            with self.assertRaisesRegex(publish.Stop, "archive hash differs"):
                publish.unpack(plan, tampered, tamper_work)

    def mac_inputs(self, root):
        data = self.setup_inputs(root, "0.7.1")
        url = publish.BASE + data["release_zips"]["colvia-v0.7.1-macos-arm64.zip"]
        script = root / "source/preview/macos-arm64/install.sh"
        script.write_bytes((
            "#!/bin/sh\n/usr/bin/curl \\\n"
            f"""  --write-out '%{{http_code}}' --output "$bundle_path" '{url}'\n"""
        ).encode())
        return script

    def test_mac_attachment_reuses_pages_bytes_and_approved_checksums(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original = self.mac_inputs(root).read_bytes()
            plan = self.pack(root, "v0.7.1")
            name = "install-macos-arm64.sh"
            path = "preview/macos-arm64/install.sh"
            payload = root / "work/payload"
            self.assertEqual(plan.data["schema"], 4)
            self.assertEqual(plan.data["release_scripts"], {name: path})
            self.assertEqual(len(plan.release_pins), 7)
            self.assertEqual(plan.release_path(name), path)
            self.assertEqual((payload / path).read_bytes(), original)
            self.assertEqual(plan.release_pins[name], publish.file_pin(payload / path))
            self.assertNotIn("release-assets/" + name, plan.archive_pins)
            checksums = (payload / "SHA256SUMS.txt").read_bytes()
            self.assertEqual(checksums.count(b"\n"), 6)
            self.assertIn(f"{publish.sha(original)}  {name}\n".encode(), checksums)
            publish.render_pages(plan, payload, root / "work")
            self.assertEqual((root / "work/site" / path).read_bytes(), original)
            self.assertFalse((root / "work/site" / name).exists())
            live = publish.approved_live_plan(plan.marker, plan.raw, plan.digest)
            self.assertEqual(publish.freshness_pins(live, None), plan.data["pages"])

    def test_draft_resumes_with_only_the_missing_installer(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.mac_inputs(root)
            plan = self.pack(root, "v0.7.1")
            name = "install-macos-arm64.sh"
            payload = root / "work/payload"
            github = Mock(commit="a" * 40)
            draft = dict(tag_name=plan.tag, name=plan.tag, body="Public release notes",
                         draft=True, prerelease=True, target_commitish=github.commit, id=1)
            github.release.return_value = draft
            github.tag_commit.side_effect = [None, github.commit]
            assets = {key: dict(name=key, size=pin["bytes"], state="uploaded", digest="sha256:" + pin["sha256"])
                      for key, pin in plan.release_pins.items()}
            github.assets.side_effect = [[v for k, v in assets.items() if k != name], list(assets.values())]
            github.upload.return_value = assets[name]
            github.publish.return_value = dict(draft, draft=False)
            verify = Mock()
            publish.complete_release(github, plan, payload, verify_pages=Mock(), verify_asset=verify)
            github.upload.assert_called_once_with(draft, name, payload / "preview/macos-arm64/install.sh")
            verify.assert_any_call(plan, assets[name], name, plan.release_pins[name])

    def test_mac_attachment_requires_fixed_public_tag_url_and_exact_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original = self.mac_inputs(root).read_bytes()
            plan = self.pack(root, "v0.7.1")
            name = "install-macos-arm64.sh"
            url = f"https://github.com/colvia/downloads/releases/download/v0.7.1/{name}"
            for address, body in ((url, original), (url, original[:-1] + b"!"),
                                  (url.replace("v0.7.1", "latest"), original)):
                response = BytesIO(body)
                response.status = 200
                with patch.object(publish, "open_public", return_value=response) as fetch:
                    if address == url and body == original:
                        publish.verify_public_asset(plan, {"browser_download_url": address}, name, plan.release_pins[name])
                        fetch.assert_called_once_with(url, release=True)
                    else:
                        with self.assertRaises(publish.Stop):
                            publish.verify_public_asset(plan, {"browser_download_url": address}, name, plan.release_pins[name])
                        if address != url:
                            fetch.assert_not_called()

    def test_mac_installers_refuse_downgrade_alias_drift_and_duplicate_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.mac_inputs(root)
            plan = self.pack(root, "v0.7.1")
            for version in (1, 2, 3):
                data = dict(plan.data, schema=version)
                del data["release_scripts"]
                if version != 3:
                    del data["release_exes"]
                with self.assertRaises(publish.Stop):
                    parse(data)
            for scripts in ({}, {"install-macos-arm64.sh": "preview/windows-x64/install.ps1"},
                            {"install.sh": "preview/macos-arm64/install.sh"}):
                with self.assertRaises(publish.Stop):
                    parse(dict(plan.data, release_scripts=scripts))

            missing_mac = b"".join(row for row in plan.checksum_bytes().splitlines(keepends=True)
                                   if b"install-macos-arm64.sh" not in row)
            with self.assertRaisesRegex(publish.Stop, "checksums"):
                parse(dict(plan.data, checksums={"bytes": len(missing_mac), "sha256": publish.sha(missing_mac)}))

        with self.assertRaisesRegex(publish.Stop, "installer schema"):
            parse(dict(self.modern(), schema=4, release_scripts={publish.MAC_ASSET: publish.MAC_INSTALLER}))

    def test_pack_refuses_wrong_origin_duplicate_script_or_missing_executable(self):
        for change in ("wrong-origin", "duplicate-url", "duplicate-file", "missing-exe"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                script = self.mac_inputs(root)
                extras = root / "source/release-assets"
                if change == "wrong-origin":
                    script.write_bytes(script.read_bytes().replace(b"colvia.github.io", b"example.invalid"))
                elif change == "duplicate-url":
                    script.write_bytes(script.read_bytes() * 2)
                elif change == "missing-exe":
                    next(extras.glob("*.exe")).unlink()
                else:
                    (extras / "install-macos-arm64.sh").write_bytes(script.read_bytes())
                with self.assertRaises(publish.Stop):
                    self.pack(root, "v0.7.1")

    def test_privacy_update_and_immutable_old_target(self):
        data = self.modern()
        old = dict(tag="v0.6.0", manifest_sha256=data["previous_manifest_sha256"],
                   root_sha256=data["root_sha256"], pages=copy.deepcopy(data["pages"]))
        old["pages"]["privacy/index.html"] = {"bytes": 1, "sha256": "f" * 64}
        self.assertTrue(publish.decide_pages(parse(data), publish.encode(old), lambda: False, lambda _: None))
        old["pages"][data["platforms"]["windows-x64"]["bootstrap"]] = {"bytes": 2, "sha256": "a" * 64}
        with self.assertRaises(publish.Stop):
            publish.decide_pages(parse(data), publish.encode(old), lambda: False, lambda _: None)


class RetireV063HistoricalTargets(unittest.TestCase):
    def setUp(self):
        predecessor_tag, predecessor_digest, tag, source = publish.V063_RETIREMENT
        self.successor = manifest()
        self.successor.update(tag=tag, source_commit=source, previous_manifest_sha256=predecessor_digest)
        self.successor["release_zips"] = {
            name.replace("v0.6.1", tag): path
            for name, path in self.successor["release_zips"].items()
        }
        self.marker = dict(tag=predecessor_tag, manifest_sha256=predecessor_digest,
                           root_sha256=self.successor["root_sha256"],
                           pages=copy.deepcopy(self.successor["pages"]))
        self.marker["pages"].update(copy.deepcopy(publish.V063_RETIRED_TARGETS))
        self.current_target = "preview/windows-x64/targets/" + "b" * 64 + ".colvia-windows-x64.zip"
        self.marker["pages"][self.current_target] = self.successor["pages"][self.current_target] = {
            "bytes": 2, "sha256": "b" * 64,
        }
        self.initial_preview_target = "preview/macos-arm64/targets/" + "c" * 64 + ".colvia-macos-arm64.zip"
        self.marker["pages"][self.initial_preview_target] = self.successor["pages"][self.initial_preview_target] = {
            "bytes": 3, "sha256": "c" * 64,
        }

    def decide(self, verify):
        plan = parse(self.successor)
        return publish.decide_pages(plan, publish.encode(self.marker), lambda: False, verify)

    def test_exact_transition_preserves_progress_check_and_can_resume(self):
        self.assertEqual(len(publish.V063_RETIRED_TARGETS), 18)
        checked = []
        self.assertTrue(self.decide(checked.append))
        self.assertEqual(checked, [self.marker["pages"]])
        plan = parse(self.successor)
        self.assertFalse(publish.decide_pages(plan, plan.marker, lambda: False, self.fail))

    def test_partial_retirement_and_altered_pin_are_rejected(self):
        path, pin = next(iter(publish.V063_RETIRED_TARGETS.items()))
        with self.subTest("partial"):
            self.successor["pages"][path] = pin
            with self.assertRaisesRegex(publish.Stop, "previous Pages file lost or replaced"):
                self.decide(self.fail)
            del self.successor["pages"][path]
        with self.subTest("altered predecessor pin"):
            self.marker["pages"][path]["bytes"] += 1
            with self.assertRaisesRegex(publish.Stop, "previous Pages file lost or replaced"):
                self.decide(self.fail)

    def test_other_transition_and_extra_loss_are_rejected(self):
        cases = (("different source", self.successor, "source_commit", "e" * 40),
                 ("different predecessor tag", self.marker, "tag", "v0.6.1"),
                 ("different predecessor digest", self.marker, "manifest_sha256", "e" * 64))
        for label, data, field, other in cases:
            with self.subTest(label):
                original = data[field]
                data[field] = other
                with self.assertRaises(publish.Stop):
                    self.decide(self.fail)
                data[field] = original
        for path in (self.current_target, self.initial_preview_target):
            with self.subTest(missing=path):
                pin = self.successor["pages"].pop(path)
                with self.assertRaisesRegex(publish.Stop, "previous Pages file lost or replaced"):
                    self.decide(self.fail)
                self.successor["pages"][path] = pin

    def test_replaced_versioned_metadata_is_rejected(self):
        path = "preview/windows-arm64/metadata/1.targets.json"
        self.marker["pages"][path] = {"bytes": 1, "sha256": "a" * 64}
        self.successor["pages"][path] = {"bytes": 2, "sha256": "b" * 64}
        with self.assertRaisesRegex(publish.Stop, "previous Pages file lost or replaced"):
            self.decide(self.fail)


class RetireV071HistoricalTargets(unittest.TestCase):
    def setUp(self):
        data = DirectBundlesAndSetupAttachments().modern()
        data["pages"].update({path: pin for path, (pin, _) in publish.V071_RETIRED_TARGETS.items()})
        data["pages"]["preview/windows-x64/metadata/1.root.json"] = data["pages"]["index.html"]
        data["tag"] = "v0.7.0"
        for key in ("release_zips", "release_exes"):
            data[key] = {name.replace("0.6.1", "0.7.0"): path for name, path in data[key].items()}
        self.before = parse(data)
        data.update(tag="v0.7.1", schema=4, source_commit="f" * 40, previous_manifest_sha256=self.before.digest,
                    release_scripts={publish.MAC_ASSET: publish.MAC_INSTALLER})
        for key in ("release_zips", "release_exes"):
            data[key] = {name.replace("0.7.0", "0.7.1"): path for name, path in data[key].items()}
        for path in publish.V071_RETIRED_TARGETS:
            del data["pages"][path]
        checksums = publish.Plan(data["tag"], "", data).checksum_bytes()
        data["checksums"] = {"bytes": len(checksums), "sha256": publish.sha(checksums)}
        self.after = parse(data)
        stamps = {publish.timestamp_path(p): dict(data["pages"][publish.timestamp_path(p)], version=2,
                                                expires="2030-01-01T00:00:00+00:00") for p in publish.PLATFORMS}
        self.record = publish.encode(dict(schema=1, manifest_sha256=self.before.digest, timestamps=stamps))
        self.approval = publish.RetirementApproval(data["source_commit"], self.after.digest, publish.sha(self.record))
        self.enterContext(patch.multiple(publish, V070_MANIFEST=self.before.digest,
                                         V070_MARKER=publish.sha(self.before.marker), V071_APPROVAL=self.approval))

    def decide(self, plan=None, live=None, check=None):
        return publish.decide_pages(plan or self.after, self.before.marker if live is None else live,
                                    lambda: False, check or self.fail)

    def test_exact_candidate_inventory_and_no_redeployment(self):
        self.assertEqual(len(publish.V071_RETIRED_TARGETS), 7)
        self.assertEqual(sum(row["bytes"] for row, _ in publish.V071_RETIRED_TARGETS.values()), 218_379_453)
        self.assertEqual(publish.sha(publish.encode(publish.V071_RETIRED_TARGETS)),
                         "7ab50c2d9a0b9bd89a14162a91e0819b4952e8d7ec7b5114f83ede16527cdde0")
        verified = Mock()
        self.assertTrue(self.decide(check=verified))
        verified.assert_called_once_with(self.before.data["pages"])
        self.assertFalse(self.decide(live=self.after.marker))
        with patch.object(publish, "V071_APPROVAL", None):
            with self.assertRaises(publish.Stop):
                self.decide()
            preserved = dict(self.after.data, pages=self.before.data["pages"])
            self.assertTrue(self.decide(parse(preserved), check=lambda _: None))

    def test_wrong_approval_tag_source_predecessor_or_manifest_fails(self):
        for key, value in (("source_commit", "0" * 40), ("previous_manifest_sha256", "0" * 64),
                           ("notes", {"bytes": 2, "sha256": "4" * 64})):
            with self.subTest(key=key), self.assertRaises(publish.Stop):
                self.decide(parse(dict(self.after.data, **{key: value})))
        for key, value in (("tag", "v0.6.4"), ("root_sha256", "e" * 64), ("manifest_sha256", "f" * 64)):
            with self.subTest(marker=key), self.assertRaises(publish.Stop):
                self.decide(live=publish.encode(dict(publish.load_json(self.before.marker), **{key: value})))
        wrong = publish.Plan("v0.7.2", self.after.digest, self.after.data)
        with self.assertRaises(publish.Stop):
            self.decide(wrong)
        with self.assertRaises(publish.Stop):
            self.decide(live=self.before.marker + b" ")

    def test_only_all_seven_and_no_other_files_may_be_lost(self):
        paths = list(publish.V071_RETIRED_TARGETS)
        for count in range(1, len(paths)):
            for subset in combinations(paths, count):
                pages = dict(self.after.data["pages"])
                pages.update({p: self.before.data["pages"][p] for p in subset})
                with self.subTest(retained=subset), self.assertRaises(publish.Stop):
                    self.check_pages(pages)
        for path in ("preview/windows-x64/metadata/1.root.json",
                     next(path for path in self.after.data["pages"] if "/bootstrap/" in path)):
            pages = dict(self.after.data["pages"])
            del pages[path]
            with self.subTest(missing=path), self.assertRaises(publish.Stop):
                self.check_pages(pages)
        pages = dict(self.after.data["pages"])
        pages[paths[0].replace("colvia-", "COLVIA-")] = self.before.data["pages"][paths[0]]
        with self.assertRaises(publish.Stop):
            self.check_pages(pages)

    def test_retired_zip_digests_cannot_reappear_under_other_pages_paths(self):
        # A different approval cannot legitimize a copy of a retired ZIP.
        for original, (pin, _) in publish.V071_RETIRED_TARGETS.items():
            digest = pin["sha256"]
            other = "windows-arm64" if "/windows-x64/" in original else "windows-x64"
            for path in (f"preview/macos-arm64/targets/{digest}.renamed.zip",
                         f"preview/{other}/targets/{digest}.colvia-{other}.zip",
                         f"preview/{other}/bootstrap/{digest}.zip"):
                pages = self.after.data["pages"] | {path: pin}
                data = dict(self.after.data, pages=pages)
                raw = publish.encode(data)
                plan = publish.Plan(data["tag"], publish.sha(raw), data, raw)
                approved = publish.RetirementApproval(data["source_commit"], plan.digest, publish.sha(self.record))
                with self.subTest(original=original, path=path), patch.object(publish, "V071_APPROVAL", approved), \
                        patch.object(publish, "read_marker", return_value=plan.marker), \
                        patch.object(publish, "live_freshness") as freshness:
                    with self.assertRaisesRegex(publish.Stop, "retirement ZIP"):
                        self.decide(plan, check=lambda _: None)
                    with self.assertRaisesRegex(publish.Stop, "retirement ZIP"):
                        self.decide(plan, live=plan.marker)
                    with self.assertRaisesRegex(publish.Stop, "retirement ZIP"):
                        publish.approved_live_plan(plan.marker, raw, plan.digest)
                    for verify in (False, True):
                        with self.assertRaisesRegex(publish.Stop, "retirement ZIP"):
                            publish.verify_live_marker(plan.tag, plan.digest, publish.sha(plan.marker),
                                                       require_approval=verify)
                    freshness.assert_not_called()

    def check_pages(self, pages):
        plan = parse(dict(self.after.data, pages=pages))
        approval = publish.RetirementApproval(plan.data["source_commit"], plan.digest, publish.sha(self.record))
        with patch.object(publish, "V071_APPROVAL", approval):
            self.decide(plan)

    def test_predecessor_bytes_and_complete_inventory_are_required(self):
        for field in ("bytes", "sha256", "absent"):
            old = publish.load_json(self.before.marker)
            path = next(iter(publish.V071_RETIRED_TARGETS))
            if field == "absent":
                del old["pages"][path]
            elif field == "bytes":
                old["pages"][path]["bytes"] += 1
            else:
                old["pages"][path]["sha256"] = "f" * 64
            marker = publish.encode(old)
            with self.subTest(field=field), patch.object(publish, "V070_MARKER", publish.sha(marker)), \
                    self.assertRaises(publish.Stop):
                self.decide(live=marker)

    def test_retirement_requires_repository_approval_and_fresh_unchanged_site(self):
        approved = "COLVIA_APPROVED_MANIFEST_SHA256"
        with patch.dict(publish.os.environ, {}, clear=True), patch.object(publish, "open_public") as fetch:
            for value in (None, "0" * 64):
                if value:
                    publish.os.environ[approved] = value
                with self.subTest(repository=value), self.assertRaises(publish.Stop):
                    self.verify_live()
            fetch.assert_not_called()
        self.enterContext(patch.dict(publish.os.environ, {approved: self.before.digest}))
        stamp = Mock()
        stamp.current.signed.expires = publish.datetime.max.replace(tzinfo=publish.timezone.utc)
        states = self.enterContext(patch.object(publish, "check_timestamp_state", return_value={"path": stamp}))
        progress = self.enterContext(patch.object(publish, "verify_timestamp_progress"))
        files = self.enterContext(patch.object(publish, "verify_retirement_files"))
        marker = self.enterContext(patch.object(publish, "read_marker", return_value=self.before.marker))
        documents = self.enterContext(patch.object(publish, "public_document"))
        good = [self.record, self.before.raw, self.before.raw, self.record]
        documents.side_effect = good
        self.verify_live()
        self.assertTrue(states.call_args.kwargs["upstream_fresh"])
        progress.assert_called_once()
        files.assert_called_once_with(deployed=False)
        for index, changed in ((0, None), (0, b"stale"), (1, None), (1, b"modified"),
                               (2, b"modified"), (3, b"different")):
            batch = list(good)
            batch[index] = changed
            documents.side_effect = batch
            with self.subTest(index=index, changed=changed), self.assertRaises(publish.Stop):
                self.verify_live()
        marker.return_value = b"changed"
        documents.side_effect = good
        with self.assertRaisesRegex(publish.Stop, "changed during predecessor"):
            self.verify_live()
        marker.return_value = self.before.marker
        stamp.current.signed.expires = publish.datetime.min.replace(tzinfo=publish.timezone.utc)
        documents.side_effect = good
        with self.assertRaisesRegex(publish.Stop, "timestamp expired"):
            self.verify_live()

    def verify_live(self):
        self.decide(check=lambda old: publish.verify_predecessor(self.after, self.before.marker, old, None))

    def test_only_the_approved_complete_transition_reaches_post_deploy_checks(self):
        marker = self.enterContext(patch.object(publish, "read_marker"))
        self.enterContext(patch.object(publish, "live_freshness", return_value=(self.record, {}, None)))
        self.enterContext(patch.object(publish, "public_document", return_value=self.record))
        files = self.enterContext(patch.object(publish, "verify_retirement_files"))

        def verify(plan):
            marker.return_value = plan.marker
            return publish.verify_live_marker(plan.tag, plan.digest, publish.sha(plan.marker), require_approval=True)

        with patch.object(publish, "V071_APPROVAL", None), self.assertRaises(publish.Stop):
            verify(self.after)
        path = next(iter(publish.V071_RETIRED_TARGETS))
        pages = self.after.data["pages"] | {path: self.before.data["pages"][path]}
        partial = parse(dict(self.after.data, pages=pages))
        approval = publish.RetirementApproval(partial.data["source_commit"], partial.digest, publish.sha(self.record))
        with patch.object(publish, "V071_APPROVAL", approval), self.assertRaises(publish.Stop):
            verify(partial)
        files.assert_not_called()
        # Stop at the first new-site download after verifying the retired paths.
        with patch.object(publish, "open_public", side_effect=publish.Stop("site readback")), \
                self.assertRaisesRegex(publish.Stop, "site readback"):
            verify(self.after)
        files.assert_called_once_with(deployed=True)

    def test_public_bytes_before_and_404_after_retirement(self):
        path, (_, url) = next(iter(publish.V071_RETIRED_TARGETS.items()))
        sample = {"bytes": 1, "sha256": publish.sha(b"x")}
        self.enterContext(patch.object(publish, "V071_RETIRED_TARGETS", {path: (sample, url)}))

        def response(data):
            if isinstance(data, int):
                return publish.urllib.error.HTTPError(publish.BASE + path, data, "", {}, None)
            stream = BytesIO(data)
            stream.status = 200
            return stream

        for deployed, pages, release, allowed in (
                (False, b"x", b"x", True), (False, b"z", b"x", False), (False, b"x", b"z", False),
                (False, b"x", b"xx", False), (True, 404, b"x", True), (True, 404, b"z", False),
                (True, b"x", b"x", False), (True, 500, b"x", False)):
            with self.subTest(deployed=deployed, pages=pages, release=release), \
                    patch.object(publish, "open_public", side_effect=[response(pages), response(release)]) as fetch:
                if allowed:
                    publish.verify_retirement_files(deployed=deployed)
                    self.assertEqual(fetch.call_args_list[0].args, (publish.BASE + path,))
                    fetch.assert_called_with(url, release=True)
                else:
                    with self.assertRaises(publish.Stop):
                        publish.verify_retirement_files(deployed=deployed)
