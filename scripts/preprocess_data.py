#!/usr/bin/env python3
"""
preprocess_data.py - ETL pipeline for Segurança Paraná dashboard.

Reads the Paraná extract of SINESP VDE (data/raw/sinesp/vde_pr.csv) and
produces compact JSON files consumed by the frontend.

Output files (all in data/processed/):
  - criminalidade.json    (municipal vitimas data)
  - violencia_letal.json  (UF-level lethal violence by crime type)
  - patrimonio.json       (UF-level property crimes by type)
  - drogas.json           (placeholder - SINESP has no drug data)
  - serie_historica.json  (monthly + annual + by-type aggregations)
  - atlas_violencia.json  (long-term Atlas da Violência series)
  - geo_map.json          (municipality -> mesoregion via IBGE API)
  - metadata.json         (dataset metadata)
"""

import json
import logging
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent.parent
RAW_DIR = BASE_DIR / "data" / "raw"
OUT_DIR = BASE_DIR / "dashboard" / "public" / "data"

IBGE_POP_JSON = RAW_DIR / "ibge" / "populacao_municipios.json"
IBGE_POP_CSV = RAW_DIR / "ibge" / "populacao_estimada_pr.csv"
IBGE_SIDRA_URL = (
    "https://apisidra.ibge.gov.br/values/t/6579/n6/in%20n3%2041/v/9324/p/all/f/c"
)
VDE_PR_CSV = RAW_DIR / "sinesp" / "vde_pr.csv"
IBGE_MUNICIPIOS_URL = "https://servicodados.ibge.gov.br/api/v1/localidades/estados/41/municipios"

# Portuguese month names -> month number
MES_PT: dict[str, int] = {
    "janeiro": 1,
    "fevereiro": 2,
    "março": 3,
    "abril": 4,
    "maio": 5,
    "junho": 6,
    "julho": 7,
    "agosto": 8,
    "setembro": 9,
    "outubro": 10,
    "novembro": 11,
    "dezembro": 12,
}

# Crime-type classification for UF data
CRIMES_LETAIS = {
    "Homicídio doloso",
    "Lesão corporal seguida de morte",
    "Roubo seguido de morte (latrocínio)",
    "Tentativa de homicídio",
}

CRIMES_PATRIMONIO = {
    "Furto de veículo",
    "Roubo a instituição financeira",
    "Roubo de carga",
    "Roubo de veículo",
}

CRIMES_SEXUAL = {
    "Estupro",
    "Estupro de vulnerável",
}


# ---------------------------------------------------------------------------
# Population data
# ---------------------------------------------------------------------------

def _load_population_from_json(path: Path) -> tuple[dict[int, dict[int, int]], str]:
    """
    Load IBGE SIDRA population data from a local JSON file.

    Returns (pop_lookup, source_label) where pop_lookup maps
    cod_ibge -> {year -> population}.
    """
    logger.info("Loading population data from %s", path.name)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)

    pop = _parse_sidra(raw)
    logger.info("Loaded population for %d municipalities from JSON", len(pop))
    return pop, "ibge_sidra_json_local"


def _parse_sidra(raw: Any) -> dict[int, dict[int, int]]:
    """Parse a SIDRA /f/c response: D1C = cod_ibge, D3C = year, V = value."""
    pop: dict[int, dict[int, int]] = {}
    rows = raw[1:] if isinstance(raw, list) else []
    for entry in rows:
        try:
            cod = int(entry["D1C"])
            year = int(entry["D3C"])
            val = int(float(entry["V"]))
        except (KeyError, ValueError, TypeError):
            continue  # header row, "..." or "-" values
        pop.setdefault(cod, {})[year] = val
    return pop


