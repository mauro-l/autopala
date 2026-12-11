"""The two public HTML boards: planning, card mapping and failure isolation."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.pages import (
    COMPUTRABAJO_TERMS,
    fetch_computrabajo,
    fetch_randstad,
    fetch_talentia,
    fetch_teamtailor,
    fetch_weremoto,
    parse_computrabajo,
    parse_randstad,
    parse_talentia,
    parse_teamtailor_feed,
    parse_weremoto,
)
from app.worker import (
    COMPUTRABAJO_HOUR,
    DAILY_HOURS,
    WEREMOTO_HOUR,
    SourcePlan,
    adapt_rows,
    due_plans,
)

AR = timezone(timedelta(hours=-3))
TODAY = date(2026, 11, 18)


def at(hour: int) -> datetime:
    return datetime(2026, 11, 18, hour, tzinfo=AR)


WEREMOTO_CARD = """
<article class="card">
  <h3><a href="/job-posts/id-web-designer-pavago-1">Web Designer</a></h3>
  <p>pavago</p>
  <div><span>Remoto</span><span>18 nov</span>
    <a href="/job-posts/id-web-designer-pavago-1">Ver trabajo</a></div>
  <div><div><span>Full Time</span><span>Programación</span></div></div>
  <details><summary>Ver descripción Ocultar descripción</summary>
    <p>Rol: Web Designer en Pavago. Ubicación: Remoto - Argentina.</p>
  </details>
</article>
"""

COMPUTRABAJO_CARD = """
<article class="box_offer sel " data-id='1EEAA028AE88572861373E686DCF3405'>
  <h2 class="fs18 fwB prB">
    <a class="js-o-link fc_base"
       href="/ofertas-de-trabajo/oferta-de-trabajo-de-desarrolladora-frontend-ssrsr-en-retiro-1EEAA028AE88572861373E686DCF3405#lc=ListOffers-Score4-0">
      Desarrollador/a Frontend SSR/SR
    </a>
  </h2>
  <p class="dFlex vm_fx fs16 fc_base mt5"><span class="icon i_verificada mr5"></span>
    <a class="fc_base t_ellipsis"
       href="https://ar.computrabajo.com/empresas/ofertas-de-trabajo-de-america-virtual"
       offer-grid-article-company-url>AMERICA VIRTUAL S.A.</a></p>
  <p class="fs16 fc_base mt5"><span class="mr10">Retiro, Capital Federal</span></p>
  <div class="fs13 mt15"><span class="dIB mr10"><span class="icon i_home_office"></span>Presencial y remoto</span></div>
  <p class="fs13 fc_aux mt15">Hace  6  d&#xED;as</p>
</article>
"""

TEAMTAILOR_FEED = json.dumps(
    {
        "version": "https://jsonfeed.org/version/1.1",
        "title": "Rooftop.dev",
        "items": [
            {
                "id": "ec5c9b90-ecf1-4e69-83ac-81e5d4c00d93",
                "title": "Analista de control de gestión (Upstream - Buenos Aires)",
                "url": (
                    "https://rooftop.na.teamtailor.com/jobs/"
                    "750786-analista-de-control-de-gestion-upstream-buenos-aires"
                ),
                "date_published": "2026-12-01T15:45:23-03:00",
                "content_html": "<p>Analista de control de gestión para el equipo.</p>",
                "_jobposting": {
                    "title": "Analista de control de gestión (Upstream - Buenos Aires)",
                    "employmentType": "FULL_TIME",
                    "hiringOrganization": {"name": "Rooftop.dev"},
                    "jobLocation": [
                        {
                            "address": {
                                "addressLocality": "Capital Federal, Buenos Aires, Argentina"
                            }
                        }
                    ],
                    "jobLocationType": None,
                },
            }
        ],
    },
    ensure_ascii=False,
)

TALENTIA_CARD = """
<a href="/offers/technology-product-lead-mxgf395bff1u" class="block">
  <div role="img" aria-label="Propel"><span>P</span></div>
  <h3>Technology Product Lead</h3>
  <button type="button">Propel</button>
  <span>Los Angeles, California, US</span>
  <span>Modalidad</span><span>Remoto</span>
  <span>Jornada</span><span>Tiempo completo</span>
  <span>Experiencia</span><span>Senior</span>
  <span>hace 1 día</span>
