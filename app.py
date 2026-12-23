"""
File: app.py
Purpose: Vercel-Native FastAPI Entrypoint & Editorial Architectural Intelligence Portal.

Features:
  - /               : 3-Column Visual Editorial Brief (Architectural, Interior, Material)
                      with cover photography, metrics strip, and live bookmarking.
  - /case-studies   : Visual Case Study Search Engine with Typology, Material, Location,
                      Category, and Saved-Only filters backed by SQLite vector DB.
  - /api/scan-now   : Non-blocking background live scan trigger with concurrency lock.
  - /api/status     : Real-time scan status, last sync timestamp, and category counts.
  - /api/bookmark   : Persistent SQLite bookmark/shortlist toggle.
  - /api/case-studies: JSON search/filter endpoint.
  - /api/health     : Lightweight health endpoint returning {"status": "ok"}.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import markdown as md_lib
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

# Ensure project root is importable across local & Vercel environments
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.ai_triage import AITriageEngine
from src.case_study_db import CaseStudyDatabase
from src.digest_builder import DailyDigestBuilder
from src.ingestor import FeedIngestor, estimate_reading_time, get_fallback_image

logger = logging.getLogger("ArchIntel.Web")

# Top-level ASGI application instance expected by Vercel's Python runtime
app = FastAPI(
    title="ArchIntel-Agent",
    description="Editorial Architectural Intelligence Portal & Case Study Search Engine",
    version="4.0.0",
)

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

REPORTS_DIR = BASE_DIR / "reports"
TMP_REPORTS_DIR = Path("/tmp/reports")
STATUS_FILE = (
    Path("/tmp/archintel_scan_status.json")
    if os.environ.get("VERCEL") == "1"
    else BASE_DIR / "data" / "scan_status.json"
)

CATEGORY_LABELS = {
    "ARCHITECTURAL_NEWS": "Architecture",
    "INTERIOR_NEWS": "Interior",
    "MATERIAL_LAUNCH_NEWS": "Material",
}

COLUMN_DEFS = [
    {
        "id": "architecture",
        "category": "ARCHITECTURAL_NEWS",
        "number": "01",
        "title": "Architectural News",
        "short_title": "Architecture",
        "subtitle": "Built works, civic & cultural landmarks, masterplans, and structural feats.",
        "badge_class": "bg-[#1A1D20]/90 text-white",
        "accent_color": "navy",
        "tag_label": "Architecture",
    },
    {
        "id": "interiors",
        "category": "INTERIOR_NEWS",
        "number": "02",
        "title": "Interior News",
        "short_title": "Interiors",
        "subtitle": "Spatial interiors, hospitality, lighting design, and acoustic environments.",
        "badge_class": "bg-[#9E6240]/92 text-white",
        "accent_color": "bronze",
        "tag_label": "Interiors",
    },
    {
        "id": "materials",
        "category": "MATERIAL_LAUNCH_NEWS",
        "number": "03",
        "title": "Material Launch News",
        "short_title": "Materials",
        "subtitle": "Engineered surfaces, bio-based composites, facades, and tactile finishes.",
        "badge_class": "bg-[#2D5D4E]/92 text-white",
        "accent_color": "sage",
        "tag_label": "Material Launch",
    },
]

GITHUB_REPO = "ScorVoid/arch-intel-agent"
GITHUB_WORKFLOW_FILE = "hourly_arch_scan.yml"
GITHUB_DISPATCH_URL = (
    f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{GITHUB_WORKFLOW_FILE}/dispatches"
)
GITHUB_RUNS_URL = (
    f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{GITHUB_WORKFLOW_FILE}/runs?per_page=1"
)
GITHUB_API_VERSION = "2022-11-28"

# Global lazy singleton & thread-safe scan state
_db_instance: Optional[CaseStudyDatabase] = None
_scan_lock = threading.Lock()
is_scanning: bool = False
_scan_meta: Dict[str, Any] = {
    "last_scan_at": None,
    "last_result": None,
    "last_error": None,
}


def get_db() -> CaseStudyDatabase:
    """Lazy-initializes the CaseStudyDatabase singleton."""
    global _db_instance
    if _db_instance is None:
        _db_instance = CaseStudyDatabase()
    return _db_instance


def _count_active_feeds() -> int:
    """Counts enabled publications in config/trusted_sources.yaml."""
    try:
        ingestor = FeedIngestor()
        return sum(1 for s in ingestor.sources if s.get("enabled", True))
    except Exception:
        return 0


def _load_status_file() -> Dict[str, Any]:
    if STATUS_FILE.exists():
        try:
            return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_status_file(payload: Dict[str, Any]) -> None:
    try:
        STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATUS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as exc:
        logger.debug("Could not persist scan status file: %s", exc)


def _format_relative_time(iso_ts: Optional[str]) -> str:
    """Formats an ISO timestamp into a crisp human-readable relative string."""
    if not iso_ts:
        return "awaiting first sync"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta_sec = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        if delta_sec < 60:
            return "just now"
        mins = delta_sec // 60
        if mins < 60:
            return f"{mins} min ago"
        hours = mins // 60
        if hours < 24:
            return f"{hours} hr ago" if hours == 1 else f"{hours} hrs ago"
        days = hours // 24
        return f"{days} day ago" if days == 1 else f"{days} days ago"
    except Exception:
        return "recently"


def _get_current_status() -> Dict[str, Any]:
    """Builds the canonical status dictionary used by both API and templates."""
    db = get_db()
    disk = _load_status_file()
    last_scan_at = _scan_meta.get("last_scan_at") or disk.get("last_scan_at") or db.get_last_updated()
    cat_counts = db.get_category_counts()
    total_items = db.get_total_count()
    active_feeds = _count_active_feeds()

    return {
        "is_scanning": is_scanning,
        "status": "scanning" if is_scanning else "idle",
        "last_scan_at": last_scan_at,
        "last_scan_relative": _format_relative_time(last_scan_at),
        "total_items": total_items,
        "active_feeds": active_feeds,
        "counts": {
            "architecture": cat_counts.get("ARCHITECTURAL_NEWS", 0),
            "interiors": cat_counts.get("INTERIOR_NEWS", 0),
            "materials": cat_counts.get("MATERIAL_LAUNCH_NEWS", 0),
        },
        "bookmarked_count": len(db.get_bookmarked()),
        "last_result": _scan_meta.get("last_result") or disk.get("last_result"),
        "last_error": _scan_meta.get("last_error") or disk.get("last_error"),
    }


def _execute_live_scan() -> None:
    """Background worker executing bounded RSS ingestion, image extraction, Gemini triage & DB update."""
    global is_scanning
    try:
        logger.info("Starting background live architectural scan...")
        max_sources = 4 if os.environ.get("VERCEL") == "1" else 6
        max_items = 1 if os.environ.get("VERCEL") == "1" else 2

        ingestor = FeedIngestor()
        enabled_sources = [s for s in ingestor.sources if s.get("enabled", True)][:max_sources]

        raw_articles: List[Dict[str, Any]] = []
        for src in enabled_sources:
            try:
                raw_articles.extend(ingestor.ingest_feed(src, max_items=max_items))
            except Exception as exc:
                logger.warning("Feed scan warning (%s): %s", src.get("name"), exc)

        triage_engine = AITriageEngine()
        db = get_db()
        triaged_items: List[Dict[str, Any]] = []
        indexed_count = 0

        for art in raw_articles:
            try:
                analysis = triage_engine.triage_article(art)
                triaged_items.append({"article": art, "analysis": analysis})
                if getattr(analysis, "is_relevant", True):
                    if db.index_article(art, analysis):
                        indexed_count += 1
            except Exception as exc:
                logger.warning("Triage warning (%s): %s", art.get("title"), exc)

        report_name = None
        if triaged_items:
            try:
                builder = DailyDigestBuilder()
                report_path = builder.generate_digest(triaged_items)
                report_name = report_path.name if report_path else None
            except Exception as exc:
                logger.warning("Digest build skipped: %s", exc)

        try:
            db.export_seed_json()
        except Exception as exc:
            logger.debug("Seed export skipped: %s", exc)

        completed_at = datetime.now(timezone.utc).isoformat()
        result_summary = {
            "sources_polled": len(enabled_sources),
            "ingested_count": len(raw_articles),
            "indexed_count": indexed_count,
            "total_now": db.get_total_count(),
            "report_name": report_name,
        }
        _scan_meta["last_scan_at"] = completed_at
        _scan_meta["last_result"] = result_summary
        _scan_meta["last_error"] = None
        _save_status_file(
            {
                "last_scan_at": completed_at,
                "last_result": result_summary,
                "last_error": None,
            }
        )
        logger.info("Live architectural scan finished: %s", result_summary)
    except Exception as exc:
        logger.error("Live architectural scan failed: %s", exc)
        _scan_meta["last_error"] = str(exc)
        _save_status_file(
            {
                "last_scan_at": _scan_meta.get("last_scan_at"),
                "last_result": _scan_meta.get("last_result"),
                "last_error": str(exc),
            }
        )
    finally:
        with _scan_lock:
            is_scanning = False


def _list_available_reports() -> List[Path]:
    """Returns Markdown reports sorted newest-first."""
    seen: Dict[str, Path] = {}
    search_dirs = [REPORTS_DIR]
    if os.environ.get("VERCEL") == "1" and TMP_REPORTS_DIR.exists():
        search_dirs.append(TMP_REPORTS_DIR)

    for directory in search_dirs:
        if not directory.exists():
            continue
        for pattern in ("*-daily-brief.md", "*.md"):
            for path in directory.glob(pattern):
                if path.is_file() and path.name not in seen:
                    seen[path.name] = path
    return sorted(seen.values(), key=lambda p: p.name, reverse=True)


def _normalize_card(raw: Dict[str, Any], default_category: str = "ARCHITECTURAL_NEWS") -> Dict[str, Any]:
    """Normalizes a DB record or parsed report item into a unified visual card dict."""
    cat_code = raw.get("category") or default_category
    title = (raw.get("title") or "Untitled Project").strip()
    url = (raw.get("url") or "").strip()
    typology = (raw.get("project_typology") or raw.get("typology") or "Contemporary").strip()
    location = (raw.get("location") or raw.get("climate_or_location") or "Global").strip()
    architect = (raw.get("architect_or_manufacturer") or raw.get("studio") or "Featured Studio").strip()
    source_name = (raw.get("source_name") or raw.get("source") or "Verified Source").strip()

    mats_list = raw.get("materials_list")
    if not isinstance(mats_list, list):
        raw_mats = raw.get("materials_used") or ""
        mats_list = [m.strip() for m in raw_mats.split(",") if m.strip() and m.strip().upper() != "N/A"]
    mats_list = [m for m in mats_list if m.lower() != "specified on site"]

    bullets = raw.get("bullets") or [
        b for b in (raw.get("bullet_1"), raw.get("bullet_2"), raw.get("bullet_3")) if b and str(b).strip()
    ]
    bullets = bullets[:3]

    image_url = raw.get("image_url") or get_fallback_image(
        category=cat_code,
        typology=typology,
        materials=", ".join(mats_list),
        title=title,
        seed=url or title,
    )
    reading_time = raw.get("reading_time") or estimate_reading_time(" ".join(bullets))

    match_pct = None
    if raw.get("similarity_score") is not None:
        match_pct = round(max(0.0, min(1.0, float(raw["similarity_score"]))) * 100, 1)

    return {
        "id": raw.get("id") or url,
        "url": url,
        "title": title,
        "category": cat_code,
        "category_label": CATEGORY_LABELS.get(cat_code, "Architecture"),
        "source_name": source_name,
        "architect_or_manufacturer": architect,
        "project_typology": typology,
        "location": location,
        "materials_list": mats_list[:4],
        "bullets": bullets,
        "image_url": image_url,
        "reading_time": reading_time,
        "publish_date": raw.get("publish_date") or "",
        "is_bookmarked": bool(raw.get("is_bookmarked", 0)),
        "match_pct": match_pct,
    }


def _collect_filter_options(db: CaseStudyDatabase) -> Dict[str, Any]:
    """Extracts dynamic typology, material, and location filter options from SQLite."""
    typologies = set()
    materials = set()
    locations = set()
    rows = db.get_all_recent(limit=500)
    for row in rows:
        t = (row.get("project_typology") or "").strip()
        if t and t.upper() != "N/A":
            typologies.add(t)
        loc = (row.get("location") or row.get("climate_or_location") or "").strip()
        if loc and loc.upper() != "N/A":
            locations.add(loc)
        for mat in row.get("materials_list") or []:
            if mat and mat.lower() != "specified on site":
                materials.add(mat)
    return {
        "typologies": sorted(typologies),
        "materials": sorted(materials, key=lambda s: s.lower()),
        "locations": sorted(locations),
    }


class BookmarkPayload(BaseModel):
    id: Optional[str] = None
    url: Optional[str] = None


def _github_headers(token: Optional[str]) -> Dict[str, str]:
    """Builds GitHub REST API headers without logging or exposing the token."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": "ArchIntel-Agent/4.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _get_dispatch_token() -> str:
    return (os.getenv("GITHUB_DISPATCH_TOKEN") or "").strip()