def _load_population_from_csv(path: Path) -> tuple[dict[int, dict[int, int]], str]:
    """
    Load IBGE population estimates from the local CSV file.

    The CSV has columns: cod_ibge, municipio, ano, populacao.
    The 'ano' column may contain descriptive text instead of a year number;
    in that case we treat the estimate as year-agnostic (applied to all years).
    """
    logger.info("Loading population data from %s", path.name)
    df = pd.read_csv(path, dtype={"cod_ibge": int, "populacao": int})
    pop: dict[int, dict[int, int]] = {}

    for rec in df.to_dict(orient="records"):
        cod = int(rec["cod_ibge"])
        populacao = int(rec["populacao"])
        try:
            year = int(rec["ano"])
        except (ValueError, TypeError):
            # Year-agnostic estimate: store under key 0
            year = 0
        pop.setdefault(cod, {})[year] = populacao

    logger.info("Loaded population for %d municipalities from CSV", len(pop))
    return pop, "ibge_estimativa_csv_local"


def _fetch_population_from_api() -> tuple[dict[int, dict[int, int]], str]:
    """
    Fetch IBGE SIDRA population data directly from the API.
    Table 6579 - Population estimates for Paraná municipalities.
    """
    logger.info("Fetching population data from IBGE SIDRA API ...")
    try:
        resp = requests.get(IBGE_SIDRA_URL, timeout=60)
        resp.raise_for_status()
        raw = resp.json()
    except Exception as exc:
        logger.warning("IBGE SIDRA API request failed: %s", exc)
        return {}, "ibge_sidra_api_failed"

    pop = _parse_sidra(raw)
    logger.info("Fetched population for %d municipalities from API", len(pop))
    return pop, "ibge_sidra_api"


def load_population() -> tuple[dict[int, dict[int, int]], str]:
    """
    Load population data, trying sources in priority order:
    1. Local JSON (IBGE SIDRA table 6579)
    2. Local CSV (populacao_estimada_pr.csv)
    3. IBGE SIDRA API (live fetch)

    Returns (pop_lookup, source_label).
    pop_lookup: cod_ibge -> {year -> population}
    Year key 0 means year-agnostic estimate.
    """
    if IBGE_POP_JSON.exists():
        return _load_population_from_json(IBGE_POP_JSON)

    if IBGE_POP_CSV.exists():
        return _load_population_from_csv(IBGE_POP_CSV)

    return _fetch_population_from_api()


def _get_population(
    pop_lookup: dict[int, dict[int, int]],
    cod_ibge: int,
    year: int,
) -> int | None:
    """
    Look up population for a municipality and year.
    Falls back to year-agnostic estimate (key 0) if exact year not found.
    """
    by_year = pop_lookup.get(cod_ibge)
    if by_year is None:
        return None
    if year in by_year:
        return by_year[year]
    if 0 in by_year:
        return by_year[0]
    # Fall back to closest available year
    available = sorted(by_year.keys())
    if not available:
        return None
    closest = min(available, key=lambda y: abs(y - year) if y != 0 else float("inf"))
    return by_year.get(closest)


def _calc_rate(vitimas: int, populacao: int | None) -> float | None:
    """Calculate per-100k rate. Returns None if population is unavailable or zero."""
    if populacao is None or populacao <= 0:
        return None
    return round((vitimas / populacao) * 100_000, 2)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _save_json(data: Any, name: str) -> None:
    """Write *data* as compact JSON to OUT_DIR / name."""
    dest = OUT_DIR / name
    dest.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    size_kb = dest.stat().st_size / 1024
    logger.info("[OK] %s  (%.1f KB)", name, size_kb)


# ---------------------------------------------------------------------------
# SINESP VDE (data/raw/sinesp/vde_pr.csv, gerado por download_data.py)
# ---------------------------------------------------------------------------
# Uma linha por município x evento x mês (x agente/arma/faixa etária em
# alguns eventos). Eventos de vítima trazem total_vitima e a quebra por sexo;
# eventos de ocorrência trazem total. Usamos só abrangência "Estadual"
# (polícias civil/militar do PR); PF e PRF entram em eventos à parte.

SEM_MUNICIPIO = "NÃO INFORMADO"
EVENTO_MUNICIPAL = "Homicídio doloso"
EVENTOS_VITIMA_SEXO = (
    "Homicídio doloso",
    "Lesão corporal seguida de morte",
    "Roubo seguido de morte (latrocínio)",
)
SEXO_COLS = {"feminino": "Feminino", "masculino": "Masculino", "nao_informado": "Sexo NI"}


