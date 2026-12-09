#!/usr/bin/env python3
"""
Download RPM packages from the Netlabs repository (OS/2, ArcaOS),
optionally resolve their dependencies and unpack them.

Runs on Linux and macOS with Python 3.9+ and only the standard library.
"""
import argparse
import fnmatch
import gzip
import hashlib
import http.client
import importlib
import io
import logging
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import cmp_to_key
from html.parser import HTMLParser
from itertools import zip_longest
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO, Callable, Iterator, Optional


BASE_URL = "https://rpm.netlabs.org/"
# Repository root: contains repodata/ and one directory per architecture plus SRPMS/.
REPOSITORY_PATH = "release/00/pentium4/"
DEFAULT_PLATFORM = "pentium4"
SUPPORTED_PLATFORMS = ("pentium4", "i686")
NETWORK_TIMEOUT = 60

# urllib.error.URLError and socket timeouts are OSError subclasses;
# HTTPException covers e.g. IncompleteRead.
NETWORK_ERRORS = (OSError, http.client.HTTPException)

# Package name components (split at '-') that mark a development package.
DEVELOPMENT_NAME_PARTS = {"devel", "dev", "headers", "sdk", "development"}

# Architectures whose packages can satisfy dependencies on a given platform.
ARCH_COMPATIBILITY = {
    "pentium4": ("pentium4", "i686", "i586", "i386", "noarch"),
    "i686": ("i686", "i586", "i386", "noarch"),
}

REPO_NS = "{http://linux.duke.edu/metadata/repo}"
COMMON_NS = "{http://linux.duke.edu/metadata/common}"
RPM_NS = "{http://linux.duke.edu/metadata/rpm}"

CPIO_NEWC_MAGICS = (b"070701", b"070702")
CPIO_NEWC_HEADER_SIZE = 110
CPIO_TRAILER = "TRAILER!!!"

# (name, url) of a package as shown to and selected by the user.
PackageRef = tuple[str, str]
# (epoch, version, release)
Evr = tuple[str, str, str]
# (algorithm as named in repodata, e.g. 'sha256', hex digest)
Checksum = tuple[str, str]

DOWNLOAD_CHUNK_SIZE = 1024 * 1024

log = logging.getLogger("rpm_downloader")


# --- Utilities ---------------------------------------------------------------

def binary_repo_url(platform: str) -> str:
    return urllib.parse.urljoin(BASE_URL, f"{REPOSITORY_PATH}{platform}/")


def source_repo_url() -> str:
    return urllib.parse.urljoin(BASE_URL, f"{REPOSITORY_PATH}SRPMS/")


def optional_import(name: str) -> Optional[ModuleType]:
    """
    Import a standard library module that may be missing, e.g. bz2, lzma or
    sqlite3 in a self-compiled Python (pyenv on Linux without the -dev packages).
    """
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def fetch_url(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=NETWORK_TIMEOUT) as response:
        return response.read()


def filename_from_url(url: str) -> str:
    return posixpath.basename(urllib.parse.urlparse(url).path)


def unique_by_url(packages: list[PackageRef]) -> list[PackageRef]:
    """Remove duplicate URLs, keeping the first occurrence and the order."""
    unique: dict[str, PackageRef] = {}
    for name, url in packages:
        unique.setdefault(url, (name, url))
    return list(unique.values())


def split_rpm_filename(filename: str) -> tuple[str, str, str, str]:
    """
    Split 'name-version-release.arch.rpm' into (name, version, release, arch).
    Example: zlib-devel-1.3-1.oc00.pentium4.rpm -> ('zlib-devel', '1.3', '1.oc00', 'pentium4')

    Filenames that do not follow this pattern are returned as (stem, '', '', '').
    """
    stem = filename[:-4] if filename.lower().endswith(".rpm") else filename

    nvr, _, arch = stem.rpartition(".")
    if not nvr or "-" in arch:
        nvr, arch = stem, ""

    parts = nvr.rsplit("-", 2)
    if len(parts) < 3:
        return stem, "", "", ""
    return parts[0], parts[1], parts[2], arch


def package_name_from_filename(filename: str) -> str:
    """Example: foo-bar-1.2.3-4.oc00.pentium4.rpm -> foo-bar"""
    return split_rpm_filename(filename)[0]


def rpm_vercmp(a: str, b: str) -> int:
    """
    Compare two version or release strings like rpm's rpmvercmp():
    numeric segments compare numerically and beat alphabetic ones,
    '~' sorts before anything (pre-releases), a longer string wins otherwise.
    """
    if a == b:
        return 0

    segments_a = re.findall(r"~|\d+|[a-zA-Z]+", a)
    segments_b = re.findall(r"~|\d+|[a-zA-Z]+", b)

    for seg_a, seg_b in zip_longest(segments_a, segments_b):
        if seg_a == seg_b:
            continue
        if seg_a == "~":
            return -1
        if seg_b == "~":
            return 1
        if seg_a is None:
            return -1
        if seg_b is None:
            return 1
        if seg_a.isdigit() and seg_b.isdigit():
            return (int(seg_a) > int(seg_b)) - (int(seg_a) < int(seg_b))
        if seg_a.isdigit():
            return 1
        if seg_b.isdigit():
            return -1
        return (seg_a > seg_b) - (seg_a < seg_b)

    return 0


