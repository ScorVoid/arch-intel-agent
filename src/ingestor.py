"""
Module: src/ingestor.py
Purpose: Strict RSS/Atom Feed Ingestion with Canonical Domain Guarding
         and Editorial Cover Photography Extraction.

Architectural Design Notes for AI Engineering:
---------------------------------------------
1. Zero-Trust Web Ingestion:
   LLM systems easily hallucinate or pick up junk if fed arbitrary web search
   results or SEO clickbait. By validating against a strict whitelist of
   authoritative architectural publications, we ensure high signal-to-noise ratio.
2. Multi-Layer Cover Image Extraction:
   Modern architectural portals demand high-resolution editorial photography.
   This ingestor inspects RSS/Atom media metadata (`media:content`,
   `media:thumbnail`, `enclosure`, inline HTML images), then article metadata
   (`og:image`, `twitter:image`, `image_src`, JSON-LD, featured `<article>` img),
   falling back gracefully to curated architectural/interior/material collections
   matched by typology and material tags.
3. Graceful Network Resilience:
   Web scrapers frequently face rate limits, network timeouts, or malformed HTML.
   We use `httpx` with timeout limits and headers, plus fallback to RSS summaries
   if full-page body extraction fails.
"""

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

try:
    import yaml
except ImportError:
    from ruamel.yaml import YAML

    _yaml_parser = YAML(typ="safe")

    class _YamlCompat:
        @staticmethod
        def safe_load(f):
            return _yaml_parser.load(f)

    yaml = _YamlCompat()

import feedparser
import httpx
from bs4 import BeautifulSoup

# Configure logging to clearly visualize pipeline activity
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ArchIntel.Ingestor")

# Default path to trusted sources YAML configuration
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "trusted_sources.yaml"

# Curated, verified high-resolution architectural photography collections
FALLBACK_IMAGES: Dict[str, List[str]] = {
    "arch_concrete": [
        "https://images.unsplash.com/photo-1511818966892-d7d671e672a2?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1518005020951-eccb494ad742?auto=format&fit=crop&w=1200&q=80",
    ],
    "arch_timber": [
        "https://images.unsplash.com/photo-1513694203232-719a280e022f?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1600585154340-be6161a56a0c?auto=format&fit=crop&w=1200&q=80",
    ],
    "arch_civic": [
        "https://images.unsplash.com/photo-1486406146926-c627a92ad1ab?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1487958449943-2429e8be8625?auto=format&fit=crop&w=1200&q=80",
    ],
    "arch_reuse": [
        "https://images.unsplash.com/photo-1497366216548-37526070297c?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1479839672679-a46483c0e7c8?auto=format&fit=crop&w=1200&q=80",
    ],
    "arch_general": [
        "https://images.unsplash.com/photo-1487958449943-2429e8be8625?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1503387762-592deb58ef4e?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1479839672679-a46483c0e7c8?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1600585154340-be6161a56a0c?auto=format&fit=crop&w=1200&q=80",
    ],
    "int_hospitality": [
        "https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1618221195710-dd6b41faaea6?auto=format&fit=crop&w=1200&q=80",
    ],
    "int_retail": [
        "https://images.unsplash.com/photo-1441986300917-64674bd600d8?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1600607687939-ce8a6c25118c?auto=format&fit=crop&w=1200&q=80",
    ],
    "int_general": [
        "https://images.unsplash.com/photo-1618221195710-dd6b41faaea6?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1600210492486-724fe5c67fb0?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1616486338812-3dadae4b4ace?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1600607687939-ce8a6c25118c?auto=format&fit=crop&w=1200&q=80",
    ],
    "mat_timber": [
        "https://images.unsplash.com/photo-1546484396-fb3fc6f95f98?auto=format&fit=crop&w=1200&q=80",
    ],
    "mat_stone_brick": [
        "https://images.unsplash.com/photo-1517581177682-a085bb7ffb15?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1504307651254-35680f356dfd?auto=format&fit=crop&w=1200&q=80",
    ],
    "mat_bio_textile": [
        "https://images.unsplash.com/photo-1528459801416-a9e53bbf4e17?auto=format&fit=crop&w=1200&q=80",
    ],
    "mat_steel_concrete": [
        "https://images.unsplash.com/photo-1558618666-fcd25c85cd64?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1518005020951-eccb494ad742?auto=format&fit=crop&w=1200&q=80",
    ],
    "mat_general": [
        "https://images.unsplash.com/photo-1518005020951-eccb494ad742?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1546484396-fb3fc6f95f98?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1528459801416-a9e53bbf4e17?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1558618666-fcd25c85cd64?auto=format&fit=crop&w=1200&q=80",
        "https://images.unsplash.com/photo-1517581177682-a085bb7ffb15?auto=format&fit=crop&w=1200&q=80",
    ],
}