def _is_cloud_dispatch_mode() -> bool:
    return os.getenv("VERCEL") == "1" or bool(_get_dispatch_token())


def _verify_cron_secret(request: Request) -> bool:
    """
    Optional Bearer token verification for GET Vercel Cron invocations.
    Only enforced when CRON_SECRET is configured AND request method is GET.
    """
    cron_secret = (os.getenv("CRON_SECRET") or "").strip()
    if not cron_secret or request.method != "GET":
        return True
    auth_header = (request.headers.get("authorization") or "").strip()
    return auth_header == f"Bearer {cron_secret}"


# ---------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------
@app.get("/api/health")
def health_check() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/api/status")
def api_status() -> Dict[str, Any]:
    """Returns live scan status, last sync timestamp, active feeds, and category counts."""
    status = _get_current_status()
    status["persistent_cloud"] = _is_cloud_dispatch_mode()
    return status


@app.api_route("/api/scan-now", methods=["POST", "GET"])
def api_scan_now(request: Request):
    """
    Triggers either:
      - Persistent cloud scan via GitHub Actions workflow dispatch (on Vercel or when
        GITHUB_DISPATCH_TOKEN is set), OR
      - Local background thread writing directly to SQLite (local dev fallback).
    Supports POST (portal button) and GET (Vercel Cron with optional CRON_SECRET Bearer auth).
    """
    if not _verify_cron_secret(request):
        return JSONResponse(
            status_code=401,
            content={"status": "error", "message": "Unauthorized: invalid or missing CRON_SECRET Bearer token."},
        )

    dispatch_token = _get_dispatch_token()
    if _is_cloud_dispatch_mode():
        if not dispatch_token:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "persistent": True,
                    "message": "GITHUB_DISPATCH_TOKEN is not configured in Vercel environment variables.",
                },
            )

        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.post(
                    GITHUB_DISPATCH_URL,
                    headers=_github_headers(dispatch_token),
                    json={"ref": "main"},
                )
        except httpx.HTTPError as exc:
            logger.error("GitHub workflow dispatch network error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=502,
                content={
                    "status": "error",
                    "persistent": True,
                    "message": "Could not reach GitHub Actions API to start cloud scan.",
                },
            )

        if resp.status_code == 204:
            return {
                "status": "dispatched",
                "persistent": True,
                "message": "Permanent cloud scan started on GitHub Actions.",
            }
        if resp.status_code in (401, 403):
            return JSONResponse(
                status_code=resp.status_code,
                content={
                    "status": "error",
                    "persistent": True,
                    "message": (
                        "GITHUB_DISPATCH_TOKEN is expired, invalid, or missing "
                        "'Actions: Read and write' repository permission."
                    ),
                },
            )
        if resp.status_code == 404:
            return JSONResponse(
                status_code=404,
                content={
                    "status": "error",
                    "persistent": True,
                    "message": (
                        f"Workflow .github/workflows/{GITHUB_WORKFLOW_FILE} was not found on 'main'. "
                        "Confirm the filename matches exactly."
                    ),
                },
            )

        logger.warning("GitHub dispatch returned unexpected status %s", resp.status_code)
        return JSONResponse(
            status_code=resp.status_code if 400 <= resp.status_code < 600 else 502,
            content={
                "status": "error",
                "persistent": True,
                "message": f"GitHub Actions dispatch returned HTTP {resp.status_code}.",
            },
        )

    # Local fallback mode (not on Vercel and no GITHUB_DISPATCH_TOKEN configured)
    global is_scanning
    with _scan_lock:
        if is_scanning:
            return JSONResponse(
                status_code=409,
                content={
                    "status": "already_scanning",
                    "persistent": False,
                    "message": "A local architectural scan is already in progress.",
                },
            )
        is_scanning = True

    worker = threading.Thread(target=_execute_live_scan, daemon=True, name="ArchIntelLiveScan")
    worker.start()

    return {
        "status": "scanning",
        "persistent": False,
        "message": "Live architectural scan initiated",
    }


