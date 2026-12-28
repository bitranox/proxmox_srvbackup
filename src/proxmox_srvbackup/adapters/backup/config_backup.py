"""Configuration backup adapter — pull config archives from remote servers.

Connects to a remote Proxmox server via SSH, creates a tar archive of
configuration files on the fly, and streams it directly to a local file.
No temporary files are created on the remote server.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from proxmox_srvbackup.adapters.ssh.commands import (
    local_pipe_to_file,
    ssh_pipe_to_file,
)
from proxmox_srvbackup.domain.behaviors import (
    build_config_filename,
    build_timestamp,
)
from proxmox_srvbackup.domain.errors import SSHConnectionError

from .retention import apply_retention

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from proxmox_srvbackup.domain.models import ServerConfig

logger = logging.getLogger(__name__)

# GNU tar's "some files differ". With --ignore-failed-read it means that a listed
# file was gone before tar read it; the archive is complete apart from that file.
_TAR_FILES_DIFFER = 1
_GZIP_MAGIC = b"\x1f\x8b"
_MAX_REPORTED_LINES = 5
# One path list serves every node type, so paths a node lacks are expected.
_EXPECTED_TAR_MESSAGES = (": Cannot stat: No such file or directory", "from member names", "from hard link targets")


def _build_tar_command(config_paths: Sequence[str], exclude_patterns: Sequence[str]) -> str:
    """Build the remote tar command string.

    ``LC_ALL=C`` because `_summarize_tar_messages` matches tar's English wording.
    """
    excludes = " ".join(f"--exclude={p}" for p in exclude_patterns)
    paths = " ".join(config_paths)
    return f"LC_ALL=C tar --hard-dereference --ignore-failed-read -czf - {excludes} {paths}"


def _summarize_tar_messages(stderr: str) -> str:
    """Return tar's noteworthy messages on one line, for a log entry and the summary mail.

    Example:
        >>> _summarize_tar_messages(
        ...     "tar: Removing leading `/' from member names\\n"
        ...     "tar: /etc/a: Warning: Cannot stat: No such file or directory\\n"
        ...     "tar: /etc/b: File removed before we read it\\n"
        ... )
        'tar: /etc/b: File removed before we read it'
    """
    lines = [line.strip() for line in stderr.splitlines()]
    notable = [line for line in lines if line and not line.endswith(_EXPECTED_TAR_MESSAGES)]
    hidden = len(notable) - _MAX_REPORTED_LINES
    more = [f"({hidden} more)"] if hidden > 0 else []
    return "; ".join([*notable[:_MAX_REPORTED_LINES], *more])


def _require_gzip(path: Path, server: ServerConfig, reason: str) -> None:
    """Delete the file and raise unless it is gzip data.

    tar is not the only program that exits 1: a disabled login shell does too,
    and writes its refusal to stdout. Accepting that would let retention delete
    a good archive in exchange for a line of text.
    """
    with path.open("rb") as handle:
        magic = handle.read(len(_GZIP_MAGIC))
    if magic != _GZIP_MAGIC:
        path.unlink()
        raise SSHConnectionError(f"Config backup of {server.hostname} exited with code 1 and sent no archive: {reason}")


def backup_config(  # noqa: PLR0913
    server: ServerConfig,
    *,
    backup_dir: Path,
    config_paths: Sequence[str],
    exclude_patterns: Sequence[str],
    ssh_key: str,
    ssh_user: str = "root",
    ssh_timeout: int = 15,
    retention_count: int = 3,
    dry_run: bool = False,
) -> str:
    """Pull configuration backup from a Proxmox server.

    Streams a tar archive of configuration files from the remote server
    directly to a local file via SSH pipe.

    Args:
        server: Target server configuration.
        backup_dir: Base directory for backups (e.g. /mnt/zpool-ssd/px-node-backups).
        config_paths: Paths to include in the tar archive.
        exclude_patterns: Paths to exclude from the tar archive.
        ssh_key: Path to SSH private key for this server.
        ssh_user: SSH user for remote connection.
        ssh_timeout: SSH connection timeout in seconds.
        retention_count: Number of backup files to retain.
        dry_run: If True, log actions without executing.

    Returns:
        A warning naming the files that disappeared while tar was reading, or
        an empty string. The archive is kept in both cases.

    Raises:
        SSHConnectionError: If SSH connection or tar command fails.
        RetentionError: If old backup files cannot be pruned.
    """
    timestamp = build_timestamp()
    filename = build_config_filename(server.name, timestamp)
    dest_dir = backup_dir / server.name / "configs"
    dest_path = dest_dir / filename
    tar_cmd = _build_tar_command(config_paths, exclude_patterns)

    if dry_run:
        logger.info("[DRY-RUN] Would backup config from %s to %s", server.hostname, dest_path)
        logger.info("[DRY-RUN] Remote command: %s", tar_cmd)
        return ""

    logger.info("Backing up config from %s to %s", server.hostname, dest_path)

    if server.is_local:
        outcome = local_pipe_to_file(
            tar_cmd,
            dest_path,
            accepted_exit_codes=(0, _TAR_FILES_DIFFER),
            clean_stderr=_summarize_tar_messages,
        )
    else:
        outcome = ssh_pipe_to_file(
            server.hostname,
            tar_cmd,
            dest_path,
            ssh_key=ssh_key,
            user=ssh_user,
            timeout=ssh_timeout,
            accepted_exit_codes=(0, _TAR_FILES_DIFFER),
            clean_stderr=_summarize_tar_messages,
        )

    warning = ""
    if outcome.returncode == _TAR_FILES_DIFFER:
        _require_gzip(dest_path, server, outcome.stderr)
        warning = outcome.stderr or "tar exited with code 1 without a reason"
        logger.warning("Config backup for %s kept with a warning: %s", server.name, warning)
    elif outcome.stderr:
        logger.debug("tar messages for %s: %s", server.name, outcome.stderr)

    file_size = dest_path.stat().st_size
    logger.info("Config backup for %s complete: %s (%.1f MB)", server.name, dest_path, file_size / 1_048_576)

    apply_retention(dest_dir, pattern="backup_config_*.tar.gz", keep=retention_count)
    return warning


__all__ = ["backup_config"]