def compare_evr(a: Evr, b: Evr) -> int:
    """Compare two (epoch, version, release) tuples."""
    epoch_a, epoch_b = int(a[0] or 0), int(b[0] or 0)
    if epoch_a != epoch_b:
        return (epoch_a > epoch_b) - (epoch_a < epoch_b)
    return rpm_vercmp(a[1], b[1]) or rpm_vercmp(a[2], b[2])


# --- Directory listing -------------------------------------------------------

class RpmLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return

        href = dict(attrs).get("href")
        if href:
            self.links.append(href)


def fetch_directory_links(url: str) -> list[str]:
    parser = RpmLinkParser()
    parser.feed(fetch_url(url).decode("utf-8", errors="ignore"))
    return parser.links


def normalize_url(base_url: str, href: str) -> Optional[str]:
    href = href.strip()
    if not href or href in ("../", "./"):
        return None

    abs_url = urllib.parse.urljoin(base_url, href)
    if urllib.parse.urlparse(abs_url).scheme not in ("http", "https"):
        return None

    return abs_url


def is_within_root(root_url: str, candidate_url: str) -> bool:
    root_parsed = urllib.parse.urlparse(root_url)
    cand_parsed = urllib.parse.urlparse(candidate_url)

    if root_parsed.scheme != cand_parsed.scheme or root_parsed.netloc != cand_parsed.netloc:
        return False

    root_path = root_parsed.path
    if not root_path.endswith("/"):
        root_path += "/"

    return cand_parsed.path.startswith(root_path)


def is_selectable_package(filename: str, sources: bool) -> bool:
    """
    Heuristic: keep packages that look like development/devel packages.
    Adjust DEVELOPMENT_NAME_PARTS if you want a different filter.
    """
    if sources:
        return True
    # Match whole name components only, so e.g. 'devtools' or a version
    # like '1.0_DEV' does not count as a development package.
    name_parts = package_name_from_filename(filename).lower().split("-")
    return any(part in DEVELOPMENT_NAME_PARTS for part in name_parts)


def collect_packages_recursive(
    base_url: str,
    all_packages: bool,
    sources: bool,
    latest_only: bool = False
) -> list[PackageRef]:
    """
    Recursively walk directory listings and return a list of (name, rpm_url),
    sorted by name.

    If latest_only is True, only the latest version of each package (per architecture) is kept.
    """
    visited_dirs: set[str] = set()
    # Key: (name, arch) with latest_only, otherwise (url,). Value: (name, url, evr).
    found: dict[tuple[str, ...], tuple[str, str, Evr]] = {}

    def add(filename: str, url: str) -> None:
        name, version, release, arch = split_rpm_filename(filename)
        evr = ("0", version, release)
        key = (name, arch) if latest_only else (url,)

        current = found.get(key)
        if current is None or compare_evr(evr, current[2]) > 0:
            found[key] = (name, url, evr)
            log.debug("  Found RPM: %s", filename)

    def walk(dir_url: str) -> None:
        if dir_url in visited_dirs or not is_within_root(base_url, dir_url):
            return

        visited_dirs.add(dir_url)
        log.debug("Scanning: %s", dir_url)

        try:
            links = fetch_directory_links(dir_url)
        except NETWORK_ERRORS as exc:
            log.warning("Failed to read directory listing %s: %s", dir_url, exc)
            return

        for href in links:
            abs_url = normalize_url(dir_url, href)
            if not abs_url or not is_within_root(base_url, abs_url):
                continue

            filename = filename_from_url(abs_url)
            if filename.lower().endswith(".rpm"):
                if all_packages or is_selectable_package(filename, sources):
                    add(filename, abs_url)
            elif href.endswith("/") and abs_url != dir_url:
                walk(abs_url)

    log.info("Scanning %s ...", base_url)
    walk(base_url)
    log.info("Found %d package(s) in %d directory listing(s).", len(found), len(visited_dirs))

    return sorted(((name, url) for name, url, _ in found.values()), key=lambda p: (p[0].lower(), p[1]))


def filter_selected_packages(
    packages: list[PackageRef],
    selected: Optional[list[str]],
) -> list[PackageRef]:
    """
    Keep packages whose name or filename (with or without '.rpm') matches one
    of the selectors, case-insensitively. Selectors are glob patterns
    (e.g. 'zlib*', '*-devel'); without wildcards they must match exactly.
    """
    if not selected:
        return packages

    patterns = [item.lower() for item in selected]
    matched_patterns: set[str] = set()
    filtered = []

    for name, url in packages:
        filename = filename_from_url(url).lower()
        candidates = {name.lower(), filename, filename[:-4] if filename.endswith(".rpm") else filename}

        hits = {p for p in patterns if any(fnmatch.fnmatchcase(c, p) for c in candidates)}
        if hits:
            matched_patterns |= hits
            filtered.append((name, url))

    for pattern in patterns:
        if pattern not in matched_patterns:
            hint = "" if any(ch in pattern for ch in "*?[") else f" (use '*{pattern}*' for a substring match)"
            log.warning("--select '%s' did not match any package%s", pattern, hint)

    return filtered


