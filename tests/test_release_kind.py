from pathlib import Path
import sys
import tempfile
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish


class ReleaseKind(unittest.TestCase):
    def test_release_create_and_publish_use_tag_policy(self):
        for tag, prerelease in (
            ("v0.1.0-preview.1", True),
            ("v0.7.1", True),
            ("v0.7.2", False),
            ("v0.7.3-rc.1", True),
            ("v0.7.3", False),
        ):
            with self.subTest(tag=tag):
                github = Mock(api_path="repos/example/downloads", commit="a" * 40)
                github.releases.return_value = [
                    {"tag_name": "v0.7.10", "draft": True, "prerelease": False},
                    {"tag_name": "v0.7.10-rc.1", "draft": False, "prerelease": True},
                ]
                publish.GitHub.create(github, SimpleNamespace(tag=tag), "notes")
                github.api.assert_called_once_with("repos/example/downloads/releases", method="POST", data={
                    "tag_name": tag, "target_commitish": github.commit, "name": tag, "body": "notes",
                    "draft": True, "prerelease": prerelease,
                })
                github.api.reset_mock()

                publish.GitHub.publish(github, {"id": 1, "tag_name": tag})
                github.api.assert_called_once_with("repos/example/downloads/releases/1", method="PATCH", data={
                    "draft": False, "prerelease": prerelease, "make_latest": "false" if prerelease else "true",
                })
                self.assertEqual(github.releases.call_count, 0 if prerelease else 1)

    def test_older_regular_draft_cannot_replace_latest(self):
        github = Mock(api_path="repos/example/downloads")
        github.releases.return_value = [
            {"tag_name": "v0.7.10", "draft": False, "prerelease": False},
        ]
        publish.GitHub.publish(github, {"id": 1, "tag_name": "v0.7.2"})
        github.api.assert_called_once_with("repos/example/downloads/releases/1", method="PATCH", data={
            "draft": False, "prerelease": False, "make_latest": "false",
        })

    def test_public_release_resume_verifies_attachments_without_promotion(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = Path(folder)
            (payload / "RELEASE-NOTES.md").write_text("notes", encoding="utf-8")
            pin = {"bytes": 1, "sha256": "a" * 64}
            name = "SHA256SUMS.txt"
            asset = {"name": name, "size": 1, "digest": "sha256:" + pin["sha256"], "state": "uploaded"}
            for tag, prerelease, latest_tag in (
                ("v0.7.1", True, None), ("v0.7.2", False, "v0.7.2"), ("v0.7.2", False, "v0.7.10"),
            ):
                with self.subTest(tag=tag, latest_tag=latest_tag):
                    plan = SimpleNamespace(tag=tag, release_pins={name: pin})
                    github = Mock(commit="a" * 40)
                    github.tag_commit.return_value = github.commit
                    github.release.return_value = {
                        "id": 1, "tag_name": tag, "name": tag, "body": "notes",
                        "draft": False, "prerelease": prerelease,
                    }
                    github.assets.return_value = [asset]
                    github.latest_release.return_value = {"tag_name": latest_tag, "draft": False, "prerelease": False}
                    verify_asset = Mock()
                    publish.complete_release(github, plan, payload, verify_pages=Mock(), verify_asset=verify_asset)
                    verify_asset.assert_called_once_with(plan, asset, name, pin)
                    github.create.assert_not_called()
                    github.upload.assert_not_called()
                    github.publish.assert_not_called()
                    self.assertEqual(github.latest_release.call_count, 0 if prerelease else 1)

    def test_new_regular_publication_reads_and_verifies_latest(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = Path(folder)
            (payload / "RELEASE-NOTES.md").write_text("notes", encoding="utf-8")
            tag = "v0.7.2"
            plan = SimpleNamespace(tag=tag, release_pins={})
            for changes, valid in (
                ({}, True),
                ({"tag_name": "v0.7.1"}, False),
                ({"tag_name": "v0.7.02"}, False),
                ({"tag_name": "v0.7.3-rc.1"}, False),
                ({"tag_name": "v0.7.3", "prerelease": True}, False),
                ({"tag_name": "v0.7.3", "draft": True}, False),
            ):
                with self.subTest(changes=changes):
                    github = Mock(api_path="repos/example/downloads", commit="a" * 40)
                    github.tag_commit.return_value = github.commit
                    published = {
                        "id": 1, "tag_name": tag, "name": tag, "body": "notes", "draft": False, "prerelease": False,
                    }
                    github.release.return_value = dict(published, draft=True)
                    github.assets.return_value = []
                    github.publish.return_value = published
                    github.api.return_value = dict(published, **changes)
                    github.latest_release.side_effect = lambda: publish.GitHub.latest_release(github)
                    context = nullcontext() if valid else self.assertRaisesRegex(publish.Stop, "GitHub Latest")
                    with context:
                        publish.complete_release(github, plan, payload, verify_pages=Mock(), verify_asset=Mock())
                    github.publish.assert_called_once()
                    github.api.assert_called_once_with("repos/example/downloads/releases/latest")

    def test_rejects_release_with_wrong_type_before_and_after_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            payload = Path(folder)
            (payload / "RELEASE-NOTES.md").write_text("notes", encoding="utf-8")
            tag = "v0.7.2"
            plan = SimpleNamespace(tag=tag, release_pins={})
            github = Mock(commit="a" * 40)
            github.tag_commit.return_value = github.commit
            draft = {"id": 1, "tag_name": tag, "name": tag, "body": "notes", "draft": True, "prerelease": False}
            github.release.return_value = dict(draft, prerelease=True)
            with self.assertRaisesRegex(publish.Stop, "Release identity, type or notes differ"):
                publish.complete_release(github, plan, payload, verify_pages=Mock(), verify_asset=Mock())
            github.assets.assert_not_called()
            github.publish.assert_not_called()

            github.release.return_value = draft
            github.assets.return_value = []
            github.publish.return_value = dict(draft, draft=False, prerelease=True)
            with self.assertRaisesRegex(publish.Stop, "publication or tag could not be verified"):
                publish.complete_release(github, plan, payload, verify_pages=Mock(), verify_asset=Mock())
