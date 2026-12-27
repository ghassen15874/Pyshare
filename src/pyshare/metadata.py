"""Package metadata parsing, PEP 508 markers, PEP 425 tags, and caching."""

from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass, field
from email.parser import Parser
from pathlib import Path
from typing import Iterable, Sequence
from urllib.parse import unquote, urlparse

from packaging.markers import Marker, default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import Tag, compatible_tags, cpython_tags, generic_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from pyshare.config import STORE_META_FILENAME
from pyshare.db import StorePackageRecord
from pyshare.env import EnvInfo, is_tag_set_compatible
from pyshare.exceptions import DependencyResolutionError, WheelError
from pyshare.wheel import compute_sha256, make_tag_key

METADATA_CACHE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class TargetEnvironment:
    """Target Python environment attributes used for resolution and marker checks."""

    python_version: str
    supported_tags: tuple[str, ...]
    marker_env: dict[str, str] = field(default_factory=dict)

    @property
    def python_major_minor(self) -> str:
        parts = self.python_version.split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else self.python_version

    @classmethod
    def from_env_info(cls, env_info: EnvInfo) -> TargetEnvironment:
        """Build a TargetEnvironment from an inspected Python venv."""
        env = dict(default_environment())
        env["python_full_version"] = env_info.python_version
        parts = env_info.python_version.split(".")
        if len(parts) >= 2:
            env["python_version"] = f"{parts[0]}.{parts[1]}"
        return cls(
            python_version=env_info.python_version,
            supported_tags=tuple(env_info.supported_tags),
            marker_env=env,
        )

    @classmethod
    def for_python(
        cls,
        python_version: str,
        *,
        supported_tags: Sequence[str] | None = None,
        sys_platform: str | None = None,
        platform_machine: str | None = None,
        os_name: str | None = None,
        extra_markers: dict[str, str] | None = None,
    ) -> TargetEnvironment:
        """Construct a TargetEnvironment cleanly for synthetic or cross-target evaluation."""
        env = dict(default_environment())
        env["python_full_version"] = python_version
        parts = python_version.split(".")
        if len(parts) >= 2:
            major, minor = int(parts[0]), int(parts[1])
            env["python_version"] = f"{major}.{minor}"
        else:
            major, minor = 3, 14

        if sys_platform is not None:
            env["sys_platform"] = sys_platform
        if platform_machine is not None:
            env["platform_machine"] = platform_machine
        if os_name is not None:
            env["os_name"] = os_name
        if extra_markers:
            env.update(extra_markers)

        if supported_tags is None:
            plat_str: Sequence[str] | None = None
            if platform_machine and sys_platform:
                if sys_platform == "linux":
                    plat_str = [f"manylinux_2_28_{platform_machine}", f"linux_{platform_machine}"]
                elif sys_platform == "win32":
                    plat_str = [f"win_{platform_machine}" if platform_machine != "x86_64" else "win_amd64"]
            ver = (major, minor)
            derived: list[Tag] = list(
                cpython_tags(python_version=ver, abis=[f"cp{major}{minor}"], platforms=plat_str)
            )
            derived.extend(generic_tags(interpreter=f"cp{major}{minor}", platforms=plat_str))
            derived.extend(compatible_tags(python_version=ver, platforms=plat_str))
            tags = tuple(dict.fromkeys(str(t) for t in derived))
        else:
            tags = tuple(supported_tags)

        return cls(
            python_version=python_version,
            supported_tags=tags,
            marker_env=env,
        )