_BAD_IMG_TOKENS = (
    "pixel",
    "1x1",
    "spacer",
    "blank",
    "tracking",
    "gravatar",
    "avatar",
    "favicon",
    "sprite",
    "logo",
    "icon",
    "badge",
    "doubleclick",
    "feedburner",
    "adsystem",
    "emoji",
)


def is_valid_image_url(url: Optional[str]) -> bool:
    """Filters out malformed URLs, data URIs, SVGs, tracking pixels, and logos."""
    if not url or not isinstance(url, str):
        return False
    candidate = url.strip()
    if not candidate.startswith(("http://", "https://")):
        return False
    lower = candidate.lower()
    if lower.startswith("data:") or ".svg" in lower.split("?")[0]:
        return False
    if any(tok in lower for tok in _BAD_IMG_TOKENS):
        return False
    return True


def get_fallback_image(
    category: str = "",
    typology: str = "",
    materials: str = "",
    title: str = "",
    seed: str = "",
) -> str:
    """
    Selects a deterministic, context-aware high-resolution architectural cover photograph
    matched to the project's category, typology, materials, and title.
    """
    cat = (category or "").upper()
    haystack = " ".join([typology or "", materials or "", title or ""]).lower()

    if "MATERIAL" in cat:
        if any(k in haystack for k in ("wool", "bio", "textile", "kvadrat", "cork", "fabric", "acoustic", "offcut")):
            bucket = "mat_bio_textile"
        elif any(k in haystack for k in ("timber", "wood", "oak", "walnut", "clt", "plywood", "rosewood", "bamboo")):
            bucket = "mat_timber"
        elif any(k in haystack for k in ("brick", "terracotta", "stone", "laterite", "granite", "tile", "lime")):
            bucket = "mat_stone_brick"
        elif any(k in haystack for k in ("steel", "metal", "aluminium", "aluminum", "waste", "auto", "concrete")):
            bucket = "mat_steel_concrete"
        else:
            bucket = "mat_general"
    elif "INTERIOR" in cat:
        if any(k in haystack for k in ("restaurant", "dining", "cafe", "hotel", "hospitality", "resort", "bar")):
            bucket = "int_hospitality"
        elif any(k in haystack for k in ("store", "retail", "shop", "gallery", "showroom", "exhibition")):
            bucket = "int_retail"
        else:
            bucket = "int_general"
    else:
        if any(k in haystack for k in ("brutalist", "concrete", "monolith", "shell", "bunker")):
            bucket = "arch_concrete"
        elif any(k in haystack for k in ("timber", "wood", "clt", "mass timber", "pavilion", "cabin")):
            bucket = "arch_timber"
        elif any(k in haystack for k in ("reuse", "power station", "converted", "adaptive", "brick", "warehouse", "heritage")):
            bucket = "arch_reuse"
        elif any(k in haystack for k in ("opera", "museum", "civic", "fire", "stirling", "cultural", "station", "campus", "tower")):
            bucket = "arch_civic"
        else:
            bucket = "arch_general"

    pool = FALLBACK_IMAGES.get(bucket, FALLBACK_IMAGES["arch_general"])
    digest_input = f"{seed}|{title}|{cat}".encode("utf-8", errors="ignore")
    idx = int(hashlib.md5(digest_input).hexdigest(), 16) % len(pool)
    return pool[idx]


def estimate_reading_time(text: str) -> str:
    """Estimates editorial reading time in minutes from extracted text."""
    words = len(re.findall(r"\S+", text or ""))
    if words <= 0:
        return "2 min read"
    minutes = max(1, min(18, round(words / 220)))
    return f"{minutes} min read"


