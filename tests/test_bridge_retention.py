"""The transition must not silently retire files used by previous installers."""
from io import BytesIO
from itertools import combinations
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish as pub


class BridgeRetention(unittest.TestCase):
    def setUp(self):
        self.rows = pub.V072_RETIRED_TARGETS
        self.keep = {"index.html": {"bytes": 10, "sha256": "1"*64}}
        for path, (pin, url) in self.rows.items():
            if url.startswith(pub.BASE):
                platform = path.split("/")[1]
                self.keep[f"preview/{platform}/bootstrap/{pin['sha256']}.zip"] = pin
        for platform in pub.PLATFORMS:
            digest = "7"*64
            self.keep[f"preview/{platform}/targets/{digest}.colvia-{platform}.zip"] = {
                "sha256": digest, "bytes": 12,
            }
        self.prior = pub.V071_APPROVAL.manifest_sha256
        self.before = dict(self.keep, **{p: row for p, (row, _) in self.rows.items()})
        self.live = pub.encode(dict(tag="v0.7.1", pages=self.before,
                                    manifest_sha256=self.prior, root_sha256="2"*64))
        self.enterContext(patch.object(pub, "V071_MARKER", pub.sha(self.live)))
        self.after = pub.Plan(pub.BRIDGE_TAG, "3"*64, dict(
            previous_manifest_sha256=self.prior, root_sha256="2"*64,
            pages=self.keep, source_commit="4"*40, platforms={}))
        self.approval = pub.RetirementApproval("4"*40, "3"*64, "5"*64)

    def decide(self, **changes):
        plan = pub.Plan(self.after.tag, self.after.digest, dict(self.after.data, **changes))
        return pub.decide_pages(plan, self.live, None, lambda old: self.assertEqual(old, self.before))

    def test_no_authority_from_old_release_or_dispatch(self):
        self.assertEqual((len(self.rows), len(self.keep)), (9, 7))
        self.assertEqual(sum(row["bytes"] for row, _ in self.rows.values()), 285_217_382)
        self.assertEqual(len({url for _, url in self.rows.values()}), 9)
        self.assertTrue(self.decide(pages=self.before))
        for approval in (None, pub.V071_APPROVAL, pub.RetirementApproval("4"*40, "3"*64, "")):
            with patch.object(pub, "V072_APPROVAL", approval), self.assertRaises(pub.Stop):
                self.decide()
        with patch.object(pub, "V072_APPROVAL", self.approval):
            self.assertTrue(self.decide())
            for changes in (dict(source_commit="a"*40), dict(previous_manifest_sha256="a"*64)):
                with self.assertRaises(pub.Stop):
                    self.decide(**changes)
            with patch.object(pub, "V071_MARKER", "b"*64), self.assertRaises(pub.Stop):
                self.decide()
            with self.assertRaises(pub.Stop):
                pub.bridge_retirement(self.keep, "6"*64)

    def test_only_nine_exact_targets_and_no_bootstrap_files(self):
        with patch.object(pub, "V072_APPROVAL", self.approval):
            for n in range(1, 9):
                for retained in combinations(self.rows, n):
                    with self.assertRaises(pub.Stop):
                        self.decide(pages=dict(self.keep, **{p: self.before[p] for p in retained}))
            for name in self.keep:
                with self.assertRaises(pub.Stop):
                    self.decide(pages={k:v for k,v in self.keep.items() if k != name})
            for name, (pin, _) in self.rows.items():
                with self.assertRaises(pub.Stop):
                    self.decide(pages=dict(self.keep, **{name.upper(): pin}))
                with self.assertRaises(pub.Stop):
                    self.decide(pages=dict(self.keep, **{"privacy/index.html": pin}))

    def test_each_platform_requires_its_original_bootstrap_even_on_resume(self):
        bootstraps = {path: pin for path, pin in self.keep.items() if "/bootstrap/" in path}
        self.assertEqual({path.split("/")[1] for path in bootstraps}, set(pub.PLATFORMS))
        self.assertEqual({url for _, url in self.rows.values() if url.startswith(pub.BASE)},
                         {pub.BASE + path for path in bootstraps})
        with patch.object(pub, "V072_APPROVAL", self.approval):
            for path, pin in bootstraps.items():
                for bad in (None, dict(pin, bytes=pin["bytes"] + 1), dict(pin, sha256="8"*64)):
                    pages = self.keep.copy()
                    if bad is None:
                        del pages[path]
                    else:
                        pages[path] = bad
                    plan = pub.Plan(self.after.tag, self.after.digest, dict(self.after.data, pages=pages))
                    with self.subTest(path=path, bad=bad), self.assertRaisesRegex(pub.Stop, "bootstrap"):
                        pub.decide_pages(plan, plan.marker, None, None)

    def test_bootstrap_must_be_directly_available_before_and_after(self):
        for path, (pin, url) in self.rows.items():
            if not url.startswith(pub.BASE):
                continue
            for deployed in (False, True):
                for code in (302, 404):
                    first = HTTPError(pub.BASE + path, 404, "", {}, None) if deployed else BytesIO(b"ok")
                    if not deployed:
                        first.status = 200
                    sample = {path: ({"bytes": 2, "sha256": pub.sha(b"ok")}, url)}
                    with (self.subTest(url=url, deployed=deployed, code=code),
                          patch.object(pub, "V072_RETIRED_TARGETS", sample),
                          patch.object(pub, "open_public",
                                       side_effect=[first, HTTPError(url, code, "", {}, None)]) as fetch,
                          self.assertRaises(HTTPError)):
                        pub.verify_retirement_files(deployed=deployed, bridge=True)
                    fetch.assert_called_with(url, release=False)

    def test_bound_refresh_and_replacement_checks_are_required(self):
        with (patch.object(pub, "V072_APPROVAL", self.approval),
              patch.dict(pub.os.environ, {"COLVIA_APPROVED_MANIFEST_SHA256": self.prior}),
              patch.object(pub, "public_document", return_value=b"wrong refresh"),
              self.assertRaisesRegex(pub.Stop, "refresh record")):
            pub.verify_predecessor(self.after, self.live, self.before, None)
        with (patch.object(pub, "V072_APPROVAL", self.approval),
              patch.dict(pub.os.environ, {"COLVIA_APPROVED_MANIFEST_SHA256": "a"*64}),
              self.assertRaisesRegex(pub.Stop, "repository approval")):
            pub.verify_predecessor(self.after, self.live, self.before, None)

    def test_every_replacement_must_match_before_and_after(self):
        def reply(data):
            response = BytesIO(data)
            response.status = 200
            return response
        for path, (_, url) in self.rows.items():
            sample = {path: ({"bytes": 2, "sha256": pub.sha(b"ok")}, url)}
            with self.subTest(path=path), patch.object(pub, "V072_RETIRED_TARGETS", sample):
                for deployed in (False, True):
                    for good in (True, False):
                        first = HTTPError(pub.BASE + path, 404, "", {}, None) if deployed else reply(b"ok")
                        fetch = Mock(side_effect=[first, reply(b"ok" if good else b"no")])
                        with patch.object(pub, "open_public", fetch):
                            if good:
                                pub.verify_retirement_files(deployed=deployed, bridge=True)
                            else:
                                with self.assertRaises(pub.Stop):
                                    pub.verify_retirement_files(deployed=deployed, bridge=True)
                        fetch.assert_called_with(url, release=not url.startswith(pub.BASE))
                with patch.object(pub, "open_public", return_value=reply(b"ok")), self.assertRaises(pub.Stop):
                    pub.verify_retirement_files(deployed=True, bridge=True)

    def test_deployment_rechecks_archive_on_both_sides(self):
        self.enterContext(patch.object(pub, "V072_APPROVAL", self.approval))
        self.enterContext(patch.dict(pub.os.environ, {"COLVIA_APPROVED_MANIFEST_SHA256": self.prior}))
        verify = self.enterContext(patch.object(pub, "verify_retirement_files"))
        freshness = self.enterContext(patch.object(pub, "live_freshness", return_value=(b"r", {}, None)))
        self.enterContext(patch.object(pub, "verify_retained_platforms"))
        self.enterContext(patch.object(pub, "verify_timestamp_progress"))
        self.enterContext(patch.object(pub, "public_document",
                                      side_effect=lambda path, **kw: b"r" if path == pub.FRESHNESS else b"ok"))
        with (patch.object(pub, "read_marker", return_value=self.live),
              self.assertRaisesRegex(pub.Stop, "approval changed")):
            pub.verify_predecessor(self.after, self.live, self.before, None)
        self.assertIs(freshness.call_args.kwargs["retirement"], self.approval)
        verify.assert_called_once_with(deployed=False, bridge=True)
        verify.reset_mock()
        with patch.object(pub, "read_marker", return_value=self.after.marker):
            verify.side_effect = pub.Stop("replacement changed")
            with self.assertRaisesRegex(pub.Stop, "replacement changed"):
                pub.verify_live_marker(self.after.tag, self.after.digest, pub.sha(self.after.marker),
                                       require_approval=True)
            verify.assert_called_once_with(deployed=True, bridge=True)

    def test_prior_installers_keep_the_same_bytes(self):
        with patch.object(pub, "V072_APPROVAL", self.approval):
            for path in self.keep:
                if path.endswith(".zip"):
                    changed = dict(self.keep)
                    changed[path] = dict(changed[path], bytes=99)
                    with self.subTest(path=path), self.assertRaises(pub.Stop):
                        self.decide(pages=changed)