</a>
"""

RANDSTAD_CARD = """
<ul class="cards__list">
<li class="cards__item" data-rs-card="true">
  <div class="cards__header"><h3 class="cards__title">
    <a href="/trabajos/oficial-multiple_general-guemes_47890125/" class="cards__link"
       target="_blank">oficial multiple<span class="make-entire-card-clickable"></span></a>
  </h3></div>
  <ul class="cards__meta">
    <li class="cards__meta-item"><span class="icon"><svg></svg></span>general guemes, salta</li>
    <li class="cards__meta-item"><span class="icon"><svg></svg></span>tiempo completo</li>
  </ul>
  <div class="cards__description">¡Esta propuesta te puede interesar! En Randstad nos moviliza ayudar.</div>
  <div class="cards__footer"><div class="cards__time-info">
    <span class="cards__date text--alternative">publicado el 10 diciembre 2026</span>
  </div></div>
  <div class="cards__backside-card"><div class="cards__backside-footer">
    <a data-jobid="47890125" class="cards__backside-footer--job-link"
       href="/trabajos/oficial-multiple_general-guemes_47890125/">mostrar detalles</a>
  </div></div>
</li>
</ul>
"""


def test_page_sources_run_once_only_on_their_own_hour() -> None:
    morning = due_plans(at(WEREMOTO_HOUR))
    assert [p.name for p in morning if p.kind == "weremoto"] == ["weremoto"]
    assert not any(p.kind == "computrabajo" for p in morning)

    later = due_plans(at(COMPUTRABAJO_HOUR))
    assert [p.name for p in later if p.kind == "computrabajo"] == [
        f"computrabajo:{term}" for term in COMPUTRABAJO_TERMS
    ]
    assert [p.params["term"] for p in later if p.kind == "computrabajo"] == list(
        COMPUTRABAJO_TERMS
    )
    assert not any(p.kind == "weremoto" for p in later)
    assert not any(p.kind in {"weremoto", "computrabajo"} for p in due_plans(at(15)))


def test_a_weremoto_card_becomes_a_remote_job_with_its_own_description() -> None:
    rows = parse_weremoto(WEREMOTO_CARD, today=TODAY)
    assert len(rows) == 1

    job = adapt_rows(SourcePlan(name="weremoto", kind="weremoto"), rows)[0]
    assert job.title == "Web Designer"
    assert job.company == "pavago"
    assert job.is_remote is True
    assert job.job_type == "Full Time"
    assert job.posted_at == TODAY
    assert job.description.startswith("Rol: Web Designer")
    assert job.sources[0].source == "weremoto"
    assert job.sources[0].url == "https://www.weremoto.com/job-posts/id-web-designer-pavago-1"


def test_a_computrabajo_card_keeps_an_absolute_url_and_its_posted_age() -> None:
    rows = parse_computrabajo(COMPUTRABAJO_CARD, today=TODAY)
    assert len(rows) == 1

    job = adapt_rows(SourcePlan(name="computrabajo:react", kind="computrabajo"), rows)[0]
    assert job.title == "Desarrollador/a Frontend SSR/SR"
    assert job.company == "AMERICA VIRTUAL S.A."
    assert job.location == "Retiro, Capital Federal"
    assert job.is_remote is True
    assert job.posted_at == TODAY - timedelta(days=6)
    assert job.sources[0].source == "computrabajo"
    assert job.sources[0].url == (
        "https://ar.computrabajo.com/ofertas-de-trabajo/"
        "oferta-de-trabajo-de-desarrolladora-frontend-ssrsr-en-retiro-"
        "1EEAA028AE88572861373E686DCF3405"
    )


def test_cards_without_a_real_link_are_dropped_and_fetch_errors_raise() -> None:
    broken = (
        '<article class="box_offer" data-id="x"><h2>'
        '<a href="javascript:void(0)">Sin enlace</a></h2></article>'
    )
    assert parse_computrabajo(broken, today=TODAY) == []

    with pytest.raises(RuntimeError, match="weremoto returned http 403"):
        fetch_weremoto(transport=lambda *args, **kwargs: (403, b""))
    with pytest.raises(RuntimeError, match="computrabajo returned http 520"):
        fetch_computrabajo("react", transport=lambda *args, **kwargs: (520, b""))
    with pytest.raises(RuntimeError, match="teamtailor returned http 403"):
        fetch_teamtailor(transport=lambda *args, **kwargs: (403, b""))
    with pytest.raises(RuntimeError, match="talentia returned http 520"):
        fetch_talentia(transport=lambda *args, **kwargs: (520, b""))
    with pytest.raises(RuntimeError, match="randstad returned http 503"):
        fetch_randstad(
            transport=lambda *args, **kwargs: (503, b""),
            today=TODAY,
            paths=("/trabajos/",),
            sleep=lambda _seconds: None,
        )


def test_the_new_sources_run_with_the_daily_set_and_not_off_hour() -> None:
    for hour in DAILY_HOURS:
        kinds = {plan.kind for plan in due_plans(at(hour))}
        assert {"teamtailor", "talentia", "randstad"} <= kinds

    off_hour = due_plans(at(DAILY_HOURS[0] + 1))
    assert not any(
        plan.kind in {"teamtailor", "talentia", "randstad"} for plan in off_hour
    )


def test_a_teamtailor_feed_item_keeps_its_description_and_posting() -> None:
    rows = parse_teamtailor_feed(TEAMTAILOR_FEED, today=TODAY)
    assert len(rows) == 1

    job = adapt_rows(SourcePlan(name="teamtailor", kind="teamtailor"), rows)[0]
    assert job.title == "Analista de control de gestión (Upstream - Buenos Aires)"
    assert job.company == "Rooftop.dev"
    assert job.location == "Capital Federal, Buenos Aires, Argentina"
    assert job.is_remote is False
    assert job.description.startswith("Analista de control de gestión")
    assert job.posted_at == date(2026, 12, 1)
    assert job.job_type == "FULL_TIME"
    assert job.sources[0].source == "teamtailor"
    assert job.sources[0].source_job_id == "ec5c9b90-ecf1-4e69-83ac-81e5d4c00d93"
    assert job.sources[0].url.startswith(
        "https://rooftop.na.teamtailor.com/jobs/750786-"
    )


def test_a_talentia_card_reads_its_badges_and_relative_url() -> None:
    rows = parse_talentia(TALENTIA_CARD, today=TODAY)
    assert len(rows) == 1

    job = adapt_rows(SourcePlan(name="talentia", kind="talentia"), rows)[0]
    assert job.title == "Technology Product Lead"
    assert job.company == "Propel"
    assert job.location == "Los Angeles, California, US"
    assert job.is_remote is True
    assert job.job_type == "Tiempo completo"
    assert job.posted_at == TODAY - timedelta(days=1)
    assert job.description == ""
    assert job.sources[0].source == "talentia"
    assert job.sources[0].source_job_id == "technology-product-lead-mxgf395bff1u"
    assert job.sources[0].url == (
        "https://empleos.talentia.com/offers/technology-product-lead-mxgf395bff1u"
    )


def test_a_randstad_card_reads_its_meta_and_full_date() -> None:
    rows = parse_randstad(RANDSTAD_CARD, today=TODAY)
    assert len(rows) == 1

    job = adapt_rows(SourcePlan(name="randstad", kind="randstad"), rows)[0]
    assert job.title == "oficial multiple"
    assert job.company == "Randstad"
    assert job.location == "general guemes, salta"
    assert job.job_type == "tiempo completo"
    assert job.is_remote is False
    assert job.posted_at == date(2026, 12, 10)
    assert job.description.startswith("¡Esta propuesta te puede interesar!")
    assert job.sources[0].source == "randstad"
    assert job.sources[0].source_job_id == "47890125"
    assert job.sources[0].url == (
        "https://www.randstad.com.ar/trabajos/"
        "oficial-multiple_general-guemes_47890125/"
    )


def test_randstad_keeps_the_good_pages_when_one_fails() -> None:
    requested: list[str] = []

    def transport(method: str, url: str, headers, body, *, timeout):
        requested.append(url)
        if "q-informatica" in url:
            return 503, b""
        return 200, RANDSTAD_CARD.encode("utf-8")

    rows = fetch_randstad(transport=transport, today=TODAY, sleep=lambda _seconds: None)
    assert len(rows) == 2
    assert len(requested) == 3
    assert any("q-informatica" in url for url in requested)
