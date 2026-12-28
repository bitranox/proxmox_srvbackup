"""Config backup when a file disappears while tar reads (real GNU tar).

pmxcfs status files such as ``/etc/pve/nodes/<node>/lrm_status.tmp.<pid>`` live
for milliseconds, so tar can list one and find it gone. tar then exits 1 with an
otherwise complete archive. ``TAR_OPTIONS`` makes tar run a script after the
first records, which removes the second file at a fixed point instead of by luck.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from proxmox_srvbackup.adapters.backup.config_backup import backup_config
from proxmox_srvbackup.adapters.backup.orchestrator import backup_server
from proxmox_srvbackup.domain.behaviors import build_summary_report
from proxmox_srvbackup.domain.enums import BackupType
from proxmox_srvbackup.domain.errors import SSHConnectionError
from proxmox_srvbackup.domain.models import BackupSummary, ServerConfig

if TYPE_CHECKING:
    from collections.abc import Callable

    from lib_layered_config import Config


def _has_gnu_tar() -> bool:
    if os.name != "posix" or shutil.which("tar") is None:
        return False
    version = subprocess.run(["tar", "--version"], capture_output=True, text=True, check=False)  # noqa: S607
    return "GNU tar" in version.stdout


pytestmark = pytest.mark.skipif(not _has_gnu_tar(), reason="the archives are made by GNU tar, which this host lacks")

LOCAL = ServerConfig(name="node", hostname="node.example.com", zfs_pool="rpool", is_local=True)
REMOTE = ServerConfig(name="node", hostname="node.example.com", zfs_pool="rpool")


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """A folder with a file large enough to pass tar's first checkpoint, then a small one."""
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "a_big").write_bytes(os.urandom(2 << 20))
    (folder / "b_status.tmp").write_text("x", encoding="utf-8")
    (folder / "c_last").write_text("last", encoding="utf-8")
    return folder


@pytest.fixture
def ssh_runs_locally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An ``ssh`` on PATH that runs the remote command (its last argument) on this host."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "ssh", 'for last; do :; done\nexec sh -c "$last"')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _during_tar(monkeypatch: pytest.MonkeyPatch, script: Path) -> None:
    monkeypatch.setenv("TAR_OPTIONS", f"--sort=name --checkpoint=50 --checkpoint-action=exec={script}")


def _backup(server: ServerConfig, source: Path, dest: Path, *, retention_count: int = 3) -> str:
    return backup_config(
        server,
        backup_dir=dest,
        config_paths=[str(source), "/does-not-exist-on-this-node"],
        exclude_patterns=[],
        ssh_key="/key",
        retention_count=retention_count,
    )


def _archives(dest: Path) -> list[Path]:
    return sorted((dest / "node" / "configs").iterdir())


@pytest.mark.usefixtures("ssh_runs_locally")
@pytest.mark.parametrize("server", [LOCAL, REMOTE], ids=["local", "ssh"])
def test_vanished_file_keeps_the_archive_and_names_the_file(
    server: ServerConfig,
    source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _during_tar(monkeypatch, _script(tmp_path / "vanish", f"rm -f {source}/b_status.tmp"))

    with caplog.at_level(logging.WARNING):
        warning = _backup(server, source, tmp_path / "dest")

    assert "b_status.tmp: File removed before we read it" in warning
    assert "does-not-exist-on-this-node" not in warning
    assert "\n" not in warning
    assert warning in caplog.text
    (archive,) = _archives(tmp_path / "dest")
    with tarfile.open(archive) as tar:
        names = [Path(name).name for name in tar.getnames()]
    assert "a_big" in names
    assert "c_last" in names
    assert "b_status.tmp" not in names


def test_undisturbed_backup_has_no_warning(source: Path, tmp_path: Path) -> None:
    assert _backup(LOCAL, source, tmp_path / "dest") == ""
    assert len(_archives(tmp_path / "dest")) == 1


def test_a_fatal_tar_error_still_fails_with_its_reason(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAR_OPTIONS", "--no-such-option")

    with pytest.raises(SSHConnectionError, match=r"exited with code \d+: .*unrecognized option"):
        _backup(LOCAL, source, tmp_path / "dest")

    assert _archives(tmp_path / "dest") == []


@pytest.mark.usefixtures("ssh_runs_locally")
def test_exit_1_without_an_archive_fails_and_prunes_nothing(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disabled login shell exits 1 too, and prints its refusal where the archive belongs."""
    _script(tmp_path / "bin" / "ssh", "echo 'This account is currently not available.'\nexit 1")
    configs = tmp_path / "dest" / "node" / "configs"
    configs.mkdir(parents=True)
    older = [configs / f"backup_config_node_2026-01-0{day}_00-00-00.tar.gz" for day in (1, 2)]
    for path in older:
        path.write_bytes(b"older")

    with pytest.raises(SSHConnectionError, match="no archive"):
        _backup(REMOTE, source, tmp_path / "dest", retention_count=1)

    assert _archives(tmp_path / "dest") == older


def test_the_summary_mail_shows_the_warning_and_the_server_stays_ok(
    source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_factory: Callable[[dict[str, Any]], Config],
) -> None:
    _during_tar(monkeypatch, _script(tmp_path / "vanish", f"rm -f {source}/b_status.tmp"))
    config = config_factory(
        {"backup": {"backup_base_dir": str(tmp_path / "dest"), "config_paths": {"paths": [str(source)]}}}
    )

    result = backup_server(LOCAL, config=config, backup_types=BackupType.CONFIG)
    report = build_summary_report(BackupSummary(results=(result,)))

    assert result.config_ok is True
    assert "b_status.tmp: File removed before we read it" in result.config_warning
    assert f"    config warning: {result.config_warning}" in report
