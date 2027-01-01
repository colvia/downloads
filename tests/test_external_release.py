"""In-memory checks for the external channel. Never performs a request."""
import copy
from io import BytesIO
from datetime import timedelta
from pathlib import Path
import sys
import unittest

from tuf.api.metadata import TargetFile, Targets

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import external_release as split
import publish as pub
import test_winget_targets as fixtures


def delivery(platform, release, host="download.example.org"):
    return {"version": 1, "origins": ["https://" + host, "https://cdn.example.org"],
            "url": f"https://{host}/v{release}/{platform}.zip"}


def upgrade(prior, platform, release, seq, *, package=None):
    rows = copy.deepcopy(prior)
    name = f"colvia-{platform}.zip"
    latest = "release-" + name
    row = copy.deepcopy(rows[latest])
    row["length"] = 700_000_000 if package is None else len(package)
    row["hashes"]["sha256"] = pub.sha((release + platform).encode() if package is None else package)
    row["custom"]["colvia"].update(release=release, sequence=seq, manifest_sha256=pub.sha(pub.encode(row)))
    row["colvia_delivery"] = delivery(platform, release)
    rows[latest] = row
    if platform.startswith("windows-"):
        rows[f"winget-{release}-{name}"] = copy.deepcopy(row)
    return rows


def inventory(release, verified):
    assets = {f"colvia-v{release}-{k}.zip": dict(bytes=t["length"], sha256=t["hashes"]["sha256"])
              for k, t in verified.items()}
    assets.update({f"colvia-{release}-windows-{a}-setup.exe": fixtures.pin(a.encode()) for a in ("x64", "arm64")})
    assets[pub.MAC_ASSET] = fixtures.pin(b"install")
    assets["SHA256SUMS.txt"] = fixtures.pin("".join(
        f"{v['sha256']}  {k}\n" for k, v in sorted(assets.items())).encode())
    return assets


