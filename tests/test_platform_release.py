import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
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

    def test_pack_and_unpack_exes_are_bound_but_not_deployed(self):
        data = self.modern()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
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
            output = root / "output"
            work = root / "work"
            with patch.object(publish, "verify_trust"):
                publish.make_input(root / "spec.json", source, output, work)
            raw = (output / publish.MANIFEST).read_bytes()
            plan = publish.read_plan(raw, data["tag"], publish.sha(raw))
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
