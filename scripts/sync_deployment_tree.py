"""Copy a release tree while preserving server-only secrets and state."""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

PRESERVED_ROOTS = {
    ".env",
    "encryption.key",
    "service-account-key.json",
    "instance",
    "backups",
    "logs",
    ".deploy-state",
    ".git",
    ".venv",
    ".tools",
    ".pytest_cache",
    "release-bundles",
    "public-url",
}


def _is_preserved(relative_path: Path) -> bool:
    return bool(relative_path.parts) and relative_path.parts[0] in PRESERVED_ROOTS


def _entries(root: Path) -> list[Path]:
    result: list[Path] = []
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        relative_current = current_path.relative_to(root)
        kept_directories = []
        for name in directories:
            relative = relative_current / name
            if _is_preserved(relative):
                continue
            path = current_path / name
            result.append(relative)
            if not path.is_symlink():
                kept_directories.append(name)
        directories[:] = kept_directories
        for name in files:
            relative = relative_current / name
            if not _is_preserved(relative):
                result.append(relative)
    return result


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def sync_tree(source: Path, destination: Path) -> None:
    """Mirror non-preserved source entries into destination, deleting stale code."""
    source = source.resolve(strict=True)
    destination = destination.resolve(strict=True)
    if (
        source == destination
        or source in destination.parents
        or destination in source.parents
    ):
        raise ValueError(
            "Source and destination must be separate, non-nested directories"
        )

    source_entries = _entries(source)
    source_set = set(source_entries)

    # Remove files left by an older release, but never touch server data or secrets.
    destination_entries = _entries(destination)
    for relative in sorted(
        destination_entries,
        key=lambda entry: (len(entry.parts), str(entry)),
        reverse=True,
    ):
        if relative not in source_set:
            _remove(destination / relative)

    # Directories are created before their children. Symlinks are copied as links.
    for relative in sorted(
        source_entries, key=lambda entry: (len(entry.parts), str(entry))
    ):
        source_path = source / relative
        destination_path = destination / relative
        if source_path.is_symlink():
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            if destination_path.exists() or destination_path.is_symlink():
                _remove(destination_path)
            destination_path.symlink_to(
                os.readlink(source_path), target_is_directory=source_path.is_dir()
            )
        elif source_path.is_dir():
            if destination_path.is_symlink() or (
                destination_path.exists() and not destination_path.is_dir()
            ):
                _remove(destination_path)
            destination_path.mkdir(parents=True, exist_ok=True)
            shutil.copystat(source_path, destination_path, follow_symlinks=False)
        else:
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            if destination_path.is_symlink() or destination_path.is_dir():
                _remove(destination_path)
            shutil.copy2(source_path, destination_path, follow_symlinks=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    sync_tree(args.source, args.destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