class ExternalRelease(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.WinGetTargets.setUpClass()
        sample = fixtures.WinGetTargets()
        cls.plan, cls.files = sample.build(2)
        cls.at = sample.now
        cls.root = pub.metadata(sample.root, "root").signed
        sample.check_refresh(cls.plan, cls.files)

    def bridge(self, platform):
        raw = self.files[f"preview/{platform}/metadata/9.targets.json"]
        return raw, pub.load_json(raw)["signed"]["targets"]

    def signed(self, rows, version, expired=False):
        expires = self.at + timedelta(days=-1 if expired else 7)
        return fixtures.WinGetTargets.signed(Targets(version=version, expires=expires, targets={
            k: TargetFile.from_dict(copy.deepcopy(v), k) for k, v in rows.items()}))

    def verify(self, platform, old, incoming, release, **kwargs):
        return split.verify_next(platform, self.root, old, incoming, release, at=self.at, **kwargs)

    def test_signed_successor_then_storage_migration(self):
        for platform in pub.PLATFORMS:
            prior, rows = self.bridge(platform)
            package = b"third " + platform.encode()
            third = upgrade(rows, platform, "0.7.3", 13, package=package)
            raw = self.signed(third, 15)
            self.verify(platform, prior, raw, "0.7.3")
            fourth = upgrade(third, platform, "0.7.4", 14)
            new = self.signed(fourth, 16)
            selected = self.verify(platform, raw, new, "0.7.4")
            for row in fourth.values():
                if "colvia_delivery" in row:
                    row["colvia_delivery"] = delivery(platform, row["custom"]["colvia"]["release"], "other.example.org")
            receipts = {}
            if platform.startswith("windows-"):
                key = f"winget-0.7.3-colvia-{platform}.zip"
                receipts[key] = split.route_receipt(fourth[key], [], BytesIO(package))
            moved = self.verify(platform, new, self.signed(fourth, 17), "0.7.4", history_receipts=receipts)
            self.assertEqual(selected["hashes"], moved["hashes"])
            self.assertNotEqual(selected["colvia_delivery"], moved["colvia_delivery"])

    def test_historical_move_needs_its_own_verified_route(self):
        platform = "windows-x64"
        key = "winget-0.7.3-colvia-windows-x64.zip"
        package = b"third release"
        third = upgrade(self.bridge(platform)[1], platform, "0.7.3", 13, package=package)
        fourth = upgrade(third, platform, "0.7.4", 14, package=b"fourth release")
        previous = self.signed(fourth, 16)
        moved = copy.deepcopy(fourth)
        moved[key]["colvia_delivery"] = delivery(platform, "0.7.3", "archive.example.org")
        incoming = self.signed(moved, 17)
        with self.assertRaises(pub.Stop):
            self.verify(platform, previous, incoming, "0.7.4")
        with self.assertRaises(pub.Stop):
            split.route_receipt(moved[key], ["https://unknown.example.org/blob"], BytesIO(package))
        with self.assertRaises(pub.Stop):
            split.route_receipt(moved[key], [], BytesIO(b"other release"))
        receipt = split.route_receipt(moved[key], ["https://cdn.example.org/object?ticket=test"], BytesIO(package))
        stale = split.route_receipt(fourth[key], [], BytesIO(package))
        latest = split.route_receipt(moved["release-colvia-windows-x64.zip"], [], BytesIO(b"fourth release"))
        for invalid in ({}, {"other": receipt}, {key: receipt, "extra": receipt}, {key: stale}, {key: latest},
                        {key: dict(receipt, pin=dict(receipt["pin"], bytes=len(package) + 1))},
                        {key: dict(receipt, pin=dict(receipt["pin"], sha256="a" * 64))}):
            with self.subTest(invalid=invalid), self.assertRaises(pub.Stop):
                self.verify(platform, previous, incoming, "0.7.4", history_receipts=invalid)
        selected = self.verify(platform, previous, incoming, "0.7.4", history_receipts={key: receipt})
        self.assertEqual(selected, fourth["release-colvia-windows-x64.zip"])
        # An unchanged alias must not trigger another read on the next role.
        self.verify(platform, incoming, self.signed(moved, 18), "0.7.4")

    def test_origin_changes_and_multiple_past_versions_on_a_new_release(self):
        platform = "windows-arm64"
        old = self.bridge(platform)[1]
        packets = {}
        for n in (3, 4):
            version = f"0.7.{n}"
            key = f"winget-{version}-colvia-{platform}.zip"
            packets[key] = version.encode()
            old = upgrade(old, platform, version, 10 + n, package=packets[key])
        previous = self.signed(old, 16)
        new = upgrade(old, platform, "0.7.5", 15)
        keys = list(packets)
        new[keys[0]]["colvia_delivery"]["origins"][1] = "https://new.example.org"
        new[keys[1]]["colvia_delivery"] = delivery(platform, "0.7.4", "archive.example.org")
        incoming = self.signed(new, 17)
        receipts = {k: split.route_receipt(new[k], [], BytesIO(body)) for k, body in packets.items()}
        stale = split.route_receipt(old[keys[0]], [], BytesIO(packets[keys[0]]))
        for invalid in ({keys[1]: receipts[keys[1]]}, {**receipts, keys[0]: stale},
                        dict(zip(keys, reversed(list(receipts.values()))))):
            with self.subTest(invalid=invalid), self.assertRaises(pub.Stop):
                self.verify(platform, previous, incoming, "0.7.5", history_receipts=invalid)
        self.verify(platform, previous, incoming, "0.7.5", history_receipts=receipts)

    def test_pinned_version_and_previous_delivery_cannot_be_rewritten(self):
        platform = "windows-x64"
        name = "colvia-windows-x64.zip"
        prior, rows = self.bridge(platform)
        third = upgrade(rows, platform, "0.7.3", 13)
        raw = self.signed(third, 15)
        self.verify(platform, prior, raw, "0.7.3")
        for issue in ("first", "old", "bytes", "history", "alias", "delivery", "sequence", "new-location",
                      "canonical", "type", "mirror", "wrong-platform", "stale", "oversize", "weak-authority"):
            fourth = upgrade(third, platform, "0.7.4", 14)
            latest = fourth["release-" + name]
            alias = fourth["winget-0.7.4-" + name]
            if issue == "first":
                del fourth["winget-0.7.1-" + name]
            elif issue == "old":
                fourth["winget-0.7.3-" + name]["hashes"]["sha256"] = "b" * 64
            elif issue == "bytes":
                for row in (latest, alias):
                    row["hashes"] = rows[name]["hashes"]
            elif issue == "history":
                fourth["winget-0.7.1-" + name]["colvia_delivery"] = delivery(platform, "0.7.1")
            elif issue == "alias":
                alias["length"] += 1
            elif issue == "delivery":
                del latest["colvia_delivery"]
            elif issue == "sequence":
                for row in (latest, alias):
                    row["custom"]["colvia"]["sequence"] = 13
            elif issue == "new-location":
                alias["colvia_delivery"] = delivery(platform, "0.7.4", "other.example.org")
            elif issue == "canonical":
                fourth[name] = rows["winget-0.7.1-" + name]
            elif issue == "type":
                alias["colvia_delivery"]["version"] = True
            elif issue == "mirror":
                fourth["mirror-" + name] = latest
            elif issue == "wrong-platform":
                latest["custom"]["colvia"]["architecture"] = "arm64"
            elif issue == "oversize":
                latest["length"] = alias["length"] = 2**31
            incoming = self.signed(fourth, 16, expired=issue == "stale")
            if issue == "weak-authority":
                body = pub.load_json(incoming)
                body["signatures"][0]["sig"] = "0" * 128
                incoming = pub.encode(body)
            with self.subTest(issue=issue), self.assertRaises(pub.Stop):
                self.verify(platform, raw, incoming, "0.7.4")
        with self.assertRaises(pub.Stop):
            self.verify(platform, raw, raw, "0.7.3")
        changed = copy.deepcopy(third)
        changed["release-" + name]["length"] += 1
        changed["winget-0.7.3-" + name]["length"] += 1
        with self.assertRaises(pub.Stop):
            self.verify(platform, raw, self.signed(changed, 17), "0.7.3")

    def test_asset_comparison_is_separate_from_pages_and_resumable(self):
        latest = {}
        for platform in pub.PLATFORMS:
            prior, rows = self.bridge(platform)
            third = upgrade(rows, platform, "0.7.3", 13)
            latest[platform] = self.verify(platform, prior, self.signed(third, 15), "0.7.3")
        approved = inventory("0.7.3", latest)
        self.assertGreater(sum(v["bytes"] for v in approved.values()), 2_000_000_000)
        pages = self.plan.data["pages"]
        # Only pin arithmetic here. The separate stream test measures actual synthetic bytes.
        receipts = {p: dict(pin=approved[f"colvia-v0.7.3-{p}.zip"],
                            policy_sha256=pub.sha(pub.encode(row["colvia_delivery"])))
                    for p, row in latest.items()}
        half = dict(approved)
        missing = "colvia-v0.7.3-windows-x64.zip"
        del half[missing]
        self.assertEqual(split.missing_assets("0.7.3", approved, half), [missing])
        with self.assertRaises(pub.Stop):
            split.check_delivery("0.7.3", approved, half, latest, pages, route_receipts=receipts)
        self.assertEqual(split.missing_assets("0.7.3", approved, approved), [])
        split.check_delivery("0.7.3", approved, approved, latest, pages, route_receipts=receipts)
        for entries in (dict(approved, unexpected=approved[missing]), approved | {missing: fixtures.pin(b"other")}):
            with self.assertRaises(pub.Stop):
                split.missing_assets("0.7.3", approved, entries)
        for n in (0, True, 2**31):
            with self.assertRaises(pub.Stop):
                split.missing_assets("0.7.3", approved | {missing: dict(approved[missing], bytes=n)}, {})
        largest = dict(approved[missing], bytes=2**31 - 1)
        self.assertEqual(split.missing_assets("0.7.3", approved | {missing: largest}, half), [missing])
        wrong = approved | {missing: largest}
        with self.assertRaises(pub.Stop):
            split.check_delivery("0.7.3", wrong, wrong, latest, pages, route_receipts=receipts)
        with self.assertRaises(pub.Stop):
            split.missing_assets("0.7.3", approved | {"SHA256SUMS.txt": fixtures.pin(b"bad")}, {})
        copy_path = f"preview/windows-x64/targets/{approved[missing]['sha256']}.colvia-windows-x64.zip"
        with self.assertRaises(pub.Stop):
            split.check_delivery("0.7.3", approved, approved, latest, pages | {copy_path: approved[missing]},
                                 route_receipts=receipts)
        moved = copy.deepcopy(latest)
        moved["windows-x64"]["colvia_delivery"] = delivery("windows-x64", "0.7.3", "other.example.org")
        with self.assertRaises(pub.Stop):
            split.check_delivery("0.7.3", approved, approved, moved, pages, route_receipts=receipts)
        self.assertEqual(split.missing_assets("0.7.2", self.plan.release_pins, self.plan.release_pins), [])

    def test_binds_both_the_measured_file_and_its_current_location(self):
        raw = b"example package"
        row = dict(length=len(raw), hashes=dict(sha256=pub.sha(raw)),
                   colvia_delivery=delivery("windows-x64", "0.7.3"))
        temporary = "https://cdn.example.org/blob?temporary=example"
        result = split.route_receipt(row, [temporary], BytesIO(raw))
        self.assertEqual(result, dict(pin=fixtures.pin(raw),
                                      policy_sha256=pub.sha(pub.encode(row["colvia_delivery"]))))
        self.assertNotIn("temporary", pub.encode(result).decode())
        for wrong in (raw[:-1], raw + b"!", raw[:-1] + b"?"):
            with self.assertRaises(pub.Stop):
                split.route_receipt(row, [temporary], BytesIO(wrong))

    def test_durable_url_and_every_redirect_are_bound(self):
        good = delivery("windows-x64", "0.7.3")
        first, cdn = good["origins"]
        steps = [first + "/releases/path", first + "/objects/a", cdn + "/abc?ticket=example%2Fstub"]
        split.check_route(good, steps)
        for origin in ("http://test.example.org", "https://10.0.0.1", "https://localhost", "https://user@site.example.org",
                       "https://site.example.org:443", "https://server.local", "https://UPPER.example.org",
                       "https://host.example.org.", "https://[::1]", first):
            with self.subTest(origin=origin), self.assertRaises(pub.Stop):
                split.check_route(dict(good, origins=[first, origin]))
        for path in ("", "/a//b.zip", "/../a.zip", "/x/./a.zip", "/a.zip?query", "/a.zip#x", "/ab\\cd.zip",
                     "/ab%2fcd.zip", "/a.zip\n", "/.zip", "/a.exe", "/" + "x" * 2048 + ".zip"):
            with self.subTest(path=path[:64]), self.assertRaises(pub.Stop):
                split.check_route(dict(good, url=first + path))
        for policy in (dict(good, version=True), dict(good, extra=True), dict(good, origins=[cdn]),
                       dict(good, origins=[first] + ["https://h%d.example.org" % n for n in range(8)])):
            with self.assertRaises(pub.Stop):
                split.check_route(policy)
        for path in ([*steps, first + "/again"], [first + "/a?query"], ["https://other.example.org/a"],
                     [cdn + "/a?bad=%xx"], [cdn + "/a?ok", first + "/back"], [cdn + "/a", cdn + "/b?x"]):
            with self.subTest(path=path), self.assertRaises(pub.Stop):
                split.check_route(good, path)
