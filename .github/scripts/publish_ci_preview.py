import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

REPOSITORY = "Poplar477a/MaaAssistantArknights"
PACKAGE_ARTIFACTS = (
    "MAA-win-x64",
    "MAA-win-arm64",
    "MAA-linux-x86_64",
    "MAA-linux-aarch64",
    "MAAComponent-android-arm64",
    "MAAComponent-android-x64",
    "MAA-OpenVINO-win-x64",
    "MAA-OpenVINO-linux-x64",
    "MAAUnified-win-x64",
    "MAAUnified-linux-x64",
    "MAAUnified-macos-x64",
)


def validate_ci(run, jobs):
    if (
        run["name"] != "Release Pipeline"
        or run["status"] != "completed"
        or run["conclusion"] != "success"
        or run["head_branch"] != "codex/verify-19496"
        or not re.fullmatch(r"[a-f0-9]{40}", run["head_sha"])
        or not jobs
    ):
        raise ValueError("Source run is not a successful personal verification build")
    for job in jobs:
        if job["status"] != "completed" or not (
            job["conclusion"] == "success"
            or (job["name"] == "Publish Release" and job["conclusion"] == "skipped")
        ):
            raise ValueError("Source run has incomplete, failed or skipped build jobs")


def select_artifacts(artifacts, run):
    selected = []
    for name in PACKAGE_ARTIFACTS:
        matches = [a for a in artifacts if a["name"] == name]
        if len(matches) != 1:
            raise ValueError(f"Missing or duplicate CI artifact: {name}")
        artifact = matches[0]
        origin = artifact.get("workflow_run", {})
        if (
            artifact["expired"]
            or origin.get("id") != run["id"]
            or origin.get("head_sha") != run["head_sha"]
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", artifact.get("digest", ""))
        ):
            raise ValueError(f"Invalid CI artifact provenance: {name}")
        selected.append(artifact)
    return selected


def validate_draft(release, run, tag):
    if (
        not release["draft"]
        or not release["prerelease"]
        or release["tag_name"] != tag
        or release["target_commitish"] != run["head_sha"]
        or release["assets"]
    ):
        raise ValueError("Expected an empty prerelease draft at the source CI commit")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_digest(path, expected):
    if "sha256:" + sha256(path) != expected:
        raise ValueError(f"Digest mismatch: {path.name}")


def safe_path(name):
    path = PurePosixPath(name.replace("\\", "/"))
    if (
        path.is_absolute()
        or ".." in path.parts
        or any(":" in part for part in path.parts)
    ):
        raise ValueError("Unsafe archive path")
    return path


