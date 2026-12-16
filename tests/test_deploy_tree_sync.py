from pathlib import Path

from scripts.sync_deployment_tree import sync_tree


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_sync_preserves_secrets_and_runtime_data_and_can_restore_source(tmp_path):
    target = tmp_path / "deployment"
    source = tmp_path / "candidate"
    snapshot = tmp_path / "snapshot"
    target.mkdir()
    source.mkdir()
    snapshot.mkdir()

    _write(target / "app.py", "stable app")
    _write(target / "old_module.py", "old code")
    _write(target / ".env", "private config")
    _write(target / "encryption.key", "private key")
    _write(target / "service-account-key.json", "private service account")
    _write(target / "instance" / "devices.sqlite3", "live database")
    _write(target / "backups" / "backup.tar.gz", "live backup")
    _write(target / ".deploy-state" / "current-tag", "stable-sha")
    _write(target / ".deploy-state" / "blocked-start", "no stable release")
    _write(target / ".git" / "config", "deployment git metadata")
    _write(target / ".tools" / "tool", "local tool")
    _write(target / "release-bundles" / "release.zip", "private release")

    sync_tree(target, snapshot)

    assert (snapshot / "app.py").read_text(encoding="utf-8") == "stable app"
    assert not (snapshot / ".env").exists()
    assert not (snapshot / "service-account-key.json").exists()
    assert not (snapshot / "instance").exists()
    assert not (snapshot / ".deploy-state").exists()

    _write(source / "app.py", "candidate app")
    _write(source / "new_module.py", "new code")
    sync_tree(source, target)

    assert (target / "app.py").read_text(encoding="utf-8") == "candidate app"
    assert (target / "new_module.py").exists()
    assert not (target / "old_module.py").exists()
    assert (target / ".env").read_text(encoding="utf-8") == "private config"
    assert (target / "encryption.key").read_text(encoding="utf-8") == "private key"
    assert (target / "service-account-key.json").read_text(
        encoding="utf-8"
    ) == "private service account"
    assert (target / "instance" / "devices.sqlite3").exists()
    assert (target / "backups" / "backup.tar.gz").exists()
    assert (target / ".deploy-state" / "current-tag").read_text(
        encoding="utf-8"
    ) == "stable-sha"
    assert (target / ".deploy-state" / "blocked-start").exists()
    assert (target / ".git" / "config").exists()
    assert (target / ".tools" / "tool").exists()
    assert (target / "release-bundles" / "release.zip").exists()

    sync_tree(snapshot, target)

    assert (target / "app.py").read_text(encoding="utf-8") == "stable app"
    assert (target / "old_module.py").exists()
    assert not (target / "new_module.py").exists()
    assert (target / ".env").read_text(encoding="utf-8") == "private config"
    assert (target / "instance" / "devices.sqlite3").exists()
    assert (target / ".deploy-state" / "current-tag").read_text(
        encoding="utf-8"
    ) == "stable-sha"
    assert (target / ".deploy-state" / "blocked-start").exists()