def print_package_list(packages: list[PackageRef]) -> None:
    for idx, (name, url) in enumerate(packages, start=1):
        print(f"{idx:4}. {name}   [{filename_from_url(url)}]")


# --- Repository metadata -----------------------------------------------------

@dataclass(frozen=True)
class PackageInfo:
    """A single package entry from the repository's primary metadata."""

    name: str
    arch: str
    epoch: str
    version: str
    release: str
    location: str
    sourcerpm: str
    requires: tuple[str, ...]
    provides: tuple[str, ...]
    files: tuple[str, ...]
    checksum_type: str = ""
    checksum: str = ""

    @property
    def filename(self) -> str:
        return posixpath.basename(self.location)

    @property
    def evr(self) -> Evr:
        return self.epoch, self.version, self.release


class RepositoryMetadata:
    """
    Package index built from repodata, with a lookup table from every
    capability (package name, provide or file path) to its providers.
    """

    def __init__(self, root_url: str, packages: list[PackageInfo]) -> None:
        self.root_url = root_url
        self.by_filename = {pkg.filename: pkg for pkg in packages}
        self.providers: dict[str, list[PackageInfo]] = {}

        for pkg in packages:
            # Source packages are never installed, so they cannot satisfy requirements.
            if pkg.arch == "src":
                continue
            for capability in {pkg.name, *pkg.provides, *pkg.files}:
                self.providers.setdefault(capability, []).append(pkg)

    def url_for(self, pkg: PackageInfo) -> str:
        return urllib.parse.urljoin(self.root_url, pkg.location)

    def checksum_for(self, filename: str) -> Optional[Checksum]:
        pkg = self.by_filename.get(filename)
        if pkg is None or not pkg.checksum_type or not pkg.checksum:
            return None
        return pkg.checksum_type, pkg.checksum


def find_repository_root(start_url: str) -> Optional[tuple[str, ET.Element]]:
    """
    Walk up from start_url until a directory containing repodata/repomd.xml is found.
    Returns (repository_root_url, parsed repomd.xml root element).
    """
    url = start_url if start_url.endswith("/") else start_url + "/"

    while True:
        repomd_url = urllib.parse.urljoin(url, "repodata/repomd.xml")
        try:
            return url, ET.fromstring(fetch_url(repomd_url))
        except (urllib.error.HTTPError, ET.ParseError):
            pass  # Not a repository root (e.g. 404), try the parent directory.
        except NETWORK_ERRORS as exc:
            log.warning("Failed to fetch %s: %s", repomd_url, exc)
            return None

        parent = urllib.parse.urljoin(url, "../")
        if parent == url:
            return None
        url = parent


def _zstd_decompressor() -> Optional[Callable[[bytes], bytes]]:
    zstd = optional_import("compression.zstd")  # Python 3.14+
    if zstd is not None:
        return zstd.decompress

    zstandard = optional_import("zstandard")  # third-party, if installed
    if zstandard is not None:
        return lambda data: zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)).read()

    return None


def metadata_decompressor(href: str) -> Optional[Callable[[bytes], bytes]]:
    """Return a decompression function for a repodata file, or None if unsupported."""
    if href.endswith(".gz"):
        return gzip.decompress
    if href.endswith(".zst"):
        return _zstd_decompressor()

    for suffix, module_name in ((".bz2", "bz2"), (".xz", "lzma")):
        if href.endswith(suffix):
            module = optional_import(module_name)
            return module.decompress if module is not None else None

    return lambda data: data


def parse_primary_xml(xml_data: bytes) -> list[PackageInfo]:
    """Parse primary.xml into PackageInfo entries."""
    packages: list[PackageInfo] = []

    for pkg_elem in ET.fromstring(xml_data).iter(f"{COMMON_NS}package"):
        version_elem = pkg_elem.find(f"{COMMON_NS}version")
        location_elem = pkg_elem.find(f"{COMMON_NS}location")
        format_elem = pkg_elem.find(f"{COMMON_NS}format")
        checksum_elem = pkg_elem.find(f"{COMMON_NS}checksum")
        if version_elem is None or location_elem is None or format_elem is None:
            continue

        def entries(tag: str) -> tuple[str, ...]:
            return tuple(
                entry.get("name", "")
                for entry in format_elem.iterfind(f"{RPM_NS}{tag}/{RPM_NS}entry")
                if entry.get("name")
            )

        packages.append(
            PackageInfo(
                name=pkg_elem.findtext(f"{COMMON_NS}name", ""),
                arch=pkg_elem.findtext(f"{COMMON_NS}arch", ""),
                epoch=version_elem.get("epoch") or "0",
                version=version_elem.get("ver", ""),
                release=version_elem.get("rel", ""),
                location=location_elem.get("href", ""),
                sourcerpm=format_elem.findtext(f"{RPM_NS}sourcerpm", ""),
                requires=entries("requires"),
                provides=entries("provides"),
                files=tuple(f.text for f in format_elem.iterfind(f"{COMMON_NS}file") if f.text),
                checksum_type=checksum_elem.get("type", "") if checksum_elem is not None else "",
                checksum=(checksum_elem.text or "").strip() if checksum_elem is not None else "",
            )
        )

    return packages


