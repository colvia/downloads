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