def _norm_nome(nome: str) -> str:
    """Upper-case, accent-free, punctuation-free municipality key."""
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFKD", str(nome)) if not unicodedata.combining(c)
    )
    return " ".join(sem_acento.upper().replace("'", " ").replace("-", " ").split())


# Grafias do VDE que diferem do IBGE (chave normalizada -> chave IBGE).
_ALIAS_MUNICIPIOS: dict[str, str] = {}


def load_vde() -> pd.DataFrame:
    """Load the Paraná extract of SINESP VDE with typed columns."""
    if not VDE_PR_CSV.exists():
        logger.warning("%s not found - run download_data.py first", VDE_PR_CSV)
        return pd.DataFrame()
    df = pd.read_csv(VDE_PR_CSV, encoding="utf-8", low_memory=False)
    df = df[df["abrangencia"] == "Estadual"].copy()
    df["data_referencia"] = pd.to_datetime(df["data_referencia"])
    df["ano"] = df["data_referencia"].dt.year
    df["mes"] = df["data_referencia"].dt.month
    for col in ("feminino", "masculino", "nao_informado", "total_vitima", "total"):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype(int)
    df["valor"] = df["total_vitima"] + df["total"]
    logger.info(
        "VDE: %d rows, %d events, %s a %s",
        len(df), df["evento"].nunique(),
        df["data_referencia"].min().date(), df["data_referencia"].max().date(),
    )
    return df


def load_municipios(vde: pd.DataFrame, ibge_municipios: list[dict]) -> pd.DataFrame:
    """Monthly homicide victims per municipality (cod_ibge, municipio, ano, mes, vitimas)."""
    if vde.empty:
        return pd.DataFrame()
    codes = {_norm_nome(m["municipio"]): int(m["cod_ibge"]) for m in ibge_municipios}
    nomes = {int(m["cod_ibge"]): m["municipio"] for m in ibge_municipios}
    df = vde[(vde["evento"] == EVENTO_MUNICIPAL) & (vde["municipio"] != SEM_MUNICIPIO)]
    df = df.groupby(["municipio", "ano", "mes"], as_index=False)["total_vitima"].sum()
    chave = df["municipio"].map(_norm_nome)
    df["cod_ibge"] = chave.map(lambda k: codes.get(_ALIAS_MUNICIPIOS.get(k, k)))
    sem_codigo = sorted(df.loc[df["cod_ibge"].isna(), "municipio"].unique())
    if sem_codigo:
        raise ValueError(f"Municípios do VDE sem código IBGE: {sem_codigo}")
    df = df.rename(columns={"total_vitima": "vitimas"})
    df["cod_ibge"] = df["cod_ibge"].astype(int)
    # O CSV só guarda linhas com valor: recompõe a grade completa
    # (399 municípios x todos os meses publicados) com zero.
    meses = vde[["ano", "mes"]].drop_duplicates()
    grade = meses.merge(pd.DataFrame({"cod_ibge": sorted(nomes)}), how="cross")
    df = grade.merge(df[["cod_ibge", "ano", "mes", "vitimas"]], how="left",
                     on=["cod_ibge", "ano", "mes"])
    df["vitimas"] = df["vitimas"].fillna(0).astype(int)
    df["municipio"] = df["cod_ibge"].map(nomes)  # grafia oficial do IBGE
    logger.info(
        "%d rows, %d municipalities, %d-%d",
        len(df), df["cod_ibge"].nunique(), df["ano"].min(), df["ano"].max(),
    )
    return df.sort_values(["ano", "mes", "cod_ibge"]).reset_index(drop=True)


def load_uf(vde: pd.DataFrame) -> pd.DataFrame:
    """State totals by crime type and month (tipo_crime, ano, mes_num, ocorrencias).

    Victim events count victims, occurrence events count occurrences; the
    'NÃO INFORMADO' municipality is included so the state total is complete.
    """
    if vde.empty:
        return pd.DataFrame()
    tipos = CRIMES_LETAIS | CRIMES_PATRIMONIO | CRIMES_SEXUAL
    df = vde[vde["evento"].isin(tipos)]
    df = df.groupby(["evento", "ano", "mes"], as_index=False)["valor"].sum()
    df = df.rename(columns={"evento": "tipo_crime", "mes": "mes_num", "valor": "ocorrencias"})
    logger.info(
        "%d rows, %d crime types, %d-%d",
        len(df), df["tipo_crime"].nunique(), df["ano"].min(), df["ano"].max(),
    )
    return df