def parse_primary_db(db_data: bytes) -> list[PackageInfo]:
    """Parse the primary SQLite database (primary_db) into PackageInfo entries."""
    sqlite3 = optional_import("sqlite3")
    if sqlite3 is None:
        raise RuntimeError("this Python installation has no sqlite3 module")

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "primary.sqlite"
        db_path.write_bytes(db_data)

        conn = sqlite3.connect(str(db_path))
        try:
            def grouped(table: str) -> dict[int, tuple[str, ...]]:
                result: dict[int, list[str]] = {}
                for pkg_key, name in conn.execute(f"SELECT pkgKey, name FROM {table}"):
                    if name:
                        result.setdefault(pkg_key, []).append(name)
                return {key: tuple(names) for key, names in result.items()}

            requires = grouped("requires")
            provides = grouped("provides")
            files = grouped("files")

            # pkgId is the package checksum, checksum_type names its algorithm.
            rows = conn.execute(
                "SELECT pkgKey, name, arch, epoch, version, release, location_href, rpm_sourcerpm, "
                "checksum_type, pkgId FROM packages"
            )
            return [
                PackageInfo(
                    name=name,
                    arch=arch,
                    epoch=epoch or "0",
                    version=version or "",
                    release=release or "",
                    location=location or "",
                    sourcerpm=sourcerpm or "",
                    requires=requires.get(pkg_key, ()),
                    provides=provides.get(pkg_key, ()),
                    files=files.get(pkg_key, ()),
                    checksum_type=checksum_type or "",
                    checksum=checksum or "",
                )
                for (pkg_key, name, arch, epoch, version, release, location, sourcerpm,
                     checksum_type, checksum) in rows
            ]
        finally:
            conn.close()


def load_repository_metadata(start_url: str) -> Optional[RepositoryMetadata]:
    """
    Locate repodata above start_url and load the primary package metadata.

    primary.xml is preferred; if its compression format is not supported by this
    Python installation (e.g. zstd before Python 3.14), primary_db (SQLite) is used.
    """
    log.info("Fetching repository metadata ...")

    found = find_repository_root(start_url)
    if found is None:
        log.warning("No repodata/repomd.xml found at or above %s", start_url)
        return None

    root_url, repomd = found
    parsers: dict[str, Callable[[bytes], list[PackageInfo]]] = {
        "primary": parse_primary_xml,
        "primary_db": parse_primary_db,
    }
    unsupported: list[str] = []

    for data_type, parse in parsers.items():
        data_elem = next(
            (d for d in repomd.iterfind(f"{REPO_NS}data") if d.get("type") == data_type),
            None,
        )
        location_elem = data_elem.find(f"{REPO_NS}location") if data_elem is not None else None
        href = location_elem.get("href") if location_elem is not None else None
        if not href:
            continue

        decompress = metadata_decompressor(href)
        if decompress is None:
            log.info("  Skipping %s: compression format not supported", posixpath.basename(href))
            unsupported.append(posixpath.basename(href))
            continue

        metadata_url = urllib.parse.urljoin(root_url, href)
        log.info("  Downloading %s", metadata_url)
        try:
            packages = parse(decompress(fetch_url(metadata_url)))
        except Exception as exc:
            # Network, decompression (gzip/bz2/lzma/zstd), XML and SQLite errors
            # have no common base class; any of them means "try the next format".
            log.warning("Failed to load %s metadata: %s", data_type, exc)
            continue

        log.info("  Loaded metadata for %d package(s)", len(packages))
        return RepositoryMetadata(root_url, packages)

    log.warning("No usable primary metadata found in repodata")
    if unsupported:
        log.warning(
            "Unsupported compression for: %s. Python 3.14+ or 'pip install zstandard' adds zstd; "
            "bz2/xz/sqlite3 need a Python built with libbz2, liblzma and libsqlite3 "
            "(e.g. pyenv on Linux: install the matching -dev/-devel packages first).",
            ", ".join(unsupported),
        )
    return None


# --- Dependency resolution ---------------------------------------------------

def best_build(builds: list[PackageInfo], arch_order: tuple[str, ...]) -> PackageInfo:
    """Pick the newest build; on equal versions prefer the earliest arch in arch_order."""

    def compare(a: PackageInfo, b: PackageInfo) -> int:
        return -compare_evr(a.evr, b.evr) or arch_order.index(a.arch) - arch_order.index(b.arch)

    return sorted(builds, key=cmp_to_key(compare))[0]


