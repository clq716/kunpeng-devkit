"""Focused tests for fixed-path package reuse, download, x86 SCP, and TOOLS lookup."""
import io
import struct
import sys
import tarfile
import tempfile
from contextlib import redirect_stderr
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import prepare_tools as tools


class PrepareToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.packages = tools.load_packages()
        # Pin the global TOOLS dir to a per-test path so hosts that really
        # have /opt/kunpeng-migration/tools cannot change test outcomes.
        self.tools_root = self.root / "global-tools"
        self.tools_patch = mock.patch.object(tools, "TOOLS_ROOT", str(self.tools_root))
        self.tools_patch.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.tools_patch.stop)

    def tearDown(self):
        self.temp.cleanup()

    def make_archive(self, package, elf_arch):
        packages_dir, archive, package_dir, _ = tools.package_paths(self.root, package)
        packages_dir.mkdir(parents=True, exist_ok=True)
        header = bytearray(20)
        header[:4] = b"\x7fELF"
        header[4] = 2
        header[5] = 1
        header[18:20] = struct.pack("<H", tools.ELF_MACHINE[elf_arch])
        with tarfile.open(archive, "w:gz") as bundle:
            directory = tarfile.TarInfo(package_dir.name)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            bundle.addfile(directory)
            entry = tarfile.TarInfo(package_dir.name + "/ai-migration")
            entry.mode = 0o755
            entry.size = len(header)
            bundle.addfile(entry, io.BytesIO(bytes(header)))
        return archive

    def place_tools_archive(self, package, elf_arch):
        """Build the declared archive inside the (mocked) global TOOLS dir."""
        archive = self.make_archive(package, elf_arch)
        self.tools_root.mkdir(parents=True, exist_ok=True)
        tools_archive = self.tools_root / package["file_name"]
        tools_archive.write_bytes(archive.read_bytes())
        archive.unlink()
        return tools_archive

    def test_manifest_declares_both_architectures_and_https_urls(self):
        self.assertEqual(set(self.packages), {"aarch64", "x86_64"})
        for package in self.packages.values():
            self.assertTrue(package["download_url"].startswith("https://"))
            self.assertTrue(package["file_name"].endswith(".tar.gz"))

    def test_existing_valid_entry_is_reused_without_downloading(self):
        package = self.packages["aarch64"]
        _, _, package_dir, entry = tools.package_paths(self.root, package)
        package_dir.mkdir(parents=True)
        header = bytearray(20)
        header[:4] = b"\x7fELF"
        header[4] = 2
        header[5] = 1
        header[18:20] = struct.pack("<H", tools.ELF_MACHINE["aarch64"])
        entry.write_bytes(header)
        with mock.patch.object(tools, "urlopen") as download:
            result = tools.prepare_local(self.root, package)
        self.assertEqual(result, package_dir)
        download.assert_not_called()

    def test_missing_package_downloads_from_json_url_and_extracts(self):
        package = self.packages["aarch64"]
        archive = self.make_archive(package, "aarch64")
        payload = archive.read_bytes()
        archive.unlink()
        with mock.patch.object(tools, "urlopen", return_value=io.BytesIO(payload)) as download:
            tool_dir = tools.prepare_local(self.root, package)
        download.assert_called_once_with(package["download_url"], timeout=60)
        self.assertTrue((tool_dir / "ai-migration").is_file())
        self.assertTrue(archive.is_file())

    def test_existing_archive_is_reused_and_extracted_without_downloading(self):
        package = self.packages["aarch64"]
        archive = self.make_archive(package, "aarch64")
        with mock.patch.object(tools, "urlopen") as download:
            tool_dir = tools.prepare_local(self.root, package)
        download.assert_not_called()
        self.assertTrue(archive.is_file())
        self.assertTrue((tool_dir / "ai-migration").is_file())

    def test_download_failure_reports_exact_upload_path(self):
        package = self.packages["x86_64"]
        expected = self.tools_root / package["file_name"]
        with mock.patch.object(tools, "urlopen", side_effect=OSError("network down")):
            with self.assertRaises(ValueError) as error:
                tools.ensure_archive(self.root, package)
        self.assertIn(str(expected), str(error.exception))
        self.assertIn("全局 TOOLS", str(error.exception))

    def test_wrong_architecture_package_is_rejected_with_upload_path(self):
        package = self.packages["x86_64"]
        archive = self.make_archive(package, "aarch64")
        with self.assertRaisesRegex(ValueError, "原始包") as error:
            tools.prepare_local(self.root, package)
        self.assertIn(str(archive), str(error.exception))

    def test_invalid_archive_is_replaced_by_valid_download(self):
        package = self.packages["aarch64"]
        archive = self.make_archive(package, "aarch64")
        payload = archive.read_bytes()
        archive.write_text("not a tarball", encoding="utf-8")
        with mock.patch.object(tools, "urlopen", return_value=io.BytesIO(payload)) as download:
            result = tools.ensure_archive(self.root, package)
        download.assert_called_once_with(package["download_url"], timeout=60)
        self.assertEqual(result, archive)
        self.assertTrue(tools.validate_archive(archive))

    def test_invalid_archive_download_failure_reports_fixed_path(self):
        package = self.packages["aarch64"]
        archive = tools.package_paths(self.root, package)[1]
        archive.parent.mkdir(parents=True)
        archive.write_text("not a tarball", encoding="utf-8")
        with mock.patch.object(tools, "urlopen", side_effect=OSError("network down")):
            with self.assertRaises(ValueError) as error:
                tools.ensure_archive(self.root, package)
        self.assertIn(str(self.tools_root / package["file_name"]), str(error.exception))

    def test_tools_archive_hit_wins_over_scene_archive_without_download(self):
        package = self.packages["aarch64"]
        scene_archive = self.make_archive(package, "aarch64")
        tools_archive = self.place_tools_archive(package, "aarch64")
        stderr = io.StringIO()
        with mock.patch.object(tools, "urlopen") as download, redirect_stderr(stderr):
            tool_dir = tools.prepare_local(self.root, package)
        download.assert_not_called()
        self.assertTrue((tool_dir / "ai-migration").is_file())
        # TOOLS is read-only: the scene archive is untouched and no copy lands there.
        self.assertTrue(tools_archive.is_file())
        self.assertFalse(scene_archive.is_file())
        self.assertIn("[tools-lookup] TOOLS 命中", stderr.getvalue())

    def test_tools_hit_reuses_ready_extracted_without_reextracting(self):
        """Steady state: TOOLS present + scene extraction already valid must log the hit and skip work."""
        package = self.packages["aarch64"]
        self.place_tools_archive(package, "aarch64")
        _, _, package_dir, entry = tools.package_paths(self.root, package)
        package_dir.mkdir(parents=True)
        header = bytearray(20)
        header[:4] = b"\x7fELF"
        header[4] = 2
        header[5] = 1
        header[18:20] = struct.pack("<H", tools.ELF_MACHINE["aarch64"])
        entry.write_bytes(header)
        stderr = io.StringIO()
        with mock.patch.object(tools, "extract_package") as extract, \
                mock.patch.object(tools, "urlopen") as download, redirect_stderr(stderr):
            result = tools.prepare_local(self.root, package)
        extract.assert_not_called()
        download.assert_not_called()
        self.assertEqual(result, package_dir)
        self.assertIn("[tools-lookup] TOOLS 命中，包仓解压成果可用，直接复用", stderr.getvalue())

    def test_missing_tools_dir_is_skipped_and_scene_archive_reused(self):
        package = self.packages["aarch64"]
        archive = self.make_archive(package, "aarch64")
        stderr = io.StringIO()
        with mock.patch.object(tools, "urlopen") as download, redirect_stderr(stderr):
            tool_dir = tools.prepare_local(self.root, package)
        download.assert_not_called()
        self.assertTrue((tool_dir / "ai-migration").is_file())
        self.assertTrue(archive.is_file())
        self.assertIn("[tools-lookup] 全局 TOOLS 目录不存在", stderr.getvalue())

    def test_invalid_tools_archive_downgrades_to_download(self):
        package = self.packages["aarch64"]
        archive = self.make_archive(package, "aarch64")
        payload = archive.read_bytes()
        archive.unlink()
        self.tools_root.mkdir(parents=True)
        (self.tools_root / package["file_name"]).write_text("not a tarball", encoding="utf-8")
        stderr = io.StringIO()
        with mock.patch.object(tools, "urlopen", return_value=io.BytesIO(payload)) as download, \
                redirect_stderr(stderr):
            tool_dir = tools.prepare_local(self.root, package)
        download.assert_called_once_with(package["download_url"], timeout=60)
        self.assertTrue((tool_dir / "ai-migration").is_file())
        self.assertIn("[tools-lookup] WARN", stderr.getvalue())

    def test_download_failure_points_to_single_tools_upload_path(self):
        """Manual upload has exactly one official exit: the global TOOLS dir."""
        package = self.packages["x86_64"]
        with mock.patch.object(tools, "urlopen", side_effect=OSError("network down")):
            with self.assertRaises(ValueError) as error:
                tools.ensure_archive(self.root, package)
        self.assertIn(str(self.tools_root / package["file_name"]), str(error.exception))
        self.assertIn("全局 TOOLS", str(error.exception))
        self.assertNotIn(str(tools.package_paths(self.root, package)[1]), str(error.exception))

    def test_x86_transfer_uses_scp_and_remote_fixed_packages_path(self):
        package = self.packages["x86_64"]
        archive = self.make_archive(package, "x86_64")
        responses = [
            mock.Mock(returncode=0),  # remote uname
            mock.Mock(returncode=1),  # remote package not ready
            mock.Mock(returncode=0),  # remote packages mkdir
            mock.Mock(returncode=0),  # scp
            mock.Mock(returncode=0),  # remote extract
        ]
        with mock.patch.object(tools.subprocess, "run", side_effect=responses) as run:
            result = tools.deploy_x86(tools.SCENE_ROOT, package, archive, "user@x86-host")
        self.assertFalse(result["reused"])
        scp_call = run.call_args_list[3].args[0]
        self.assertEqual(scp_call[0], "scp")
        self.assertEqual(scp_call[-1], "user@x86-host:/opt/kunpeng-migration/docker_image_migration/packages/" + package["file_name"])
        remote_command = run.call_args_list[4].args[0][-1]
        self.assertIn("tar -xzf", remote_command)
        self.assertIn("/opt/kunpeng-migration/docker_image_migration/packages/", remote_command)
        self.assertNotIn("curl", remote_command)
        self.assertNotIn("wget", remote_command)

    def test_valid_remote_package_is_reused_without_scp(self):
        package = self.packages["x86_64"]
        archive = self.make_archive(package, "x86_64")
        responses = [mock.Mock(returncode=0), mock.Mock(returncode=0)]
        with mock.patch.object(tools.subprocess, "run", side_effect=responses) as run:
            result = tools.deploy_x86(tools.SCENE_ROOT, package, archive, "user@x86-host")
        self.assertTrue(result["reused"])
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