@app.get("/api/scan-progress")
def api_scan_progress() -> Dict[str, Any]:
    """
    Lightweight live scan progress proxy.
    Queries the latest GitHub Actions run when GITHUB_DISPATCH_TOKEN is configured,
    or reflects local background scan state in local dev mode.
    """
    db_status = _get_current_status()
    last_scan_utc = db_status.get("last_scan_at")
    dispatch_token = _get_dispatch_token()

    if dispatch_token:
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(GITHUB_RUNS_URL, headers=_github_headers(dispatch_token))

            if resp.status_code == 200:
                payload = resp.json()
                runs = payload.get("workflow_runs") or []
                if not runs:
                    return {
                        "state": "idle",
                        "conclusion": None,
                        "updated_at": None,
                        "run_url": None,
                        "last_scan_utc": last_scan_utc,
                    }

                latest = runs[0]
                gh_status = (latest.get("status") or "idle").lower()
                if gh_status not in ("queued", "in_progress", "completed"):
                    gh_status = "queued" if gh_status in ("requested", "waiting", "pending") else "idle"

                return {
                    "state": gh_status,
                    "conclusion": latest.get("conclusion"),
                    "updated_at": latest.get("updated_at") or latest.get("created_at"),
                    "run_url": latest.get("html_url"),
                    "last_scan_utc": last_scan_utc,
                }

            logger.warning("GitHub scan-progress returned HTTP %s", resp.status_code)
            return {
                "state": "idle",
                "conclusion": None,
                "updated_at": None,
                "run_url": None,
                "last_scan_utc": last_scan_utc,
                "error": f"GitHub API returned HTTP {resp.status_code}",
            }
        except httpx.HTTPError as exc:
            logger.warning("GitHub scan-progress network error: %s", type(exc).__name__)
            return {
                "state": "idle",
                "conclusion": None,
                "updated_at": None,
                "run_url": None,
                "last_scan_utc": last_scan_utc,
                "error": "Could not reach GitHub Actions API.",
            }

    # Local status mapping (no GITHUB_DISPATCH_TOKEN)
    if is_scanning:
        state = "in_progress"
        conclusion = None
    elif last_scan_utc:
        state = "completed"
        conclusion = "failure" if db_status.get("last_error") else "success"
    else:
        state = "idle"
        conclusion = None

    return {
        "state": state,
        "conclusion": conclusion,
        "updated_at": last_scan_utc,
        "run_url": None,
        "last_scan_utc": last_scan_utc,
    }