def choose_package_from_matches(
        dep_name: str,
        matches: list[PackageRef],
        assume_yes: bool = False
) -> Optional[PackageRef]:
    """
    Return a single package for a dependency.

    If there is exactly one match, it is returned.
    If there are multiple matches, ask the user to choose one unless assume_yes is enabled.
    """
    if not matches:
        return None

    if len(matches) == 1:
        return matches[0]

    if assume_yes:
        log.info(
            "      - '%s' is provided by %d packages, choosing %s",
            dep_name, len(matches), filename_from_url(matches[0][1]),
        )
        return matches[0]

    # Interactive prompt: always shown, independent of --quiet.
    print(f"\nDependency '{dep_name}' is ambiguous. Available matches:")
    print_package_list(matches)
    print("   0. Skip this dependency")

    while True:
        try:
            choice = input("Select package number: ").strip()
        except EOFError:
            raise SystemExit(
                f"\nError: No interactive input available to resolve '{dep_name}'. "
                f"Re-run with --yes to choose the first match automatically."
            ) from None

        if choice == "0":
            return None

        try:
            index = int(choice)
        except ValueError:
            print("Please enter a valid number.")
            continue

        if 1 <= index <= len(matches):
            return matches[index - 1]

        print(f"Please enter a number between 0 and {len(matches)}.")


def choose_provider(
        requirement: str,
        candidates: list[PackageInfo],
        metadata: RepositoryMetadata,
        arch_order: tuple[str, ...],
        assume_yes: bool
) -> Optional[PackageInfo]:
    """
    Select the package that should satisfy a requirement.

    Candidates are grouped by package name and reduced to their best build.
    If several different packages provide the requirement, the user is asked.
    """
    builds_by_name: dict[str, list[PackageInfo]] = {}
    for candidate in candidates:
        builds_by_name.setdefault(candidate.name, []).append(candidate)

    def compare(a: PackageInfo, b: PackageInfo) -> int:
        # Preferred first (and chosen by --yes): exact name match, then runtime
        # packages over -devel/-debuginfo ones, then the newest version.
        def rank(pkg: PackageInfo) -> tuple[bool, bool]:
            return pkg.name != requirement, pkg.name.endswith(("-devel", "-debuginfo"))

        if rank(a) != rank(b):
            return -1 if rank(a) < rank(b) else 1
        return -compare_evr(a.evr, b.evr) or (a.name.lower() > b.name.lower()) - (a.name.lower() < b.name.lower())

    best = sorted(
        (best_build(builds, arch_order) for builds in builds_by_name.values()),
        key=cmp_to_key(compare),
    )

    matches = [(pkg.name, metadata.url_for(pkg)) for pkg in best]
    choice = choose_package_from_matches(requirement, matches, assume_yes=assume_yes)
    if choice is None:
        return None

    return best[matches.index(choice)]


def resolve_dependencies(
        selected_packages: list[PackageRef],
        metadata: RepositoryMetadata,
        platform: str,
        sources: bool = False,
        assume_yes: bool = False
) -> list[PackageRef]:
    """
    Resolve all dependencies of the selected packages using repository metadata.

    Each requirement (package name, virtual provide like 'pkgconfig(sdl2)',
    DLL name or file path) is looked up in the provides index. Version
    constraints are ignored; the newest compatible build is used.

    With sources=True the selected packages are SRPMs: their BuildRequires are
    resolved to binary packages and the corresponding source RPMs are returned.

    Returns the additional packages as (name, url), excluding the selected ones.
    """
    arch_order = ARCH_COMPATIBILITY[platform]

    queue: list[PackageInfo] = []
    for _, url in selected_packages:
        pkg = metadata.by_filename.get(filename_from_url(url))
        if pkg is None:
            log.warning("%s not found in repository metadata", filename_from_url(url))
        else:
            queue.append(pkg)

    queued: set[PackageInfo] = set(queue)
    # Binary packages already chosen; any of them satisfies a requirement it provides.
    installed: set[PackageInfo] = set() if sources else set(queue)
    decisions: dict[str, Optional[PackageInfo]] = {}
    resolved: list[PackageRef] = []

    while queue:
        pkg = queue.pop(0)
        own_capabilities = {pkg.name, *pkg.provides, *pkg.files}
        requirements = sorted(
            req for req in set(pkg.requires)
            if not req.startswith("rpmlib(") and req not in own_capabilities
        )

        log.debug("  Analyzing dependencies for %s (%d requirement(s)) ...", pkg.filename, len(requirements))

        for req in requirements:
            candidates = [p for p in metadata.providers.get(req, ()) if p.arch in arch_order]

            if not candidates:
                log.warning("'%s' (required by %s) is not provided by any package", req, pkg.name)
                continue

            if any(p in installed for p in candidates):
                continue

            if req not in decisions:
                decisions[req] = choose_provider(req, candidates, metadata, arch_order, assume_yes)

            provider = decisions[req]
            if provider is None:
                log.info("      - '%s' skipped", req)
                continue

            installed.add(provider)
            target = metadata.by_filename.get(provider.sourcerpm) if sources else provider
            if target is None:
                log.warning("Source RPM %s for '%s' not found in repository", provider.sourcerpm, req)
                continue

            if target not in queued:
                log.info("      - Will download dependency: %s (for '%s')", target.filename, req)
                queued.add(target)
                queue.append(target)
                resolved.append((target.name, metadata.url_for(target)))

    return resolved