def _pick_largest_srcset(srcset: str) -> Optional[str]:
    """Selects the highest-resolution image URL from an HTML srcset attribute."""
    if not srcset:
        return None
    best_url = None
    best_score = -1
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0]
        score = 0
        if len(tokens) > 1:
            m = re.match(r"(\d+)(w|x)", tokens[1])
            if m:
                score = int(m.group(1))
        if score > best_score and is_valid_image_url(url):
            best_score = score
            best_url = url
    return best_url


class DomainGuard:
    """
    Enforces strict whitelisting of domains. Any URL outside the allowed domains
    is immediately rejected before fetching to protect pipeline integrity.
    """

    def __init__(self, allowed_domains: List[str]):
        self.allowed_domains = {d.lower().strip() for d in allowed_domains}

    def is_allowed(self, url: str) -> bool:
        """Validates if the provided URL's domain or parent domain matches the whitelist."""
        if not url:
            return False
        try:
            parsed = urlparse(url)
            hostname = (parsed.netloc or "").lower().split(":")[0]
            if not hostname:
                return False

            if hostname in self.allowed_domains:
                return True

            parts = hostname.split(".")
            if len(parts) > 2:
                parent_domain = ".".join(parts[-2:])
                if parent_domain in self.allowed_domains:
                    return True

            return False
        except Exception as e:
            logger.warning(f"Domain validation error for URL '{url}': {e}")
            return False


