import copy
import hashlib
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
import zipfile
from pathlib import Path

import publish_ci_preview as preview


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.run = {
            "id": 123,
            "head_sha": "a" * 40,
            "head_branch": "codex/verify-19496",
            "status": "completed",
            "conclusion": "success",
            "name": "Release Pipeline",
        }
        self.jobs = [
            {
                "name": "Build for Windows (x64)",
                "status": "completed",
                "conclusion": "success",
            },
            {"name": "Publish Release", "status": "completed", "conclusion": "skipped"},
        ]

    def test_successful_ci_with_skipped_release_is_accepted(self):
        preview.validate_ci(self.run, self.jobs)

    def test_failed_or_running_ci_is_rejected(self):
        for field, value in (("conclusion", "failure"), ("status", "in_progress")):
            with self.subTest(field=field):
                run = dict(self.run, **{field: value})
                with self.assertRaises(ValueError):
                    preview.validate_ci(run, self.jobs)

    def test_skipped_build_is_not_accepted_as_pass(self):
        jobs = copy.deepcopy(self.jobs)
        jobs[0]["conclusion"] = "skipped"
        with self.assertRaises(ValueError):
            preview.validate_ci(self.run, jobs)

    def test_other_branch_is_rejected(self):
        with self.assertRaises(ValueError):
            preview.validate_ci(dict(self.run, head_branch="dev-v2"), self.jobs)

    def test_artifacts_match_pipeline_without_retired_avalonia_builds(self):
        self.assertEqual(
            (
                "MAA-win-x64",
                "MAA-win-arm64",
                "MAA-linux-x86_64",
                "MAA-linux-aarch64",
                "MAAComponent-android-arm64",
                "MAAComponent-android-x64",
                "MAA-OpenVINO-win-x64",
                "MAA-OpenVINO-linux-x64",
            ),
            preview.PACKAGE_ARTIFACTS,
        )

    def test_personal_preview_is_manual_and_branch_restricted(self):
        root = Path(__file__).resolve().parents[2]
        workflow = (root / ".github/workflows/ci-avalonia.yml").read_text()
        self.assertNotRegex(workflow, r"(?m)^  (push|pull_request):")
        self.assertNotIn("src/MAAUnified", workflow)
        self.assertIn(
            "github.repository == 'Poplar477a/MaaAssistantArknights'", workflow
        )
        self.assertIn("github.ref == 'refs/heads/codex/verify-19496'", workflow)
        self.assertIn("default: false", workflow)

    def test_pipeline_retains_openvino_without_retired_avalonia(self):
        root = Path(__file__).resolve().parents[2]
        workflow = (root / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("src/MAAUnified", workflow)
        self.assertNotIn("MAARuntime-", workflow)
        self.assertNotIn("maaunified-startup-tests.patch", workflow)
        self.assertIn("  openvino-extension:", workflow)
        self.assertIn(
            "needs: [meta, windows, ubuntu, android, macOS-Core, macOS-GUI, openvino-extension]",
            workflow,
        )

    def test_gpu_logging_routes_openvino_before_selecting_a_gpu(self):
        root = Path(__file__).resolve().parents[2]
        source = (root / "src/MaaWpfGui/Main/AsstProxy.cs").read_text()
        method = source.split("public void LogGpuStatus()", 1)[1].split(
            "private void LogGpuStatus(", 1
        )[0]
        self.assertLess(
            method.index("PerformanceUserControlModel.IsOpenVino(backend)"),
            method.index("GpuOption.GetCurrent()"),
        )
        self.assertIn("LogNpuStatus();", method)
        self.assertIn("LogGpuStatus(option);", method)

    def test_initialization_reuses_the_selected_gpu_and_backend(self):
        root = Path(__file__).resolve().parents[2]
        source = (root / "src/MaaWpfGui/Main/AsstProxy.cs").read_text()
        method = source.split(
            "if (selector is null && GpuOption.GetCurrent() is GpuOption.EnableOption x)",
            1,
        )[1].split("if (selector is not null", 1)[0]
        self.assertIn("LogGpuStatus(x);", method)
        self.assertIn("selector = backend switch", method)
        self.assertNotIn("var selector", method)
        self.assertNotIn("var backend", method)

    def test_selected_artifacts_must_belong_to_exact_source_commit(self):
        artifacts = [
            {
                "name": name,
                "expired": False,
                "digest": "sha256:" + "b" * 64,
                "workflow_run": {"id": 123, "head_sha": "a" * 40},
            }
            for name in preview.PACKAGE_ARTIFACTS
        ]
        self.assertEqual(
            len(preview.PACKAGE_ARTIFACTS),
            len(preview.select_artifacts(artifacts, self.run)),
        )
        artifacts[0]["workflow_run"]["head_sha"] = "c" * 40
        with self.assertRaises(ValueError):
            preview.select_artifacts(artifacts, self.run)

    def test_expired_missing_or_duplicate_artifacts_are_rejected(self):
        artifacts = [
            {
                "name": name,
                "expired": False,
                "digest": "sha256:" + "b" * 64,
                "workflow_run": {"id": 123, "head_sha": "a" * 40},
            }
            for name in preview.PACKAGE_ARTIFACTS
        ]
        for change in ("expired", "missing", "duplicate"):
            with self.subTest(change=change):
                value = copy.deepcopy(artifacts)
                if change == "expired":
                    value[0]["expired"] = True
                elif change == "missing":
                    value.pop()
                else:
                    value.append(value[0])
                with self.assertRaises(ValueError):
                    preview.select_artifacts(value, self.run)

    def test_only_matching_empty_prerelease_draft_can_be_published(self):
        release = {
            "draft": True,
            "prerelease": True,
            "tag_name": "test-openvino-preview",
            "target_commitish": "a" * 40,
            "assets": [],
        }
        preview.validate_draft(release, self.run, "test-openvino-preview")
        for field, value in (
            ("draft", False),
            ("prerelease", False),
            ("target_commitish", "b" * 40),
            ("tag_name", "other"),
            ("assets", [{"name": "existing.zip"}]),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                preview.validate_draft(
                    dict(release, **{field: value}), self.run, "test-openvino-preview"
                )

    def test_artifact_and_release_downloads_use_their_required_media_types(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                expected = (
                    "application/vnd.github+json"
                    if self.path.startswith("/actions/")
                    else "application/octet-stream"
                )
                if self.headers.get("Accept") != expected:
                    self.send_error(415)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"verified-original-archive")

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        github = preview.GitHub.__new__(preview.GitHub)
        github.base = f"http://127.0.0.1:{server.server_port}"
        github.headers = {"Accept": "application/vnd.github+json"}
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for index, path in enumerate(
                    ("/actions/artifacts/1/zip", "/releases/assets/1")
                ):
                    output = Path(tmp) / f"{index}.zip"
                    github.download(path, output)
                    self.assertEqual(b"verified-original-archive", output.read_bytes())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_hash_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "artifact.zip"
            path.write_bytes(b"original-ci-bytes")
            digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
            preview.validate_digest(path, digest)
            path.write_bytes(b"modified")
            with self.assertRaises(ValueError):
                preview.validate_digest(path, digest)

    def test_extract_keeps_original_package_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "artifact.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("MAA-test-win-x64.zip", b"original-package-bytes")
            output = root / "assets"
            output.mkdir()
            paths = preview.extract_packages(archive, output)
            self.assertEqual(b"original-package-bytes", paths[0].read_bytes())

    def test_archive_traversal_and_symlink_are_rejected(self):
        for name, symlink in (
            ("../outside.zip", False),
            ("C:/outside.zip", False),
            ("package.zip", True),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                archive = root / "artifact.zip"
                with zipfile.ZipFile(archive, "w") as z:
                    info = zipfile.ZipInfo(name)
                    if symlink:
                        info.create_system = 3
                        info.external_attr = 0o120777 << 16
                    z.writestr(info, b"not-published")
                output = root / "assets"
                output.mkdir()
                with self.assertRaises(ValueError):
                    preview.extract_packages(archive, output)
                self.assertFalse((root / "outside.zip").exists())

    def test_openvino_package_accepts_parent_directory_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "MAA-OpenVINO-test-win-x64.zip"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("extensions/", "")
                z.writestr("extensions/openvino/MaaOpenVino.dll", b"backend")
                z.writestr(
                    "extensions/openvino/manifest.json",
                    json.dumps(
                        {
                            "backend_id": "openvino",
                            "backend_abi_version": 1,
                            "library": "MaaOpenVino.dll",
                        }
                    ),
                )
            self.assertEqual(1, preview.inspect_package(path)["backend_abi"])

    def test_openvino_package_rejects_unrelated_runtime_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "MAA-OpenVINO-test-win-x64.zip"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("unexpected.dll", b"outside-extension")
            with self.assertRaises(ValueError):
                preview.inspect_package(path)

    def test_windows_package_requires_core_and_separate_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "MAA-test-win-x64.zip"
            with zipfile.ZipFile(path, "w") as z:
                for name in ("MAA.exe", "MaaCore.dll", "MaaUtils.dll"):
                    z.writestr(name, b"runtime")
            self.assertEqual(3, preview.inspect_package(path)["entries"])
            with zipfile.ZipFile(path, "a") as z:
                z.writestr("extensions/openvino/MaaOpenVino.dll", b"optional")
            with self.assertRaises(ValueError):
                preview.inspect_package(path)

    def test_duplicate_package_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "artifact.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("package.zip", b"new")
            output = root / "assets"
            output.mkdir()
            (output / "package.zip").write_bytes(b"existing")
            with self.assertRaises(ValueError):
                preview.extract_packages(archive, output)
            self.assertEqual(b"existing", (output / "package.zip").read_bytes())


if __name__ == "__main__":
    unittest.main()
