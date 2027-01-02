"""Pod bundle inspection, receipt reading, default preferences, and OS-only refusal. Standard library only.

It never imports the Pod package, so it runs before the package is loaded, and it never reads
or writes the state directory. Installation and updates are performed solely by OS.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import unicodedata

OS_RECEIPT_SCHEMA = "os-pod-install/v1"
OS_LAUNCHER_MARKER = "# os-pod-launcher/v1"
OS_REPAIR = "sudo omctl host update apply"
_OS_ONLY_MESSAGE = f"Pod is managed by OS; repair or update it via OS: {OS_REPAIR}"
# The bundle is derived from the skill directory: these kinds of file, plus VERSION.
BUNDLE_SUFFIXES = (".py", ".md", ".json", ".yaml")
REGISTRY = "models/registry.json"
NEVER_DEFAULT = ("ultra",)
ROUTE = re.compile(r"[a-z][a-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9._-]*/[a-z][a-z0-9_-]*")
_YAML_SCALAR_NON_STRING = frozenset({"", "null", "~", "Null", "NULL", "true", "True", "false", "False"})


def yaml_string(value: str) -> str:
    """Encode a plain string so yamlsubset.scalar() always reads it back as a str."""
    if (value in _YAML_SCALAR_NON_STRING or re.fullmatch(r"-?\d+", value)
            or value != value.strip() or value[0] in "[{&*!|>%@`'\"" or "#" in value):
        return f"'{value}'"
    return value


class InstallError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _clean(value: object) -> str:
    """Strip control, format and surrogate characters before anything is printed."""
    text = str(value)
    if text.isascii() and text.isprintable():
        return text
    return "".join(char for char in text if unicodedata.category(char) not in ("Cc", "Cf", "Cs"))


def _failure(message: str, code: int) -> None:
    for line in (
        _clean(message),
        "State: No installation action was accepted. Existing agent sessions and workers are unchanged.",
        f"Next: Repair or update Pod via OS: {OS_REPAIR}",
        f"Exit code: {code}",
    ):
        print("pod-install: " + line, file=sys.stderr, flush=True)


# Locations, the derived bundle and the receipt.

def _absolute_env(name: str, fallback: Path) -> Path:
    raw = os.environ.get(name, str(fallback))
    if not raw or len(raw) > 4096 or "\x00" in raw:
        raise InstallError(1, f"{name} must be an absolute directory path")
    path = Path(raw)
    if not path.is_absolute() or (path.exists() and not path.is_dir()):
        raise InstallError(1, f"{name} must be an absolute directory path")
    return path


def _data_home(home: Path) -> Path:
    return _absolute_env("XDG_DATA_HOME", home / ".local/share") / "pod"


def _paths() -> dict[str, Path]:
    """Where everything lives. Reading these places refuses nothing."""
    home = Path.home()
    if not home.is_absolute():
        raise InstallError(1, "HOME must be absolute")
    config = _absolute_env("POD_CONFIG_HOME", _absolute_env("XDG_CONFIG_HOME", home / ".config") / "pod")
    claude = _absolute_env("CLAUDE_CONFIG_DIR", home / ".claude")
    codex = _absolute_env("CODEX_HOME", home / ".agents")
    return {"home": home, "data": _data_home(home), "config": config, "claude": claude, "codex": codex,
            "canonical": home / ".agents/skills/pod", "launcher": home / ".local/bin/pod"}


def bundle_files(root: Path) -> list[str]:
    """Relative names of the bundle's files, read from the directory itself."""
    names = []
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [name for name in subdirs if name != "__pycache__"]
        names += [(Path(directory) / name).relative_to(root).as_posix() for name in files
                  if name == "VERSION" or name.endswith(BUNDLE_SUFFIXES)]
    return sorted(names)


