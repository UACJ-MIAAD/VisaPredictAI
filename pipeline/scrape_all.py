"""Single-fetch driver for all three Visa Bulletin scrapers.

Fetches each monthly bulletin page ONCE and parses all three sections
(employment, family, diversity visa) from the same soup — instead of the three
standalone scrapers each re-downloading every ~290 pages (3x the HTTP traffic,
~12 min). Every per-block extractor is reused verbatim; only the fetch loop is
shared, so behavior is identical to running the three scripts in sequence.

A failed month drops from all three blocks (counted once, then the shared
MAX_FETCH_FAILURES gate applies) — the same whole-month-drop the standalone
scrapers use.

    ante/bin/python -m pipeline.scrape_all
"""

import logging

from bs4 import BeautifulSoup
from tqdm import tqdm

from pipeline import scrape_dv_visa_bulletins as dv
from pipeline import scrape_family_visa_bulletins as fam
from pipeline import scrape_visa_bulletins as emp
from pipeline.freeze_snapshots import SNAP_DIR
from vp_data.errors import PARSE_FAILURES, ParseError
from vp_data.extract import unknown_country_headers
from vp_data.visa_common import SCRAPER_COUNTRIES, extract_datetime_from_link, parse_tables, report_failures

logger = logging.getLogger(__name__)


def month_label(ym) -> str | None:
    """El mes en texto para el reporte; `ym` ya viene validado por el llamador."""
    return None if ym is None else str(ym)


def main() -> None:
    # Parse the frozen HTML snapshots OFFLINE -- the bulletins are fixed, so the
    # only live fetch is freeze_snapshots.py grabbing a newly published month.
    # Same parser + same HTML the live scrape used, so the CSVs are identical.
    snapshots = sorted(SNAP_DIR.glob("*.html"))
    if not snapshots:
        raise SystemExit(f"No snapshots in {SNAP_DIR}/ -- run freeze_snapshots.py (or `aws s3 sync` them down) first")

    emp_tables = []
    fam_tables = []
    dv_frames = []
    failed: list[ParseError] = []  # fallos del PANEL objetivo (employment+family) -- esto sí es "mes perdido"
    dv_failed: list[ParseError] = []  # fallos SOLO del parser DV (dataset no-predictivo) -- NO contamina el panel
    for path in tqdm(snapshots, desc="Parsing frozen bulletins offline (employment + family + DV)"):
        try:
            # J6: errors="replace" — mismo criterio que el gate de freeze. Una página
            # cp1252 pasaba el freeze (que valida con replace) y reventaba AQUÍ con
            # decode estricto, convirtiendo un byte raro en un mes perdido.
            soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
            ym = extract_datetime_from_link(path.name)
        except PARSE_FAILURES as exc:
            # Un snapshot ilegible o con un nombre que no da mes: fallo ESPERADO del
            # formato. Un defecto nuestro (AttributeError, TypeError…) NO entra aquí y
            # escapa, en vez de disfrazarse de mes perdido.
            failed.append(ParseError("lectura", path.name, str(exc), month=None))
            continue
        # I1: a snapshot whose filename doesn't map to a month used to flow on with
        # ym=None and get dropped row-by-row downstream (notna filter) — zero rows,
        # zero warnings. That silence hid 5 real, complete bulletins for months.
        # Skip it HERE and say so; if it's a real bulletin, extend the regex.
        if ym is None:
            logger.warning("snapshot sin mes mapeable (se OMITE del panel): %s", path.name)
            continue
        # Sección objetivo (panel): su fallo SÍ es un mes perdido.
        try:
            e_parsed = parse_tables(soup, ym, emp.is_employment_section)
            f_parsed = parse_tables(soup, ym, fam.is_family_section)
        except PARSE_FAILURES as exc:
            failed.append(ParseError("tablas del panel", path.name, str(exc), month=month_label(ym)))
        else:  # all-or-nothing REAL: si familia truena, empleo no queda medio-poblado (H1)
            unknown = [h for df in (*e_parsed, *f_parsed) for h in unknown_country_headers(df, SCRAPER_COUNTRIES)]
            if unknown:  # a header nobody recognizes is a country column about to vanish in silence
                raise SystemExit(f"{path.name}: encabezado(s) de país no reconocido(s): {unknown}")
            emp_tables.extend(e_parsed)
            fam_tables.extend(f_parsed)
        # Diversity Visa: AISLADO -- un fallo aquí NO marca el mes como perdido ni cuenta
        # contra el gate del panel (antes un IndexError de DV tiraba el mes entero).
        try:
            rows = dv.extract_month_rows(soup, ym)
            if not rows.empty:
                dv_frames.append(rows)
        except PARSE_FAILURES as exc:
            dv_failed.append(ParseError("tablas DV", path.name, str(exc), month=month_label(ym)))

    report_failures([(err.source, err.describe()) for err in failed], logger)
    if dv_failed:
        logger.warning(
            "DV parser falló en %d meses (dataset no-predictivo; panel objetivo intacto): %s",
            len(dv_failed),
            [err.describe() for err in dv_failed],
        )
    emp.write_csvs(emp_tables)
    fam.write_csvs(fam_tables)
    dv.finalize(dv_frames)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    main()
