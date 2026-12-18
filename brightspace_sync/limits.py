"""Shared download limits and optional reuse of explicit answers."""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Callable

from .util import human_size

MIB = 1024 ** 2
LIMIT_ANSWERS_NAME = '.bs_limit_answers.sqlite3'


class DownloadStopped(BaseException):
    """Cancellation must escape optional-download exception/fallback handlers."""


class DownloadSkipped(BaseException):
    """Skip one transfer without triggering downloader retries or fallbacks."""


@dataclass(frozen=True)
class LimitRequest:
    kind: str
    label: str
    limit: int
    requested: int
    remember_answers: bool = False

    @property
    def description(self) -> str:
        return (f"Downloading {self.label} would exceed the {self.kind} limit "
                f"({human_size(self.limit)}; at least {human_size(self.requested)} needed).")

    @property
    def message(self) -> str:
        scope = "this file" if self.kind == "file" else "this run"
        rejection = ("No skips this file." if self.kind == "file"
                     else "No stops the sync and keeps completed files.")
        if self.remember_answers:
            persistence = " Explicit yes and no answers are saved for future runs using this flag."
        elif self.kind == "file":
            persistence = " You will be asked again next sync. Approval is not saved."
        else:
            persistence = " Approval is not saved."
        return (f"{self.description}\n\n"
                f"Allow exceeding this limit for {scope}? Other limits still apply. "
                f"{rejection}{persistence}")


