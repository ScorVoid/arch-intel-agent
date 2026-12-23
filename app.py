"""
File: app.py
Purpose: Vercel-Native FastAPI Entrypoint for ArchIntel-Agent.

Provides two clean architectural editorial views powered by Jinja2 + Tailwind CSS:
  - /              : Daily 3-Part Brief parsed from the latest Markdown report in reports/
  - /case-studies  : Search & filter engine over data/case_studies_db/case_studies.sqlite3
  - /api/health    : Health check endpoint returning {"status": "ok"}

All existing backend ingestion, 3-part Gemini triage, and Case Study DB logic in src/
remains untouched. Optional local Streamlit UI lives in streamlit_app.py.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import markdown as md_lib
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

# Ensure project root is importable regardless of working directory / runtime
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.case_study_db import CaseStudyDatabase

logger = logging.getLogger("ArchIntel.Web")

# Top-level ASGI application instance expected by Vercel's Python runtime
app = FastAPI(
    title="ArchIntel-Agent",
    description="Architectural Intelligence Briefs & Verified Case Study Search Engine",
    version="3.1.0",
)

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

REPORTS_DIR = BASE_DIR / "reports"
TMP_REPORTS_DIR = Path("/tmp/reports")

CATEGORY_LABELS = {
    "ARCHITECTURAL_NEWS": "Architecture",
    "INTERIOR_NEWS": "Interior",
    "MATERIAL_LAUNCH_NEWS": "Material",
}

SECTION_DEFS = [
    {
        "id": "architecture",
        "number": "01",
        "heading_pattern": r"^##\s*1\.\s*Architectural News.*$",
        "title": "1. Architectural News",
        "short_title": "Architectural News",
        "subtitle": "Structures, civic & cultural developments, masterplans, and structural engineering feats.",
        "accent": "slate",
    },
    {
        "id": "interiors",
        "number": "02",
        "heading_pattern": r"^##\s*2\.\s*Interior News.*$",
        "title": "2. Interior News",
        "short_title": "Interior News",
        "subtitle": "Spatial design, hospitality, residential interiors, lighting design, and acoustic environments.",
        "accent": "terracotta",
    },
    {
        "id": "materials",
        "number": "03",
        "heading_pattern": r"^##\s*3\.\s*Newly Launched Material News.*$",
        "title": "3. Newly Launched Material News",
        "short_title": "Newly Launched Material News",
        "subtitle": "Engineered surfaces, bio-based composites, facade technologies, and sustainable material breakthroughs.",
        "accent": "sage",
    },
]

_db_instance: Optional[CaseStudyDatabase] = None


def get_db() -> CaseStudyDatabase:
    """Lazy-initializes the CaseStudyDatabase singleton."""
    global _db_instance
    if _db_instance is None:
        _db_instance = CaseStudyDatabase()
    return _db_instance


def _list_available_reports() -> List[Path]:
    """Returns Markdown reports sorted newest-first across reports/ and /tmp/reports."""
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


def _extract_metrics(header_md: str) -> List[Dict[str, str]]:
    """Extracts bulleted executive metrics from the report header."""
    metrics: List[Dict[str, str]] = []
    for match in re.finditer(r"^\s*-\s*\*\*(.+?):\*\*\s*(.+?)\s*$", header_md, re.MULTILINE):
        metrics.append({"label": match.group(1).strip(), "value": match.group(2).strip()})
    return metrics


def _parse_report_articles(section_body: str) -> Tuple[List[Dict[str, Any]], str]:
    """
    Parses structured article entries (### [Title](URL)) from a report section.
    Also returns rendered HTML via python-markdown as a safe fallback for unstructured text.
    """
    cleaned_body = re.sub(r"\n---\s*\n\*Report auto-generated.*$", "", section_body, flags=re.DOTALL).strip()
    cleaned_body = re.sub(r"\n---\s*$", "", cleaned_body).strip()

    # Drop leading italic section subtitle line if present
    cleaned_body = re.sub(r"^\*[^*\n]+\*\s*", "", cleaned_body).strip()

    fallback_html = md_lib.markdown(cleaned_body, extensions=["extra", "sane_lists"]) if cleaned_body else ""

    if not cleaned_body or cleaned_body.startswith("_No major verified"):
        return [], fallback_html

    chunks = re.split(r"(?m)^(?=###\s+)", cleaned_body)
    articles: List[Dict[str, Any]] = []

    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk.startswith("### "):
            continue

        lines = chunk.splitlines()
        heading = lines[0].replace("### ", "", 1).strip()

        link_match = re.match(r"^\[(.+?)\]\((.+?)\)$", heading)
        if link_match:
            title = link_match.group(1).strip()
            url = link_match.group(2).strip()
        else:
            title = heading
            url = ""

        meta_text = "\n".join(lines[1:])

        def _grab(label: str) -> str:
            m = re.search(rf"\*\*{re.escape(label)}:\*\*\s*([^|\n]+)", meta_text)
            return m.group(1).strip() if m else ""

        source = _grab("Source")
        studio = _grab("Studio / Manufacturer")
        typology = _grab("Typology")
        location = _grab("Location / Climate")

        materials: List[str] = []
        mat_match = re.search(r"\*\*Materials Identified:\*\*\s*(.+)", meta_text)
        if mat_match:
            raw_mats = mat_match.group(1)
            backticked = re.findall(r"`([^`]+)`", raw_mats)
            if backticked:
                materials = [m.strip() for m in backticked if m.strip() and m.strip().lower() != "specified on site"]
            else:
                materials = [m.strip() for m in raw_mats.split(",") if m.strip() and m.strip().lower() != "specified on site"]

        takeaways: List[str] = []
        in_takeaways = False
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.startswith("**Key Takeaways:**"):
                in_takeaways = True
                continue
            if in_takeaways and stripped.startswith("- "):
                takeaways.append(stripped[2:].strip())

        if not takeaways:
            for line in lines[1:]:
                stripped = line.strip()
                if stripped.startswith("- "):
                    takeaways.append(stripped[2:].strip())

        articles.append(
            {
                "title": title,
                "url": url,
                "source": source or "Verified Source",
                "studio": studio,
                "typology": typology,
                "location": location,
                "materials": materials,
                "takeaways": takeaways,
            }
        )

    return articles, fallback_html


def parse_daily_brief(report_path: Path) -> Dict[str, Any]:
    """Reads and structures a 3-part Markdown daily brief."""
    raw_text = report_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")

    # Extract title & date metadata from header
    title_match = re.search(r"^#\s+(.+)$", raw_text, re.MULTILINE)
    report_title = title_match.group(1).strip() if title_match else "ArchIntel-Agent Daily Intelligence Brief"

    date_match = re.search(r"\*\*Date:\*\*\s*([^|\n]+)", raw_text)
    report_date = date_match.group(1).strip() if date_match else report_path.stem.replace("-daily-brief", "")

    # Locate the three category headings
    matches: List[Tuple[Dict[str, str], int, int]] = []
    for sdef in SECTION_DEFS:
        m = re.search(sdef["heading_pattern"], raw_text, re.MULTILINE | re.IGNORECASE)
        if m:
            matches.append((sdef, m.start(), m.end()))

    matches.sort(key=lambda item: item[1])

    header_end = matches[0][1] if matches else len(raw_text)
    header_md = raw_text[:header_end]
    metrics = _extract_metrics(header_md)

    sections_by_id: Dict[str, Dict[str, Any]] = {}
    for idx, (sdef, _start, content_start) in enumerate(matches):
        next_start = matches[idx + 1][1] if idx + 1 < len(matches) else len(raw_text)
        section_body = raw_text[content_start:next_start]
        articles, fallback_html = _parse_report_articles(section_body)
        sections_by_id[sdef["id"]] = {
            **sdef,
            "articles": articles,
            "count": len(articles),
            "fallback_html": fallback_html,
        }

    ordered_sections: List[Dict[str, Any]] = []
    for sdef in SECTION_DEFS:
        if sdef["id"] in sections_by_id:
            ordered_sections.append(sections_by_id[sdef["id"]])
        else:
            ordered_sections.append(
                {
                    **sdef,
                    "articles": [],
                    "count": 0,
                    "fallback_html": "",
                }
            )

    total_items = sum(sec["count"] for sec in ordered_sections)

    return {
        "filename": report_path.name,
        "title": report_title,
        "date": report_date,
        "metrics": metrics,
        "total_items": total_items,
        "sections": ordered_sections,
        "has_content": True,
    }


def _collect_filter_options(db: CaseStudyDatabase) -> Dict[str, Any]:
    """Queries distinct typologies, materials, and total count from SQLite via CaseStudyDatabase."""
    typologies = set()
    materials = set()
    total_count = 0

    try:
        total_count = db.get_total_count()
        rows = db.get_all_recent(limit=500)
        for row in rows:
            raw_typ = (row.get("project_typology") or "").strip()
            if raw_typ and raw_typ.upper() != "N/A":
                typologies.add(raw_typ)
            raw_mat = (row.get("materials_used") or "").strip()
            if raw_mat and raw_mat.upper() != "N/A":
                for piece in raw_mat.split(","):
                    mat = piece.strip()
                    if mat and mat.lower() != "specified on site":
                        materials.add(mat)
    except Exception as exc:
        logger.warning("Could not load filter options from CaseStudyDatabase: %s", exc)

    return {
        "typologies": sorted(typologies),
        "materials": sorted(materials, key=lambda s: s.lower()),
        "total_count": total_count,
    }


def _split_materials(raw_materials: Optional[str]) -> List[str]:
    if not raw_materials or raw_materials.strip().upper() == "N/A":
        return []
    return [m.strip() for m in raw_materials.split(",") if m.strip()]


@app.get("/api/health")
def health_check() -> Dict[str, str]:
    """Lightweight health endpoint for Vercel & uptime monitoring."""
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def daily_brief_view(
    request: Request,
    report: Optional[str] = Query(None, description="Optional report filename from reports/"),
):
    """Renders the latest 3-Part Daily Architectural Intelligence Brief."""
    available_reports = _list_available_reports()
    selected_path: Optional[Path] = None

    if available_reports:
        if report:
            for candidate in available_reports:
                if candidate.name == report:
                    selected_path = candidate
                    break
        if selected_path is None:
            selected_path = available_reports[0]

    if selected_path is not None:
        brief = parse_daily_brief(selected_path)
    else:
        brief = {
            "filename": "",
            "title": "ArchIntel-Agent Daily Intelligence Brief",
            "date": "No report found",
            "metrics": [],
            "total_items": 0,
            "sections": [{**sdef, "articles": [], "count": 0, "fallback_html": ""} for sdef in SECTION_DEFS],
            "has_content": False,
        }

    total_db_count = 0
    try:
        total_db_count = get_db().get_total_count()
    except Exception:
        pass

    return templates.TemplateResponse(
        request=request,
        name="daily_brief.html",
        context={
            "active_page": "brief",
            "brief": brief,
            "available_reports": [p.name for p in available_reports],
            "total_db_count": total_db_count,
        },
    )


def _query_case_studies(
    q: str = "",
    category: str = "ALL",
    typology: str = "ALL",
    material: str = "ALL",
    limit: int = 60,
) -> List[Dict[str, Any]]:
    """Shared search/filter logic backed by src.case_study_db.CaseStudyDatabase."""
    db = get_db()
    clean_q = (q or "").strip()
    clean_cat = (category or "ALL").strip()
    clean_typ = (typology or "ALL").strip()
    clean_mat = (material or "ALL").strip()

    cat_arg = clean_cat if clean_cat and clean_cat != "ALL" else None
    typ_arg = clean_typ if clean_typ and clean_typ != "ALL" else None

    if clean_q:
        results = db.search_case_studies(
            query=clean_q,
            n_results=max(limit, 50),
            category=cat_arg,
            typology=typ_arg,
        )
    else:
        results = db.get_all_recent(limit=200, category=cat_arg)
        if typ_arg:
            typ_lower = typ_arg.lower()
            results = [r for r in results if typ_lower in (r.get("project_typology") or "").lower()]

    if clean_mat and clean_mat != "ALL":
        mat_lower = clean_mat.lower()
        results = [r for r in results if mat_lower in (r.get("materials_used") or "").lower()]

    formatted: List[Dict[str, Any]] = []
    for item in results[:limit]:
        enriched = dict(item)
        cat_code = enriched.get("category") or "ARCHITECTURAL_NEWS"
        enriched["category_label"] = CATEGORY_LABELS.get(cat_code, cat_code)
        enriched["materials_list"] = _split_materials(enriched.get("materials_used"))
        enriched["bullets"] = [
            b for b in (enriched.get("bullet_1"), enriched.get("bullet_2"), enriched.get("bullet_3")) if b
        ]
        if "similarity_score" in enriched and enriched["similarity_score"] is not None:
            enriched["match_pct"] = round(max(0.0, min(1.0, float(enriched["similarity_score"]))) * 100, 1)
        else:
            enriched["match_pct"] = None
        formatted.append(enriched)

    return formatted


@app.get("/case-studies", response_class=HTMLResponse)
def case_studies_view(
    request: Request,
    q: str = Query("", description="Natural language architectural search query"),
    category: str = Query("ALL", description="Category filter"),
    typology: str = Query("ALL", description="Project typology filter"),
    material: str = Query("ALL", description="Material filter"),
):
    """Renders the Case Study Search Engine backed by SQLite via src/case_study_db.py."""
    db = get_db()
    options = _collect_filter_options(db)
    results = _query_case_studies(q=q, category=category, typology=typology, material=material, limit=60)

    has_active_filters = any(
        [
            bool(q.strip()),
            category not in ("", "ALL"),
            typology not in ("", "ALL"),
            material not in ("", "ALL"),
        ]
    )

    return templates.TemplateResponse(
        request=request,
        name="case_studies.html",
        context={
            "active_page": "case_studies",
            "results": results,
            "query": q.strip(),
            "selected_category": category or "ALL",
            "selected_typology": typology or "ALL",
            "selected_material": material or "ALL",
            "typologies": options["typologies"],
            "materials": options["materials"],
            "total_db_count": options["total_count"],
            "has_active_filters": has_active_filters,
            "category_options": [
                ("ALL", "All Categories"),
                ("ARCHITECTURAL_NEWS", "Architectural News"),
                ("INTERIOR_NEWS", "Interior News"),
                ("MATERIAL_LAUNCH_NEWS", "Material Launches"),
            ],
        },
    )


@app.get("/api/case-studies")
def api_case_studies(
    q: str = Query("", description="Search query"),
    category: str = Query("ALL", description="Category filter"),
    typology: str = Query("ALL", description="Typology filter"),
    material: str = Query("ALL", description="Material filter"),
    limit: int = Query(30, ge=1, le=100),
) -> Dict[str, Any]:
    """JSON endpoint for searching verified case studies."""
    results = _query_case_studies(q=q, category=category, typology=typology, material=material, limit=limit)
    return {
        "query": q.strip(),
        "count": len(results),
        "results": results,
    }