@dataclass(frozen=True)
class PackageMetadata:
    """Normalized package distribution metadata for resolution and lockfiles."""

    name: str
    raw_name: str
    version: str
    tag_key: str
    wheel_tags: tuple[str, ...]
    wheel_filename: str
    wheel_sha256: str
    requires_python: str | None = None
    provides_extra: tuple[str, ...] = ()
    requires_dist: tuple[str, ...] = ()
    source: str = "wheel"  # "store" | "wheel" | "synthetic"
    source_path: str | None = None
    store_package: StorePackageRecord | None = None

    @property
    def parsed_version(self) -> Version:
        return Version(self.version)

    def declared_extras(self) -> set[str]:
        """Return all normalized extras declared via Provides-Extra or referenced in Requires-Dist."""
        extras = {canonicalize_name(ex) for ex in self.provides_extra if ex.strip()}
        for raw_req in self.requires_dist:
            try:
                req = Requirement(raw_req)
            except InvalidRequirement:
                continue
            if req.marker is None:
                continue
            # Scan AST / serialized marker tokens cleanly via string/regex match for extra == / !=
            marker_str = str(req.marker)
            for token_prefix in ('extra == "', "extra == '"):
                idx = 0
                while True:
                    pos = marker_str.find(token_prefix, idx)
                    if pos == -1:
                        break
                    qchar = token_prefix[-1]
                    start = pos + len(token_prefix)
                    end = marker_str.find(qchar, start)
                    if end != -1:
                        extras.add(canonicalize_name(marker_str[start:end]))
                        idx = end + 1
                    else:
                        break
        return extras

    def to_cache_dict(self) -> dict:
        return {
            "schema_version": METADATA_CACHE_SCHEMA_VERSION,
            "name": self.name,
            "raw_name": self.raw_name,
            "version": self.version,
            "tag_key": self.tag_key,
            "wheel_tags": list(self.wheel_tags),
            "wheel_filename": self.wheel_filename,
            "wheel_sha256": self.wheel_sha256,
            "requires_python": self.requires_python,
            "provides_extra": list(self.provides_extra),
            "requires_dist": list(self.requires_dist),
        }

    @classmethod
    def from_cache_dict(
        cls,
        data: dict,
        *,
        source: str,
        source_path: str | None = None,
        store_package: StorePackageRecord | None = None,
    ) -> PackageMetadata:
        return cls(
            name=canonicalize_name(data["name"]),
            raw_name=str(data.get("raw_name", data["name"])),
            version=str(data["version"]),
            tag_key=str(data["tag_key"]),
            wheel_tags=tuple(data.get("wheel_tags", [])),
            wheel_filename=str(data["wheel_filename"]),
            wheel_sha256=str(data["wheel_sha256"]),
            requires_python=data.get("requires_python"),
            provides_extra=tuple(data.get("provides_extra", [])),
            requires_dist=tuple(data.get("requires_dist", [])),
            source=source,
            source_path=source_path,
            store_package=store_package,
        )


def parse_requirement_strict(raw: str) -> Requirement:
    """Parse a PEP 508 requirement string and validate optional direct URL safety."""
    text = raw.strip()
    if not text:
        raise DependencyResolutionError("Empty requirement string is not valid.")
    try:
        req = Requirement(text)
    except InvalidRequirement as exc:
        raise DependencyResolutionError(f"Invalid requirement '{raw}': {exc}") from exc

    if req.url is not None:
        parsed = urlparse(req.url)
        if parsed.scheme != "file" or not unquote(parsed.path).endswith(".whl"):
            raise DependencyResolutionError(
                f"Unsupported direct URL requirement '{raw}': only local file:// .whl references are safely supported."
            )
    return req


def normalize_requirement_spec(req: Requirement) -> tuple[str, SpecifierSet, frozenset[str], Marker | None, str | None]:
    """Return normalized components of a parsed Requirement."""
    canon = canonicalize_name(req.name)
    extras = frozenset(canonicalize_name(e) for e in req.extras)
    return canon, req.specifier, extras, req.marker, req.url


