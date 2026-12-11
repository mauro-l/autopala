"""Adapters for the public job sources approved in T1.

Every board here renders its listing server-side (or publishes a public JSON
Feed), so the standard library is enough: ``html.parser`` reads the cards, no
browser, no JavaScript and no paid API. The parsers are pure functions over the
page text and the transport is injected, so the tests never touch the network.

Policy: one request per plan (Randstad paces three allowed pages). The scheduler
picks the hour, and a page answering anything other than 200 fails only its own
run.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urljoin

LOG = logging.getLogger(__name__)

WEREMOTO_URL = "https://www.weremoto.com/"
COMPUTRABAJO_TERMS = ("desarrollador-frontend", "react", "desarrollador-junior")
COMPUTRABAJO_URL = "https://ar.computrabajo.com/trabajo-de/{term}"

# Teamtailor publishes a public JSON Feed next to the HTML board, so the whole
# listing arrives in one request with the description included.
TEAMTAILOR_FEED_URL = "https://rooftop.na.teamtailor.com/jobs.json"
# Both boards render their cards server-side. Randstad pages through clean
# ``/trabajos/page-N/`` paths, so no query string is needed (robots disallows the
# ``search=`` variants).
TALENTIA_URL = "https://empleos.talentia.com/offers"
RANDSTAD_URL = "https://www.randstad.com.ar"
RANDSTAD_PATHS = (
    "/trabajos/",
    "/trabajos/q-informatica/",
    "/trabajos/q-programacion/",
)
RANDSTAD_DELAY_SECONDS = 2.0

_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}

# Argentina has kept a fixed -03 offset since 2009, and this offset only feeds
# the year and "hace N días" arithmetic, never a stored timestamp.
_AR = timezone(timedelta(hours=-3))

_MONTHS = {
    "ene": 1,
    "feb": 2,
    "mar": 3,
    "abr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "ago": 8,
    "sep": 9,
    "set": 9,
    "oct": 10,
    "nov": 11,
    "dic": 12,
}
_MODALITIES = {
    "remoto",
    "remote",
    "híbrido",
    "hibrido",
    "presencial",
    "presencial y remoto",
    "remoto y presencial",
    "100% remoto",
}
_JOB_TYPES = {
    "full time",
    "part time",
    "medio tiempo",
    "tiempo completo",
    "freelance",
    "contrato",
    "por hora",
    "temporal",
    "pasantía",
    "pasantia",
}
# TalentIA adds a few labels the older boards never used. Keep them separate so
# the WeRemoto/CompuTrabajo output does not change.
_EXTENDED_JOB_TYPES = _JOB_TYPES | {
    "flexible",
    "tiempo parcial",
    "jornada completa",
    "jornada parcial",
}
_DAY_MONTH = re.compile(
    r"\b(\d{1,2})\s+(ene|feb|mar|abr|may|jun|jul|ago|sep|set|oct|nov|dic)\b",
    re.IGNORECASE,
)
_DAYS_AGO = re.compile(r"hace\s+(m[aá]s\s+de\s+)?(\d+)\s+d[ií]as?", re.IGNORECASE)
_WEREMOTO_JOB_PATH = "/job-posts/"
_COMPUTRABAJO_JOB_PATH = "/ofertas-de-trabajo/oferta-de-trabajo-"
_TALENTIA_JOB_PATH = "/offers/"
_RANDSTAD_JOB_PATH = "/trabajos/"
_DAY_MONTH_YEAR = re.compile(
    r"\b(\d{1,2})\s+([a-záéíóúüñ]+)\s+(\d{4})\b", re.IGNORECASE
)
_TALENTIA_LABELS = {"modalidad", "jornada", "experiencia"}
_SENIORITY_BADGES = {
    "senior",
    "semi senior",
    "junior",
    "trainee",
    "ssr",
    "sr",
    "mid",
    "lead",
}

Transport = Callable[..., tuple[int, bytes]]


def _squash(parts: Iterable[str]) -> str:
    """Collapse a buffered run of text nodes into one single-spaced string."""
    return " ".join("".join(parts).split())


def _decode(raw: bytes | str) -> str:
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw


_TAG_RE = re.compile(r"<[^>]+>")


def _plain(value: str) -> str:
    """Collapse an HTML fragment (the Teamtailor feed ships ``content_html``)."""
    return " ".join(_TAG_RE.sub(" ", unescape(value)).split())


def _local_today() -> date:
    return datetime.now(_AR).date()


def _day_month_date(text: str, today: date) -> date | None:
    """Read a "18 nov" style date, assuming the current year unless that is future."""
    match = _DAY_MONTH.search(text)
    if match is None:
        return None
    month = _MONTHS.get(match.group(2).lower())
    if month is None:
        return None
    try:
        found = date(today.year, month, int(match.group(1)))
    except ValueError:
        return None
    if found > today + timedelta(days=1):
        try:
            found = date(today.year - 1, month, int(match.group(1)))
        except ValueError:
            return None
    return found


def _days_ago_date(text: str, today: date) -> date | None:
    """Read "Hace 6 días" / "Hoy" / "Ayer"; "más de N" keeps N as a floor."""
    match = _DAYS_AGO.search(text)
    if match is not None:
        days = int(match.group(2)) + (1 if match.group(1) else 0)
        return today - timedelta(days=days)
    lowered = text.strip().lower()
    if lowered == "hoy" or "hora" in lowered or "minuto" in lowered:
        # The model stores a date, so anything inside the last day is today.
        return today
    if lowered == "ayer":
        return today - timedelta(days=1)
    return None


def _full_date(text: str) -> date | None:
    """Read "publicado el 10 diciembre 2026" into a real date."""
    match = _DAY_MONTH_YEAR.search(text)
    if match is None:
        return None
    month = _MONTHS.get(match.group(2).lower()[:3])
    if month is None:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(1)))
    except ValueError:
        return None


def _word(value: str) -> str:
    """Letters only, so a badge with an emoji ("Remote 📍") still reads as text."""
    return " ".join(re.sub(r"[^a-záéíóúüñ ]+", " ", value.lower()).split())


def _modality(value: str) -> str | None:
    """Canonical work modality of a badge, or ``None`` when it is not one."""
    word = _word(value)
    if word in _MODALITIES:
        if "hibrid" in word:
            return "Híbrido"
        return "Presencial" if word == "presencial" else "Remoto"
    if word.startswith("remot") and len(word) <= 16:
        return "Remoto"
    return None


def _place(value: str) -> str:
    """A country or city badge ("🇨🇱 Chile"), never an emoji or a digit run."""
    word = _word(value)
    if not word or len(word) > 40 or any(ch.isdigit() for ch in word):
        return ""
    return word.title()


def _classes(attributes: Mapping[str, str | None]) -> set[str]:
    return set((attributes.get("class") or "").split())


class _WeRemotoParser(HTMLParser):
    """Read WeRemoto's server-rendered cards: title, company, badges, description."""

    _IMPLICIT_CLOSERS = {"div", "article", "section", "ul", "details", "h2", "h3", "p"}

    def __init__(self, *, today: date) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, Any]] = []
        self._today = today
        self._depth = 0
        self._card: dict[str, Any] | None = None
        self._h3: list[str] = []
        self._company: list[str] = []
        self._description: list[str] = []
        self._spans: list[list[str]] = []
        self._badges: list[str] = []
        self._in_h3 = False
        self._in_company = False
        self._in_details = False
        self._in_summary = False

    def _reset_card(self) -> None:
        self._card = {"url": None, "title": "", "company": ""}
        self._h3 = []
        self._company = []
        self._description = []
        self._spans = []
        self._badges = []
        self._in_h3 = self._in_company = self._in_details = self._in_summary = False

    def _finish_h3(self) -> None:
        if self._card is not None and not self._card["title"]:
            self._card["title"] = _squash(self._h3)
        self._in_h3 = False

    def _finish_company(self) -> None:
        if self._card is not None and not self._card["company"]:
            self._card["company"] = _squash(self._company)
        self._in_company = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "article":
            self._depth += 1
            if self._depth == 1:
                self._reset_card()
            return
        if self._card is None:
            return
        if tag in self._IMPLICIT_CLOSERS:
            if self._in_company:
                self._finish_company()
            if self._in_h3:
                self._finish_h3()
        if tag == "h3":
            self._in_h3 = True
            self._h3 = []
        elif tag == "a":
            href = attributes.get("href") or ""
            if self._in_h3 and not self._card["url"] and _WEREMOTO_JOB_PATH in href:
                self._card["url"] = urljoin(WEREMOTO_URL, href.split("#")[0])
        elif tag == "p":
            if self._card["url"] and not self._card["company"]:
                self._in_company = True
                self._company = []
        elif tag == "span":
            self._spans.append([])
        elif tag == "details":
            self._in_details = True
        elif tag == "summary":
            self._in_summary = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "article":
            if self._depth == 1:
                self._finish_card()
            self._depth = max(0, self._depth - 1)
            return
        if self._card is None:
            return
        if tag == "h3":
            self._finish_h3()
        elif tag == "p":
            self._finish_company()
        elif tag == "span":
            if self._spans:
                text = _squash(self._spans.pop())
                if text:
                    self._badges.append(text)
        elif tag == "summary":
            self._in_summary = False
        elif tag == "details":
            self._in_details = False

    def handle_data(self, data: str) -> None:
        if self._card is None:
            return
        if self._in_h3:
            self._h3.append(data)
        if self._in_company:
            self._company.append(data)
        if self._spans:
            self._spans[-1].append(data)
        if self._in_details and not self._in_summary:
            self._description.append(data)

    def _finish_card(self) -> None:
        card = self._card
        self._card = None
        if card is None:
            return
        title = str(card["title"]).strip()
        url = card["url"]
        if not title or not url:
            return
        location = ""
        posted_at: date | None = None
        job_type: str | None = None
        # The card lays the badge out as [modality or country][date][type][category],
        # so the badge right before the date is the only place the location lives.
        date_index: int | None = None
        for index, badge in enumerate(self._badges):
            if _DAY_MONTH.search(badge) or _DAYS_AGO.search(badge):
                posted_at = _day_month_date(badge, self._today) or _days_ago_date(
                    badge, self._today
                )
                date_index = index
                break
        if date_index is not None and date_index >= 1:
            label = self._badges[date_index - 1]
            location = _modality(label) or _place(label)
        for badge in self._badges:
            if _word(badge) in _JOB_TYPES:
                job_type = badge
                break
        self.rows.append(
            {
                "source": "weremoto",
                "title": title,
                "company": card["company"],
                "location": location,
                "is_remote": "presencial" not in location.lower(),
                "description": _squash(self._description),
                "posted_at": posted_at,
                "job_type": job_type,
                "url": url,
                "source_job_id": str(url).rstrip("/").rsplit("/", 1)[-1] or None,
            }
        )