class FeedIngestor:
    """
    Handles fetching and parsing of trusted RSS feeds, domain verification,
    article full-text extraction, and multi-layer cover photography extraction.
    """

    def __init__(self, config_file: Optional[Path] = None):
        self.config_path = config_file or CONFIG_PATH
        self.config = self._load_config()
        self.domain_guard = DomainGuard(self.config.get("allowed_domains", []))
        self.sources = self.config.get("sources", [])

        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36 ArchIntelBot/1.0"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

    def _load_config(self) -> Dict[str, Any]:
        """Loads and parses the YAML whitelist config."""
        if not self.config_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {self.config_path}")
        with open(self.config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def extract_rss_image(self, entry: Any, base_url: str = "") -> Optional[str]:
        """
        Extracts the best cover image from an RSS/Atom feedparser entry:
        1) media:content (preferring largest width)
        2) media:thumbnail
        3) enclosure / links[rel='enclosure']
        4) embedded <img> inside content:encoded or summary HTML
        """
        # 1. media:content
        media_content = entry.get("media_content") or []
        if media_content:
            ranked = []
            for item in media_content:
                m_url = item.get("url", "")
                m_type = (item.get("type") or "").lower()
                if m_type and not m_type.startswith("image/"):
                    continue
                if base_url:
                    m_url = urljoin(base_url, m_url)
                if is_valid_image_url(m_url):
                    try:
                        width = int(item.get("width") or 0)
                    except ValueError:
                        width = 0
                    ranked.append((width, m_url))
            if ranked:
                ranked.sort(key=lambda x: x[0], reverse=True)
                return ranked[0][1]

        # 2. media:thumbnail
        media_thumbs = entry.get("media_thumbnail") or []
        for thumb in media_thumbs:
            t_url = thumb.get("url", "")
            if base_url:
                t_url = urljoin(base_url, t_url)
            if is_valid_image_url(t_url):
                return t_url

        # 3. enclosure(s)
        enclosures = list(entry.get("enclosures") or [])
        for link_item in entry.get("links") or []:
            if link_item.get("rel") == "enclosure":
                enclosures.append(link_item)

        for enc in enclosures:
            e_url = enc.get("href") or enc.get("url") or ""
            e_type = (enc.get("type") or "").lower()
            if e_type and not e_type.startswith("image/"):
                continue
            if base_url:
                e_url = urljoin(base_url, e_url)
            if is_valid_image_url(e_url):
                return e_url

        # 4. Inline <img> in content:encoded or summary
        html_blobs = []
        for content_obj in entry.get("content") or []:
            val = content_obj.get("value")
            if val:
                html_blobs.append(val)
        if entry.get("summary"):
            html_blobs.append(entry.get("summary"))

        for blob in html_blobs:
            try:
                soup = BeautifulSoup(blob, "html.parser")
                for img in soup.find_all("img"):
                    candidate = (
                        img.get("data-src")
                        or img.get("data-lazy-src")
                        or _pick_largest_srcset(img.get("srcset") or "")
                        or img.get("src")
                        or ""
                    )
                    if base_url:
                        candidate = urljoin(base_url, candidate)
                    if is_valid_image_url(candidate):
                        return candidate
            except Exception:
                continue

        return None

    def extract_html_image(self, soup: BeautifulSoup, base_url: str) -> Optional[str]:
        """
        Extracts the featured project cover photo from article HTML:
        1) og:image / og:image:secure_url
        2) twitter:image / twitter:image:src
        3) <link rel="image_src">
        4) JSON-LD Article/NewsArticle image
        5) First prominent <img> inside <article>, <main>, or body
        """
        meta_specs = [
            ("property", "og:image:secure_url"),
            ("property", "og:image"),
            ("name", "og:image"),
            ("name", "twitter:image"),
            ("property", "twitter:image"),
            ("name", "twitter:image:src"),
        ]
        for attr, val in meta_specs:
            tag = soup.find("meta", attrs={attr: val})
            if tag and tag.get("content"):
                candidate = urljoin(base_url, tag["content"].strip())
                if is_valid_image_url(candidate):
                    return candidate

        link_tag = soup.find("link", rel="image_src")
        if link_tag and link_tag.get("href"):
            candidate = urljoin(base_url, link_tag["href"].strip())
            if is_valid_image_url(candidate):
                return candidate

        # JSON-LD structured data
        for script_tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                raw_json = script_tag.string or script_tag.get_text() or ""
                if not raw_json.strip():
                    continue
                payload = json.loads(raw_json)
                nodes = payload if isinstance(payload, list) else [payload]
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    graph = node.get("@graph")
                    candidates = graph if isinstance(graph, list) else [node]
                    for entry in candidates:
                        if not isinstance(entry, dict):
                            continue
                        img_field = entry.get("image")
                        urls: List[str] = []
                        if isinstance(img_field, str):
                            urls.append(img_field)
                        elif isinstance(img_field, dict) and img_field.get("url"):
                            urls.append(str(img_field["url"]))
                        elif isinstance(img_field, list):
                            for elem in img_field:
                                if isinstance(elem, str):
                                    urls.append(elem)
                                elif isinstance(elem, dict) and elem.get("url"):
                                    urls.append(str(elem["url"]))
                        for u in urls:
                            resolved = urljoin(base_url, u.strip())
                            if is_valid_image_url(resolved):
                                return resolved
            except Exception:
                continue

        # Featured <img> inside main article container
        container = soup.find("article") or soup.find("main") or soup.body
        if container:
            for img in container.find_all("img"):
                # Skip tiny explicitly sized icons
                try:
                    w = int(img.get("width") or 0)
                    h = int(img.get("height") or 0)
                    if (w and w < 220) or (h and h < 140):
                        continue
                except ValueError:
                    pass

                candidate = (
                    img.get("data-src")
                    or img.get("data-lazy-src")
                    or img.get("data-original")
                    or _pick_largest_srcset(img.get("srcset") or "")
                    or img.get("src")
                    or ""
                )
                resolved = urljoin(base_url, candidate.strip())
                if is_valid_image_url(resolved):
                    return resolved

        return None

    def fetch_article_details(self, url: str, client: httpx.Client) -> Dict[str, Any]:
        """
        Fetches the article webpage and extracts clean readable text,
        featured cover image URL, and estimated reading time.
        """
        result: Dict[str, Any] = {"text": "", "image_url": None, "reading_time": "2 min read"}

        if not self.domain_guard.is_allowed(url):
            logger.warning(f"SECURITY GUARD: URL rejected by domain whitelist: {url}")
            return result

        try:
            response = client.get(url, headers=self.headers, timeout=10.0, follow_redirects=True)
            if response.status_code != 200:
                logger.debug(f"Failed to fetch {url} (HTTP {response.status_code})")
                return result

            soup = BeautifulSoup(response.text, "html.parser")

            # Extract cover image BEFORE stripping <head>/<header>/<figure>
            result["image_url"] = self.extract_html_image(soup, str(response.url))

            # Remove non-content elements for clean body text
            for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form", "noscript", "svg"]):
                tag.decompose()

            article_tag = soup.find("article") or soup.find("main") or soup.find(id="content") or soup.body
            if not article_tag:
                return result

            paragraphs = [p.get_text(separator=" ", strip=True) for p in article_tag.find_all("p")]
            cleaned_text = "\n\n".join(p for p in paragraphs if len(p) > 25)
            result["text"] = cleaned_text[:4000]
            result["reading_time"] = estimate_reading_time(cleaned_text)
            return result

        except Exception as e:
            logger.debug(f"Could not extract full details for {url}: {e}")
            return result

    def fetch_full_text(self, url: str, client: httpx.Client) -> str:
        """Backwards-compatible wrapper returning extracted article body text."""
        return self.fetch_article_details(url, client).get("text", "")

    def ingest_feed(self, source: Dict[str, Any], max_items: int = 5) -> List[Dict[str, Any]]:
        """
        Parses a single feed, filters entries against the domain guard,
        and extracts article payloads including cover photography and reading time.
        """
        feed_url = source.get("feed_url")
        source_name = source.get("name")
        category_hint = source.get("category_hint", "GENERAL")
        logger.info(f"Ingesting feed: {source_name} ({feed_url})")

        articles: List[Dict[str, Any]] = []

        try:
            parsed_feed = feedparser.parse(feed_url)
            if not parsed_feed.entries:
                logger.warning(f"No entries returned for {source_name}")
                return articles

            with httpx.Client(http2=False) as client:
                for entry in parsed_feed.entries[:max_items]:
                    link = entry.get("link", "").strip()
                    title = entry.get("title", "").strip()
                    published = entry.get("published", "") or entry.get("updated", "")

                    if not link or not title:
                        continue

                    if not self.domain_guard.is_allowed(link):
                        logger.warning(f"Skipping link from unauthorized domain: {link}")
                        continue

                    rss_summary = ""
                    if "summary" in entry:
                        rss_summary = BeautifulSoup(entry.summary, "html.parser").get_text(strip=True)

                    rss_image = self.extract_rss_image(entry, base_url=link)
                    details = self.fetch_article_details(link, client)

                    content_to_use = details["text"] if details["text"] else rss_summary
                    best_image = details["image_url"] or rss_image or get_fallback_image(
                        category=category_hint,
                        title=title,
                        seed=link,
                    )
                    reading_time = details["reading_time"] if details["text"] else estimate_reading_time(rss_summary)

                    articles.append(
                        {
                            "title": title,
                            "url": link,
                            "source_name": source_name,
                            "publish_date": published,
                            "raw_content": content_to_use,
                            "rss_summary": rss_summary,
                            "category_hint": category_hint,
                            "image_url": best_image,
                            "reading_time": reading_time,
                        }
                    )

            logger.info(f"Successfully ingested {len(articles)} articles from {source_name}")
        except Exception as e:
            logger.error(f"Error reading feed {source_name}: {e}")

        return articles

    def ingest_all(self, max_items_per_source: int = 3) -> List[Dict[str, Any]]:
        """Iterates over all enabled trusted sources and extracts articles."""
        all_articles: List[Dict[str, Any]] = []
        for source in self.sources:
            if not source.get("enabled", True):
                continue
            items = self.ingest_feed(source, max_items=max_items_per_source)
            all_articles.extend(items)
        return all_articles


if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("ArchIntel-Agent: Live Ingestor & Image Extraction Dry Run")
    print("=" * 60)

    ingestor = FeedIngestor()
    print(f"Loaded {len(ingestor.sources)} sources from configuration.")
    sample_articles = ingestor.ingest_feed(ingestor.sources[0], max_items=2)
    for i, art in enumerate(sample_articles, 1):
        print(f"\n--- Article {i} ---")
        print(f"Title:        {art['title']}")
        print(f"Image URL:    {art['image_url']}")
        print(f"Reading Time: {art['reading_time']}")
        print(f"URL:          {art['url']}")