def evaluate_marker(
    marker: Marker | str | None,
    target: TargetEnvironment,
    *,
    active_extras: Iterable[str] = (),
) -> bool:
    """Evaluate a PEP 508 environment marker for target environment and active extras."""
    if marker is None:
        return True
    parsed_marker = marker if isinstance(marker, Marker) else Marker(marker)
    extras_list = list(active_extras)
    if not extras_list:
        return parsed_marker.evaluate({**target.marker_env, "extra": ""})
    # Include empty extra so non-extra conditional dependencies (e.g. sys_platform) still match,
    # while dependencies gated on a specific extra only match when that extra is active.
    if parsed_marker.evaluate({**target.marker_env, "extra": ""}):
        return True
    for ex in extras_list:
        if parsed_marker.evaluate({**target.marker_env, "extra": ex}):
            return True
    return False


def is_python_compatible(
    requires_python: str | None,
    python_version: str,
    *,
    allow_prereleases: bool = False,
) -> bool:
    """Check whether a distribution's Requires-Python specifier accepts python_version."""
    if not requires_python or not requires_python.strip():
        return True
    try:
        spec = SpecifierSet(requires_python.strip())
        ver = Version(python_version)
    except (InvalidSpecifier, InvalidVersion):
        return False
    # For Requires-Python compatibility checks against an interpreter version (e.g. 3.14.0rc1),
    # PEP 440 compares numeric release if exact dev/alpha prerelease isn't excluded; allow None/True cleanly.
    if spec.contains(ver, prereleases=True if allow_prereleases else None):
        return True
    # Also accept pre-release host interpreters against standard `>=3.x` base bounds unless excluded.
    if ver.is_prerelease and spec.contains(ver.base_version):
        return True
    return False


def is_wheel_compatible_with_env(
    wheel_tags: Sequence[str], target: TargetEnvironment
) -> int | None:
    """Return lowest tag specificity rank (0 is best) if compatible with target, else None."""
    if not target.supported_tags:
        return 0
    return is_tag_set_compatible(list(wheel_tags), list(target.supported_tags))


def parse_core_metadata(raw_text: str) -> dict[str, object]:
    """Parse RFC 822 / PEP 566 core METADATA text into normalized fields."""
    msg = Parser().parsestr(raw_text)
    raw_name = (msg.get("Name") or "").strip()
    version = (msg.get("Version") or "").strip()
    requires_python = msg.get("Requires-Python")
    requires_python_clean = requires_python.strip() if requires_python and requires_python.strip() else None

    provides_extra = tuple(
        sorted(
            {
                canonicalize_name(v.strip())
                for v in msg.get_all("Provides-Extra", [])
                if v and v.strip()
            }
        )
    )
    requires_dist = tuple(
        " ".join(line.strip() for line in v.splitlines())
        for v in msg.get_all("Requires-Dist", [])
        if v and v.strip()
    )
    return {
        "name": canonicalize_name(raw_name) if raw_name else "",
        "raw_name": raw_name,
        "version": version,
        "requires_python": requires_python_clean,
        "provides_extra": provides_extra,
        "requires_dist": requires_dist,
    }