def load_uf_vitimas(vde: pd.DataFrame) -> pd.DataFrame:
    """State victims by sex (tipo_crime, ano, mes_num, sexo, vitimas)."""
    if vde.empty:
        return pd.DataFrame()
    df = vde[vde["evento"].isin(EVENTOS_VITIMA_SEXO)]
    df = df.groupby(["evento", "ano", "mes"], as_index=False)[list(SEXO_COLS)].sum()
    df = df.melt(id_vars=["evento", "ano", "mes"], var_name="sexo", value_name="vitimas")
    df["sexo"] = df["sexo"].map(SEXO_COLS)
    df = df.rename(columns={"evento": "tipo_crime", "mes": "mes_num"})
    return df.sort_values(["tipo_crime", "ano", "mes_num", "sexo"]).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Output builders
# ---------------------------------------------------------------------------

def build_criminalidade(
    df_mun: pd.DataFrame,
    pop_lookup: dict[int, dict[int, int]],
    pop_fonte: str,
) -> list[dict]:
    """Municipal-level vitimas data -> criminalidade.json"""
    if df_mun.empty:
        return []

    records = []
    for rec in df_mun[["cod_ibge", "municipio", "ano", "mes", "vitimas"]].to_dict(orient="records"):
        cod = int(rec["cod_ibge"])
        ano = int(rec["ano"])
        vitimas = int(rec["vitimas"])
        populacao = _get_population(pop_lookup, cod, ano)
        taxa = _calc_rate(vitimas, populacao)

        entry: dict[str, Any] = {
            "cod_ibge": cod,
            "municipio": str(rec["municipio"]).strip(),
            "ano": ano,
            "mes": int(rec["mes"]),
            "vitimas": vitimas,
        }
        if populacao is not None:
            entry["populacao"] = populacao
        if taxa is not None:
            entry["taxa_por_100k"] = taxa

        records.append(entry)
    return records


def build_violencia_letal(df_uf: pd.DataFrame) -> list[dict]:
    """UF lethal violence crimes -> violencia_letal.json"""
    if df_uf.empty:
        return []

    subset = df_uf[df_uf["tipo_crime"].isin(CRIMES_LETAIS)].copy()
    return [
        {
            "tipo_crime": str(rec["tipo_crime"]),
            "ano": int(rec["ano"]),
            "mes": int(rec["mes_num"]),
            "ocorrencias": int(rec["ocorrencias"]),
        }
        for rec in subset[["tipo_crime", "ano", "mes_num", "ocorrencias"]].to_dict(orient="records")
    ]


def build_patrimonio(df_uf: pd.DataFrame) -> list[dict]:
    """UF property crimes -> patrimonio.json"""
    if df_uf.empty:
        return []

    subset = df_uf[df_uf["tipo_crime"].isin(CRIMES_PATRIMONIO)].copy()
    return [
        {
            "tipo_crime": str(rec["tipo_crime"]),
            "ano": int(rec["ano"]),
            "mes": int(rec["mes_num"]),
            "ocorrencias": int(rec["ocorrencias"]),
        }
        for rec in subset[["tipo_crime", "ano", "mes_num", "ocorrencias"]].to_dict(orient="records")
    ]


def build_drogas() -> dict:
    """Placeholder - SINESP has no drug data at municipal or UF level."""
    return {
        "nota": (
            "SINESP não disponibiliza dados sobre drogas. "
            "Os relatórios SESP-PR/CAPE contêm essas informações em PDF. "
            "Consulte data/raw/sesp_pr/ para os relatórios anuais de drogas."
        ),
        "fonte_alternativa": "SESP-PR/CAPE relatórios anuais (PDF)",
        "dados": [],
    }