def bundle_digest(root: Path) -> str:
    """One digest over every bundle file's name and bytes, the same for a linked or copied VERSION."""
    names = bundle_files(root)
    if "SKILL.md" not in names or "VERSION" not in names:
        raise InstallError(1, "Not a Pod bundle")
    digest = hashlib.sha256()
    for name in names:
        data = (root / name).read_bytes()
        digest.update(name.encode() + b"\0" + len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def optional_digest(root: Path) -> str | None:
    try:
        return bundle_digest(root) if root.is_dir() else None
    except (OSError, InstallError):
        return None


def receipt_path() -> Path:
    """The receipt's own location. No other place can keep it from being read."""
    return _data_home(Path.home()) / "install.json"


def _valid_os_release(value: object) -> bool:
    return (isinstance(value, dict) and bool(re.fullmatch(r"\d+\.\d+\.\d+", str(value.get("version", ""))))
            and all(re.fullmatch(r"[0-9a-f]{40}", str(value.get(k, ""))) for k in ("commit", "tree"))
            and bool(re.fullmatch(r"[0-9a-f]{64}", str(value.get("manifest_digest", "")))))


def is_os_managed(path: Path | None = None) -> bool:
    """Whether the receipt marks OS ownership (independent of skill discovery)."""
    try:
        target = receipt_path() if path is None else path
        value = (json.loads(target.read_text(encoding="utf-8"))
                 if not target.is_symlink() and target.is_file() and target.stat().st_size <= 64 * 1024 else None)
    except (InstallError, OSError, UnicodeError, ValueError):
        return False
    return isinstance(value, dict) and (value.get("schema") == OS_RECEIPT_SCHEMA or value.get("managed_by") == "os")


def read_receipt(path: Path) -> dict | None:
    if path.is_symlink():
        raise InstallError(1, "Installation receipt is redirected")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 64 * 1024:
        raise InstallError(1, "Installation receipt is unsafe")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise InstallError(1, "Installation receipt is unreadable") from exc
    target = value.get("target") if isinstance(value, dict) else None
    previous = value.get("previous") if isinstance(value, dict) else None
    schema = value.get("schema") if isinstance(value, dict) else None
    valid_schema = (schema == "pod-install/v1"
                    or (schema == OS_RECEIPT_SCHEMA and value.get("managed_by") == "os"
                        and _valid_os_release(value.get("os_release"))))
    if (not isinstance(value, dict) or not valid_schema
            or value.get("status") not in ("installing", "installed") or not isinstance(target, dict)
            or not re.fullmatch(r"\d+\.\d+\.\d+", str(target.get("version", "")))
            or not re.fullmatch(r"[0-9a-f]{64}", str(target.get("digest", "")))
            or (previous is not None and (not isinstance(previous, dict)
                                          or not re.fullmatch(r"[0-9a-f]{64}", str(previous.get("digest", "")))))):
        raise InstallError(1, "Installation receipt has an unsupported schema")
    return value


def _python() -> Path:
    return Path(getattr(sys, "_base_executable", None) or sys.executable)


def launcher_owned(path: Path, digests: set) -> dict:
    """Whether the launcher is the file recorded: its bytes match a known launcher digest."""
    if path.is_symlink():
        return {"owned": False, "reason": "symlink"}
    if not path.exists():
        return {"owned": False, "reason": "missing"}
    if not path.is_file() or path.stat().st_size > 16 * 1024:
        return {"owned": False, "reason": "foreign"}
    owned = hashlib.sha256(path.read_bytes()).hexdigest() in digests
    return {"owned": owned, "reason": "owned" if owned else "foreign"}


def duplicates(paths: dict[str, Path]) -> list[str]:
    canonical = paths["canonical"].resolve(strict=False)
    found = []
    for path in dict.fromkeys((paths["codex"] / "skills/pod", paths["home"] / ".codex/skills/pod",
                               paths["home"] / ".claude/skills/pod")):
        if path in (paths["canonical"], paths["claude"] / "skills/pod"):
            continue
        if (path.exists() or path.is_symlink()) and path.resolve(strict=False) != canonical:
            found.append(str(path))
    return found


# Preferences: initial seed built from shipped registry.json.

def default_preferences(source_bundle: Path, *, include_routes: bool = True) -> bytes:
    """Build initial preferences from `registry.json`: the single shipped default source.

    When `include_routes` is True (first install), each registry route except `NEVER_DEFAULT`
    efforts is enabled. When False (explicit edit creating a missing file), `routes: {}` is
    written so only the person's explicit edit enables a route.
    """
    routes: list[str] = []
    review_agents: list[str] | None = None
    profiles: dict[str, str] = {}
    default_profiles: dict[str, str] = {}
    try:
        registry = json.loads((source_bundle / REGISTRY).read_text(encoding="utf-8"))
        if include_routes:
            for model in registry["models"]:
                routes += [f"{model['agent']}/{model['id']}/{effort}" for effort in model["efforts"]
                           if effort not in NEVER_DEFAULT]
            if any(not ROUTE.fullmatch(route) for route in routes) or len(set(routes)) != len(routes):
                routes = []
        defaults = registry.get("defaults")
        if isinstance(defaults, dict):
            raw_review = defaults.get("review_agents")
            if isinstance(raw_review, list) and all(isinstance(a, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", a) for a in raw_review):
                review_agents = raw_review
            raw_profiles = defaults.get("profiles")
            if isinstance(raw_profiles, dict) and all(
                isinstance(k, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", k)
                and isinstance(v, str) and len(v.split()) >= 2
                and re.sub(r"\+mcp(:(none|readonly|full))?$", "", v.split()[0]) in ("implement", "review", "investigate")
                for k, v in raw_profiles.items()
            ):
                profiles = dict(raw_profiles)
            raw_defaults = defaults.get("default_profiles")
            if isinstance(raw_defaults, dict) and all(
                k in ("implement", "review", "investigate") and isinstance(v, str) and v in profiles
                and re.sub(r"\+mcp(:(none|readonly|full))?$", "", profiles[v].split()[0]) == k
                for k, v in raw_defaults.items()
            ):
                default_profiles = dict(raw_defaults)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        routes, review_agents, profiles, default_profiles = [], None, {}, {}
    lines = ["schema: pod/v2", "routes:" if routes else "routes: {}", *(f"  {route}: enabled" for route in routes),
             "preferred: null", "pinned: null", "merge_authorization: person"]
    if review_agents is not None:
        lines.append("review_agents: [" + ", ".join(review_agents) + "]")
    if default_profiles:
        lines.append("default_profiles:")
        lines += [f"  {role}: {yaml_string(name)}" for role, name in default_profiles.items()]
    if profiles:
        lines.append("profiles:")
        lines += [f"  {name}: {spec}" for name, spec in profiles.items()]
    return ("\n".join(lines) + "\n").encode()


def install(stage: Path | None = None) -> int:
    """Standalone installation is refused; OS supplies and updates Pod."""
    raise InstallError(2, _OS_ONLY_MESSAGE)


def update() -> int:
    """Standalone update is refused; OS supplies and updates Pod."""
    raise InstallError(2, _OS_ONLY_MESSAGE)


def main(argv: list[str] | None = None) -> int:
    """Refuse every standalone install/update invocation unconditionally and name the OS command."""
    try:
        raise InstallError(2, _OS_ONLY_MESSAGE)
    except InstallError as exc:
        _failure(str(exc), exc.code)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
