import asyncio
import os
import re
import signal
import tempfile
import uuid
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select

from app.ai import generate_project_summary
from app.analyzers import (
    embed_and_persist_workspace_chunks,
    extract_and_persist_evidence,
    extract_and_persist_file_symbols,
    extract_git_history,
    persist_analyzed_files,
    scan_workspace_files,
)
from app.analyzers.dependencies import (
    extract_file_dependencies,
    get_dependency_parser,
    persist_dependencies,
)
from app.core.database import AsyncSessionLocal
from app.models.project import Project, RepositorySnapshot
from app.schemas.summary import ProjectSummaryInput
from app.security.sanitizer import MAX_FILE_SIZE_BYTES, sanitize_workspace
from app.security.traversal import validate_safe_path
from app.services.github_app import redact_token_from_url, resolve_project_clone_url

logger = structlog.get_logger(__name__)

# Valid git branch name regex: alphanumeric, dots, underscores, slashes, dashes
_SAFE_BRANCH_REGEX = re.compile(r"^[a-zA-Z0-9_./-]+$")


def sanitize_git_branch(branch: str) -> str:
    """Validates and sanitizes a git branch name to prevent argument injection attacks."""
    cleaned = branch.strip()
    if not cleaned:
        raise ValueError("Branch name cannot be empty")
    if cleaned.startswith("-"):
        raise ValueError(f"Branch name cannot start with a dash: {branch}")
    if ".." in cleaned:
        raise ValueError(f"Path traversal characters not allowed in branch name: {branch}")
    if not _SAFE_BRANCH_REGEX.match(cleaned):
        raise ValueError(f"Invalid characters in branch name: {branch}")
    return cleaned


async def _cleanup_proc(proc: asyncio.subprocess.Process) -> None:
    """Terminates process group and suppresses ProcessLookupError on finished process."""
    try:
        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except (asyncio.TimeoutError, Exception):
        pass