def build_vitimas_sexo(df_vit: pd.DataFrame) -> list[dict]:
    """UF victim data by sex -> vitimas_sexo.json"""
    if df_vit.empty:
        return []
    return [
        {
            "tipo_crime": str(rec["tipo_crime"]),
            "ano": int(rec["ano"]),
            "mes": int(rec["mes_num"]),
            "sexo": str(rec["sexo"]),
            "vitimas": int(rec["vitimas"]),
        }
        for rec in df_vit[["tipo_crime", "ano", "mes_num", "sexo", "vitimas"]].to_dict(orient="records")
    ]


def build_serie_historica(
    df_mun: pd.DataFrame,
    df_uf: pd.DataFrame,
    pop_lookup: dict[int, dict[int, int]],
) -> dict:
    """
    Combined time series:
      - mensal_municipal: monthly totals (all municipalities summed)
      - anual_municipal: annual totals
      - mensal_uf_tipo: monthly by crime type (UF level)
      - anual_uf_tipo: annual by crime type (UF level)
    """
    result: dict[str, Any] = {}

    # Municipal aggregations
    if not df_mun.empty:
        mensal = (
            df_mun.groupby(["ano", "mes"])["vitimas"]
            .sum()
            .reset_index()
            .sort_values(["ano", "mes"])
        )
        # Compute total state population per year for rate calculation
        state_pop_by_year: dict[int, int] = {}
        for year in mensal["ano"].unique():
            total = 0
            for cod in pop_lookup:
                # 2022/2023 (Censo) não têm estimativa na tabela 6579:
                # mesmo fallback de ano mais próximo usado nos municípios.
                p = _get_population(pop_lookup, cod, int(year))
                if p is not None:
                    total += p
            if total > 0:
                state_pop_by_year[int(year)] = total

        mensal_records = []
        for rec in mensal.to_dict(orient="records"):
            ano = int(rec["ano"])
            vitimas = int(rec["vitimas"])
            entry: dict[str, Any] = {"ano": ano, "mes": int(rec["mes"]), "vitimas": vitimas}
            state_pop = state_pop_by_year.get(ano)
            taxa = _calc_rate(vitimas, state_pop)
            if taxa is not None:
                entry["taxa_por_100k"] = taxa
            mensal_records.append(entry)
        result["mensal_municipal"] = mensal_records

        anual = (
            df_mun.groupby("ano")["vitimas"]
            .sum()
            .reset_index()
            .sort_values("ano")
        )
        anual_records = []
        for rec in anual.to_dict(orient="records"):
            ano = int(rec["ano"])
            vitimas = int(rec["vitimas"])
            entry_a: dict[str, Any] = {"ano": ano, "vitimas": vitimas}
            state_pop = state_pop_by_year.get(ano)
            # For annual, multiply monthly rate base by 12 is wrong;
            # use annual vitimas / population directly
            taxa = _calc_rate(vitimas, state_pop)
            if taxa is not None:
                entry_a["taxa_por_100k"] = taxa
            anual_records.append(entry_a)
        result["anual_municipal"] = anual_records
    else:
        result["mensal_municipal"] = []
        result["anual_municipal"] = []

    # UF by crime type aggregations
    if not df_uf.empty:
        mensal_tipo = (
            df_uf.groupby(["tipo_crime", "ano", "mes_num"])["ocorrencias"]
            .sum()
            .reset_index()
            .sort_values(["tipo_crime", "ano", "mes_num"])
        )
        result["mensal_uf_tipo"] = [
            {
                "tipo_crime": str(rec["tipo_crime"]),
                "ano": int(rec["ano"]),
                "mes": int(rec["mes_num"]),
                "ocorrencias": int(rec["ocorrencias"]),
            }
            for rec in mensal_tipo.to_dict(orient="records")
        ]

        anual_tipo = (
            df_uf.groupby(["tipo_crime", "ano"])["ocorrencias"]
            .sum()
            .reset_index()
            .sort_values(["tipo_crime", "ano"])
        )
        result["anual_uf_tipo"] = [
            {
                "tipo_crime": str(rec["tipo_crime"]),
                "ano": int(rec["ano"]),
                "ocorrencias": int(rec["ocorrencias"]),
            }
            for rec in anual_tipo.to_dict(orient="records")
        ]
    else:
        result["mensal_uf_tipo"] = []
        result["anual_uf_tipo"] = []

    return result