class _CompuTrabajoParser(HTMLParser):
    """Read CompuTrabajo's server-rendered offer cards.

    The company link, the location paragraph and the age line each carry a
    distinct hook, so neither the visual classes nor the surrounding layout are
    guessed: a missing hook leaves the field empty instead of inventing a value.
    """

    def __init__(self, *, today: date) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, Any]] = []
        self._today = today
        self._stack: list[str] = []
        self._card: dict[str, Any] | None = None
        self._title: list[str] = []
        self._company: list[str] = []
        self._date: list[str] = []
        self._spans: list[tuple[set[str], list[str]]] = []
        self._in_title = False
        self._in_company = False
        self._in_date = False

    def _reset_card(self, data_id: str | None) -> None:
        self._card = {"id": data_id, "url": None, "title": "", "company": ""}
        self._title = []
        self._company = []
        self._date = []
        self._in_title = self._in_company = self._in_date = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        self._stack.append(tag)
        if tag == "article":
            if "box_offer" in _classes(attributes):
                self._reset_card(attributes.get("data-id"))
            return
        if self._card is None:
            return
        if tag == "a":
            href = attributes.get("href") or ""
            if not self._card["url"] and _COMPUTRABAJO_JOB_PATH in href:
                self._card["url"] = urljoin(
                    COMPUTRABAJO_URL.format(term=""), href.split("#")[0]
                )
                self._in_title = True
                self._title = []
            elif "offer-grid-article-company-url" in attributes:
                self._in_company = True
                self._company = []
        elif tag == "p" and "fc_aux" in _classes(attributes):
            self._in_date = True
            self._date = []
        elif tag == "p" and "dFlex" in _classes(attributes) and not self._card["company"]:
            # A confidential employer is plain text inside the same paragraph.
            self._in_company = True
            self._company = []
        elif tag == "span":
            self._spans.append((_classes(attributes), []))

    def handle_endtag(self, tag: str) -> None:
        if self._card is not None:
            if tag == "a":
                if self._in_title:
                    self._card["title"] = _squash(self._title)
                    self._in_title = False
                elif self._in_company:
                    self._card["company"] = _squash(self._company)
                    self._in_company = False
            elif tag == "p":
                self._in_date = False
                if self._in_company:
                    self._card["company"] = _squash(self._company)
                    self._in_company = False
            elif tag == "span" and self._spans:
                classes, buffer = self._spans.pop()
                text = _squash(buffer)
                parent = self._stack[-2] if len(self._stack) >= 2 else ""
                if text and parent == "p" and "mr10" in classes:
                    self._card.setdefault("location", text)
                elif _modality(text):
                    self._card["modality"] = _modality(text)
            elif tag == "article":
                self._finish_card()
        if self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        if self._card is None:
            return
        if self._in_title:
            self._title.append(data)
        if self._in_company:
            self._company.append(data)
        if self._in_date:
            self._date.append(data)
        if self._spans:
            self._spans[-1][1].append(data)

    def _finish_card(self) -> None:
        card = self._card
        self._card = None
        if card is None:
            return
        title = str(card.get("title") or "").strip()
        url = card.get("url")
        if not title or not url:
            return
        location = str(card.get("location") or "").strip()
        modality = str(card.get("modality") or "")
        self.rows.append(
            {
                "source": "computrabajo",
                "title": title,
                "company": card.get("company", ""),
                "location": location,
                "is_remote": "remoto" in modality.lower(),
                "description": "",
                "posted_at": _days_ago_date(_squash(self._date), self._today),
                "job_type": None,
                "url": url,
                "source_job_id": card.get("id"),
            }
        )


