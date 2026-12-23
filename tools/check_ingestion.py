"""Gate de ingesta del cron semanal (A2/A3): el mes congelado DEBE entrar al panel.

Dos modos, ambos comparando el mes más nuevo en data/snapshots/ contra el mes más
nuevo del panel commiteado (data/processed/visa_panel_long.csv):

  --mode pending : imprime "stale" si hay un snapshot congelado que el panel aún no
                   ingiere (el Action reconstruye aunque new=0 — auto-reparación tras
                   un fallo a mitad de corrida), o "fresh" si no hay nada pendiente.
  --mode assert  : sale con código 1 si tras reconstruir el panel el mes congelado
                   sigue sin aparecer (deriva de formato → el parser lo dejó en 0
                   filas). Sin esto el job terminaba VERDE con "nothing to commit"
                   y el boletín jamás entraba.

Tercer modo (auto-reparación del MODELADO, pendiente #17 del audit EDA 3-jul):

  --mode model-pending : imprime "stale" si los artefactos derivados comiteados
                   (key_facts.json, eda_facts.json y el manifiesto) van DETRÁS del panel — la
                   huella de un paso model/eda que falló tras publicar los datos.
                   Sin esto, la corrida siguiente hacía exit 0 por "fresh" y los
                   forecasts/EDA del mes no se recuperaban hasta el boletín
                   siguiente. "fresh" si los tres reflejan el vintage del panel.

Cuarto modo (estado de la fuente, D3/A3):

  --mode source : imprime el status registrado en el feed de ingesta
                  (ok|blocked|partial|offline), o "absent" si el feed aún no
                  existe. El cron lo surfacea como output y decide el mensaje
                  de commit del snapshot manual.

Quinto modo (tras un rebuild validado, también manual):

  --mode refresh-panel : actualiza panel_vintage y la expectativa de calendario
                  sin inventar una observación de red ni un éxito de la fuente.
                  La expectativa del día 15 no confirma una publicación oficial.

Uso: python tools/check_ingestion.py --mode {pending,assert,model-pending,source,refresh-panel}
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "data" / "snapshots"
PANEL = ROOT / "data" / "processed" / "visa_panel_long.csv"
STATE = ROOT / "reports" / "governance" / "ingestion_state.json"

# K3: presencia del mes-unión no basta — si la fuente cambia el markup de UNA
# sección (solo family, o solo la tabla DFF), ese bloque parsea a 0 filas sin
# excepción y el mes entra al panel por el otro bloque: medio boletín comiteado
# con todo verde. El mes recién ingerido debe traer las 4 combinaciones y un
# piso de filas (un boletín moderno trae ~120 entre las cuatro). Piso
# single-sourced en vp_data.config (A2: ingest_manual aplica el MISMO antes de
# que una página manual toque data/snapshots/); se re-exporta aquí.
from vp_data.config import MIN_ROWS_NEW_MONTH, REQUIRED_COMBOS  # noqa: E402


def month_coverage_problems(panel: pd.DataFrame) -> list[str]:
    """Return the coverage defects of the panel's newest month ([] = complete).

    Pure on a DataFrame with (block, table, bulletin_date) so the gate is unit-
    testable with synthetic panels.
    """
    per = pd.to_datetime(panel["bulletin_date"]).dt.to_period("M")
    newest = panel[per == per.max()]
    problems: list[str] = []
    combos = {(b, t) for b, t in newest[["block", "table"]].drop_duplicates().itertuples(index=False)}
    missing = REQUIRED_COMBOS - combos
    if missing:
        problems.append(f"combinaciones bloque×tabla ausentes: {sorted(missing)}")
    if len(newest) < MIN_ROWS_NEW_MONTH:
        problems.append(f"solo {len(newest)} filas (< {MIN_ROWS_NEW_MONTH})")
    return problems


def country_parity_problems(panel: pd.DataFrame) -> list[str]:
    """Tables where one area carries categories the others lack ([] = even).

    Since April 2005 every bulletin prints the five areas side by side, so a missing
    column header empties ONE country of ONE month: invisible to month-level checks.
    """
    countries = set(panel["country"])
    panel = panel[pd.to_datetime(panel["bulletin_date"]) >= "2005-04-01"]
    uneven = []
    for key, table in panel.groupby(["bulletin_date", "block", "table"]):
        areas = table.groupby("country")["category"].agg(frozenset)
        if set(areas.index) != countries or areas.nunique() != 1:
            uneven.append("/".join(map(str, key)))
    return [f"{len(uneven)} tablas con países desparejos: {uneven[:5]}"] if uneven else []


def snapshot_max() -> pd.Timestamp:
    from vp_data.visa_common import extract_datetime_from_link

    months = [extract_datetime_from_link(p.name) for p in SNAP_DIR.glob("*.html")]
    dated = [m for m in months if m is not None]
    if not dated:
        raise SystemExit(f"ERROR: sin snapshots fechables en {SNAP_DIR}")
    return pd.Timestamp(max(dated))


def panel_max() -> pd.Timestamp:
    col = pd.read_csv(PANEL, usecols=["bulletin_date"])["bulletin_date"]
    return pd.to_datetime(col).max()


def model_artifacts_stale(
    panel_month: str, key_facts: dict, eda_facts: dict, manifest: dict, panel_md5: str | None = None
) -> list[str]:
    """Artefactos derivados que van detrás del panel ([] = todo al día).

    Pura sobre dicts para ser unit-testable: compara el vintage que cada artefacto
    declara (derivado del panel al construirse) contra el mes tope del panel.
    """
    lagging: list[str] = []
    if key_facts.get("date_last") != panel_month:
        lagging.append(f"key_facts date_last={key_facts.get('date_last')}")
    if eda_facts.get("vintage") != panel_month:
        lagging.append(f"eda_facts vintage={eda_facts.get('vintage')}")
    if manifest.get("panel_vintage") != panel_month:
        lagging.append(f"release panel_vintage={manifest.get('panel_vintage')}")
    # A corrected history keeps the newest month: only the bytes tell the sealed panel apart.
    sealed = manifest.get("panel_hash_md5_12")
    if panel_md5 and sealed and not panel_md5.startswith(sealed):
        lagging.append(f"release panel_hash={sealed} (panel {panel_md5[:12]})")
    return lagging


def source_status() -> str:
    """Status del feed de ingesta ('absent' = aún no publicado; degradar)."""
    from vp_data.ingestion_state import read_state

    state = read_state(STATE)
    return str(state.get("status", "absent")) if state else "absent"


def refresh_panel_status(today: date | None = None) -> bool:
    """Refresh panel/calendar facts without fabricating a new source observation.

    The automated source status, reason, status-since and last success remain
    exactly as recorded. An expected month follows the existing day-15 policy;
    it does not assert that the source has actually published that bulletin.
    """
    from vp_data import ingestion_state

    previous = ingestion_state.read_state(STATE)
    if previous is None:
        return False  # an absent source observation cannot become an invented ok
    month = f"{panel_max():%Y-%m}"
    if previous["panel_vintage"] and month < previous["panel_vintage"]:
        raise ValueError("el panel reconstruido retrocede respecto al estado registrado")
    updated = ingestion_state.derive_state(
        status=previous["status"],
        reason=previous["reason"],
        n_index_links=previous["n_index_links"],
        failed_links=previous["failed_links"],
        panel_vintage=month,
        today=today or date.today(),
        previous=previous,
    )
    updated["last_success_date"] = previous["last_success_date"]
    return ingestion_state.write_if_transition(updated, STATE)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=("pending", "assert", "model-pending", "source", "refresh-panel"), required=True)
    mode = ap.parse_args().mode
    if mode == "refresh-panel":
        try:
            print("panel-state updated" if refresh_panel_status() else "panel-state unchanged")
        except (ValueError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        return 0
    if mode == "source":
        try:
            print(source_status())
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        return 0
    if mode == "model-pending":
        import json

        month = f"{panel_max():%Y-%m}"
        key = json.loads((ROOT / "reports" / "governance" / "key_facts.json").read_text())
        eda = json.loads((ROOT / "reports" / "eda" / "eda_facts.json").read_text())
        manifest_path = ROOT / "reports" / "release" / "release_manifest.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
        panel_md5 = hashlib.md5(PANEL.read_bytes()).hexdigest()
        lagging = model_artifacts_stale(month, key, eda, manifest, panel_md5)
        if lagging:
            print("stale")
            print(f"  panel en {month} pero: {'; '.join(lagging)}", file=sys.stderr)
        else:
            print("fresh")
        return 0
    s, p = snapshot_max(), panel_max()
    ingested = p.to_period("M") >= s.to_period("M")
    if mode == "pending":
        print("fresh" if ingested else "stale")
        return 0
    if not ingested:
        print(
            f"ERROR: snapshot {s:%Y-%m} congelado pero el panel termina en {p:%Y-%m} — "
            "el parser no ingirió el boletín nuevo (¿deriva de formato?)",
            file=sys.stderr,
        )
        return 1
    # K3: el mes está, pero ¿está COMPLETO? Deriva parcial de sección = medio
    # boletín con job verde; es el único fallo silencioso que quedaba.
    panel = pd.read_csv(PANEL, usecols=["country", "block", "category", "table", "bulletin_date"])
    if uneven := country_parity_problems(panel):
        print(f"ERROR: {uneven[0]} (¿encabezado de país no reconocido?)", file=sys.stderr)
        return 1
    problems = month_coverage_problems(panel)
    if problems:
        print(
            f"ERROR: el mes más nuevo del panel ({p:%Y-%m}) está incompleto — "
            f"{'; '.join(problems)} (¿deriva de markup en una sección?)",
            file=sys.stderr,
        )
        return 1
    print(f"OK: panel al día ({p:%Y-%m} >= snapshot {s:%Y-%m}) y mes completo (4/4 bloque×tabla)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