async def run_git_shallow_clone(
    github_url: str,
    branch: str,
    target_dir: Path,
    depth: int = 100,
    timeout: float = 120.0,
) -> str:
    """Performs shallow git clone of repository and returns HEAD commit hash."""
    safe_branch = sanitize_git_branch(branch)
    clone_cmd = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.pager=cat",
        "-c",
        "diff.external=",
        "clone",
        f"--depth={depth}",
        "--single-branch",
        "--branch",
        safe_branch,
        "--",
        github_url,
        str(target_dir),
    ]

    clean_url = redact_token_from_url(github_url)
    logger.info("git_clone_started", url=clean_url, branch=safe_branch, target=str(target_dir))
    proc = await asyncio.create_subprocess_exec(
        *clone_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await _cleanup_proc(proc)
        raise
    if proc.returncode != 0:
        raw_err = stderr.decode(errors="replace").strip()
        err_msg = redact_token_from_url(raw_err)
        logger.error("git_clone_failed", returncode=proc.returncode, stderr=err_msg)
        raise RuntimeError(f"git clone failed with code {proc.returncode}: {err_msg}")

    # Deterministically extract commit hash
    rev_cmd = ["git", "-C", str(target_dir), "rev-parse", "HEAD"]
    proc_rev = await asyncio.create_subprocess_exec(
        *rev_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout_rev, stderr_rev = await asyncio.wait_for(proc_rev.communicate(), timeout=10.0)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await _cleanup_proc(proc_rev)
        raise
    if proc_rev.returncode != 0:
        err_msg = redact_token_from_url(stderr_rev.decode(errors="replace").strip())
        raise RuntimeError(f"git rev-parse HEAD failed: {err_msg}")

    commit_hash = stdout_rev.decode().strip()
    logger.info("git_clone_success", commit_hash=commit_hash, target=str(target_dir))
    return commit_hash


async def clone_and_sanitize_repository(ctx: dict[str, Any], project_id: str) -> dict[str, Any]:
    """Background ARQ job that clones, sanitizes, analyzes, and vectorizes a GitHub repo."""
    project_uuid = uuid.UUID(project_id)
    logger.info("starting_clone_job", project_id=project_id)

    async with AsyncSessionLocal() as session:
        stmt = select(Project).where(Project.id == project_uuid)
        project = (await session.execute(stmt)).scalar_one_or_none()
        if not project:
            logger.error("project_not_found_for_cloning", project_id=project_id)
            return {"status": "failed", "error": f"Project {project_id} not found"}

        project.status = "cloning"
        await session.commit()
        github_url = await resolve_project_clone_url(project)
        branch = project.default_branch

    with tempfile.TemporaryDirectory(prefix="repodefense_clone_") as temp_dir_str:
        temp_dir = Path(temp_dir_str)
        try:
            commit_hash = await run_git_shallow_clone(github_url, branch, temp_dir)
            sanitization = sanitize_workspace(temp_dir)
            files_meta = scan_workspace_files(temp_dir, sanitization.valid_files)

            async with AsyncSessionLocal() as session:
                stmt = select(Project).where(Project.id == project_uuid)
                project = (await session.execute(stmt)).scalar_one()

                lang_counts: dict[str, int] = {}
                total_lines = 0
                for f in files_meta:
                    lang_counts[f.language] = lang_counts.get(f.language, 0) + 1
                    total_lines += f.total_lines

                top_langs = sorted(lang_counts.items(), key=lambda x: x[1], reverse=True)[:3]

                snapshot = RepositorySnapshot(
                    id=uuid.uuid4(),
                    project_id=project.id,
                    commit_hash=commit_hash,
                    summary="Processing snapshot files, symbols, dependencies, and evidence...",
                )
                session.add(snapshot)
                created_files = await persist_analyzed_files(session, snapshot.id, files_meta)

                # 1. AST Symbol Extraction
                total_symbols = 0
                for af in created_files:
                    full_path = temp_dir / af.path
                    if full_path.is_file():
                        syms = await extract_and_persist_file_symbols(session, af, full_path)
                        total_symbols += len(syms)

                # 2. Dependency Manifest & Infrastructure Config Extraction
                total_deps = 0
                all_dep_names: list[str] = []
                for af in created_files:
                    try:
                        full_path = validate_safe_path(temp_dir, temp_dir / af.path)
                    except ValueError:
                        continue
                    if full_path.is_file() and get_dependency_parser(af.path):
                        if full_path.stat().st_size > MAX_FILE_SIZE_BYTES:
                            continue
                        deps = extract_file_dependencies(af.path, full_path.read_bytes())
                        if deps:
                            await persist_dependencies(session, project.id, deps)
                            total_deps += len(deps)
                            all_dep_names.extend(d.name for d in deps)

                # 3. Git History & Contributor Extraction
                git_history = await extract_git_history(temp_dir, max_commits=100)

                # 4. Deterministic Architectural Evidence Extraction
                evidence_items = await extract_and_persist_evidence(
                    session, project.id, snapshot.id
                )
                total_evidence = len(evidence_items)

                # 5. Local Vector Embeddings & Code Chunk Persistence
                total_chunks = await embed_and_persist_workspace_chunks(
                    session, temp_dir, created_files
                )

                # 6. AI-Powered Project Summary Generation
                evidence_tags = [
                    (
                        f"{getattr(e.evidence_type, 'value', e.evidence_type)}: "
                        f"{getattr(e, 'title', getattr(e, 'label', ''))}"
                    )
                    for e in evidence_items[:30]
                ]
                summary_input = ProjectSummaryInput(
                    project_name=project.name,
                    commit_hash=commit_hash[:7],
                    total_files=len(files_meta),
                    total_lines=total_lines,
                    top_languages=[f"{lang} ({cnt})" for lang, cnt in top_langs],
                    dependencies=all_dep_names[:30],
                    evidence_tags=evidence_tags,
                    top_contributors=[
                        f"{c.name} ({c.commit_count} commits)" for c in git_history.contributors[:5]
                    ],
                )
                ai_summary = await generate_project_summary(summary_input)
                snapshot.summary = ai_summary.model_dump_json()
                project.status = "cloned"
                await session.commit()

            logger.info(
                "clone_and_sanitize_completed",
                project_id=project_id,
                commit_hash=commit_hash,
                valid_file_count=len(files_meta),
                total_lines=total_lines,
                symbol_count=total_symbols,
                dependency_count=total_deps,
                evidence_count=total_evidence,
                total_commits=git_history.total_commits,
                contributor_count=len(git_history.contributors),
                top_contributor=git_history.primary_author,
                summary_title=ai_summary.title,
            )
            return {
                "status": "cloned",
                "commit_hash": commit_hash,
                "file_count": len(files_meta),
                "total_lines": total_lines,
                "total_bytes": sanitization.total_bytes,
                "symbol_count": total_symbols,
                "dependency_count": total_deps,
                "evidence_count": total_evidence,
                "embedding_count": total_chunks,
                "total_commits": git_history.total_commits,
                "contributor_count": len(git_history.contributors),
                "top_contributor": git_history.primary_author,
                "summary_title": ai_summary.title,
            }

        except Exception as exc:
            logger.error(
                "clone_and_sanitize_failed",
                project_id=project_id,
                error=str(exc),
            )
            async with AsyncSessionLocal() as session:
                stmt = select(Project).where(Project.id == project_uuid)
                project = (await session.execute(stmt)).scalar_one_or_none()
                if project:
                    project.status = "failed"
                    await session.commit()

            return {
                "status": "failed",
                "error": str(exc),
            }