def parse_weremoto(page: str, *, today: date) -> list[dict[str, Any]]:
    parser = _WeRemotoParser(today=today)
    parser.feed(page)
    parser.close()
    return parser.rows


def parse_computrabajo(page: str, *, today: date) -> list[dict[str, Any]]:
    parser = _CompuTrabajoParser(today=today)
    parser.feed(page)
    parser.close()
    return parser.rows


def fetch_weremoto(
    *, transport: Transport, today: date | None = None
) -> list[Mapping[str, Any]]:
    """One request for WeRemoto's listing; a non-200 fails only this run."""
    status, raw = transport("GET", WEREMOTO_URL, dict(_HEADERS), None, timeout=30.0)
    if status != 200:
        raise RuntimeError(f"weremoto returned http {status}")
    return parse_weremoto(_decode(raw), today=today or _local_today())


def fetch_computrabajo(
    term: str, *, transport: Transport, today: date | None = None
) -> list[Mapping[str, Any]]:
    """One request per search term, never a paged crawl of the board."""
    url = COMPUTRABAJO_URL.format(term=term)
    status, raw = transport("GET", url, dict(_HEADERS), None, timeout=30.0)
    if status != 200:
        raise RuntimeError(f"computrabajo returned http {status}")
    return parse_computrabajo(_decode(raw), today=today or _local_today())