def extract_packages(archive, directory):
    paths = []
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            path = safe_path(info.filename)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("Artifact contains a symlink")
            if info.is_dir():
                continue
            if not path.name.lower().endswith(
                (".zip", ".tar.gz", ".tgz", ".appimage", ".dmg")
            ):
                continue
            if info.file_size <= 0 or info.file_size >= 2 * 1024**3:
                raise ValueError("Invalid release package size")
            target = directory / path.name
            if target.exists():
                raise ValueError("Duplicate release package name")
            with z.open(info) as source, target.open("xb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
            paths.append(target)
    if not paths:
        raise ValueError("Artifact has no distributable package")
    return paths


def inspect_package(path):
    names = []
    manifest = None
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            if z.testzip() is not None:
                raise ValueError("Package ZIP CRC mismatch")
            names = [str(safe_path(name)) for name in z.namelist()]
            manifest_name = "extensions/openvino/manifest.json"
            if manifest_name in names:
                manifest = json.loads(z.read(manifest_name))
    elif path.name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(path, "r|gz") as archive:
            for member in archive:
                name = str(safe_path(member.name))
                names.append(name)
                if name == "extensions/openvino/manifest.json":
                    manifest = json.load(archive.extractfile(member))
    elif path.suffix.lower() == ".appimage":
        with path.open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                raise ValueError("AppImage is not an ELF binary")
        return {"entries": 1}
    if not names:
        raise ValueError("Empty release package")
    if path.name.startswith("MAA-OpenVINO-"):
        if any(
            name not in (".", "extensions", "extensions/openvino")
            and not name.startswith("extensions/openvino/")
            for name in names
        ):
            raise ValueError(
                "OpenVINO package contains files outside its extension directory"
            )
        if (
            not manifest
            or manifest.get("backend_abi_version") != 1
            or manifest.get("backend_id") != "openvino"
        ):
            raise ValueError("Invalid OpenVINO backend manifest")
        if "extensions/openvino/" + manifest["library"] not in names:
            raise ValueError("OpenVINO backend library is missing")
    if (
        path.name.startswith("MAA-")
        and "-win-" in path.name
        and not path.name.startswith("MAA-OpenVINO-")
    ):
        if not {"MAA.exe", "MaaCore.dll", "MaaUtils.dll"}.issubset(names):
            raise ValueError("Windows package is missing its GUI or core")
        if any(name.startswith("extensions/openvino/") for name in names):
            raise ValueError(
                "Main package unexpectedly bundles the optional OpenVINO extension"
            )
    return {
        "entries": len(names),
        "backend_abi": manifest.get("backend_abi_version") if manifest else None,
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self):
        self.base = "https://api.github.com/repos/" + REPOSITORY
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "User-Agent": "MAA-personal-preview",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def api(self, path, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base + path, data=data, headers=self.headers, method=method
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    def download(self, path, destination):
        headers = dict(self.headers)
        if path.startswith("/releases/assets/"):
            headers["Accept"] = "application/octet-stream"
        request = urllib.request.Request(self.base + path, headers=headers)
        try:
            response = urllib.request.build_opener(NoRedirect).open(request, timeout=60)
        except urllib.error.HTTPError as error:
            if error.code != 302:
                raise
            target = error.headers["Location"]
            if urllib.parse.urlparse(target).scheme != "https":
                raise ValueError("Unexpected download URL scheme")
            response = urllib.request.urlopen(target, timeout=120)
        with response, destination.open("xb") as stream:
            shutil.copyfileobj(response, stream, length=1024 * 1024)

    def upload(self, release, path):
        target = release["upload_url"].split("{", 1)[0]
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme != "https" or parsed.netloc != "uploads.github.com":
            raise ValueError("Unexpected release upload host")
        headers = dict(
            self.headers,
            **{
                "Content-Type": "application/octet-stream",
                "Content-Length": str(path.stat().st_size),
            },
        )
        connection = http.client.HTTPSConnection(parsed.netloc, timeout=300)
        try:
            with path.open("rb") as stream:
                connection.request(
                    "POST",
                    parsed.path + "?name=" + urllib.parse.quote(path.name),
                    body=stream,
                    headers=headers,
                )
            response = connection.getresponse()
            raw = response.read()
            if response.status != 201:
                raise RuntimeError(
                    f"Asset upload failed: HTTP {response.status}: {raw[:300]!r}"
                )
            asset = json.loads(raw)
        finally:
            connection.close()
        if asset["state"] != "uploaded" or asset["size"] != path.stat().st_size:
            raise ValueError("Uploaded asset size or state mismatch")
        validate_digest(path, asset["digest"])
        return asset


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--release-id", type=int, required=True)
    parser.add_argument("--directory", type=Path, default=Path("preview-output"))
    args = parser.parse_args()
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise ValueError("Previews are restricted to the personal repository")
    if not re.fullmatch(r"test-openvino-[A-Za-z0-9._-]{1,60}", args.tag):
        raise ValueError("Expected a personal test-openvino tag")
    github = GitHub()
    run = github.api(f"/actions/runs/{args.run_id}")
    jobs = github.api(f"/actions/runs/{args.run_id}/jobs?per_page=100")["jobs"]
    validate_ci(run, jobs)
    tag = github.api("/git/ref/tags/" + urllib.parse.quote(args.tag, safe=""))
    if tag["object"]["type"] != "commit" or tag["object"]["sha"] != run["head_sha"]:
        raise ValueError("Existing preview tag does not match the source CI commit")
    release = github.api(f"/releases/{args.release_id}")
    validate_draft(release, run, args.tag)
    artifacts = select_artifacts(
        github.api(f"/actions/runs/{args.run_id}/artifacts?per_page=100")["artifacts"],
        run,
    )
    root = args.directory
    root.mkdir(parents=True, exist_ok=False)
    packages = root / "assets"
    packages.mkdir()
    records = []
    for artifact in artifacts:
        archive = root / (str(artifact["id"]) + ".zip")
        github.download(f"/actions/artifacts/{artifact['id']}/zip", archive)
        validate_digest(archive, artifact["digest"])
        for path in extract_packages(archive, packages):
            checked = inspect_package(path)
            records.append(
                {
                    "name": path.name,
                    "size": path.stat().st_size,
                    "sha256": sha256(path),
                    "artifact_id": artifact["id"],
                    "artifact_digest": artifact["digest"],
                    **checked,
                }
            )
            print("PACKAGE_VERIFIED", path.name, path.stat().st_size, flush=True)
        archive.unlink()
    provenance = {
        "repository": REPOSITORY,
        "source_run": run["id"],
        "source_commit": run["head_sha"],
        "source_branch": run["head_branch"],
        "source_url": run["html_url"],
        "packages": records,
    }
    (packages / "PREVIEW-PROVENANCE.json").write_text(
        json.dumps(provenance, indent=2), encoding="utf8"
    )
    (packages / "SHA256SUMS.txt").write_text(
        "".join(
            f"{sha256(path)}  {path.name}\n"
            for path in sorted(packages.iterdir())
            if path.is_file()
        ),
        encoding="utf8",
    )
    body = (
        "个人仓库验证用 Pre-release，非 MAA 官方发行版。\n\n"
        f"- 源码提交：`{run['head_sha']}`\n"
        f"- 官方 CI 原始构建：[Release Pipeline]({run['html_url']})，15 项通过，发布任务跳过。\n"
        "- 所有安装包原样取自上述 CI 产物，没有重新编译、重打包或改写版本号。\n"
        "- 包含 Windows / Linux 主包、Android Core、Windows / Linux OpenVINO 扩展和三平台 Avalonia 包。\n"
        "- OpenVINO 扩展单独解压到对应主包根目录；不会自动启用或切换设备。\n"
        "- Linux Avalonia 全量测试 1224 项通过；仍有 Tmds.DBus.Protocol 0.20.0 的 NU1903 已知依赖漏洞警告。\n"
        "- 本次只验证包完整性、目录布局与发布资产哈希；不代表这些包完成实机游戏验收。\n"
        "- SHA256SUMS.txt 与 PREVIEW-PROVENANCE.json 提供下载校验及原始 CI 来源。\n"
        "- 不发布 macOS WPF DMG：该分支构建没有生成可分发 DMG，macOS 提供 Avalonia 包。\n"
    )
    release = github.api(f"/releases/{release['id']}", "PATCH", {"body": body})
    uploaded = [github.upload(release, path) for path in sorted(packages.iterdir())]
    expected = {asset["name"]: asset["digest"] for asset in uploaded}
    draft = github.api(f"/releases/{release['id']}")
    if (
        not draft["draft"]
        or not draft["prerelease"]
        or {asset["name"]: asset["digest"] for asset in draft["assets"]} != expected
    ):
        raise ValueError("Draft release asset verification failed")
    sample = next(
        asset
        for asset in uploaded
        if asset["name"].startswith("MAA-OpenVINO-")
        and asset["name"].endswith("-win-x64.zip")
    )
    downloaded = root / "release-roundtrip.zip"
    github.download(f"/releases/assets/{sample['id']}", downloaded)
    validate_digest(downloaded, sample["digest"])
    github.api(
        f"/releases/{release['id']}",
        "PATCH",
        {"draft": False, "prerelease": True, "make_latest": "false"},
    )
    final = github.api(f"/releases/{release['id']}")
    if (
        final["draft"]
        or not final["prerelease"]
        or {asset["name"]: asset["digest"] for asset in final["assets"]} != expected
    ):
        raise ValueError("Published release verification failed")
    (root / "release-result.json").write_text(
        json.dumps(final, indent=2), encoding="utf8"
    )
    print(
        "PRE_RELEASE_VERIFIED", final["html_url"], "ASSETS", len(uploaded), flush=True
    )


if __name__ == "__main__":
    main()