def build_atlas_violencia() -> dict:
    """
    Long-term Atlas da Violência series.
    Reads the downloaded XLSX if available.
    """
    path = RAW_DIR / "atlas" / "atlas_violencia.xlsx"
    if not path.exists():
        logger.warning("Atlas da Violência XLSX not found")
        return {"nota": "Arquivo não encontrado. Execute download_data.py.", "dados": []}

    try:
        logger.info("Reading %s ...", path.name)
        df = pd.read_excel(path)

        # Atlas structure varies; try to find Paraná rows
        # Known UF column patterns (tried in priority order)
        col_lower = {c: c.lower().strip() for c in df.columns}
        df = df.rename(columns=col_lower)

        # Try filtering for PR using known column name patterns
        uf_col_candidates = ("sigla_uf", "uf", "nome_uf", "estado")
        uf_col = None
        for candidate in uf_col_candidates:
            if candidate in df.columns:
                uf_col = candidate
                break

        if uf_col is not None:
            mask = df[uf_col].astype(str).str.strip().str.upper().isin({"PR", "PARANÁ"})
            df_pr = df[mask].copy()
            if df_pr.empty:
                logger.warning(
                    "Atlas: UF column '%s' found but no PR/PARANÁ rows matched. "
                    "Unique values: %s",
                    uf_col,
                    df[uf_col].unique()[:10].tolist(),
                )
        else:
            logger.warning(
                "Atlas: no UF column found. Tried columns: %s. "
                "Available columns: %s. Using all rows.",
                uf_col_candidates,
                list(df.columns),
            )
            df_pr = df.copy()

        # Try to identify value columns for better error reporting
        value_col_candidates = ("taxa_homicidio", "num_homicidios", "taxa")
        found_value_cols = [c for c in value_col_candidates if c in df_pr.columns]
        if not found_value_cols and not df_pr.empty:
            logger.info(
                "Atlas: none of the expected value columns %s found. "
                "Available columns: %s",
                value_col_candidates,
                list(df_pr.columns),
            )

        records = df_pr.to_dict(orient="records")
        # Convert numpy types to native Python
        clean = json.loads(json.dumps(records, default=str))
        logger.info("%d rows for Atlas da Violência", len(clean))
        return {"fonte": "IPEA / Atlas da Violência", "dados": clean}

    except Exception as exc:
        logger.error("Could not parse Atlas XLSX: %s", exc)
        return {"nota": f"Erro ao processar: {exc}", "dados": []}