# --------------------------------------------------------------------------- #
# Teamtailor JSON Feed
# --------------------------------------------------------------------------- #


def parse_teamtailor_feed(payload: bytes | str, *, today: date) -> list[dict[str, Any]]:
    """Read one Teamtailor JSON Feed 1.1 document.

    The feed carries the full description and a schema.org ``JobPosting``, so no
    detail request is needed. A malformed item is skipped instead of failing the
    whole feed, because one bad record is not worth the twelve good ones.
    """
    parsed: Any = json.loads(_decode(payload))
    if not isinstance(parsed, Mapping):
        raise RuntimeError("teamtailor returned an unexpected response")
    items = parsed.get("items")
    if not isinstance(items, list):
        raise RuntimeError("teamtailor returned an unexpected response")
    feed_title = str(parsed.get("title") or "").strip()
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        posting = item.get("_jobposting")
        posting = posting if isinstance(posting, Mapping) else {}
        title = str(posting.get("title") or item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not url:
            continue
        organization = posting.get("hiringOrganization")
        company = ""
        if isinstance(organization, Mapping):
            company = str(organization.get("name") or "").strip()
        location = ""
        places = posting.get("jobLocation")
        if isinstance(places, list) and places and isinstance(places[0], Mapping):
            address = places[0].get("address")
            if isinstance(address, Mapping):
                location = str(address.get("addressLocality") or "").strip()
        remote = str(posting.get("jobLocationType") or "").upper() == "TELECOMMUTE"
        description = _plain(
            str(item.get("content_html") or posting.get("description") or "")
        )
        rows.append(
            {
                "source": "teamtailor",
                "title": title,
                "company": company or feed_title,
                "location": location,
                "is_remote": remote or "remote" in location.lower(),
                "description": description,
                "posted_at": item.get("date_published") or posting.get("datePosted"),
                "job_type": posting.get("employmentType"),
                "url": url,
                "source_job_id": item.get("id"),
            }
        )
    return rows


def fetch_teamtailor(
    *, transport: Transport, today: date | None = None
) -> list[Mapping[str, Any]]:
    """One request for the public JSON Feed; no browser, no detail fetch."""
    headers = dict(_HEADERS)
    headers["Accept"] = "application/feed+json,application/json;q=0.9,*/*;q=0.8"
    status, raw = transport("GET", TEAMTAILOR_FEED_URL, headers, None, timeout=30.0)
    if status != 200:
        raise RuntimeError(f"teamtailor returned http {status}")
    return parse_teamtailor_feed(raw, today=today or _local_today())


# --------------------------------------------------------------------------- #
# TalentIA (server-rendered cards)
# --------------------------------------------------------------------------- #


class _TalentiaParser(HTMLParser):
    """Read TalentIA's server-rendered cards.

    Every card is one anchor to ``/offers/<slug>``. The title is the ``h3``, the
    company is the logo's ``aria-label`` (fallback: the company button), and the
    location/modality/job-type/experience badges are plain spans. The card has no
    description, so the row carries an empty one: the listing is cheaper than ten
    detail requests and the title still scores.
    """

    def __init__(self, *, today: date) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, Any]] = []
        self._today = today
        self._card: dict[str, Any] | None = None
        self._title: list[str] = []
        self._button: list[str] = []
        self._logo = ""
        self._spans: list[tuple[list[str], bool]] = []
        self._in_title = False
        self._in_button = False
        self._in_logo = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "a":
            href = attributes.get("href") or ""
            if self._card is None and href.startswith(_TALENTIA_JOB_PATH):
                self._card = {
                    "url": urljoin(TALENTIA_URL, href.split("#")[0]),
                    "title": "",
                    "company": "",
                    "spans": [],
                }
                self._title = []
                self._button = []
                self._logo = ""
                self._spans = []
                self._in_title = self._in_button = self._in_logo = False
            return
        if self._card is None:
            return
        if tag == "h3":
            self._in_title = True
            self._title = []
        elif tag == "button":
            self._in_button = True
            self._button = []
        elif tag == "div" and attributes.get("role") == "img":
            self._in_logo = True
            if not self._logo:
                self._logo = str(attributes.get("aria-label") or "").strip()
        elif tag == "span":
            self._spans.append(([], self._in_logo))

    def handle_endtag(self, tag: str) -> None:
        if self._card is None:
            return
        if tag == "h3":
            if self._in_title and not self._card["title"]:
                self._card["title"] = _squash(self._title)
            self._in_title = False
        elif tag == "button":
            if self._in_button and not self._card["company"]:
                self._card["company"] = _squash(self._button)
            self._in_button = False
        elif tag == "div":
            self._in_logo = False
        elif tag == "span":
            if self._spans:
                buffer, ignored = self._spans.pop()
                text = _squash(buffer)
                if text and not ignored:
                    self._card["spans"].append(text)
        elif tag == "a":
            self._finish_card()

    def handle_data(self, data: str) -> None:
        if self._card is None:
            return
        if self._in_title:
            self._title.append(data)
        if self._in_button:
            self._button.append(data)
        if self._spans:
            self._spans[-1][0].append(data)

    def _finish_card(self) -> None:
        card = self._card
        self._card = None
        if card is None:
            return
        title = str(card["title"]).strip()
        url = card["url"]
        if not title or not url:
            return
        location = ""
        modality = ""
        job_type = None
        posted_at: date | None = None
        for text in card["spans"]:
            word = _word(text)
            if not word or text == "—" or word in _TALENTIA_LABELS:
                continue
            age = _days_ago_date(text, self._today)
            if age is not None:
                posted_at = posted_at or age
                continue
            found = _modality(text)
            if found is not None:
                modality = modality or found
                continue
            if word in _EXTENDED_JOB_TYPES:
                job_type = job_type or text
                continue
            if word in _SENIORITY_BADGES:
                continue
            if not location and ("," in text or len(text) > 2):
                location = text.strip()
        company = str(card["company"] or self._logo).strip()
        slug = url.rstrip("/").rsplit("/", 1)[-1] or None
        self.rows.append(
            {
                "source": "talentia",
                "title": title,
                "company": company,
                "location": location,
                "is_remote": modality == "Remoto" or _modality(location) == "Remoto",
                "description": "",
                "posted_at": posted_at,
                "job_type": job_type,
                "url": url,
                "source_job_id": slug,
            }
        )