# --- Download and extraction -------------------------------------------------

def new_hasher(checksum_type: str) -> Any:
    """Return a hashlib object for a repodata checksum type ('sha' is the legacy name of sha1)."""
    algorithm = checksum_type.lower()
    try:
        return hashlib.new("sha1" if algorithm == "sha" else algorithm)
    except ValueError:
        raise RuntimeError(f"Unsupported checksum type: {checksum_type!r}") from None


def file_matches_checksum(path: Path, checksum: Checksum) -> bool:
    hasher = new_hasher(checksum[0])
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(DOWNLOAD_CHUNK_SIZE), b""):
            hasher.update(chunk)
    return hasher.hexdigest() == checksum[1].lower()


def download_file(url: str, destination: Path, checksum: Optional[Checksum] = None) -> None:
    """
    Download url to destination via a '.part' file, which only replaces
    destination once the download is complete and matches checksum (if given).
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    hasher = new_hasher(checksum[0]) if checksum else None

    tmp = destination.with_suffix(destination.suffix + ".part")
    try:
        with urllib.request.urlopen(url, timeout=NETWORK_TIMEOUT) as response, tmp.open("wb") as f:
            for chunk in iter(lambda: response.read(DOWNLOAD_CHUNK_SIZE), b""):
                f.write(chunk)
                if hasher is not None:
                    hasher.update(chunk)

        if checksum and hasher is not None and hasher.hexdigest() != checksum[1].lower():
            raise RuntimeError(
                f"Checksum mismatch for {url}: expected {checksum[0]} {checksum[1]}, "
                f"got {hasher.hexdigest()}"
            )
        tmp.replace(destination)
    except NETWORK_ERRORS as exc:
        raise RuntimeError(f"Failed to download {url}: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise RuntimeError("cpio archive is truncated")
    return data


def iter_cpio_newc_members(stream: BinaryIO) -> Iterator[tuple[str, int]]:
    """
    Yield (path, mode) for each member of a cpio archive in 'newc' format,
    which is what rpm2cpio produces. File contents are skipped, not read.
    """
    while True:
        header = _read_exact(stream, CPIO_NEWC_HEADER_SIZE)
        if header[:6] not in CPIO_NEWC_MAGICS:
            raise RuntimeError(f"Unsupported cpio format (magic {header[:6]!r})")

        # 13 fields of 8 hex digits follow the magic; we need mode, filesize and namesize.
        fields = [int(header[6 + i * 8:14 + i * 8], 16) for i in range(13)]
        mode, file_size, name_size = fields[1], fields[6], fields[11]

        name = _read_exact(stream, name_size).rstrip(b"\0").decode("utf-8", errors="surrogateescape")
        # Header + name and the file data are each padded to a multiple of 4 bytes.
        stream.seek(-(CPIO_NEWC_HEADER_SIZE + name_size) % 4, io.SEEK_CUR)

        if name == CPIO_TRAILER:
            return

        yield name, mode
        stream.seek(file_size + (-file_size % 4), io.SEEK_CUR)


def validate_cpio_members(stream: BinaryIO, output_dir: Path) -> None:
    """
    Reject archives that could write outside output_dir: absolute paths,
    '..' components, or entries placed below a symlink (from this archive
    or already present in output_dir, e.g. from a previously extracted RPM).
    """
    archive_symlinks: set[tuple[str, ...]] = set()

    for name, mode in iter_cpio_newc_members(stream):
        if name.startswith("/"):
            raise RuntimeError(f"Refusing to extract absolute path from archive: {name!r}")

        parts = tuple(part for part in name.split("/") if part not in ("", "."))
        if ".." in parts:
            raise RuntimeError(f"Refusing to extract path containing '..': {name!r}")

        # casefold: macOS and Windows file systems are usually case-insensitive.
        folded = tuple(part.casefold() for part in parts)
        for depth in range(1, len(parts)):
            if folded[:depth] in archive_symlinks or output_dir.joinpath(*parts[:depth]).is_symlink():
                raise RuntimeError(
                    f"Refusing to extract {name!r} through symlink '{'/'.join(parts[:depth])}'"
                )

        if stat.S_ISLNK(mode):
            archive_symlinks.add(folded)


def _process_error(tool: str, rpm_path: Path, proc: subprocess.CompletedProcess) -> RuntimeError:
    stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
    return RuntimeError(
        f"{tool} failed for {rpm_path} (exit code {proc.returncode}). "
        f"stderr: {stderr_text or '<no stderr output>'}"
    )


def _extract_with_bsdtar(rpm_path: Path, output_dir: Path) -> None:
    """
    bsdtar (libarchive) reads RPMs directly. By default it strips leading '/',
    refuses '..' components and refuses to extract through symlinks.
    """
    bsdtar = shutil.which("bsdtar")
    if not bsdtar:
        raise RuntimeError(
            "bsdtar is not available on PATH "
            "(Linux: install 'libarchive-tools' or 'bsdtar'; preinstalled on macOS)."
        )

    proc = subprocess.run(
        [bsdtar, "-xf", str(rpm_path), "-C", str(output_dir)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise _process_error("bsdtar", rpm_path, proc)


def _extract_with_rpm2cpio(rpm_path: Path, output_dir: Path) -> None:
    """
    rpm2cpio + cpio. The archive is validated before cpio runs, because
    GNU cpio (the default on Linux) does not reject '..' or symlink tricks.
    """
    rpm2cpio = shutil.which("rpm2cpio")
    cpio = shutil.which("cpio")
    if not rpm2cpio or not cpio:
        raise RuntimeError("'rpm2cpio' and/or 'cpio' is not available on PATH.")

    cpio_args = [cpio, "-idmu", "--quiet"]
    version = subprocess.run([cpio, "--version"], capture_output=True, text=True, check=False)
    if "GNU cpio" in version.stdout:
        # bsdcpio (macOS) already refuses absolute paths by default.
        cpio_args.append("--no-absolute-filenames")

    # Spool to a temporary file: the archive must be read twice and may be large.
    with tempfile.TemporaryFile() as cpio_file:
        proc = subprocess.run(
            [rpm2cpio, str(rpm_path)],
            stdout=cpio_file,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0:
            raise _process_error("rpm2cpio", rpm_path, proc)

        cpio_file.seek(0)
        validate_cpio_members(cpio_file, output_dir)

        cpio_file.seek(0)
        proc = subprocess.run(
            cpio_args,
            stdin=cpio_file,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            cwd=str(output_dir),
            check=False,
        )
        if proc.returncode != 0:
            raise _process_error("cpio", rpm_path, proc)


def extract_rpm(rpm_path: Path, output_dir: Path) -> None:
    """
    Extract an RPM into output_dir without writing outside of it.

    Uses bsdtar if available, otherwise (or if bsdtar cannot read the payload,
    e.g. missing zstd support) rpm2cpio + cpio with a prior safety check.
    """
    if not rpm_path.exists():
        raise FileNotFoundError(f"RPM file does not exist: {rpm_path}")

    if rpm_path.is_dir():
        raise IsADirectoryError(f"Expected an RPM file, but got a directory: {rpm_path}")

    if rpm_path.stat().st_size == 0:
        raise RuntimeError(f"RPM file is empty: {rpm_path}")

    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        _extract_with_bsdtar(rpm_path, output_dir)
    except RuntimeError as first_error:
        try:
            _extract_with_rpm2cpio(rpm_path, output_dir)
        except RuntimeError as fallback_error:
            raise RuntimeError(
                f"Failed to extract RPM {rpm_path}.\n"
                f"bsdtar: {first_error}\n"
                f"rpm2cpio/cpio: {fallback_error}\n"
                f"Possible causes: the RPM is corrupted, truncated, contains unsafe paths, "
                f"or uses a payload format unsupported by the installed tools."
            ) from fallback_error


# --- Command line ------------------------------------------------------------

class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        if record.levelno >= logging.ERROR:
            return f"Error: {message}"
        if record.levelno >= logging.WARNING:
            return f"Warning: {message}"
        return message


def setup_logging(verbose: bool, quiet: bool) -> None:
    """Progress goes to stdout, warnings and errors to stderr."""
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.addFilter(lambda record: record.levelno < logging.WARNING)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.WARNING)

    for handler in (stdout_handler, stderr_handler):
        handler.setFormatter(ConsoleFormatter("%(message)s"))

    log.handlers[:] = [stdout_handler, stderr_handler]
    log.setLevel(logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO)
    log.propagate = False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download development RPM packages from Netlabs and unpack them."
    )
    parser.add_argument(
        "output_dir",
        nargs="?",
        help="Directory where RPMs will be downloaded and extracted",
    )
    parser.add_argument(
        "--platform",
        choices=SUPPORTED_PLATFORMS,
        default=DEFAULT_PLATFORM,
        help=f"Target platform directory (default: {DEFAULT_PLATFORM})",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override the directory listing URL completely",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Include all RPMs instead of only development packages",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List available packages and exit",
    )
    parser.add_argument(
        "--select",
        nargs="+",
        help="Only download packages whose name or filename matches one of these "
             "case-insensitive glob patterns (e.g. 'zlib-devel', 'SDL2*', '*-devel')",
    )
    parser.add_argument(
        "--dependencies",
        action="store_true",
        help="Also download all dependencies of the selected packages recursively "
             "(with --list: also list them)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="With --dependencies: automatically choose the first package if dependency "
             "resolution is ambiguous",
    )
    parser.add_argument(
        "--no-extract",
        action="store_true",
        help="Download packages but do not unpack them",
    )
    parser.add_argument(
        "--sources",
        action="store_true",
        help="Download only sources packages",
    )
    parser.add_argument(
        "--keep-rpms",
        action="store_true",
        help="Keep downloaded RPM files after extraction",
    )
    parser.add_argument(
        "--latest",
        action="store_true",
        help="Only download the latest version of each package (ignore older versions)",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Do not verify downloaded RPMs against the checksums in the repository "
             "metadata (skips downloading the metadata unless --dependencies is used)",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Show every scanned directory, found RPM and analyzed dependency",
    )
    verbosity.add_argument(
        "-q", "--quiet",
        action="store_true",
        help="Only show warnings, errors and results (e.g. the --list output)",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        parser.print_help()
        return 0

    args = parser.parse_args(argv)
    setup_logging(args.verbose, args.quiet)

    if not args.list and not args.output_dir:
        parser.error("output_dir is required unless --list is used")
    if args.yes and not args.dependencies:
        log.warning("--yes has no effect without --dependencies")
    if args.keep_rpms and args.no_extract:
        log.info("Note: --keep-rpms is implied by --no-extract")

    if args.base_url:
        base_url = args.base_url.rstrip("/") + "/"
    elif args.sources:
        base_url = source_repo_url()
    else:
        base_url = binary_repo_url(args.platform)

    packages = collect_packages_recursive(base_url, args.all, args.sources, args.latest)
    packages = filter_selected_packages(packages, args.select)

    if not packages:
        log.error("No matching packages found.")
        return 1

    verify = not args.list and not args.no_verify
    metadata: Optional[RepositoryMetadata] = None

    if args.dependencies or verify:
        metadata = load_repository_metadata(base_url)

        if metadata is None and args.dependencies:
            log.error("Repository metadata is required for dependency resolution.")
            return 1
        if metadata is None:
            log.warning("Downloads cannot be verified without repository metadata "
                        "(use --no-verify to skip this check).")

    if args.dependencies and metadata is not None:
        log.info("\n--- Resolving package dependencies ---")
        dependency_packages = resolve_dependencies(
            packages,
            metadata,
            args.platform,
            sources=args.sources,
            assume_yes=args.yes
        )

        if dependency_packages:
            log.info("\nResolved %d additional dependency package(s).", len(dependency_packages))
            packages.extend(dependency_packages)
        else:
            log.info("No additional dependencies found.")

    packages = unique_by_url(packages)

    if args.list:
        log.info("\nFound %d package(s):", len(packages))
        print_package_list(packages)
        return 0

    output_dir = Path(args.output_dir).expanduser().resolve()
    rpm_dir = output_dir / "_rpms"
    output_dir.mkdir(parents=True, exist_ok=True)
    rpm_dir.mkdir(parents=True, exist_ok=True)

    log.info("\nProcessing %d package(s).", len(packages))
    failures: list[tuple[str, str]] = []

    for idx, (name, url) in enumerate(packages, start=1):
        filename = filename_from_url(url)
        rpm_path = rpm_dir / filename
        progress = f"[{idx}/{len(packages)}]"

        checksum = metadata.checksum_for(filename) if verify and metadata is not None else None
        if verify and metadata is not None and checksum is None:
            log.warning("%s No checksum for %s in repository metadata, cannot verify it", progress, filename)

        try:
            if rpm_path.exists() and checksum and not file_matches_checksum(rpm_path, checksum):
                log.warning("%s Existing %s does not match its checksum, downloading again", progress, filename)
                rpm_path.unlink()

            if not rpm_path.exists():
                log.info("%s Downloading %s ...", progress, name)
                download_file(url, rpm_path, checksum)
            else:
                log.info("%s Already downloaded %s%s", progress, name, " (checksum OK)" if checksum else "")

            if not args.no_extract:
                log.info("%s Extracting %s ...", progress, name)
                extract_rpm(rpm_path, output_dir)
        except (RuntimeError, OSError) as exc:
            # Keep a failed RPM on disk so it can be inspected or retried.
            log.error("%s %s", progress, exc)
            failures.append((filename, str(exc).splitlines()[0]))
            continue

        if not args.keep_rpms and not args.no_extract:
            rpm_path.unlink(missing_ok=True)

    if not args.keep_rpms and not args.no_extract:
        try:
            rpm_dir.rmdir()
        except OSError:
            pass  # Not empty: failed RPMs are kept.

    succeeded = len(packages) - len(failures)
    if not args.no_extract:
        log.info("\nDone. %d of %d package(s) extracted to: %s", succeeded, len(packages), output_dir)
    else:
        log.info("\nDone. %d of %d package(s) downloaded to: %s", succeeded, len(packages), rpm_dir)

    if failures:
        log.error("%d package(s) failed:", len(failures))
        for filename, reason in failures:
            log.error("  - %s: %s", filename, reason)
        return 1

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        raise SystemExit(130)
