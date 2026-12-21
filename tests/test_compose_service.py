import os
from pathlib import Path
import shutil
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compose-service.sh"


@pytest.fixture
def service(tmp_path):
    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    bash = (
        str(git_bash)
        if os.name == "nt" and git_bash.is_file()
        else shutil.which("bash")
    )
    if not bash:
        pytest.skip("Bash is required")

    (tmp_path / "scripts").mkdir()
    (tmp_path / "test-bin").mkdir()
    (tmp_path / ".deploy-state").mkdir()
    shutil.copyfile(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    (tmp_path / "test-bin" / "docker").write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == "image inspect "* ]]; then\n'
        '    [[ "$3" == "ctop-middleware:verified-release" && "${MISSING_IMAGE:-0}" == 0 ]]\n'
        "else\n"
        '    printf "%s|%s\\n" "${IMAGE_TAG:-}" "$*"\n'
        "fi\n",
        encoding="utf-8",
        newline="\n",
    )

    def run(command, tag=None, missing_image=False):
        if tag is not None:
            (tmp_path / ".deploy-state" / "current-tag").write_text(
                tag + "\n", encoding="utf-8", newline="\n"
            )
        return subprocess.run(
            [
                bash,
                "-c",
                'chmod +x test-bin/docker && export PATH="$PWD/test-bin:$PATH" && exec bash scripts/compose-service.sh "$1"',
                "_",
                command,
            ],
            cwd=tmp_path,
            env={
                **os.environ,
                "IMAGE_TAG": "unverified",
                "MISSING_IMAGE": str(int(missing_image)),
            },
            capture_output=True,
            text=True,
            timeout=15,
        )

    return run


def test_boot_uses_the_verified_image(service):
    result = service("up", tag="verified-release")
    assert result.returncode == 0, result.stderr
    assert (
        result.stdout.strip()
        == "verified-release|compose up -d --remove-orphans --no-build --pull never"
    )


def test_missing_verified_image_does_not_start_a_replacement(service):
    result = service("up", tag="verified-release", missing_image=True)
    assert result.returncode == 1
    assert "verified image" in result.stderr
    assert not result.stdout


def test_invalid_tag_blocks_start_but_allows_stop(service):
    result = service("up", tag="wrong tag")
    assert result.returncode == 1
    assert "Invalid image tag" in result.stderr
    stopped = service("down")
    assert stopped.returncode == 0, stopped.stderr
    assert stopped.stdout.strip().endswith("|compose down")


def test_first_manual_start_defaults_to_local(service):
    result = service("up")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "local|compose up -d --remove-orphans"
