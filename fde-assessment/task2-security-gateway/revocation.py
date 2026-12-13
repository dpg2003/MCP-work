"""Revoke individual subjects' tokens without rotating the signing secret.

Tokens live for up to 24 hours and carry no id, so before this the only way
to cut off one leaked or departed identity was to rotate the secret, which
logs *everyone* out. A revocation file lists subjects whose tokens are
refused, however valid their signature:

    # one subject per line; blank lines and '#' comments are ignored
    reader@example.com
    contractor-7

Point ``GATEWAY_REVOCATION_FILE`` at it. The file is re-read whenever its
modification time or size changes, so edits take effect on the next request
without a restart. Removing a line reinstates that subject.

Failure behaviour: a configured file that is missing at startup stops the
gateway (a typo in the path must not silently disable revocation). If it
disappears or becomes unreadable later, the last successfully loaded list stays
in force and a warning is logged, rather than either refusing every token or
quietly reinstating every revoked one.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

REVOCATION_FILE_ENV_VAR = "GATEWAY_REVOCATION_FILE"

logger = logging.getLogger("fde.gateway.revocation")


def parse_subjects(text: str) -> frozenset[str]:
    """The subjects listed in ``text``: one per line, ignoring blanks and comments."""
    subjects = set()
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            subjects.add(entry)
    return frozenset(subjects)


class RevocationList:
    """Subjects whose tokens are refused, reloaded when the file changes."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        """Load ``path`` now.

        Raises:
            OSError: The file does not exist or cannot be read.
        """
        self.path = Path(path)
        self._signature: tuple[int, int] | None = None
        self._subjects: frozenset[str] = frozenset()
        self._load(os.stat(self.path))

    @classmethod
    def from_env(cls) -> RevocationList | None:
        """The list named by ``GATEWAY_REVOCATION_FILE``, or ``None`` when unset."""
        path = os.environ.get(REVOCATION_FILE_ENV_VAR, "").strip()
        return cls(path) if path else None

    def _load(self, stat: os.stat_result) -> None:
        """Read the file and remember which version of it was read."""
        self._subjects = parse_subjects(self.path.read_text(encoding="utf-8"))
        self._signature = (stat.st_mtime_ns, stat.st_size)
        logger.info("loaded %d revoked subject(s) from %s", len(self._subjects), self.path)

    def subjects(self) -> frozenset[str]:
        """The current revoked subjects, re-reading the file if it changed."""
        try:
            stat = os.stat(self.path)
            if (stat.st_mtime_ns, stat.st_size) != self._signature:
                self._load(stat)
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "revocation file %s unreadable (%s); keeping the last %d revoked subject(s)",
                self.path, type(exc).__name__, len(self._subjects),
            )
        return self._subjects

    def is_revoked(self, subject: str) -> bool:
        """Whether tokens for ``subject`` must be refused."""
        return subject in self.subjects()
