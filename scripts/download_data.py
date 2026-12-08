#!/usr/bin/env python3
"""
download_data.py - Downloads raw data from all 6 sources for Segurança Paraná.

Sources:
  1. SINESP VDE/MJ (yearly national XLSX, Paraná extracted to CSV) [required]
  2. IPARDES (delegates to scrape_ipardes.py)
  3. Atlas da Violência / IPEA
  4. SESP-PR / CAPE (PDF catalog 2007-2025, only with --with-sesp-pdfs)
  5. IBGE SIDRA population [required]
  6. Base dos Dados / FBSP
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    import pandas as pd

import requests

logger = logging.getLogger("download_data")

BASE_DIR = Path(__file__).parent.parent
RAW_DIR = BASE_DIR / "data" / "raw"

# ---------------------------------------------------------------------------
# Immutable result tracking
# ---------------------------------------------------------------------------


class DownloadResult(NamedTuple):
    source: str
    file: str
    status: str  # "ok" | "fail" | "skip"


@dataclass(frozen=True)
class DownloadSummary:
    results: tuple[DownloadResult, ...] = ()

    @property
    def ok(self) -> int:
        return sum(1 for r in self.results if r.status == "ok")

    @property
    def fail(self) -> int:
        return sum(1 for r in self.results if r.status == "fail")

    @property
    def skip(self) -> int:
        return sum(1 for r in self.results if r.status == "skip")

    def add(self, result: DownloadResult) -> "DownloadSummary":
        """Return a new summary with the result appended (immutable)."""
        return DownloadSummary(results=self.results + (result,))


# ---------------------------------------------------------------------------
# Retry wrapper
# ---------------------------------------------------------------------------

_MAX_RETRIES = 3
_BACKOFF_SECONDS = (2, 4, 8)
assert len(_BACKOFF_SECONDS) >= _MAX_RETRIES - 1, \
    "BACKOFF_SECONDS must have at least MAX_RETRIES-1 entries"


def _request_with_retry(
    method: str,
    url: str,
    *,
    timeout: int = 120,
    stream: bool = False,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    allow_304: bool = False,
) -> requests.Response:
    """Execute an HTTP request with exponential-backoff retry (3 attempts).

    When *allow_304* is True, HTTP 304 responses are returned without raising.
    """
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            resp = requests.request(
                method,
                url,
                timeout=timeout,
                stream=stream,
                headers=headers or {},
                params=params or {},
            )
            if allow_304 and resp.status_code == 304:
                return resp
            resp.raise_for_status()
            return resp
        except (requests.RequestException, OSError) as exc:
            last_exc = exc
            if attempt < _MAX_RETRIES - 1:
                delay = _BACKOFF_SECONDS[attempt]
                logger.warning(
                    "Attempt %d/%d failed for %s: %s — retrying in %ds",
                    attempt + 1,
                    _MAX_RETRIES,
                    url,
                    exc,
                    delay,
                )
                time.sleep(delay)
    raise last_exc  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ensure_dirs() -> None:
    """Create all required subdirectories inside data/raw."""
    for sub in ("sinesp", "ipardes", "atlas", "sesp_pr", "ibge", "basedosdados"):
        (RAW_DIR / sub).mkdir(parents=True, exist_ok=True)


def _download(
    url: str,
    dest: Path,
    *,
    force: bool = True,
    timeout: int = 120,
) -> str:
    """Download *url* to *dest*.

    Returns:
        "ok"   – file was (re-)downloaded successfully
        "skip" – file was fresh (force=False + server says not modified)
        raises on unrecoverable failure
    """
    headers: dict[str, str] = {}

    if dest.exists() and not force:
        # Conditional GET — use If-Modified-Since if we have a local copy
        mtime = dest.stat().st_mtime
        headers["If-Modified-Since"] = formatdate(mtime, usegmt=True)

    logger.info("  [GET]  %s", url)

    resp = _request_with_retry(
        "GET", url, timeout=timeout, stream=True, headers=headers,
        allow_304=bool(headers.get("If-Modified-Since")),
    )

    if resp.status_code == 304:
        logger.info("         -> %s  (not modified)", dest.name)
        return "skip"

    # Stream to disk
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    written = 0
    try:
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 16):
                fh.write(chunk)
                written += len(chunk)

        # Content-Length validation
        expected = resp.headers.get("Content-Length")
        if expected is not None and int(expected) != written:
            tmp.unlink(missing_ok=True)
            raise IOError(
                f"Size mismatch for {dest.name}: "
                f"expected {expected} bytes, got {written}"
            )

        # Atomic replace
        tmp.replace(dest)

        # Preserve Last-Modified as mtime for future conditional GETs
        last_mod = resp.headers.get("Last-Modified")
        if last_mod:
            try:
                ts = parsedate_to_datetime(last_mod).timestamp()
                os.utime(dest, (ts, ts))
            except Exception:
                pass

        size_kb = written / 1024
        logger.info("         -> %s  (%.0f KB)", dest.name, size_kb)
        return "ok"
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _safe_download(
    url: str,
    dest: Path,
    *,
    source: str,
    force: bool = True,
    timeout: int = 120,
) -> DownloadResult:
    """Wrapper around _download that retries the whole transfer and returns a result.

    _request_with_retry only covers opening the connection; a body cut off
    mid-stream (IncompleteRead, size mismatch) is retried here.
    """
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            status = _download(url, dest, force=force, timeout=timeout)
            return DownloadResult(source=source, file=dest.name, status=status)
        except Exception as exc:
            last_exc = exc
            if attempt < _MAX_RETRIES - 1:
                logger.warning(
                    "  Transfer %d/%d of %s failed: %s — retrying",
                    attempt + 1, _MAX_RETRIES, dest.name, str(exc)[:160],
                )
                time.sleep(_BACKOFF_SECONDS[attempt])
    logger.error("  [FAIL] %s: %s", dest.name, last_exc)
    return DownloadResult(source=source, file=dest.name, status="fail")


# ---------------------------------------------------------------------------
# 1. SINESP VDE / Ministério da Justiça  — one XLSX per year (all UFs)
# ---------------------------------------------------------------------------
# dados.mj.gov.br (CKAN) saiu do ar em 2026; o MJ publica agora a base do
# SINESP VDE em gov.br, um arquivo por ano (2015 em diante), com todos os
# municípios do país. Baixamos cada ano para um diretório temporário,
# extraímos só o Paraná e gravamos um CSV compacto (data/raw/sinesp/vde_pr.csv),
# que é o que o preprocess lê. O XLSX nacional (~25 MB/ano) não é versionado.

VDE_URL_TEMPLATE = (
    "https://www.gov.br/mj/pt-br/assuntos/sua-seguranca/seguranca-publica/"
    "estatistica/download/dnsp-base-de-dados/bancovde-{ano}.xlsx/@@download/file"
)
VDE_FIRST_YEAR = 2015
VDE_PR_CSV = RAW_DIR / "sinesp" / "vde_pr.csv"
VDE_COLUMNS = (
    "uf", "municipio", "evento", "data_referencia", "agente", "arma",
    "faixa_etaria", "feminino", "masculino", "nao_informado",
    "total_vitima", "total", "total_peso", "abrangencia",
)
VDE_VALUE_COLUMNS = ("feminino", "masculino", "nao_informado", "total_vitima", "total")
VDE_KEEP_COLUMNS = tuple(c for c in VDE_COLUMNS if c not in ("uf", "total_peso"))


def _extract_vde_pr(xlsx: Path) -> "pd.DataFrame":
    """Read one national VDE workbook and return only Paraná rows."""
    import pandas as pd

    df = pd.read_excel(xlsx, engine="calamine")
    missing = [c for c in VDE_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"{xlsx.name}: colunas ausentes no VDE: {missing}")
    pr = df[df["uf"].astype(str).str.strip().str.upper() == "PR"]
    if pr.empty:
        raise ValueError(f"{xlsx.name}: nenhuma linha do PR")
    # A grade do VDE traz uma linha por município x evento x mês mesmo
    # quando tudo é zero; guardamos só linhas com valor (o preprocess
    # recompõe os zeros), o que reduz o CSV versionado em ~85%.
    valores = pr[list(VDE_VALUE_COLUMNS)].fillna(0)
    pr = pr[(valores != 0).any(axis=1)]
    return pr.loc[:, list(VDE_KEEP_COLUMNS)]


def download_sinesp(force: bool = True) -> DownloadSummary:
    """Download every VDE year and consolidate Paraná rows into one CSV."""
    import tempfile
    from datetime import date

    import pandas as pd

    logger.info("\n=== 1. SINESP VDE / MJ ===")
    summary = DownloadSummary()
    frames: list[pd.DataFrame] = []
    last_year = date.today().year

    with tempfile.TemporaryDirectory() as tmp:
        for ano in range(VDE_FIRST_YEAR, last_year + 1):
            dest = Path(tmp) / f"bancovde-{ano}.xlsx"
            result = _safe_download(
                VDE_URL_TEMPLATE.format(ano=ano), dest,
                source="sinesp", force=True, timeout=300,
            )
            # O arquivo do ano corrente pode ainda não existir em janeiro.
            if result.status != "ok" and ano == last_year:
                logger.warning("  VDE %d ainda não publicado — ignorando", ano)
                continue
            summary = summary.add(result)
            if result.status != "ok":
                continue
            try:
                pr = _extract_vde_pr(dest)
            except Exception as exc:
                logger.error("  [FAIL] VDE %d: %s", ano, exc)
                summary = summary.add(
                    DownloadResult(source="sinesp", file=dest.name, status="fail")
                )
                continue
            logger.info("         -> PR %d: %d linhas", ano, len(pr))
            frames.append(pr)

    if summary.fail > 0 or not frames:
        logger.error("  VDE incompleto — vde_pr.csv NÃO foi sobrescrito")
        return summary

    out = pd.concat(frames, ignore_index=True)
    out["data_referencia"] = pd.to_datetime(out["data_referencia"]).dt.strftime("%Y-%m-%d")
    out = out.sort_values(["data_referencia", "municipio", "evento", "abrangencia"], kind="stable")
    VDE_PR_CSV.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(VDE_PR_CSV, index=False, encoding="utf-8")
    logger.info(
        "  [OK] %s: %d linhas, %s a %s",
        VDE_PR_CSV.name, len(out),
        out["data_referencia"].min(), out["data_referencia"].max(),
    )
    return summary


# ---------------------------------------------------------------------------
# 2. IPARDES  (delegates to scrape_ipardes.py)
# ---------------------------------------------------------------------------


def download_ipardes() -> DownloadSummary:
    logger.info("\n=== 2. IPARDES ===")
    script = Path(__file__).parent / "scrape_ipardes.py"
    if not script.exists():
        logger.warning("  scrape_ipardes.py not found - skipping")
        return DownloadSummary(
            results=(DownloadResult(source="ipardes", file="scrape_ipardes.py", status="skip"),)
        )
    result = subprocess.run([sys.executable, str(script)], check=False)
    status = "ok" if result.returncode == 0 else "fail"
    if status == "fail":
        logger.error("  scrape_ipardes.py exited with code %d", result.returncode)
    return DownloadSummary(
        results=(DownloadResult(source="ipardes", file=script.name, status=status),)
    )


# ---------------------------------------------------------------------------
# 3. Atlas da Violência / IPEA
# ---------------------------------------------------------------------------

ATLAS_URL = (
    "https://www.ipea.gov.br/atlasviolencia/arquivos/downloads/"
    "atlas_da_violencia_dados_brutos.xlsx"
)


def download_atlas(force: bool = True) -> DownloadSummary:
    logger.info("\n=== 3. Atlas da Violência / IPEA ===")
    result = _safe_download(
        ATLAS_URL,
        RAW_DIR / "atlas" / "atlas_violencia.xlsx",
        source="atlas",
        force=force,
    )
    return DownloadSummary(results=(result,))


# ---------------------------------------------------------------------------
# 4. SESP-PR / CAPE  –  complete PDF catalog 2007-2025
# ---------------------------------------------------------------------------

_SESP_BASE = "https://www.seguranca.pr.gov.br/sites/default/arquivos_restritos/files/documento"

# fmt: off
SESP_PDFS: dict[str, str] = {
    # --- 2025 ---------------------------------------------------------
    "2025_3tri_mortes_violentas.pdf":      f"{_SESP_BASE}/2025-04/mortes_violentas_3_tri_2025.pdf",
    "2025_3tri_criminal.pdf":              f"{_SESP_BASE}/2025-04/criminal_3_tri_2025.pdf",
    "2025_3tri_drogas.pdf":                f"{_SESP_BASE}/2025-04/drogas_3_tri_2025.pdf",
    # --- 2024 ---------------------------------------------------------
    "2024_mortes_violentas.pdf":           f"{_SESP_BASE}/2024-04/mortes_violentas_2024.pdf",
    "2024_criminal.pdf":                   f"{_SESP_BASE}/2024-04/criminal_2024.pdf",
    "2024_drogas.pdf":                     f"{_SESP_BASE}/2024-04/drogas_2024.pdf",
    # --- 2023 ---------------------------------------------------------
    "2023_mortes_violentas.pdf":           f"{_SESP_BASE}/2023-04/mortes_violentas_2023.pdf",
    "2023_criminal.pdf":                   f"{_SESP_BASE}/2023-04/criminal_2023.pdf",
    "2023_drogas.pdf":                     f"{_SESP_BASE}/2023-04/drogas_2023.pdf",
    # --- 2022 ---------------------------------------------------------
    "2022_mortes_violentas.pdf":           f"{_SESP_BASE}/2022-04/mortes_violentas_2022.pdf",
    "2022_criminal.pdf":                   f"{_SESP_BASE}/2022-04/criminal_2022.pdf",
    "2022_drogas.pdf":                     f"{_SESP_BASE}/2022-04/drogas_2022.pdf",
    # --- 2021 ---------------------------------------------------------
    "2021_mortes_violentas.pdf":           f"{_SESP_BASE}/2021-04/mortes_violentas_2021.pdf",
    "2021_criminal.pdf":                   f"{_SESP_BASE}/2021-04/criminal_2021.pdf",
    "2021_drogas.pdf":                     f"{_SESP_BASE}/2021-04/drogas_2021.pdf",
    # --- 2020 ---------------------------------------------------------
    "2020_mortes_violentas.pdf":           f"{_SESP_BASE}/2020-04/mortes_violentas_2020.pdf",
    "2020_criminal.pdf":                   f"{_SESP_BASE}/2020-04/criminal_2020.pdf",
    "2020_drogas.pdf":                     f"{_SESP_BASE}/2020-04/drogas_2020.pdf",
    # --- 2019 ---------------------------------------------------------
    "2019_mortes_violentas.pdf":           f"{_SESP_BASE}/2019-04/mortes_violentas_2019.pdf",
    "2019_criminal.pdf":                   f"{_SESP_BASE}/2019-04/criminal_2019.pdf",
    "2019_drogas.pdf":                     f"{_SESP_BASE}/2019-04/drogas_2019.pdf",
    # --- 2018 ---------------------------------------------------------
    "2018_mortes_violentas.pdf":           f"{_SESP_BASE}/2018-04/mortes_violentas_2018.pdf",
    "2018_criminal.pdf":                   f"{_SESP_BASE}/2018-04/criminal_2018.pdf",
    "2018_drogas.pdf":                     f"{_SESP_BASE}/2018-04/drogas_2018.pdf",
    # --- 2017 ---------------------------------------------------------
    "2017_mortes_violentas.pdf":           f"{_SESP_BASE}/2017-04/mortes_violentas_2017.pdf",
    "2017_criminal.pdf":                   f"{_SESP_BASE}/2017-04/criminal_2017.pdf",
    "2017_drogas.pdf":                     f"{_SESP_BASE}/2017-04/drogas_2017.pdf",
    # --- 2016 ---------------------------------------------------------
    "2016_mortes_violentas.pdf":           f"{_SESP_BASE}/2016-04/mortes_violentas_2016.pdf",
    "2016_criminal.pdf":                   f"{_SESP_BASE}/2016-04/criminal_2016.pdf",
    "2016_drogas.pdf":                     f"{_SESP_BASE}/2016-04/drogas_2016.pdf",
    # --- 2015 ---------------------------------------------------------
    "2015_mortes_violentas.pdf":           f"{_SESP_BASE}/2015-04/mortes_violentas_2015.pdf",
    "2015_criminal.pdf":                   f"{_SESP_BASE}/2015-04/criminal_2015.pdf",
    "2015_drogas.pdf":                     f"{_SESP_BASE}/2015-04/drogas_2015.pdf",
    # --- 2014 (includes transito) ------------------------------------
    "2014_mortes_violentas.pdf":           f"{_SESP_BASE}/2014-04/mortes_violentas_2014.pdf",
    "2014_criminal.pdf":                   f"{_SESP_BASE}/2014-04/criminal_2014.pdf",
    "2014_drogas.pdf":                     f"{_SESP_BASE}/2014-04/drogas_2014.pdf",
    "2014_transito.pdf":                   f"{_SESP_BASE}/2014-04/transito_2014.pdf",
    # --- 2013 (criminal + mortes + transito) -------------------------
    "2013_criminal.pdf":                   f"{_SESP_BASE}/2013-04/criminal_2013.pdf",
    "2013_mortes_violentas.pdf":           f"{_SESP_BASE}/2013-04/mortes_violentas_2013.pdf",
    "2013_transito.pdf":                   f"{_SESP_BASE}/2013-04/transito_2013.pdf",
    # --- 2012 (criminal + mortes + transito) -------------------------
    "2012_criminal.pdf":                   f"{_SESP_BASE}/2012-04/criminal_2012.pdf",
    "2012_mortes_violentas.pdf":           f"{_SESP_BASE}/2012-04/mortes_violentas_2012.pdf",
    "2012_transito.pdf":                   f"{_SESP_BASE}/2012-04/transito_2012.pdf",
    # --- 2011 (criminal only) ----------------------------------------
    "2011_criminal.pdf":                   f"{_SESP_BASE}/2011-04/criminal_2011.pdf",
    # --- 2010 (criminal only) ----------------------------------------
    "2010_criminal.pdf":                   f"{_SESP_BASE}/2010-04/criminal_2010.pdf",
    # --- 2009 (criminal only) ----------------------------------------
    "2009_criminal.pdf":                   f"{_SESP_BASE}/2009-04/criminal_2009.pdf",
    # --- 2008 (criminal only) ----------------------------------------
    "2008_criminal.pdf":                   f"{_SESP_BASE}/2008-04/criminal_2008.pdf",
    # --- 2007 (criminal only) ----------------------------------------
    "2007_criminal.pdf":                   f"{_SESP_BASE}/2007-04/criminal_2007.pdf",
}
# fmt: on


def download_sesp_pr(force: bool = True) -> DownloadSummary:
    logger.info("\n=== 4. SESP-PR / CAPE  (PDF catalog) ===")
    dest_dir = RAW_DIR / "sesp_pr"
    summary = DownloadSummary()

    for fname, url in SESP_PDFS.items():
        dest = dest_dir / fname
        result = _safe_download(
            url, dest, source="sesp_pr", force=force
        )
        summary = summary.add(result)
        time.sleep(0.5)  # be polite

    return summary


# ---------------------------------------------------------------------------
# 5. IBGE SIDRA  –  population estimates by municipality
# ---------------------------------------------------------------------------

SIDRA_URL = (
    "https://apisidra.ibge.gov.br/values"
    "/t/6579"            # Table 6579 – population estimates
    "/n6/in%20n3%2041"   # municipalities of Paraná only (n6/all returns 400)
    "/v/9324"            # estimated population
    "/p/all"             # all periods
    "/f/c"               # codes: D1C = cod_ibge, D3C = year
)


def download_ibge(force: bool = True) -> DownloadSummary:
    logger.info("\n=== 5. IBGE SIDRA (population) ===")
    result = _safe_download(
        SIDRA_URL,
        RAW_DIR / "ibge" / "populacao_municipios.json",
        source="ibge",
        force=force,
        timeout=180,
    )
    return DownloadSummary(results=(result,))


# ---------------------------------------------------------------------------
# 6. Base dos Dados / FBSP
# ---------------------------------------------------------------------------

BASEDOSDADOS_URL = (
    "https://basedosdados.org/dataset/"
    "br-fbsp-atlas-violencia?"
    "bdm_table=municipio"
)


def download_basedosdados() -> DownloadSummary:
    logger.info("\n=== 6. Base dos Dados / FBSP ===")
    logger.info("  Base dos Dados requires BigQuery access.")
    logger.info("  Dataset page: %s", BASEDOSDADOS_URL)
    logger.info("  To download programmatically:")
    logger.info("    pip install basedosdados")
    logger.info("    import basedosdados as bd")
    logger.info(
        '    df = bd.read_table("br_fbsp_atlas_violencia", "municipio",'
        ' billing_project_id="SEU_PROJETO")'
    )
    dest = RAW_DIR / "basedosdados" / "README_manual.txt"
    if not dest.exists():
        dest.write_text(
            "Base dos Dados / FBSP\n"
            "=====================\n\n"
            "This dataset requires a Google Cloud billing project.\n"
            f"See: {BASEDOSDADOS_URL}\n\n"
            "Run:\n"
            "  pip install basedosdados\n"
            "  import basedosdados as bd\n"
            '  df = bd.read_table("br_fbsp_atlas_violencia", "municipio",\n'
            '                     billing_project_id="SEU_PROJETO")\n'
            '  df.to_csv("atlas_fbsp.csv", index=False)\n',
            encoding="utf-8",
        )
        logger.info("  Wrote instructions to %s", dest)

    return DownloadSummary(
        results=(DownloadResult(source="basedosdados", file="README_manual.txt", status="skip"),)
    )


# ---------------------------------------------------------------------------
# CLI and main
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download raw data for Segurança Paraná.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help=(
            "Force re-download of all files. When omitted, uses "
            "If-Modified-Since to skip fresh files."
        ),
    )
    parser.add_argument(
        "--with-sesp-pdfs",
        action="store_true",
        default=False,
        help=(
            "Also download the SESP-PR/CAPE PDF catalog (not used by the "
            "dashboard; the site often refuses connections from abroad)."
        ),
    )
    return parser.parse_args(argv)


# Fontes que alimentam o painel: falha nelas derruba o job.
# As demais são complementares e só geram aviso.
REQUIRED_SOURCES = frozenset({"sinesp", "ibge"})


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    args = _parse_args(argv)
    force = args.force

    logger.info("Base dir : %s", BASE_DIR)
    logger.info("Raw dir  : %s", RAW_DIR)
    logger.info("Force    : %s", force)
    _ensure_dirs()

    # Accumulate results immutably
    summary = DownloadSummary()
    steps = [
        lambda: download_sinesp(force=force),
        download_ipardes,
        lambda: download_atlas(force=force),
        lambda: download_ibge(force=force),
        download_basedosdados,
    ]
    if args.with_sesp_pdfs:
        steps.append(lambda: download_sesp_pr(force=force))
    for download_fn in steps:
        partial = download_fn()
        for r in partial.results:
            summary = summary.add(r)

    # Final summary
    logger.info("\n=== Download Summary ===")
    logger.info("  OK   : %d", summary.ok)
    logger.info("  Skip : %d", summary.skip)
    logger.info("  Fail : %d", summary.fail)

    failed = [r for r in summary.results if r.status == "fail"]
    optional = [r for r in failed if r.source not in REQUIRED_SOURCES]
    required = [r for r in failed if r.source in REQUIRED_SOURCES]
    for r in optional:
        logger.warning("  - [%s] %s (opcional, painel não depende)", r.source, r.file)
    if required:
        logger.error("Failed required downloads:")
        for r in required:
            logger.error("  - [%s] %s", r.source, r.file)
        # Falhar o job: dados do painel não podem congelar em silêncio.
        logger.info("=== Done (with failures) ===")
        sys.exit(1)

    logger.info("=== Done ===")


if __name__ == "__main__":
    main()