def metadata_from_wheel(
    wheel_path: Path, *, compute_digest: bool = True
) -> PackageMetadata:
    """Extract PackageMetadata directly from a wheel's .dist-info headers without full extraction."""
    if not wheel_path.is_file():
        raise WheelError(f"Wheel file does not exist: {wheel_path}")
    try:
        parsed_name, parsed_ver, _build_tag, parsed_tags = parse_wheel_filename(
            wheel_path.name
        )
    except Exception as exc:
        raise WheelError(f"Invalid wheel filename '{wheel_path.name}': {exc}") from exc

    canon_name = canonicalize_name(parsed_name)
    tag_key = make_tag_key(wheel_path.name)

    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            names = zf.namelist()
            dist_infos = sorted(
                {
                    n.split("/", 1)[0]
                    for n in names
                    if "/" in n and n.split("/", 1)[0].endswith(".dist-info")
                }
            )
            if len(dist_infos) != 1:
                raise WheelError(
                    f"Expected exactly 1 .dist-info directory in '{wheel_path.name}', found {dist_infos}"
                )
            di = dist_infos[0]
            meta_member = f"{di}/METADATA"
            wheel_member = f"{di}/WHEEL"
            if meta_member not in names or wheel_member not in names:
                raise WheelError(
                    f"Missing METADATA or WHEEL inside '{wheel_path.name}' ({di})"
                )
            core = parse_core_metadata(
                zf.read(meta_member).decode("utf-8", errors="replace")
            )
            wheel_msg = Parser().parsestr(
                zf.read(wheel_member).decode("utf-8", errors="replace")
            )
            tags = tuple(
                t.strip() for t in wheel_msg.get_all("Tag", []) if t and t.strip()
            ) or tuple(sorted(str(t) for t in parsed_tags))
    except zipfile.BadZipFile as exc:
        raise WheelError(f"Corrupt wheel archive '{wheel_path.name}': {exc}") from exc

    sha = compute_sha256(wheel_path) if compute_digest else ""
    return PackageMetadata(
        name=str(core["name"]) or canon_name,
        raw_name=str(core["raw_name"]) or parsed_name,
        version=str(core["version"]) or str(parsed_ver),
        tag_key=tag_key,
        wheel_tags=tags,
        wheel_filename=wheel_path.name,
        wheel_sha256=sha,
        requires_python=core["requires_python"],  # type: ignore[arg-type]
        provides_extra=core["provides_extra"],  # type: ignore[arg-type]
        requires_dist=core["requires_dist"],  # type: ignore[arg-type]
        source="wheel",
        source_path=str(wheel_path.resolve()),
    )


def metadata_from_store_entry(store_pkg: StorePackageRecord) -> PackageMetadata:
    """Load PackageMetadata lazily from a central store entry without mutating the store."""
    entry_dir = Path(store_pkg.store_path)
    meta_json_path = entry_dir / STORE_META_FILENAME
    store_meta: dict = {}
    if meta_json_path.is_file():
        try:
            store_meta = json.loads(meta_json_path.read_text(encoding="utf-8"))
        except Exception:
            store_meta = {}

    requires_python: str | None = store_meta.get("requires_python")
    provides_extra: tuple[str, ...] = tuple(store_meta.get("provides_extra", []))
    requires_dist_val = store_meta.get("requires_dist")

    if requires_dist_val is not None and "requires_python" in store_meta:
        return PackageMetadata(
            name=store_pkg.name,
            raw_name=store_meta.get("raw_name", store_pkg.name),
            version=store_pkg.version,
            tag_key=store_pkg.tag_key,
            wheel_tags=tuple(store_pkg.wheel_tags),
            wheel_filename=store_pkg.wheel_filename,
            wheel_sha256=store_pkg.wheel_sha256,
            requires_python=requires_python,
            provides_extra=provides_extra,
            requires_dist=tuple(str(r) for r in requires_dist_val),
            source="store",
            source_path=store_pkg.store_path,
            store_package=store_pkg,
        )

    files_root = entry_dir / "files"
    if files_root.is_dir():
        for cand in sorted(files_root.glob("*.dist-info/METADATA")):
            core = parse_core_metadata(cand.read_text(encoding="utf-8", errors="replace"))
            return PackageMetadata(
                name=store_pkg.name,
                raw_name=str(core["raw_name"]) or store_pkg.name,
                version=store_pkg.version,
                tag_key=store_pkg.tag_key,
                wheel_tags=tuple(store_pkg.wheel_tags),
                wheel_filename=store_pkg.wheel_filename,
                wheel_sha256=store_pkg.wheel_sha256,
                requires_python=core["requires_python"],  # type: ignore[arg-type]
                provides_extra=core["provides_extra"],  # type: ignore[arg-type]
                requires_dist=core["requires_dist"],  # type: ignore[arg-type]
                source="store",
                source_path=store_pkg.store_path,
                store_package=store_pkg,
            )

    return PackageMetadata(
        name=store_pkg.name,
        raw_name=store_pkg.name,
        version=store_pkg.version,
        tag_key=store_pkg.tag_key,
        wheel_tags=tuple(store_pkg.wheel_tags),
        wheel_filename=store_pkg.wheel_filename,
        wheel_sha256=store_pkg.wheel_sha256,
        requires_python=None,
        provides_extra=(),
        requires_dist=(),
        source="store",
        source_path=store_pkg.store_path,
        store_package=store_pkg,
    )