def parse_talentia(page: str, *, today: date) -> list[dict[str, Any]]:
    parser = _TalentiaParser(today=today)
    parser.feed(page)
    parser.close()
    return parser.rows


def fetch_talentia(
    *, transport: Transport, today: date | None = None
) -> list[Mapping[str, Any]]:
    """One request for TalentIA's listing; each card is a job."""
    status, raw = transport("GET", TALENTIA_URL, dict(_HEADERS), None, timeout=30.0)
    if status != 200:
        raise RuntimeError(f"talentia returned http {status}")
    return parse_talentia(_decode(raw), today=today or _local_today())


# --------------------------------------------------------------------------- #
# Randstad Argentina (server-rendered cards)
# --------------------------------------------------------------------------- #


class _RandstadParser(HTMLParser):
    """Read one Randstad listing page.

    Each offer is an ``li[data-rs-card]``: the title anchor, a ``cards__meta`` list
    carrying the location and job type, a description snippet and the publication
    date. Randstad is the posting entity, so the company is the board name; the
    client is not published on the card.
    """

    def __init__(self, *, today: date) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[dict[str, Any]] = []
        self._today = today
        self._card: dict[str, Any] | None = None
        self._title: list[str] = []
        self._meta: list[list[str] | None] = []
        self._current_meta: list[str] | None = None
        self._description: list[str] = []
        self._date: list[str] = []
        self._in_title = self._in_description = self._in_date = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "li" and "data-rs-card" in attributes:
            self._finish_card()
            self._card = {}
            self._title = []
            self._meta = []
            self._current_meta = None
            self._description = []
            self._date = []
            self._in_title = self._in_description = self._in_date = False
            return
        if self._card is None:
            return
        job_id = str(attributes.get("data-jobid") or "").strip()
        if job_id and not self._card.get("job_id"):
            self._card["job_id"] = job_id
        if tag == "a" and "cards__link" in _classes(attributes):
            href = attributes.get("href") or ""
            if href.startswith(_RANDSTAD_JOB_PATH) and not self._card.get("url"):
                self._card["url"] = urljoin(RANDSTAD_URL, href.split("#")[0])
            self._in_title = True
            self._title = []
        elif tag == "li" and "cards__meta-item" in _classes(attributes):
            self._current_meta = []
        elif tag == "div" and "cards__description" in _classes(attributes):
            self._in_description = True
            self._description = []
        elif tag == "span" and "cards__date" in _classes(attributes):
            self._in_date = True
            self._date = []

    def handle_endtag(self, tag: str) -> None:
        if self._card is None:
            return
        if tag == "a" and self._in_title:
            if not self._card.get("title"):
                self._card["title"] = _squash(self._title)
            self._in_title = False
        elif tag == "li" and self._current_meta is not None:
            text = _squash(self._current_meta)
            if text:
                self._card.setdefault("meta", []).append(text)
            self._current_meta = None
        elif tag == "div" and self._in_description:
            if not self._card.get("description"):
                self._card["description"] = _squash(self._description)
            self._in_description = False
        elif tag == "span" and self._in_date:
            if not self._card.get("date"):
                self._card["date"] = _squash(self._date)
            self._in_date = False

    def handle_data(self, data: str) -> None:
        if self._card is None:
            return
        if self._in_title:
            self._title.append(data)
        if self._current_meta is not None:
            self._current_meta.append(data)
        if self._in_description:
            self._description.append(data)
        if self._in_date:
            self._date.append(data)

    def close(self) -> None:
        super().close()
        self._finish_card()

    def _finish_card(self) -> None:
        card = self._card
        self._card = None
        if not card:
            return
        title = str(card.get("title") or "").strip()
        url = card.get("url")
        if not title or not url:
            return
        location = ""
        job_type = None
        for text in card.get("meta", []):
            if _word(text) in _EXTENDED_JOB_TYPES:
                job_type = job_type or text
            elif not location:
                location = text
        job_id = str(card.get("job_id") or "")
        if not job_id:
            match = re.search(r"_(\d{6,})/?$", url)
            job_id = match.group(1) if match else ""
        self.rows.append(
            {
                "source": "randstad",
                "title": title,
                "company": "Randstad",
                "location": location,
                "is_remote": _modality(location) == "Remoto",
                "description": str(card.get("description") or ""),
                "posted_at": _full_date(str(card.get("date") or "")),
                "job_type": job_type,
                "url": url,
                "source_job_id": job_id or None,
            }
        )