class LimitAnswers:
    def __init__(self, path: Path, *scope: str):
        self.path = path
        self.scope = scope

    def key(self, request: LimitRequest, identity: tuple[str, ...]) -> str:
        # Resource identities can include URLs. Keep only the hash on disk.
        # Small changes to existing files can leave the storage prompt identical.
        requested = human_size(request.requested) if request.kind == 'storage' else request.requested
        return sha256(json.dumps((self.scope, identity, request.kind, request.label,
                                  request.limit, requested)).encode('utf-8')).hexdigest()

    def get(self, key: str) -> bool | None:
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'answers'").fetchone():
                return None
            row = db.execute('SELECT approved FROM answers WHERE key = ?', (key,)).fetchone()
        return bool(row[0]) if row is not None else None

    def save(self, key: str, decision: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS answers (key TEXT PRIMARY KEY, approved INTEGER NOT NULL)')
            db.execute('INSERT OR REPLACE INTO answers VALUES (?, ?)', (key, decision))


class DownloadBudget:
    def __init__(self, root: Path, file_limit: int, run_limit: int, storage_limit: int,
                 confirm: Callable[[LimitRequest], bool | None] | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 *, answers: LimitAnswers | None = None):
        if min(file_limit, run_limit, storage_limit) <= 0:
            raise ValueError("download limits must be positive")
        self.file_limit, self.run_limit, self.storage_limit = file_limit, run_limit, storage_limit
        self.confirm = confirm
        self.answers = answers
        self.should_stop = should_stop or (lambda: False)
        self.used = 0
        self.root = root
        # The answer database itself should not change a saved storage request.
        answer_path = answers.path if answers else root / LIMIT_ANSWERS_NAME
        self.stored = sum(p.stat().st_size for p in root.rglob('*')
                          if p != answer_path and p.is_file() and not p.is_symlink()) if root.exists() else 0
        self.approved = set()

    def transfer(self, label: str, directory: Path | None = None,
                 *, identity: tuple[str, ...] | None = None):
        return Transfer(self, label, directory, identity)

    def check(self, kind: str, label: str, value: int, limit: int, approved: set,
              identity: tuple[str, ...] = ()):
        if self.should_stop():
            raise DownloadStopped("Sync stopped by user; completed files were kept.")
        if value <= limit or kind in approved:
            return
        answers = self.answers
        request = LimitRequest(kind, label, limit, value, remember_answers=answers is not None)
        decision = None
        reused = False
        if answers is not None:
            key = answers.key(request, identity)
            try:
                decision = answers.get(key)
            except (OSError, sqlite3.Error) as exc:
                raise DownloadStopped(f"Could not read saved download-limit answers: {exc}. "
                                      "Re-run without --rla.") from None
            reused = decision is not None
        try:
            if not reused and self.confirm is not None:
                decision = self.confirm(request)
        except Exception:
            raise DownloadStopped('Could not obtain download-limit approval; sync stopped. Re-run interactively.') from None
        if self.should_stop():
            raise DownloadStopped("Sync stopped by user; completed files were kept.")
        if answers is not None and not reused and decision is not None:
            try:
                answers.save(key, decision)
            except (OSError, sqlite3.Error) as exc:
                raise DownloadStopped(f"Could not save the download-limit answer: {exc}. "
                                      "Re-run without --rla.") from None
        if not decision:
            if kind == 'file':
                reason = "saved answer was no" if reused else "file limit declined"
                retry = "; will ask again next sync" if answers is None else ""
                raise DownloadSkipped(f"Skipped {label}: {reason}{retry}.")
            retry = ("Re-run without --rla to answer again." if reused else
                     "Re-run interactively to approve, or adjust download_limits in config.yaml.")
            reason = " Saved answer was no." if reused else ""
            raise DownloadStopped(f"{request.description}{reason}\n"
                                  f"Sync stopped; no further downloads were authorized. {retry}")
        approved.add(kind)


class Transfer:
    def __init__(self, budget: DownloadBudget, label: str, directory: Path | None = None,
                 identity: tuple[str, ...] | None = None):
        self.budget, self.label = budget, label
        self.directory = directory or budget.root
        self.identity = identity if identity is not None else (str(self.directory),)
        self.size = 0
        self.approved = set()

    def check_size(self, size: int):
        budget = self.budget
        remaining = max(0, size - self.size)
        budget.check('file', self.label, size, budget.file_limit, self.approved, self.identity)
        budget.check('run', self.label, budget.used + remaining, budget.run_limit, budget.approved, self.identity)
        # Count temporary/replacement files conservatively, without assuming a
        # successful replacement or deleting older material to make room.
        budget.check('storage', self.label, budget.stored + budget.used + remaining,
                     budget.storage_limit, budget.approved, self.identity)
        directory = self.directory
        while not directory.exists():
            directory = directory.parent
        if shutil.disk_usage(directory).free < remaining + 64 * MIB:
            raise DownloadStopped('Insufficient free disk space; sync stopped to preserve 64 MiB free. '
                                  'Free space and re-run; completed files were kept.')

    def consume(self, amount: int):
        self.check_size(self.size + amount)
        self.size += amount
        self.budget.used += amount


def progress_hook(budget: DownloadBudget | None, *, source: tuple[str, ...] = ()):
    """Apply the same prompts to yt-dlp media, captions and temporary audio."""
    transfers = {}

    def hook(data):
        if budget is None or data.get('status') not in ('downloading', 'finished'):
            return
        name = str(data.get('filename') or data.get('tmpfilename') or 'media')
        downloaded = int(data.get('downloaded_bytes') or 0)
        transfer = transfers.get(name)
        if transfer is None or downloaded < transfer.size:
            path = Path(name)
            transfer = transfers[name] = budget.transfer(path.name, path.parent, identity=source or None)
        total = data.get('total_bytes') or data.get('total_bytes_estimate')
        if total:
            transfer.check_size(int(total))
        transfer.consume(max(0, downloaded - transfer.size))

    return hook


def youtube_dl_class(module, budget):
    """Do not delegate capped network transfers to an unmetered subprocess."""
    if budget is None:
        return module.YoutubeDL
    from yt_dlp.downloader import get_suitable_downloader
    from yt_dlp.downloader.external import ExternalFD

    class CappedYoutubeDL(module.YoutubeDL):
        def dl(self, name, info, subtitle=False, test=False):
            from urllib.parse import urlsplit
            protocol = info.get('protocol') or urlsplit(info.get('url', '')).scheme
            if protocol not in ('http', 'https', 'm3u8', 'm3u8_native', 'http_dash_segments',
                                'http_dash_segments_generator', 'dash_frag_urls', 'm3u8_frag_urls'):
                raise DownloadStopped('Unsupported media protocol for capped downloads; sync stopped. '
                                      'Use the saved online link instead.')
            downloader = get_suitable_downloader(info, self.params)
            if downloader and issubclass(downloader, ExternalFD):
                raise DownloadStopped('This media protocol requires an external downloader that cannot '
                                      'honor interactive limits. Sync stopped; use its saved online link.')
            return super().dl(name, info, subtitle=subtitle, test=test)

    return CappedYoutubeDL


def postprocess_hook(budget, *, source: tuple[str, ...] = ()):
    def hook(data):
        if budget is None or data.get('status') != 'started':
            return
        info = data.get('info_dict') or {}
        files = info.get('__files_to_merge') or []
        if not files:
            return
        size = sum(Path(path).stat().st_size for path in files)
        output = Path(info.get('filepath') or 'merged video')
        label = output.name
        identity = ('merge', str(output), *source)
        budget.check('file', label, size, budget.file_limit, set(), identity)
        budget.check('storage', label, budget.stored + budget.used + size,
                     budget.storage_limit, budget.approved, identity)
        directory = Path(files[0]).parent
        if shutil.disk_usage(directory).free < size + 64 * MIB:
            raise DownloadStopped('Insufficient free disk space for video merge; sync stopped.')
    return hook
