# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
"""Discover immutable runtime recipes from the project's public GitHub releases."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import unquote, urlsplit

import requests
from packaging.tags import platform_tags
from packaging.utils import InvalidWheelFilename, parse_wheel_filename
from packaging.version import Version

from . import db

REPOSITORY = "1CatAI/1CatRT"
ALLOWED_REPOSITORIES = ("1CatAI/1CatRT", "1CatAI/1Cat-vLLM")
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
API_URL = f"https://api.github.com/repos/{REPOSITORY}/releases"
DEFAULT_RELEASE_PROXY = "https://ghfast.top"
DEFAULT_MIRROR_CATALOG_URL = "http://155.103.158.49:8089/onecat/runtimes/index.json"
FALLBACK_MIRROR_CATALOG_URLS = (
    "http://156.226.174.161:8089/onecat/runtimes/index.json",
)
MIRROR_CATALOG_FORMAT = "onecat-runtimes-v1"
CACHE_SECONDS = 900
RETRY_SECONDS = 60
_refresh_lock = threading.Lock()


def asset_url(url: str, name: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "github.com"
        and not parsed.query
        and not parsed.fragment
        and "/" not in name
        and "\\" not in name
        and any(parsed.path.startswith(f"/{repo}/releases/download/") for repo in ALLOWED_REPOSITORIES)
        and unquote(parsed.path.rsplit("/", 1)[-1]) == name
    )


def mirror_asset_url(url: str, name: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme in {"https", "http"}
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
        and "/" not in name
        and "\\" not in name
        and not any(char.isspace() for char in url)
        and unquote(parsed.path.rsplit("/", 1)[-1]) == name
    )


def mirror_catalog_url() -> str:
    raw = os.environ.get("ONECAT_RUNTIME_CATALOG_URL", DEFAULT_MIRROR_CATALOG_URL).strip()
    if not raw:
        return ""
    from .update_protocol import validate_url

    return validate_url(raw)


def candidate_mirror_catalog_urls() -> list[str]:
    primary = mirror_catalog_url()
    if not primary:
        return []
    if "ONECAT_RUNTIME_CATALOG_URL" in os.environ:
        return [primary]
    return [primary, *[u for u in FALLBACK_MIRROR_CATALOG_URLS if u != primary]]


def wheel_download_url(url: str) -> str:
    # Keep the official URL and SHA256 in the recipe. Only the transfer uses the proxy.
    proxy = os.environ.get("ONECAT_RUNTIME_RELEASE_PROXY", DEFAULT_RELEASE_PROXY).strip().rstrip("/")
    if not proxy:
        return url
    parsed = urlsplit(proxy)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or "?" in proxy
        or "#" in proxy
        or any(char.isspace() for char in proxy)
    ):
        raise ValueError(
            "ONECAT_RUNTIME_RELEASE_PROXY must be an HTTPS URL without credentials, query, or fragment"
        )
    return f"{proxy}/{url}"


def wheel_download_urls(asset: dict) -> list[str]:
    """Return ordered download URLs for an asset: domestic mirrors -> proxy -> direct."""
    urls: list[str] = []
    mirror = str(asset.get("mirror_url") or "").strip()
    if mirror and mirror_asset_url(mirror, asset["name"]):
        urls.append(mirror)
    for extra in asset.get("mirror_urls") or []:
        extra_url = str(extra or "").strip()
        if extra_url and extra_url not in urls and mirror_asset_url(extra_url, asset["name"]):
            urls.append(extra_url)
    primary = wheel_download_url(asset["url"])
    if primary not in urls:
        urls.append(primary)
    if asset["url"] not in urls:
        urls.append(asset["url"])
    return urls


def wheel_info(name: str) -> dict | None:
    try:
        package, version, _, tags = parse_wheel_filename(name)
    except (InvalidWheelFilename, ValueError):
        return None
    candidates = set()
    for tag in tags:
        match = re.fullmatch(r"cp(3)(\d+)", tag.interpreter)
        if match and (tag.abi == tag.interpreter or tag.abi == "abi3"):
            minor = int(match[2])
            if tag.abi == "abi3" and minor <= 12:
                minor = 12
            if 10 <= minor <= 14:
                candidates.add(f"3.{minor}")
    python = "3.12" if "3.12" in candidates else next(iter(sorted(candidates)), None)
    return {
        "package": str(package),
        "package_version": str(version),
        "python": python,
        "platforms": sorted({tag.platform for tag in tags}),
    }


def native_v2_archive_info(name: str) -> dict | None:
    """Parse a native 1CatRT V2 release tarball such as:
    - `1catrt-2.0.0-linux-x86_64-sm70.tar.gz` (bundled CUDA 12 runtime)
    - `1catrt-2.0.0-linux-x86_64-sm70-thin.tar.gz` (requires host CUDA 12)
    - `onecat-v2-2.0.0-linux-x86_64-sm70.tar.gz`
    - `onecat-v2-2.3.0-cu128-linux-x86_64.tar.gz`
    """
    if not name.endswith(".tar.gz"):
        return None
    if name.startswith("1catrt-"):
        package = "1catrt"
        stem = name[len("1catrt-") : -len(".tar.gz")]
    elif name.startswith("onecat-v2-"):
        package = "onecat-v2"
        stem = name[len("onecat-v2-") : -len(".tar.gz")]
    else:
        return None
    if not stem:
        return None
    is_thin = bool(re.search(r"[-_]thin(?:[-_]|$)", stem, re.IGNORECASE))
    # Strip trailing variant/arch qualifiers from package_release.sh (-thin, -bundled, -sm70, etc.)
    stem = re.sub(r"(?:[-_](?:thin|bundled|portable|sm\d+))+$", "", stem, flags=re.IGNORECASE)
    plat = "linux_x86_64"
    plat_match = re.search(
        r"[-_]((?:linux|manylinux[0-9_]*|darwin|win)[_-](?:x86_64|aarch64|arm64|amd64))$",
        stem,
        re.IGNORECASE,
    )
    if plat_match:
        plat = plat_match.group(1).lower().replace("-", "_")
        stem = stem[: plat_match.start()]
    ver_match = re.match(r"^(\d+\.\d+(?:\.\d+)?(?:(?:a|b|rc|post|dev)\d+)?)", stem)
    if not ver_match:
        return None
    pkg_version = ver_match.group(1)
    cuda = None
    cuda_match = re.search(r"(?:^|[.+-])cu(\d{2})(\d)(?:\b|$)", stem, re.IGNORECASE)
    if cuda_match:
        cuda = f"{int(cuda_match.group(1))}.{cuda_match.group(2)}"
    return {
        "package": package,
        "package_version": pkg_version,
        "runtime_kind": "native_v2",
        "variant": "thin" if is_thin else "bundle",
        "python": None,
        "cuda": cuda or "12.8",
        "platforms": [plat],
    }


def _sha(asset: dict) -> str | None:
    digest = asset.get("digest") or ""
    return digest[7:].lower() if re.fullmatch(r"sha256:[a-fA-F0-9]{64}", digest) else None


def _checksums(release: dict) -> dict:
    sums = {}
    installable = [
        a
        for a in release.get("assets", [])
        if a.get("name", "").endswith(".whl") or native_v2_archive_info(a.get("name", ""))
    ]
    if all(_sha(a) for a in installable):
        return sums
    for asset in release.get("assets", []):
        name = asset.get("name", "")
        if name.lower() not in {
            "sha256sums",
            "sha256sums.txt",
            "checksums.txt",
        } and not name.endswith((".whl.sha256", ".tar.gz.sha256")):
            continue
        if asset.get("size", 0) > 256 * 1024 or not asset_url(
            asset.get("browser_download_url", ""), name
        ):
            continue
        checksum_urls = []
        proxied = wheel_download_url(asset["browser_download_url"])
        if proxied:
            checksum_urls.append(proxied)
        if asset["browser_download_url"] not in checksum_urls:
            checksum_urls.append(asset["browser_download_url"])
        payload = bytearray()
        last_err: Exception | None = None
        for checksum_url in checksum_urls:
            try:
                payload.clear()
                with requests.get(checksum_url, timeout=(5, 15), stream=True) as response:
                    response.raise_for_status()
                    for chunk in response.iter_content(8192):
                        payload.extend(chunk)
                        if len(payload) > 256 * 1024:
                            raise ValueError("Release checksum file exceeds 256 KiB")
                last_err = None
                break
            except requests.RequestException as exc:
                last_err = exc
        if last_err is not None:
            raise last_err
        for line in payload.decode("utf-8").splitlines():
            match = re.fullmatch(r"([a-fA-F0-9]{64})[ \t]+\*?(.+)", line.strip())
            if match:
                filename, digest = match[2].removeprefix("./"), match[1].lower()
            elif name.endswith((".whl.sha256", ".tar.gz.sha256")) and re.fullmatch(
                r"[a-fA-F0-9]{64}", line.strip()
            ):
                filename, digest = name[:-7], line.strip().lower()
            else:
                continue
            if filename in sums and sums[filename] != digest:
                raise ValueError("Release contains conflicting checksums")
            sums[filename] = digest
    return sums


def parse_release(release: dict, sums: dict | None = None) -> list[dict]:
    if release.get("draft"):
        return []
    sums = sums or {}
    assets = []
    native_assets = []
    for asset in release.get("assets", []):
        name = asset.get("name", "")
        info = wheel_info(name)
        if info:
            assets.append(
                {
                    **info,
                    "asset_id": asset["id"],
                    "name": name,
                    "url": asset["browser_download_url"],
                    "bytes": asset.get("size", 0),
                    "sha256": _sha(asset) or sums.get(name),
                }
            )
            continue
        native_info = native_v2_archive_info(name)
        if native_info:
            native_assets.append(
                {
                    **native_info,
                    "asset_id": asset["id"],
                    "name": name,
                    "url": asset["browser_download_url"],
                    "bytes": asset.get("size", 0),
                    "sha256": _sha(asset) or sums.get(name),
                }
            )
    notes = release.get("body") or ""
    title = release.get("name") or release["tag_name"]
    cuda_targets = set(re.findall(r"\bCUDA\s*[:：]?\s*`?(\d+\.\d+)\b", notes, re.IGNORECASE))
    torch_targets = set(
        re.findall(r"\b(?:PyTorch|Torch)\s*[:：]?\s*`?(\d+\.\d+(?:\.\d+)?)", notes, re.IGNORECASE)
    )
    experimental = bool(
        release.get("prerelease")
        or re.search(r"\b(beta|alpha|experimental|rc\d*)\b", title, re.IGNORECASE)
    )
    result = []
    for main in assets:
        if main["package"] not in {"vllm", "1cat-vllm"}:
            continue
        bundled = [
            a
            for a in assets
            if a["package"] == "flash-attn-v100"
            and a["python"] == main["python"]
            and set(a["platforms"]) & set(main["platforms"])
        ]
        problems = []
        if len(bundled) > 1:
            problems.append("配套 FlashAttention wheel 不唯一 / Multiple companion wheels")
        selected = [main, *bundled]
        if any(
            a["sha256"] and sums.get(a["name"]) and a["sha256"] != sums[a["name"]] for a in selected
        ):
            problems.append("官方 SHA256 校验信息冲突 / Conflicting official SHA256 checksums")
        if any(not a["sha256"] for a in selected):
            problems.append("缺少官方 SHA256 校验信息 / Official SHA256 is missing")
        if any(not asset_url(a["url"], a["name"]) for a in selected):
            problems.append("发行附件地址无效 / Invalid release asset URL")
        if not main["python"]:
            problems.append("Python wheel 标签暂不支持 / Unsupported Python wheel tags")
        cuda = next(iter(cuda_targets)) if len(cuda_targets) == 1 else None
        if not cuda:
            embedded = re.search(r"[.+]cu(\d{2})(\d)\b", main["package_version"])
            if embedded and not cuda_targets:
                cuda = f"{int(embedded[1])}.{embedded[2]}"
        if not cuda:
            problems.append("发布说明未明确单一 CUDA 构建目标 / No unambiguous CUDA build target")
        if not re.search(r"\bV100\b|\bSM[_ -]?70\b", notes + " " + title, re.IGNORECASE):
            problems.append("发布说明未声明 V100/SM70 支持 / V100/SM70 support is not declared")
        if any(a["package"] == "flash-attn-v100" for a in assets) and not bundled:
            problems.append(
                "缺少匹配此 Python/平台的配套 wheel / Matching companion wheel is missing"
            )
        identity = hashlib.sha256(
            json.dumps(
                [(a["asset_id"], a["sha256"]) for a in selected], separators=(",", ":")
            ).encode()
        ).hexdigest()[:12]
        result.append(
            {
                "id": f"github-{main['asset_id']}-{identity}",
                "version": release["tag_name"].removeprefix("v"),
                "tag": release["tag_name"],
                "title": title,
                "release_id": release["id"],
                "evidence": f"{RELEASES_URL}/tag/{release['tag_name']}",
                "published_at": release.get("published_at"),
                "prerelease": experimental,
                "python": main["python"],
                "platform": main["platforms"][0],
                "platforms": main["platforms"],
                "cuda": cuda,
                "torch": next(iter(torch_targets)) if len(torch_targets) == 1 else None,
                "compute_capabilities": [[7, 0]],
                "assets": selected,
                "url": main["url"],
                "sha256": main["sha256"],
                "bytes": sum(a["bytes"] for a in selected),
                "problems": problems,
                "source": "github",
            }
        )
    for native in native_assets:
        problems = []
        if native["sha256"] and sums.get(native["name"]) and native["sha256"] != sums[native["name"]]:
            problems.append("官方 SHA256 校验信息冲突 / Conflicting official SHA256 checksums")
        if not native["sha256"]:
            problems.append("缺少官方 SHA256 校验信息 / Official SHA256 is missing")
        if not asset_url(native["url"], native["name"]):
            problems.append("发行附件地址无效 / Invalid release asset URL")
        cuda = native.get("cuda") or (next(iter(cuda_targets)) if len(cuda_targets) == 1 else None)
        if not cuda and len(cuda_targets) > 1:
            problems.append("发布说明未明确单一 CUDA 构建目标 / No unambiguous CUDA build target")
        if not re.search(r"\bV100\b|\bSM[_ -]?70\b", notes + " " + title, re.IGNORECASE):
            problems.append("发布说明未声明 V100/SM70 支持 / V100/SM70 support is not declared")
        identity = hashlib.sha256(
            json.dumps(
                [(native["asset_id"], native["sha256"])], separators=(",", ":")
            ).encode()
        ).hexdigest()[:12]
        variant = native.get("variant") or "bundle"
        display_title = title
        if variant == "thin" and "thin" not in display_title.lower():
            display_title = f"{title} (Thin)"
        result.append(
            {
                "id": f"github-{native['asset_id']}-{identity}",
                "version": release["tag_name"].removeprefix("v"),
                "tag": release["tag_name"],
                "title": display_title,
                "release_id": release["id"],
                "evidence": f"{RELEASES_URL}/tag/{release['tag_name']}",
                "published_at": release.get("published_at"),
                "prerelease": experimental,
                "runtime_kind": "native_v2",
                "variant": variant,
                "min_glibc": "2.34",
                "python": None,
                "platform": native["platforms"][0],
                "platforms": native["platforms"],
                "cuda": cuda,
                "torch": None,
                "compute_capabilities": [[7, 0]],
                "assets": [native],
                "url": native["url"],
                "sha256": native["sha256"],
                "bytes": native["bytes"],
                "problems": problems,
                "source": "github",
            }
        )
    return result


def github_page(page: int) -> list[dict]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "1Cat-Studio"}
    if token := os.environ.get("ONECAT_GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    response = requests.get(
        API_URL,
        params={"per_page": 100, "page": page},
        headers=headers,
        timeout=(5, 15),
    )
    # Reuse the server user's existing GitHub login only for this fixed public API.
    # Never expose credentials to the browser, release assets, or subprocess arguments.
    if response.status_code in {403, 429} and (gh := shutil.which("gh")):
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_PAGER": "cat"}
        env.pop("GH_DEBUG", None)
        try:
            result = subprocess.run(
                [
                    gh,
                    "api",
                    "--hostname",
                    "github.com",
                    "--method",
                    "GET",
                    f"repos/{REPOSITORY}/releases?per_page=100&page={page}",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
                env=env,
            )
            if result.returncode == 0:
                entries = json.loads(result.stdout)
                if isinstance(entries, list):
                    return entries
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
    response.raise_for_status()
    entries = response.json()
    if not isinstance(entries, list):
        raise TypeError("GitHub did not return a release list")
    return entries


def verify_mirror_catalog(payload: dict, keys: dict | None = None) -> list[dict]:
    """Validate a domestic runtime catalog (signed with Studio's Ed25519 key)."""
    import base64

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from . import update_protocol as protocol

    if payload.get("format") != MIRROR_CATALOG_FORMAT:
        raise ValueError("Unsupported domestic runtime catalog format")
    trusted = keys if keys is not None else json.loads(protocol.KEYS.read_text())
    try:
        public = base64.b64decode(trusted[payload["key_id"]], validate=True)
        signature = base64.b64decode(payload["signature"], validate=True)
        Ed25519PublicKey.from_public_bytes(public).verify(signature, protocol.canonical(payload))
    except (KeyError, TypeError, ValueError, InvalidSignature) as error:
        raise ValueError("Domestic runtime catalog signature verification failed") from error
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("Domestic runtime catalog has no release entries")
    validated = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        row = copy.deepcopy(raw)
        assets = row.get("assets")
        if not isinstance(assets, list) or not assets:
            continue
        clean_assets = []
        valid = True
        for asset in assets:
            if not isinstance(asset, dict):
                valid = False
                break
            info = wheel_info(str(asset.get("name") or "")) or native_v2_archive_info(
                str(asset.get("name") or "")
            )
            sha = str(asset.get("sha256") or "").lower()
            if (
                not info
                or not re.fullmatch(r"[a-f0-9]{64}", sha)
                or not asset_url(str(asset.get("url") or ""), str(asset["name"]))
            ):
                valid = False
                break
            entry = {**info, **asset, "sha256": sha}
            if entry.get("mirror_url") and not mirror_asset_url(
                str(entry["mirror_url"]), entry["name"]
            ):
                entry.pop("mirror_url", None)
            if isinstance(entry.get("mirror_urls"), list):
                entry["mirror_urls"] = [
                    str(u)
                    for u in entry["mirror_urls"]
                    if isinstance(u, str) and mirror_asset_url(u, entry["name"])
                ]
            clean_assets.append(entry)
        if not valid or not clean_assets:
            continue
        main = clean_assets[0]
        if main.get("runtime_kind") == "native_v2":
            row.setdefault("runtime_kind", "native_v2")
            row.setdefault("variant", main.get("variant") or "bundle")
            row.setdefault("min_glibc", "2.34")
        row.setdefault("tag", "v" + str(row["version"]))
        row.setdefault(
            "title",
            ("1CatRT " if row.get("runtime_kind") == "native_v2" else "1Cat-vLLM ")
            + str(row["version"]),
        )
        row.setdefault("evidence", f"{RELEASES_URL}/tag/{row['tag']}")
        row.setdefault("prerelease", False)
        row["python"] = row.get("python") or main["python"]
        row["platforms"] = row.get("platforms") or main["platforms"]
        row["platform"] = row.get("platform") or row["platforms"][0]
        row.setdefault("compute_capabilities", [[7, 0]])
        row["assets"] = clean_assets
        row["url"] = main["url"]
        row["sha256"] = main["sha256"]
        row["bytes"] = sum(int(a.get("bytes") or 0) for a in clean_assets)
        row.setdefault("problems", [])
        row["source"] = "mirror"
        validated.append(row)
    if not validated:
        raise ValueError("Domestic runtime catalog contains no valid releases")
    return validated


def fetch_mirror_releases() -> list[dict]:
    urls = candidate_mirror_catalog_urls()
    if not urls:
        raise ValueError("Domestic runtime catalog is disabled")
    last_error: Exception | None = None
    for url in urls:
        try:
            response = requests.get(
                url,
                headers={"User-Agent": "1Cat-Studio", "Cache-Control": "no-cache"},
                timeout=(3, 8),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError("Domestic runtime catalog is not a JSON object")
            return verify_mirror_catalog(payload)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            last_error = exc
            continue
    raise last_error or ValueError("Domestic runtime catalog is unavailable")


def fetch_github_releases() -> list[dict]:
    rows = []
    for page in range(1, 11):
        entries = github_page(page)
        for entry in entries:
            if not entry.get("draft"):
                try:
                    sums = _checksums(entry)
                except (requests.RequestException, ValueError) as error:
                    affected = parse_release(entry)
                    for row in affected:
                        row["problems"].append(
                            "此版本校验文件读取失败 / Could not read this release's checksums: "
                            + str(error)[:200]
                        )
                    rows.extend(affected)
                else:
                    rows.extend(parse_release(entry, sums))
        if len(entries) < 100:
            break
    else:
        raise ValueError("Release list exceeds the supported page limit")
    return rows


def fetch_releases() -> list[dict]:
    mirror_error = None
    rows: list[dict] = []
    if mirror_catalog_url():
        try:
            rows = fetch_mirror_releases()
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            mirror_error = error
    if not rows:
        try:
            rows = fetch_github_releases()
        except Exception:
            if mirror_error is not None:
                raise
            raise
    elif not any(r.get("runtime_kind") == "native_v2" for r in rows):
        # Supplement V1-only domestic mirrors with native 1CatRT V2 releases from GitHub
        # when reachable, without ever failing mirror catalog discovery if offline.
        try:
            seen_shas = {str(r.get("sha256") or "").lower() for r in rows if r.get("sha256")}
            seen_ids = {r.get("id") for r in rows}
            for gh_row in fetch_github_releases():
                if gh_row.get("runtime_kind") != "native_v2":
                    continue
                gh_sha = str(gh_row.get("sha256") or "").lower()
                if gh_row.get("id") in seen_ids or (gh_sha and gh_sha in seen_shas):
                    continue
                rows.append(gh_row)
                seen_ids.add(gh_row.get("id"))
                if gh_sha:
                    seen_shas.add(gh_sha)
        except Exception:
            pass

    # Release publication time alone is not version order (older tags can be republished).
    def ordering(row):
        try:
            version = Version(row["version"])
        except ValueError:
            version = Version("0")
        is_bundle = 0 if row.get("variant") == "thin" else 1
        return version, is_bundle, row.get("published_at") or "", row["id"]

    return sorted(rows, key=ordering, reverse=True)


def bundled_releases() -> list[dict]:
    from .runtimes import RELEASES

    result = []
    for release in RELEASES:
        row = copy.deepcopy(release)
        name = row["url"].rsplit("/", 1)[-1]
        size = int(row.get("bytes") or 0)
        row.update(
            tag="v" + row["version"],
            title="1Cat-vLLM " + row["version"],
            evidence=f"{RELEASES_URL}/tag/v{row['version']}",
            platforms=[row["platform"]],
            prerelease=False,
            bytes=size,
            problems=[],
            source="bundled",
            assets=[
                {
                    **wheel_info(name),
                    "name": name,
                    "url": row["url"],
                    "sha256": row["sha256"],
                    "bytes": size,
                }
            ],
        )
        result.append(row)
    return result


def catalog(*, force=False) -> dict:
    now = time.time()
    with _refresh_lock:
        cached = db.get("runtime_release_catalog", "github", {})
        checked = cached.get("checked_at", 0)
        attempted = cached.get("attempted_at", 0)
        minimum_interval = 5 if force else RETRY_SECONDS
        if (force or now - checked >= CACHE_SECONDS) and now - attempted >= minimum_interval:
            try:
                rows = fetch_releases()
                cached = {
                    "items": rows,
                    "source": rows[0].get("source", "github") if rows else "github",
                    "checked_at": now,
                    "attempted_at": now,
                    "error": None,
                }
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                cached = {
                    **cached,
                    "attempted_at": now,
                    "error": "无法刷新 GitHub 发布列表 / Could not refresh GitHub releases: "
                    + str(error)[:300],
                }
            db.put("runtime_release_catalog", "github", cached)
    return {
        "items": copy.deepcopy(cached.get("items", bundled_releases())),
        "source": cached.get("source", "bundled"),
        "checked_at": cached.get("checked_at"),
        "stale": bool(cached.get("error")) or not cached.get("checked_at"),
        "error": cached.get("error"),
        "repository_url": RELEASES_URL,
    }


def installed_runtime(release: dict) -> dict | None:
    target_shas = [str(a.get("sha256") or "").lower() for a in release.get("assets") or [] if a.get("sha256")]
    target_main_sha = str(release.get("sha256") or "").lower()
    for runtime in db.all_records("runtimes"):
        installed = runtime.get("release") or {}
        if not runtime.get("validated"):
            continue
        inst_main_sha = str(installed.get("sha256") or "").lower()
        if not target_main_sha or inst_main_sha != target_main_sha:
            continue
        old_assets = installed.get("assets")
        if not old_assets and len(release["assets"]) > 1:
            continue
        if old_assets:
            inst_shas = [str(a.get("sha256") or "").lower() for a in old_assets if a.get("sha256")]
            if inst_shas != target_shas:
                continue
        return runtime
    return None


def _parse_glibc_tuple(raw: str | None) -> tuple[int, int] | None:
    match = re.search(r"(\d+)\.(\d+)", str(raw or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def host_glibc_version() -> tuple[int, int] | None:
    if platform.system() != "Linux":
        return None
    libc_name, libc_ver = platform.libc_ver()
    if libc_name.lower() != "glibc":
        return None
    return _parse_glibc_tuple(libc_ver)


def required_glibc_version(release: dict) -> tuple[int, int] | None:
    explicit = _parse_glibc_tuple(release.get("min_glibc"))
    if explicit:
        return explicit
    version = str(release.get("version") or "").strip().lower()
    # 1.6.1.post1+cu128 is dual-compatible (max GLIBC_2.34, supports Ubuntu 22.04 & 24.04).
    if "1.6.1.post1" in version:
        return (2, 34)
    # 1.6.1.post2+cu128 (and unpatched 1.6.1 / 1.6.0 / 1.5.x builds on Ubuntu 24.04) need GLIBC_2.38.
    notes = str(release.get("notes") or "") + " " + str(release.get("title") or "")
    if "1.6.1.post2" in version or re.search(r"glibc\s*2\.38", notes, re.IGNORECASE):
        return (2, 38)
    return None


def glibc_incompatibility(release: dict) -> str | None:
    host = host_glibc_version()
    needed = required_glibc_version(release)
    if host and needed and host < needed:
        host_str = f"{host[0]}.{host[1]}"
        need_str = f"{needed[0]}.{needed[1]}"
        return (
            f"此运行包需要 glibc {need_str}+（Ubuntu 24.04+），当前系统为 glibc {host_str}"
            f"（如 Ubuntu 22.04），请选择 1.6.1.post1+cu128 兼容版 / "
            f"Requires glibc {need_str}+ (Ubuntu 24.04+); host has glibc {host_str} — choose 1.6.1.post1+cu128"
        )
    return None


def availability(release: dict, devices: list[dict]) -> list[str]:
    problems = list(release.get("problems", []))
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        problems.append(
            "自动安装目前支持 Linux x86_64 / Automatic installation requires Linux x86_64"
        )
    elif release.get("runtime_kind") == "native_v2":
        if not any("x86_64" in p and "linux" in p for p in release.get("platforms", [])):
            problems.append("此运行包与本机平台不兼容 / Runtime archive platform is incompatible")
    elif not set(release.get("platforms", [])) & set(platform_tags()):
        problems.append("此 wheel 与本机平台不兼容 / Wheel platform is incompatible")
    glibc_problem = glibc_incompatibility(release)
    if glibc_problem:
        problems.append(glibc_problem)
    allowed_ccs = release.get("compute_capabilities") or [[7, 0]]
    if not any(d.get("compute_capability") in allowed_ccs for d in devices):
        labels = "/".join(
            f"SM{cc[0]}{cc[1]}" for cc in allowed_ccs if isinstance(cc, list) and len(cc) == 2
        ) or "SM70"
        problems.append(
            f"此安装流程适用于 {labels} / This installation targets {labels}"
        )
    return problems


def resolve(release_id: str, devices: list[dict]) -> dict:
    rows = catalog()["items"]
    release = next((r for r in rows if r["id"] == release_id), None)
    if not release:
        # Existing clients and queued 0.4.0 jobs still use these pinned identifiers.
        release = next((r for r in bundled_releases() if r["id"] == release_id), None)
    if not release:
        raise ValueError(
            "发行包已变化或不存在，请刷新列表 / Release changed or is unavailable; refresh the list"
        )
    problems = availability(release, devices)
    if problems:
        raise ValueError("; ".join(problems))
    return release
