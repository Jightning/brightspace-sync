"""authenticate, picks courses, then sync each section."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

from .assignments import sync_assignments
from .auth import AuthError, build_session
from .calendar_events import sync_calendar
from .client import AuthExpired, Brightspace
from .config import Config
from .content import sync_content
from .enrollments import Course, list_all_courses, select_courses
from .grades import sync_grades
from .manifest import Manifest
from .limits import DownloadBudget, DownloadStopped, LIMIT_ANSWERS_NAME, LimitAnswers, MIB
from .external import ExternalDownloads
from .mapping import resolve_placements
from .media import VideoOpts
from .news import sync_news
from .transcribe import TranscribeOpts
from .util import log, now_iso

class SyncOutcome:
    """Output for the sync"""
    def __init__(self) -> None:
        self.courses: list[str] = []
        self.auth_failed = False
        self.stopped = False
        self.errors: list[str] = []
        self.file_errors = 0
        self.pruned = 0

    @property
    def ok(self) -> bool:
        return not self.auth_failed and not self.stopped and not self.errors


# (fraction 0..1, human-readable status) - the GUI turns this into a progress bar.
ProgressCb = Callable[[float, str], None]


def _report(cb: Optional[ProgressCb], fraction: float, message: str) -> None:
    if cb:
        cb(max(0.0, min(1.0, fraction)), message)

def run_sync(
    cfg: Config,
    *,
    cli_course_ids: list[int] | None = None,
    only: set[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
    prune: bool = False,
    skip_videos: bool = False,
    transcribe: bool = False,
    on_progress: Optional[ProgressCb] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    interactive: bool = False,
    confirm_download_limit=None,
    remember_limit_answers: bool = False,
) -> SyncOutcome:
    out = SyncOutcome()
    do_prune = prune or cfg.prune
    stop = should_stop or (lambda: False)

    # Authenticate
    _report(on_progress, 0.0, "Connecting to Brightspace...")
    try:
        session, whoami = build_session(cfg, interactive=interactive)
    except AuthError as exc:
        out.auth_failed = True
        out.errors.append(str(exc))
        log.error("%s", exc)
        return out

    bs = Brightspace(session, cfg)
    answers = None
    if remember_limit_answers and not dry_run:
        account = str(whoami.get('Identifier') or whoami.get('UniqueName') or '')
        answers = LimitAnswers(cfg.data_dir / LIMIT_ANSWERS_NAME, cfg.base_url, account)
    bs.download_budget = DownloadBudget(
        cfg.data_dir, *(cfg.download_limits[k] * MIB for k in ('file_mib', 'run_mib', 'storage_mib')),
        confirm=confirm_download_limit, should_stop=stop, answers=answers)
    bs.external_options = cfg.external_downloads
    bs.external_downloads = ExternalDownloads(bs, cfg.external_downloads)

    # Pick Courses
    _report(on_progress, 0.02, "Reading your course list...")
    all_courses = list_all_courses(bs)
    log.info("Enrolled in %d course offerings", len(all_courses))
    courses = select_courses(cfg, all_courses, cli_course_ids)
    if not courses:
        log.warning("No courses matched the current filter. Nothing to do.")
        _report(on_progress, 1.0, "No courses matched your selection.")
        return out

    placements = resolve_placements(cfg, courses)
    sections = only or {k for k, v in cfg.include.items() if v}

    log.info("%sWriting to: %s", "[dry-run] " if dry_run else "", cfg.courses_dir)
    if do_prune and only:
        log.warning("--prune with --only: will only prune the section(s) %s",
                    ", ".join(sorted(sections)))

    if not dry_run:
        cfg.courses_dir.mkdir(parents=True, exist_ok=True)
        _write_root_index(cfg.courses_dir, whoami, courses, all_courses, placements)

    # Sync Each Course
    total = len(courses)
    for i, course in enumerate(courses):
        if stop():
            out.stopped = True
            log.warning("Stopped by user - progress so far is saved; re-run to continue.")
            break
        _report(on_progress, 0.05 + 0.95 * i / total,
                f"Course {i + 1} of {total}: {course.code or course.name}")

        pl = placements[course.id]
        cdir = cfg.courses_dir.joinpath(*pl.parts())
        tag = pl.folder + (f"/{pl.subfolder}" if pl.subfolder else "")
        log.info("=== %s | %s (id %s) -> %s%s ===",
                 course.code or "no-code", course.name, course.id, tag,
                 f"  [merged: {pl.merged_with} courses]" if pl.merged_with > 1 else "")
        manifest = Manifest.load(cdir)

        if not dry_run:
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "course.json").write_text(json.dumps({
                "id": course.id, "name": course.name, "code": course.code,
                "is_active": course.is_active, "synced_at": now_iso(),
            }, indent=2), "utf-8")

        want_videos = cfg.includes_section("videos") and not skip_videos
        vopts = VideoOpts(
            enabled=want_videos,
            rate_limit=cfg.video_rate_limit,
            max_height=cfg.video_quality,
            timeout=cfg.video_timeout,
            archive=cdir / ".video-archive.txt",
            budget=bs.download_budget,
        )
        want_transcripts = transcribe or cfg.includes_section("transcripts")
        topts = TranscribeOpts(
            enabled=want_transcripts,
            model=cfg.transcribe_model,
            language=cfg.transcribe_language,
            budget=bs.download_budget,
        )

        try:
            if "content" in sections and cfg.includes_section("content"):
                st = sync_content(bs, course, cdir, manifest, force=force,
                                  dry_run=dry_run, video_opts=vopts,
                                  transcribe_opts=topts)

                log.info("  content: %d new, %d updated, %d unchanged, %d links, "
                        "%d text blocks, %d images, %d embeds, %d videos, "
                        "%d transcripts, %d external files, %d errors",
                        st.downloaded, st.updated, st.skipped, st.links,
                        st.descriptions, st.assets, st.embeds, st.videos,
                        st.transcripts, st.external_files,
                        st.errors + st.video_errors + st.transcript_errors)
                out.file_errors += st.errors + st.video_errors + st.transcript_errors
                out.errors.extend(st.error_detail)
            if "grades" in sections and cfg.includes_section("grades"):
                sync_grades(bs, course, cdir, manifest, dry_run=dry_run)
            if "news" in sections and cfg.includes_section("news"):
                sync_news(bs, course, cdir, manifest, force=force, dry_run=dry_run)
            if "assignments" in sections and cfg.includes_section("assignments"):
                sync_assignments(bs, course, cdir, manifest, force=force, dry_run=dry_run)
            if "calendar" in sections and cfg.includes_section("calendar"):
                sync_calendar(bs, course, cdir, manifest, dry_run=dry_run)

            if do_prune:
                prune_sections = set(sections)
                if want_videos:
                    prune_sections.add("videos")
                if want_transcripts:
                    prune_sections.add("transcripts")
                gone = manifest.prune(prune_sections, dry_run=dry_run)
                for p in gone:
                    log.info("  %s %s", "would remove" if dry_run else "removed",
                             p.name)
                out.pruned += len(gone)
        except DownloadStopped as exc:
            out.stopped = True
            out.errors.append(str(exc))
            log.error("%s", exc)
            break
        except AuthExpired as exc:
            out.auth_failed = True
            out.errors.append(str(exc))
            log.error("%s", exc)
            log.error("Stopping - progress so far is saved (see the `finally` "
                      "below); re-run after signing back into Brightspace.")
            break
        except Exception as exc:  # noqa: BLE001 - keep going with other courses
            log.exception("  course %s failed: %s", course.id, exc)
            out.errors.append(f"{course.code or course.id}: {exc}")
        finally:
            if not dry_run:
                manifest.save()

        out.courses.append(f"{course.code or course.id} - {course.name}")

    log.info("Done. %d course(s) into %s", len(out.courses), cfg.courses_dir)
    if out.file_errors:
        log.warning("%d file(s) could not be downloaded (see content_index.json)",
                    out.file_errors)
    if out.pruned:
        log.info("%s %d local file(s) that are gone from Brightspace",
                 "would prune" if dry_run else "pruned", out.pruned)
    if not out.stopped:
        _report(on_progress, 1.0,
                f"Done - {len(out.courses)} course(s), {out.file_errors} file error(s).")
    return out


def _write_root_index(root: Path, whoami: dict, selected, all_courses, placements) -> None:
    payload = {
        "generated_at": now_iso(),
        "user": {
            "name": (whoami.get("FirstName", "") + " " + whoami.get("LastName", "")).strip(),
            "unique_name": whoami.get("UniqueName"),
            "id": whoami.get("Identifier"),
        },
        "synced_courses": [
            {"id": c.id, "name": c.name, "code": c.code,
             "folder": "/".join(placements[c.id].parts()),
             "merged": placements[c.id].merged_with > 1}
            for c in selected
        ],
        "all_enrollments": [
            {"id": c.id, "name": c.name, "code": c.code, "active": c.is_active}
            for c in all_courses
        ],
    }

    (root / "index.json").write_text(json.dumps(payload, indent=2), "utf-8")