def parse_randstad(page: str, *, today: date) -> list[dict[str, Any]]:
    parser = _RandstadParser(today=today)
    parser.feed(page)
    parser.close()
    return parser.rows


def fetch_randstad(
    *,
    transport: Transport,
    today: date | None = None,
    paths: Iterable[str] = RANDSTAD_PATHS,
    delay_seconds: float = RANDSTAD_DELAY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Mapping[str, Any]]:
    """Fetch a few allowed Randstad pages, pacing between requests.

    A listing with 500+ offers is too broad to crawl entirely; the fresh first page
    plus the two allowed technology keyword pages keep this to three requests. A
    failed page is logged and skipped, so one 503 does not lose the other pages.
    """
    reference = today or _local_today()
    rows: list[Mapping[str, Any]] = []
    failed: list[str] = []
    last_status: int | None = None
    for index, path in enumerate(paths):
        if index:
            sleep(delay_seconds)
        url = urljoin(RANDSTAD_URL, path)
        status, raw = transport("GET", url, dict(_HEADERS), None, timeout=30.0)
        last_status = status
        if status != 200:
            failed.append(path)
            continue
        rows.extend(parse_randstad(_decode(raw), today=reference))
    if failed:
        LOG.warning("randstad skipped %s", ", ".join(failed))
        if not rows:
            raise RuntimeError(f"randstad returned http {last_status}")
    return rows
