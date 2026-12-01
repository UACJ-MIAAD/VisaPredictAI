"""Manifiesto de release verificable (B1, plan auditoría 2026-07-11).

Emite ``reports/release/release_manifest.json``: la lista COMPLETA de artefactos que
constituyen un corte publicable (panel, forecasts, scorecards, facts, galerías, PDFs,
gobernanza), cada uno con SHA-256, tamaño, MIME y criticidad, bajo un ``release_id``
determinista derivado del contenido (mismos bytes ⇒ mismo id; ``generated_at`` NO entra
al id). El consumidor (B2, loader del web) descarga el manifiesto, verifica cada hash y
hace swap atómico: o toma el corte completo o se queda con el anterior — nunca una
mezcla de añadas.

Criticidad (contrato de dos lados):
- ``critical``/``required``: el PRODUCTOR aborta si faltan **o si están vacíos** (D2-A: un
  archivo de 0 bytes es un bloqueante inválido, no un corte publicable). Para el CONSUMIDOR:
  ``critical`` bloquea el deploy; ``required`` permite servir con insignia de stale.
- ``optional``: se omite con aviso (cosmético: PDFs/galerías); el consumidor degrada.

La lista espejea el consumo real del web (``scripts/fetch-data.mjs`` del repo hermano:
11 archivos base + 72 PNG de galería) más la gobernanza que el RAG indexa.

Corre en ``ante`` desde la raíz:  ante/bin/python experiments/build_release_manifest.py
(en el cron: paso 4h, tras EDA/FE y antes del commit del bloque de modelado)
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vp_model import config, ledger  # noqa: E402

log = config.get_logger("release_manifest")

OUT = ROOT / "reports" / "release" / "release_manifest.json"
SCHEMA_VERSION = 1
#: D4: versión del bloque de identidad. Un manifiesto sin él es PRE-D4 y su identidad no se
#: puede verificar (se emitió con el ciclo viejo); el validador lo dice en voz alta.
IDENTITY_SCHEMA = 2
#: La tarjeta es el artefacto cuyo contenido depende del propio release_id: entra al digest
#: NORMALIZADA (con el sentinel) y se registra con el SHA-256 de sus bytes FINALES.
CARD_REL = "reports/governance/MODEL_CARD.md"
#: Rutas EXACTAS que jamás entran al digest de identidad (el manifiesto sobre sí mismo, y el
#: estado de release que publica el web a partir de él).
SELF_EXCLUDED = frozenset(
    {"reports/release/release_manifest.json", "public/data/release-state.json", "data/release-state.json"}
)

MIME = {
    ".csv": "text/csv",
    ".json": "application/json",
    ".md": "text/markdown",
    ".png": "image/png",
    ".pdf": "application/pdf",
    ".svg": "image/svg+xml",
}

_EDA_FIGS = [
    "g01_panel", "g02_trayectorias", "g03_backlog", "g04_retros", "g05_brecha",
    "g06_pulso_fiscal", "g07_leadlag", "g08_congelados", "g09_estacionariedad",
    "g10_dv", "g11_completitud",
]  # fmt: skip
_FE_FIGS = [
    "f01_differencing", "f02_calendar", "f03_importance", "f04_gaps",
    "f05_regime", "f06_parser", "f07_pipeline",
]  # fmt: skip
_VARIANTS = ["", "dark/", "en/", "en/dark/"]


def artifact_spec(root: Path = ROOT) -> list[tuple[str, str]]:
    """(path repo-relativo, criticidad) — la definición del corte publicable."""
    spec: list[tuple[str, str]] = [
        ("data/processed/visa_panel_long.csv", "critical"),
        ("data/processed/bulletins.json", "required"),
        ("reports/prospective/web_forecasts.csv", "critical"),
        ("reports/prospective/web_forecasts_meta.json", "critical"),
        ("reports/prospective/forecast_scorecard_meta.json", "critical"),
        ("reports/prospective/forecast_scorecard.csv", "required"),
        ("reports/prospective/forecast_scorecard_shadow.csv", "required"),
        ("reports/prospective/forecast_scorecard_shadow_meta.json", "required"),
        ("reports/prospective/forecast_log.csv", "required"),
        ("reports/prospective/forecast_log_shadow.csv", "required"),
        ("reports/prospective/pi_scale_by_h.json", "required"),
        ("reports/prospective/prospective_head_to_head.json", "required"),
        ("reports/eda/eda_facts.json", "critical"),
        ("reports/eda/eda_report.pdf", "optional"),
        ("reports/eda/en/eda_report.pdf", "optional"),
        ("reports/fe/fe_facts.json", "required"),
        ("reports/fe/fe_report.pdf", "optional"),
        ("reports/fe/en/fe_report.pdf", "optional"),
        ("reports/governance/key_facts.json", "critical"),
        ("reports/governance/champion_manifest.json", "critical"),
        ("reports/governance/champion_challenger.json", "required"),
        ("reports/governance/completeness_allowlist.json", "required"),
        # F2: el feed de ingesta (D3) viaja en el corte para que el sitio informe el estado de
        # la FUENTE en vez de prometer una actualización automática que dejó de ser cierta el
        # 6-ago-2026. `required`: sin él, el consumidor no puede distinguir «no lo sé» de «ok».
        ("reports/governance/ingestion_state.json", "required"),
        ("reports/governance/promotion_decision.json", "required"),
        # E5: la fuente ÚNICA de las cifras de la épica de cohortes y el catálogo del que sale
        # la cohorte de cada serie. `required`: sin ellos el sitio no inventa cohortes ni cifras,
        # simplemente no las muestra. El corte YA PUBLICADO se emitió sin ambos y no se regenera.
        ("reports/governance/e5_facts.json", "required"),
        ("reports/eval/series_cohorts.json", "required"),
        ("reports/governance/MODEL_CARD.md", "required"),
        ("reports/governance/mega_audit_report.md", "optional"),
    ]
    # B3: los contratos viajan EN el release — el loader del web compara su hash contra
    # su copia vendorizada (lib/contracts/) y trata la deriva como corte incompatible.
    for c in sorted((root / "vp_data" / "contracts").glob("*.json")):
        spec.append((f"vp_data/contracts/{c.name}", "required"))
    for base, figs in (("reports/eda/gallery", _EDA_FIGS), ("reports/fe/gallery", _FE_FIGS)):
        for fig in figs:
            for sub in _VARIANTS:
                spec.append((f"{base}/{sub}{fig}.png", "optional"))
    return spec


def _entry(root: Path, rel: str, criticality: str) -> dict | None:
    p = root / rel
    if not p.exists():
        return None
    data = p.read_bytes()
    return {
        "path": rel,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "mime": MIME.get(p.suffix, "application/octet-stream"),
        "criticality": criticality,
    }


def build(root: Path = ROOT, card_renderer: Callable[[str], str] | None = None) -> dict:
    """Construye el manifiesto Y emite la tarjeta; aborta (SystemExit) si falta un bloqueante.

    D4, identidad sin ciclo y en un solo emisor:

    1. se renderiza la tarjeta NORMALIZADA (con ``RELEASE_ID_SENTINEL``);
    2. el digest de identidad toma esos bytes con sentinel para la tarjeta y el SHA-256 real del
       resto de artefactos — el propio manifiesto y ``release-state.json`` quedan fuera porque no
       están en ``artifact_spec``;
    3. de ese digest sale el ``release_id``;
    4. se renderiza la tarjeta FINAL con ese id, se escribe, y el manifiesto registra el SHA-256
       de esos bytes finales.

    Mismo contenido ⇒ mismo ``release_id``: ``generated_at`` nunca entra al digest.
    """
    # D4: import perezoso — el emisor vive en experiments/ y así se evita tocar sys.path arriba.
    sys.path.insert(0, str(ROOT / "experiments"))
    import build_model_card

    render = card_renderer or build_model_card.render
    entries: list[dict] = []
    missing_blocking: list[str] = []
    missing_optional: list[str] = []
    empty_blocking: list[str] = []
    for rel, crit in artifact_spec(root):
        e = _entry(root, rel, crit)
        if e is None:
            (missing_optional if crit == "optional" else missing_blocking).append(f"{crit}:{rel}")
            continue
        # D2-A: un bloqueante de 0 bytes es tan inválido como uno ausente — existe el archivo
        # pero no hay corte que publicar. Los opcionales conservan su trato (se incluyen).
        if crit != "optional" and e["size"] == 0:
            empty_blocking.append(f"{crit}:{rel}")
        entries.append(e)
    if missing_blocking:
        raise SystemExit(f"ABORT release manifest — artefactos bloqueantes ausentes: {missing_blocking}")
    if empty_blocking:
        raise SystemExit(f"ABORT release manifest — artefactos bloqueantes vacíos (0 bytes): {empty_blocking}")
    for m in missing_optional:
        log.warning("artefacto opcional ausente (omitido del corte): %s", m)

    vintage = ledger.panel_vintage(root / "data" / "processed" / "visa_panel_long.csv")
    # D4. release_id determinista: SOLO el contenido define el id (generated_at fuera). La tarjeta
    # entra NORMALIZADA para romper el ciclo tarjeta↔manifiesto.
    normalized_card = render(build_model_card.RELEASE_ID_SENTINEL)
    normalized_sha = hashlib.sha256(normalized_card.encode()).hexdigest()
    identity_pairs = [(e["path"], normalized_sha if e["path"] == CARD_REL else e["sha256"]) for e in entries]
    # El manifiesto y el estado de release del web quedan FUERA de su propio digest. La guarda
    # compara RUTAS EXACTAS (nada de basename: `vp_data/contracts/release_manifest.json` es el
    # CONTRATO del manifiesto, un artefacto legítimo, y sí entra) y es un fallo explícito, no un
    # `assert`: con `python -O` los asserts desaparecen y la guarda tiene que seguir viva.
    self_paths = sorted({p for p, _ in identity_pairs if p in SELF_EXCLUDED})
    if self_paths:
        raise SystemExit(f"ABORT release manifest — no pueden entrar en su propio digest: {self_paths}")
    # El contrato del sentinel se verifica en la emisión, no se supone.
    if normalized_card.count(build_model_card.RELEASE_ID_SENTINEL) != 1:
        raise SystemExit("ABORT release manifest — la tarjeta normalizada no tiene exactamente un sentinel")
    content = json.dumps(identity_pairs, sort_keys=True).encode()
    identity_digest = hashlib.sha256(content).hexdigest()
    release_id = f"{vintage}-{identity_digest[:12]}"

    # La tarjeta FINAL lleva el id recién calculado; el manifiesto registra el hash de ESOS bytes.
    final_card = render(release_id)
    if build_model_card.normalize(final_card) != normalized_card:
        raise SystemExit("ABORT release manifest — normalizar la tarjeta final no reproduce los bytes normalizados")
    card_path = root / CARD_REL
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.write_text(final_card, encoding="utf-8")
    for e in entries:
        if e["path"] == CARD_REL:
            e["sha256"] = hashlib.sha256(final_card.encode()).hexdigest()
            e["size"] = len(final_card.encode())

    def _json(rel: str) -> dict:
        # Degradación C1: un JSON ausente o corrupto no tumba el manifiesto — los campos
        # informativos quedan vacíos (los checksums de arriba ya garantizan la integridad).
        p = root / rel
        try:
            return json.loads(p.read_text()) if p.exists() else {}
        except json.JSONDecodeError:
            log.warning("%s ilegible como JSON — campos informativos vacíos", rel)
            return {}

    kf = _json("reports/governance/key_facts.json")
    champions = _json("reports/governance/champion_manifest.json")

    from vp_data.tracking import pipeline_run_id  # C3: enlaza el corte con el run que lo produjo

    dirty = ledger.dirty_paths(ledger.Scope.ALL, root=ledger.ROOT)
    return {
        "schema_version": SCHEMA_VERSION,
        "release_id": release_id,
        "generated_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "pipeline_run_id": pipeline_run_id(),
        # Auditoria 11-jul: git_sha SIEMPRE resoluble a un commit (sin sufijo -dirty --
        # el cron genera con el arbol sucio por diseno: los artefactos del run aun no se
        # commitean). La suciedad se registra aparte como worktree_dirty; un manifiesto
        # commiteado con worktree_dirty=true por CODIGO local sucio es rastreable aqui.
        "git_sha": ledger.git_sha().removesuffix("-dirty"),
        # Qué estaba sucio, no sólo si lo estaba (fuera del digest: no cambia el release_id). Una
        # sola lectura del árbol alimenta los dos campos, para que no puedan contradecirse.
        "worktree_dirty": None if dirty is None else bool(dirty),
        "worktree_dirty_paths": dirty,
        "panel_vintage": vintage,
        "panel_hash_md5_12": ledger.panel_hash(root / "data" / "processed" / "visa_panel_long.csv"),
        "champion_recipes": {t: r.get("models") for t, r in champions.items()} if champions else {},
        "counts": {k: kf[k] for k in ("n_obs", "n_series_structural", "n_series_evaluable", "n_months") if k in kf},
        "identity": {
            "schema": IDENTITY_SCHEMA,
            "card_path": CARD_REL,
            "sentinel": build_model_card.RELEASE_ID_SENTINEL,
            "digest": identity_digest,
            "card_sha256_normalized": normalized_sha,
        },
        "n_artifacts": len(entries),
        "missing_optional": [m.split(":", 1)[1] for m in missing_optional],
        "artifacts": entries,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Emit the release and its model card; never publish.")
    ap.add_argument("--reconciliation-root", type=Path)
    ap.add_argument("--parent-root", type=Path)
    args = ap.parse_args()
    if (args.reconciliation_root is None) != (args.parent_root is None):
        ap.error("--reconciliation-root y --parent-root deben darse juntos")
    from build_model_card import render

    manifest = build(
        card_renderer=lambda rid: render(
            rid, reconciliation_root=args.reconciliation_root, parent_root=args.parent_root
        )
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    if manifest.get("worktree_dirty"):
        # Esperado en el cron (artefactos del run sin commitear); en escritorio significa
        # codigo sin commitear mezclado -- regenerar tras commitear da worktree_dirty=false
        # y el MISMO release_id (content-addressed).
        log.warning(
            "worktree_dirty=true: arbol sucio al generar (normal en el cron; en local, regenera tras commitear)"
        )
    log.info(
        "release %s · vintage %s · %d artefactos (%d opcionales ausentes) → %s",
        manifest["release_id"],
        manifest["panel_vintage"],
        manifest["n_artifacts"],
        len(manifest["missing_optional"]),
        OUT,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