class MetadataIndex:
    """In-memory + SHA-256 disk cache preventing repeated wheel zip opens and metadata parses."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = cache_dir
        self._by_sha: dict[str, PackageMetadata] = {}
        self._by_file_stat: dict[tuple[str, int, int], PackageMetadata] = {}

    def _disk_cache_path(self, wheel_sha256: str) -> Path | None:
        if self.cache_dir is None or not wheel_sha256:
            return None
        return self.cache_dir / f"{wheel_sha256}.json"

    def get_wheel_metadata(self, wheel_path: Path) -> PackageMetadata:
        resolved = wheel_path.resolve()
        st = resolved.stat()
        stat_key = (str(resolved), st.st_size, st.st_mtime_ns)
        cached = self._by_file_stat.get(stat_key)
        if cached is not None:
            return cached

        sha = compute_sha256(resolved)
        by_sha = self._by_sha.get(sha)
        if by_sha is not None:
            wrapped = PackageMetadata(
                name=by_sha.name,
                raw_name=by_sha.raw_name,
                version=by_sha.version,
                tag_key=by_sha.tag_key,
                wheel_tags=by_sha.wheel_tags,
                wheel_filename=resolved.name,
                wheel_sha256=sha,
                requires_python=by_sha.requires_python,
                provides_extra=by_sha.provides_extra,
                requires_dist=by_sha.requires_dist,
                source="wheel",
                source_path=str(resolved),
            )
            self._by_file_stat[stat_key] = wrapped
            return wrapped

        disk_path = self._disk_cache_path(sha)
        if disk_path is not None and disk_path.is_file():
            try:
                raw = json.loads(disk_path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw, dict)
                    and raw.get("schema_version") == METADATA_CACHE_SCHEMA_VERSION
                    and raw.get("wheel_sha256") == sha
                ):
                    loaded = PackageMetadata.from_cache_dict(
                        raw, source="wheel", source_path=str(resolved)
                    )
                    self._by_sha[sha] = loaded
                    self._by_file_stat[stat_key] = loaded
                    return loaded
            except Exception:
                pass

        meta = metadata_from_wheel(resolved, compute_digest=False)
        meta = PackageMetadata(
            name=meta.name,
            raw_name=meta.raw_name,
            version=meta.version,
            tag_key=meta.tag_key,
            wheel_tags=meta.wheel_tags,
            wheel_filename=meta.wheel_filename,
            wheel_sha256=sha,
            requires_python=meta.requires_python,
            provides_extra=meta.provides_extra,
            requires_dist=meta.requires_dist,
            source="wheel",
            source_path=str(resolved),
        )
        self._by_sha[sha] = meta
        self._by_file_stat[stat_key] = meta

        if disk_path is not None:
            try:
                disk_path.parent.mkdir(parents=True, exist_ok=True)
                disk_path.write_text(
                    json.dumps(meta.to_cache_dict(), sort_keys=True),
                    encoding="utf-8",
                )
            except OSError:
                pass

        return meta

    def get_store_metadata(self, store_pkg: StorePackageRecord) -> PackageMetadata:
        sha = store_pkg.wheel_sha256
        cached = self._by_sha.get(sha)
        if cached is not None and cached.store_package is not None and cached.store_package.store_path == store_pkg.store_path:
            return cached

        meta = metadata_from_store_entry(store_pkg)
        if sha:
            self._by_sha[sha] = meta
        return meta

    def clear(self) -> None:
        self._by_sha.clear()
        self._by_file_stat.clear()
