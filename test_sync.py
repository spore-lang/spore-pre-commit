# /// script
# requires-python = ">=3.13"
# dependencies = ["packaging>=24.0"]
# ///
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from packaging.version import Version

import sync


class SyncTests(unittest.TestCase):
    def test_full_tag_name_maps_stable_and_prerelease_versions(self) -> None:
        self.assertEqual(sync.full_tag_name(Version("0.0.3")), "v0.0.3")
        self.assertEqual(sync.full_tag_name(Version("0.0.1a1")), "v0.0.1-alpha.1")
        self.assertEqual(sync.full_tag_name(Version("0.2.0b3")), "v0.2.0-beta.3")
        self.assertEqual(sync.full_tag_name(Version("1.0.0rc2")), "v1.0.0-rc.2")

    def test_find_new_versions_discovers_alpha_reset_and_skips_yanked(self) -> None:
        payload = json.dumps(
            {
                "releases": {
                    "0.0.1a1": [{"filename": "spore_lang-0.0.1a1.tar.gz", "yanked": False}],
                    "0.0.1a2": [{"filename": "spore_lang-0.0.1a2.tar.gz", "yanked": True}],
                    "0.0.2": [],
                    "0.0.3": [{"filename": "spore_lang-0.0.3.tar.gz", "yanked": False}],
                    "0.1.0": [{"filename": "spore_lang-0.1.0.tar.gz", "yanked": False}],
                }
            }
        )
        stable, prereleases = sync.find_new_versions(
            Version("0.0.3"),
            fetcher=lambda _url: payload,
            tag_exists=lambda tag: tag == "v0.0.3",
        )
        self.assertEqual(stable, [Version("0.1.0")])
        self.assertEqual(prereleases, [Version("0.0.1a1")])

        # Already mirrored prerelease tags are skipped on reruns.
        stable2, prereleases2 = sync.find_new_versions(
            Version("0.0.3"),
            fetcher=lambda _url: payload,
            tag_exists=lambda tag: tag in {"v0.0.3", "v0.0.1-alpha.1"},
        )
        self.assertEqual(stable2, [Version("0.1.0")])
        self.assertEqual(prereleases2, [])

    def test_update_files_handles_prerelease_and_stable_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pyproject = root / "pyproject.toml"
            readme = root / "README.md"
            pyproject.write_text(
                '[project]\nname = "spore-pre-commit"\nversion = "0.0.3"\n'
                'dependencies = ["spore-lang==0.0.3"]\n',
                encoding="utf-8",
            )
            readme.write_text("rev: v0.0.3\n", encoding="utf-8")

            changed = sync.update_files(
                Version("0.0.1a1"), pyproject_path=pyproject, readme_path=readme
            )
            self.assertEqual(changed, ("pyproject.toml", "README.md"))
            self.assertIn('version = "0.0.1a1"', pyproject.read_text(encoding="utf-8"))
            self.assertIn('"spore-lang==0.0.1a1"', pyproject.read_text(encoding="utf-8"))
            self.assertEqual(readme.read_text(encoding="utf-8"), "rev: v0.0.1-alpha.1\n")

            changed2 = sync.update_files(
                Version("0.1.0"), pyproject_path=pyproject, readme_path=readme
            )
            self.assertEqual(changed2, ("pyproject.toml", "README.md"))
            self.assertEqual(readme.read_text(encoding="utf-8"), "rev: v0.1.0\n")


if __name__ == "__main__":
    unittest.main()