def build_geo_map() -> list[dict]:
    """
    Municipality -> mesoregion mapping via IBGE API.
    GET https://servicodados.ibge.gov.br/api/v1/localidades/estados/41/municipios
    """
    logger.info("Fetching municipality -> mesoregion mapping from IBGE API ...")
    try:
        resp = requests.get(IBGE_MUNICIPIOS_URL, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        cached = OUT_DIR / "geo_map.json"
        if cached.exists():
            logger.warning("IBGE API request failed (%s) - using cached %s", exc, cached.name)
            return json.loads(cached.read_text(encoding="utf-8"))
        logger.error("IBGE API request failed: %s", exc)
        return []

    records = [
        {
            "cod_ibge": mun["id"],
            "municipio": mun["nome"],
            "microrregiao": mun.get("microrregiao", {}).get("nome", ""),
            "mesorregiao": mun.get("microrregiao", {}).get("mesorregiao", {}).get("nome", ""),
        }
        for mun in data
    ]

    logger.info("%d municipalities mapped", len(records))
    return records


def build_metadata(
    df_mun: pd.DataFrame,
    df_uf: pd.DataFrame,
    pop_fonte: str,
) -> dict:
    """Dataset metadata summary, including how fresh the SINESP data is."""
    meta: dict[str, Any] = {
        "gerado_em": datetime.now().isoformat(timespec="seconds"),
        "populacao_fonte": pop_fonte,
        "fontes": {
            "sinesp_municipios": {
                "arquivo": "vde_pr.csv (SINESP VDE / MJ)",
                "evento": EVENTO_MUNICIPAL,
                "periodo": "",
                "municipios": 0,
                "registros": 0,
                "nota": "Vítimas de homicídio doloso por município e mês (abrangência estadual)",
            },
            "sinesp_uf": {
                "arquivo": "vde_pr.csv (SINESP VDE / MJ)",
                "periodo": "",
                "tipos_crime": [],
                "registros": 0,
                "nota": (
                    "Total estadual mensal. Crimes contra a vida e estupros contam "
                    "vítimas; crimes patrimoniais contam ocorrências."
                ),
            },
            "atlas_violencia": {
                "arquivo": "atlas_violencia.xlsx",
                "nota": "Série longa IPEA",
            },
            "ibge": {
                "nota": "Estimativas populacionais por município (SIDRA tabela 6579)",
            },
        },
    }

    if not df_mun.empty:
        ultimo = df_mun[["ano", "mes"]].drop_duplicates().sort_values(["ano", "mes"]).iloc[-1]
        meses_por_ano = df_mun.groupby("ano")["mes"].nunique()
        completos = meses_por_ano[meses_por_ano == 12].index
        meta["ultimo_mes_disponivel"] = f"{int(ultimo['ano'])}-{int(ultimo['mes']):02d}"
        meta["ultimo_ano_completo"] = int(completos.max()) if len(completos) else None
        meta["fontes"]["sinesp_municipios"]["periodo"] = (
            f"{int(df_mun['ano'].min())}-{int(df_mun['ano'].max())}"
        )
        meta["fontes"]["sinesp_municipios"]["municipios"] = int(df_mun["cod_ibge"].nunique())
        meta["fontes"]["sinesp_municipios"]["registros"] = len(df_mun)

    if not df_uf.empty:
        meta["fontes"]["sinesp_uf"]["periodo"] = (
            f"{int(df_uf['ano'].min())}-{int(df_uf['ano'].max())}"
        )
        meta["fontes"]["sinesp_uf"]["tipos_crime"] = sorted(df_uf["tipo_crime"].unique().tolist())
        meta["fontes"]["sinesp_uf"]["registros"] = len(df_uf)

    return meta


# copy_geojson() removido: municipios.geojson (47 MB) era copiado para o
# build do Pages sem nenhum consumidor — o dashboard usa o TopoJSON de
# 4,4 MB servido pelo hub via CDN (useData.js TOPO_URL).


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    logger.info("Base dir : %s", BASE_DIR)
    logger.info("Output   : %s", OUT_DIR)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # Load population data
    logger.info("--- Loading population data ---")
    pop_lookup, pop_fonte = load_population()
    if not pop_lookup:
        logger.warning("No population data available - per-capita rates will be omitted")

    # Load raw data
    logger.info("--- Loading SINESP VDE ---")
    vde = load_vde()
    geo_map = build_geo_map()
    if not vde.empty and not geo_map:
        raise RuntimeError("Sem lista de municípios do IBGE: impossível mapear códigos")

    logger.info("--- Loading municipal data ---")
    df_mun = load_municipios(vde, geo_map)

    logger.info("--- Loading UF data ---")
    df_uf = load_uf(vde)

    logger.info("--- Loading UF victims by sex ---")
    df_vit = load_uf_vitimas(vde)

    # Build outputs
    logger.info("--- Building output JSONs ---")

    _save_json(build_criminalidade(df_mun, pop_lookup, pop_fonte), "criminalidade.json")
    _save_json(build_violencia_letal(df_uf), "violencia_letal.json")
    _save_json(build_patrimonio(df_uf), "patrimonio.json")
    _save_json(build_vitimas_sexo(df_vit), "vitimas_sexo.json")
    _save_json(build_drogas(), "drogas.json")
    _save_json(build_serie_historica(df_mun, df_uf, pop_lookup), "serie_historica.json")
    _save_json(build_atlas_violencia(), "atlas_violencia.json")
    _save_json(geo_map, "geo_map.json")
    _save_json(build_metadata(df_mun, df_uf, pop_fonte), "metadata.json")

    logger.info("=== Preprocessing complete ===")


if __name__ == "__main__":
    main()