@app.post("/api/bookmark")
def api_toggle_bookmark(payload: BookmarkPayload):
    """Toggles saved/bookmarked status in SQLite for a case study."""
    identifier = (payload.id or payload.url or "").strip()
    if not identifier:
        return JSONResponse(status_code=400, content={"success": False, "error": "Missing id or url"})
    db = get_db()
    new_state = db.toggle_bookmark(identifier)
    return {
        "success": True,
        "id": identifier,
        "is_bookmarked": new_state,
        "bookmarked_count": len(db.get_bookmarked()),
    }


def _query_case_studies(
    q: str = "",
    category: str = "ALL",
    typology: str = "ALL",
    material: str = "ALL",
    location: str = "ALL",
    saved_only: bool = False,
    limit: int = 60,
) -> List[Dict[str, Any]]:
    """Shared search & filter engine backed by src.case_study_db.CaseStudyDatabase."""
    db = get_db()
    clean_q = (q or "").strip()
    clean_cat = (category or "ALL").strip()
    clean_typ = (typology or "ALL").strip()
    clean_mat = (material or "ALL").strip()
    clean_loc = (location or "ALL").strip()

    cat_arg = clean_cat if clean_cat and clean_cat != "ALL" else None
    typ_arg = clean_typ if clean_typ and clean_typ != "ALL" else None
    loc_arg = clean_loc if clean_loc and clean_loc != "ALL" else None

    if clean_q:
        rows = db.search_case_studies(
            query=clean_q,
            n_results=max(limit, 60),
            category=cat_arg,
            typology=typ_arg,
            location=loc_arg,
        )
    else:
        rows = db.get_all_recent(limit=250, category=cat_arg)
        if typ_arg:
            t_low = typ_arg.lower()
            rows = [r for r in rows if t_low in (r.get("project_typology") or "").lower()]
        if loc_arg:
            l_low = loc_arg.lower()
            rows = [
                r for r in rows
                if l_low in (r.get("location") or r.get("climate_or_location") or "").lower()
            ]

    if clean_mat and clean_mat != "ALL":
        m_low = clean_mat.lower()
        rows = [
            r for r in rows
            if m_low in (r.get("materials_used") or "").lower()
            or any(m_low in str(m).lower() for m in (r.get("materials_list") or []))
        ]

    if saved_only:
        rows = [r for r in rows if r.get("is_bookmarked")]

    return [_normalize_card(r) for r in rows[:limit]]


@app.get("/api/case-studies")
def api_case_studies(
    q: str = Query(""),
    category: str = Query("ALL"),
    typology: str = Query("ALL"),
    material: str = Query("ALL"),
    location: str = Query("ALL"),
    saved: bool = Query(False),
    limit: int = Query(40, ge=1, le=100),
) -> Dict[str, Any]:
    results = _query_case_studies(
        q=q, category=category, typology=typology, material=material, location=location, saved_only=saved, limit=limit
    )
    return {"query": q.strip(), "count": len(results), "results": results}


# ---------------------------------------------------------------------
# Editorial Web Views
# ---------------------------------------------------------------------
def _parse_brief_date(report_path: Optional[Path]) -> str:
    if not report_path or not report_path.exists():
        return datetime.now().strftime("%B %d, %Y")
    text = report_path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"\*\*Date:\*\*\s*([^|\n]+)", text)
    if m:
        return m.group(1).strip()
    return report_path.stem.replace("-daily-brief", "")


@app.get("/", response_class=HTMLResponse)
def daily_brief_portal(request: Request):
    """
    Renders the 3-Column Visual Architectural Intelligence Portal:
      - Column 1: Architectural News
      - Column 2: Interior News
      - Column 3: Material Launch News
    Pulls enriched cover imagery, reading times, materials, and bookmark states from SQLite.
    """
    db = get_db()
    status = _get_current_status()
    reports = _list_available_reports()
    latest_report = reports[0] if reports else None
    brief_date = _parse_brief_date(latest_report)

    columns: List[Dict[str, Any]] = []
    for cdef in COLUMN_DEFS:
        raw_items = db.get_all_recent(limit=24, category=cdef["category"])
        # Deduplicate cleanly by URL so columns stay crisp and editorial
        seen_urls = set()
        cards = []
        for row in raw_items:
            u = (row.get("url") or "").strip()
            if u and u in seen_urls:
                continue
            if u:
                seen_urls.add(u)
            cards.append(_normalize_card(row, default_category=cdef["category"]))

        columns.append(
            {
                **cdef,
                "cards": cards,
                "count": len(cards),
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="daily_brief.html",
        context={
            "active_page": "brief",
            "status": status,
            "total_db_count": status["total_items"],
            "brief_date": brief_date,
            "report_filename": latest_report.name if latest_report else "",
            "columns": columns,
        },
    )


@app.get("/case-studies", response_class=HTMLResponse)
def case_studies_portal(
    request: Request,
    q: str = Query("", description="Natural language search query"),
    category: str = Query("ALL"),
    typology: str = Query("ALL"),
    material: str = Query("ALL"),
    location: str = Query("ALL"),
    saved: bool = Query(False),
):
    """Renders the visual Case Studies DB search & filter portal."""
    db = get_db()
    status = _get_current_status()
    options = _collect_filter_options(db)
    results = _query_case_studies(
        q=q,
        category=category,
        typology=typology,
        material=material,
        location=location,
        saved_only=saved,
        limit=60,
    )

    has_active_filters = any(
        [
            bool(q.strip()),
            category not in ("", "ALL"),
            typology not in ("", "ALL"),
            material not in ("", "ALL"),
            location not in ("", "ALL"),
            saved,
        ]
    )

    return templates.TemplateResponse(
        request=request,
        name="case_studies.html",
        context={
            "active_page": "case_studies",
            "status": status,
            "total_db_count": status["total_items"],
            "results": results,
            "query": q.strip(),
            "selected_category": category or "ALL",
            "selected_typology": typology or "ALL",
            "selected_material": material or "ALL",
            "selected_location": location or "ALL",
            "saved_only": saved,
            "typologies": options["typologies"],
            "materials": options["materials"],
            "locations": options["locations"],
            "has_active_filters": has_active_filters,
            "category_options": [
                ("ALL", "All Categories"),
                ("ARCHITECTURAL_NEWS", "Architectural News"),
                ("INTERIOR_NEWS", "Interior News"),
                ("MATERIAL_LAUNCH_NEWS", "Material Launches"),
            ],
        },
    )
