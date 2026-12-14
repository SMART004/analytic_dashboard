"""controllers/oos_hvc_controller.py

Controller unifie pour la page OOS & Variations HVC.

Deux domaines distincts, un seul controller :
- OOS Listing   : photo instantanee des POS en rupture (listing_oos)
- HVC Variation : evolution temporelle par snapshot (hvc_variations)

Points importants (issus du diagnostic Tache 6) :
1. listing_oos ne contient QUE des POS en rupture (is_oos == 1 toujours).
   Le vrai taux OOS = nb_oos / nb_referentiel est calcule en croisant
   avec referentiel_pos — jamais sur listing_oos seule.
2. oos_pct dans les deux tables est une fraction 0.0-1.0. Toute valeur
   <= 1.0 est multipliee par 100 pour l'affichage dans l'IHM.
3. Le filtre heure s'applique sur snapshot_timestamp (hvc_variations)
   ou last_trx_time (listing_oos) — pas sur la table transactions.
4. Le graphe de progression OOS/Day HVC est construit sur la serie de
   snapshots horodates de hvc_variations (Option A validee), ordonnee
   par snapshot_timestamp sur l'axe X.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import sqlite3
import re
import io
from typing import Optional
from datetime import datetime

import numpy as np
import pandas as pd
import polars as pl
import streamlit as st

from models.hvc_model import get_hvc_variations, get_hvc_snapshot_timestamps, get_hvc_commercial_mapping
from models.oos_model import (
    get_oos_listing, get_oos_filter_options, find_frequent_commercial_for_unassigned_pos,
    insert_oos_rows, get_oos_average_frequency, get_oos_progression_series,
    get_hvc_frequently_oos_data, get_oos_history_for_msisdns,
    get_latest_snapshot_in_range
)
from models.pos_model import get_all_pos, get_pos_referentiel_count
from utils.helpers import clean_phone


# ---------------------------------------------------------------------------
# Filtres
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OosHvcFilters:
    # Filtres communs (influencent les deux onglets)
    zone: str = "Toutes"
    territory: str = "Toutes"
    cluster: str = "Tous"
    zone_sa: str = "Toutes"
    hour_min: int = 0
    hour_max: int = 23

    # Plage de dates
    date_start: Optional[str] = None
    date_end: Optional[str] = None

    # Filtres specifiques OOS Listing
    snapshot_date: Optional[str] = None
    segment_group: str = "Tous"   # influence UNIQUEMENT le tableau listing_oos

    # Filtres specifiques HVC Variation
    snapshot_t1: Optional[str] = None
    snapshot_t2: Optional[str] = None


def _filter_by_hour_range(df: pd.DataFrame, filters: OosHvcFilters) -> pd.DataFrame:
    """Filtre les relevés OOS selon la plage horaire sélectionnée (hour_min à hour_max).
    Priorité :
    1. Heure du snapshot (snapshot_date), qui représente le moment exact où le relevé OOS a eu lieu.
    2. Fallback sur l'heure de dernière transaction (last_trx_time) si snapshot_date est à 00:00:00 ou absent.
    """
    if (
        df is None
        or df.empty
        or (filters.hour_min == 0 and filters.hour_max == 23)
    ):
        return df

    hours = None
    # 1. Extraction depuis snapshot_date (heure de la capture OOS)
    if "snapshot_date" in df.columns:
        s_dt = pd.to_datetime(df["snapshot_date"], errors="coerce")
        valid_s = s_dt.dropna()
        if not valid_s.empty and (valid_s.dt.hour != 0).any():
            hours = s_dt.dt.hour
        elif not valid_s.empty and (valid_s.dt.hour == 0).all():
            # Snapshot sans composante horaire (00:00:00) : fallback sur last_trx_time si disponible
            if "last_trx_time" in df.columns:
                t_dt = pd.to_datetime(df["last_trx_time"], errors="coerce", format="mixed", dayfirst=True)
                if t_dt.notna().any():
                    hours = t_dt.dt.hour

    # Si snapshot_date n'était pas présent ou sans heure valide
    if hours is None and "last_trx_time" in df.columns:
        t_dt = pd.to_datetime(df["last_trx_time"], errors="coerce", format="mixed", dayfirst=True)
        if t_dt.notna().any():
            hours = t_dt.dt.hour

    if hours is None:
        return df

    mask = hours.between(filters.hour_min, filters.hour_max)
    return df.loc[mask].copy()


_filter_by_last_trx_hour = _filter_by_hour_range


# ---------------------------------------------------------------------------
# Contextes de sortie
# ---------------------------------------------------------------------------

@dataclass
class OosKpis:
    total_pos_referentiel: int = 0
    nb_pos_oos: int = 0
    pct_oos_global: float = 0.0
    pct_oos_previous: float = 0.0
    day_hvc_moyen: float = 0.0
    nb_hvc_oos: int = 0
    frequence_oos: float = 0.0   # nb moyen de snapshots par POS ou il est en OOS
    latest_snapshot: Optional[str] = None
    latest_nb_lignes: int = 0


@dataclass
class OosListingContext:
    table: pd.DataFrame = field(default_factory=pd.DataFrame)
    par_cluster: pd.DataFrame = field(default_factory=pd.DataFrame)
    is_empty: bool = False
    message: str = ""


@dataclass
class HvcVariationContext:
    table: pd.DataFrame = field(default_factory=pd.DataFrame)
    top10: pd.DataFrame = field(default_factory=pd.DataFrame)
    flop10: pd.DataFrame = field(default_factory=pd.DataFrame)
    progression: pd.DataFrame = field(default_factory=pd.DataFrame)   # serie temporelle pour le graphe
    kpis_variation: dict = field(default_factory=dict)
    available_snapshots: list = field(default_factory=list)
    is_empty: bool = False
    message: str = ""


@dataclass
class OosHvcContext:
    filters: OosHvcFilters
    global_kpis: OosKpis
    listing: OosListingContext
    variation: HvcVariationContext
    filter_options: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Point d'entree principal
# ---------------------------------------------------------------------------

@st.cache_data(ttl=300, show_spinner=False)
def build_oos_hvc_context(filters: OosHvcFilters) -> OosHvcContext:
    options = _load_filter_options()
    hvc_msisdns = _get_hvc_msisdns()

    listing_ctx = _build_listing_context_uncached(filters, hvc_msisdns)
    variation_ctx = _build_variation_context(filters)
    global_kpis = _build_global_kpis(filters, listing_ctx, variation_ctx, hvc_msisdns)

    return OosHvcContext(
        filters=filters,
        global_kpis=global_kpis,
        listing=listing_ctx,
        variation=variation_ctx,
        filter_options=options,
    )


def clear_oos_cache() -> None:
    """Vide le cache Streamlit lors des opérations d'ingestion/modification."""
    st.cache_data.clear()


@st.cache_data(ttl=300, show_spinner=False)  # 5 minutes — options quasi-statiques
def load_filter_options() -> dict:
    return _load_filter_options()



# ---------------------------------------------------------------------------
# KPIs globaux (barre de statut en haut de page)
# ---------------------------------------------------------------------------

def _build_global_kpis(
    filters: OosHvcFilters,
    listing_ctx: OosListingContext,
    variation_ctx: HvcVariationContext,
    hvc_msisdns: set,
) -> OosKpis:
    kpis = OosKpis()

    # Total POS referentiel
    kpis.total_pos_referentiel = get_pos_referentiel_count(
        zone=filters.zone if filters.zone not in ("Toutes", "") else None,
        territory=filters.territory if filters.territory not in ("Toutes", "") else None,
        cluster=filters.cluster if filters.cluster not in ("Tous", "") else None,
        zone_sa=filters.zone_sa if filters.zone_sa not in ("Toutes", "") else None,
        segment_group=filters.segment_group if filters.segment_group not in ("Tous", "Toutes", "") else None,
    )

    # Depuis listing_oos
    if not listing_ctx.table.empty:
        kpis.nb_pos_oos = len(listing_ctx.table)
        
        # Calcul du Taux OOS Global réel basé sur le Référentiel
        kpis.pct_oos_global = (
            round(kpis.nb_pos_oos / kpis.total_pos_referentiel * 100, 1)
            if kpis.total_pos_referentiel else 0.0
        )
        
        # HVC en OOS
        if "segment_group" in listing_ctx.table.columns:
            seg = listing_ctx.table["segment_group"].astype(str).str.upper()
            kpis.nb_hvc_oos = int((seg.str.contains("HVC", na=False)).sum())

        # Frequence OOS
        try:
            kpis.frequence_oos = get_oos_average_frequency(
                zone=filters.zone if filters.zone != "Toutes" else None,
                territory=filters.territory if filters.territory != "Toutes" else None,
                cluster=filters.cluster if filters.cluster != "Tous" else None,
                zone_sa=filters.zone_sa if filters.zone_sa not in ("Toutes", "") else None,
                date_start=filters.date_start,
                date_end=filters.date_end,
            )
        except Exception:
            pass

    # Day HVC moyen depuis le dernier snapshot disponible
    if not variation_ctx.table.empty and "day_hvc_t2" in variation_ctx.table.columns:
        kpis.day_hvc_moyen = round(variation_ctx.table["day_hvc_t2"].mean(), 2)
    elif not variation_ctx.progression.empty and "day_hvc" in variation_ctx.progression.columns:
        latest = variation_ctx.progression.sort_values("snapshot_timestamp").iloc[-1]
        kpis.day_hvc_moyen = round(latest["day_hvc"], 2)
    
    # ---------------------------------------------------------
    # OOS précédent pour les graphiques (SANS écraser pct_oos_global !)
    # ---------------------------------------------------------

    if not variation_ctx.progression.empty:
        progression = (
            variation_ctx.progression
            .sort_values("snapshot_timestamp")
            .reset_index(drop=True)
        )

        # On prend uniquement la valeur précédente pour la comparaison (variation)
        if len(progression) >= 2:
            kpis.pct_oos_previous = float(
                progression.iloc[-2]["oos_pct"]
            )
        else:
            kpis.pct_oos_previous = kpis.pct_oos_global
            
        # Si pour une raison quelconque listing_ctx était vide, on utilise la valeur de la progression en fallback
        if listing_ctx.table.empty:
            kpis.pct_oos_global = float(progression.iloc[-1]["oos_pct"])

    # Fraicheur des donnees
    options = get_oos_filter_options()
    kpis.latest_snapshot = options.get("latest_snapshot_date")
    kpis.latest_nb_lignes = kpis.nb_pos_oos

    return kpis

# ---------------------------------------------------------------------------
# Listing OOS
# ---------------------------------------------------------------------------

# def _build_listing_context(
#     filters: OosHvcFilters,
#     hvc_msisdns: set,
# ) -> OosListingContext:
#     snapshot_date = filters.snapshot_date
#     if not snapshot_date:
#         # Tient enfin la promesse du help text : vide = dernier snapshot,
#         # pas "tout l'historique confondu".
#         options = get_oos_filter_options()
#         snapshot_date = options.get("latest_snapshot_date")
#     # Charge le référentiel pour l'enrichissement nom du POS
#     ref_df = get_all_pos()
#     try:
#         df = get_oos_listing(
#             snapshot_date=snapshot_date,
#             zone=filters.zone if filters.zone != "Toutes" else None,
#             territory=filters.territory if filters.territory != "Toutes" else None,
#             cluster=filters.cluster if filters.cluster != "Tous" else None,
#             segment_group=filters.segment_group if filters.segment_group != "Tous" else None,
#         )
#     except Exception as exc:
#         return OosListingContext(is_empty=True, message=f"Erreur chargement OOS : {exc}")

#         # ---------- Enrichissement Commercial + Nom POS ----------
#     try:
#         mapping = get_hvc_commercial_mapping()
#         if not mapping.empty and "msisdn" in df.columns:
#             mapping = mapping.copy()
#             mapping["hvc_msisdn"] = mapping["hvc_msisdn"].astype(str).str.strip()
#             df["msisdn"] = df["msisdn"].astype(str).str.strip()

#             df = df.merge(
#                 mapping[["hvc_msisdn", "commercial"]].rename(columns={"hvc_msisdn": "msisdn"}),
#                 on="msisdn",
#                 how="left",
#             )
#             df["commercial"] = df["commercial"].fillna("Non attribué")
#     except Exception:
#         df["commercial"] = "Non attribué"

#     # Nom du POS depuis le référentiel
#     if not ref_df.empty and "msisdn" in df.columns:
#         name_col = next((c for c in ["full_name", "profile", "nom_pos", "Full name"] if c in ref_df.columns), None)
#         msisdn_ref = next((c for c in ["msisdn", "agent_msisdn"] if c in ref_df.columns), None)
#         if name_col and msisdn_ref:
#             ref_names = ref_df[[msisdn_ref, name_col]].copy()
#             ref_names[msisdn_ref] = ref_names[msisdn_ref].astype(str).str.strip()
#             ref_names = ref_names.rename(columns={msisdn_ref: "msisdn", name_col: "full_name"})
#             df = df.merge(ref_names, on="msisdn", how="left")

#     # Filtre heure sur last_trx_time si disponible
#     if not df.empty and "last_trx_time" in df.columns and (filters.hour_min > 0 or filters.hour_max < 23):
#         try:
#             df["_hour"] = pd.to_datetime(df["last_trx_time"], errors="coerce").dt.hour
#             df = df[df["_hour"].between(filters.hour_min, filters.hour_max)].drop(columns=["_hour"])
#         except Exception:
#             pass

#     # Filtre zone_sa si disponible
#     if not df.empty and filters.zone_sa != "Toutes" and "zone_sa" in df.columns:
#         df = df[df["zone_sa"] == filters.zone_sa]

#     if df.empty:
#         return OosListingContext(is_empty=True, message="Aucun POS en rupture pour ces filtres.")

#     # Normalise oos_pct : fraction 0-1 -> pourcentage
#     if "oos_pct" in df.columns:
#         df["oos_pct"] = pd.to_numeric(df["oos_pct"], errors="coerce").fillna(0).astype(int)
#         #  = vals.apply(lambda v: v * 100 if v <= 1.0 else v).round(1)

#     # Vrai taux OOS par cluster (croisement referentiel)
#     par_cluster = _compute_cluster_coverage(df, ref_df, filters)

#     return OosListingContext(table=df, par_cluster=par_cluster)

# def _build_listing_context(
#     filters: OosHvcFilters,
#     hvc_msisdns: set,
# ) -> OosListingContext:
#     snapshot_date = filters.snapshot_date
#     if not snapshot_date:
#         options = get_oos_filter_options()
#         snapshot_date = options.get("latest_snapshot_date")
        
#     ref_df = get_all_pos()
#     try:
#         df = get_oos_listing(
#             snapshot_date=snapshot_date,
#             zone=filters.zone if filters.zone != "Toutes" else None,
#             territory=filters.territory if filters.territory != "Toutes" else None,
#             cluster=filters.cluster if filters.cluster != "Tous" else None,
#             segment_group=filters.segment_group if filters.segment_group != "Tous" else None,
#         )
#     except Exception as exc:
#         return OosListingContext(is_empty=True, message=f"Erreur chargement OOS : {exc}")

#     if df.empty:
#         return OosListingContext(is_empty=True, message="Aucun POS en rupture pour ces filtres.")

#     # Nettoyage MSISDN initial
#     if "msisdn" in df.columns:
#         df["msisdn"] = df["msisdn"].astype(str).str.strip()
        

#     # ---------- 1. Enrichissement Commercial (SÉCURISÉ) ----------
#     try:
#         mapping = get_hvc_commercial_mapping()
#         if not mapping.empty and "msisdn" in df.columns:
#             mapping = mapping.copy()
#             mapping["hvc_msisdn"] = mapping["hvc_msisdn"].astype(str).str.strip()
            
#             # SÉCURITÉ ANTI-DOUBLON : Conserve un seul commercial par MSISDN
#             mapping_clean = mapping[["hvc_msisdn", "commercial"]].drop_duplicates(subset=["hvc_msisdn"])

#             df = df.merge(
#                 mapping_clean.rename(columns={"hvc_msisdn": "msisdn"}),
#                 on="msisdn",
#                 how="left",
#             )
#             df["commercial"] = df["commercial"].fillna("Non attribué")
#     except Exception:
#         df["commercial"] = "Non attribué"

#     # ---------- 2. Nom du POS depuis le Référentiel (SÉCURISÉ) ----------
#     if not ref_df.empty and "msisdn" in df.columns:
#         name_col = next((c for c in ["full_name", "profile", "nom_pos", "Full name"] if c in ref_df.columns), None)
#         msisdn_ref = next((c for c in ["msisdn", "agent_msisdn"] if c in ref_df.columns), None)
#         zone_sa_col = next((c for c in ["zone_sa", "Zone_SA"] if c in ref_df.columns), None)

#         if msisdn_ref and zone_sa_col:
#             ref_sa = ref_df[[msisdn_ref, zone_sa_col]].copy()
#             ref_sa[msisdn_ref] = ref_sa[msisdn_ref].astype(str).str.strip()
#             ref_sa = (
#                 ref_sa
#                 .rename(columns={msisdn_ref: "msisdn", zone_sa_col: "zone_sa"})
#                 .drop_duplicates(subset=["msisdn"], keep="last")
#             )
#             if "zone_sa" in df.columns:
#                 df = df.drop(columns=["zone_sa"])
#             df = df.merge(ref_sa, on="msisdn", how="left")
#         if name_col and msisdn_ref:
#             ref_names = ref_df[[msisdn_ref, name_col]].copy()
#             ref_names[msisdn_ref] = ref_names[msisdn_ref].astype(str).str.strip()
            
#             # SÉCURITÉ ANTI-DOUBLON : Conserve un seul nom par MSISDN dans le référentiel
#             ref_names_clean = ref_names.rename(columns={msisdn_ref: "msisdn", name_col: "full_name"}).drop_duplicates(subset=["msisdn"])
            
#             df = df.merge(ref_names_clean, on="msisdn", how="left")

#     # ---------- 3. Filtres Heure & Zone ----------
#     if "last_trx_time" in df.columns and (filters.hour_min > 0 or filters.hour_max < 23):
#         try:
#             df["_hour"] = pd.to_datetime(df["last_trx_time"], errors="coerce").dt.hour
#             df = df[df["_hour"].between(filters.hour_min, filters.hour_max)].drop(columns=["_hour"])
#         except Exception:
#             pass

#     if filters.zone_sa not in (None, "Toutes", "") and "zone_sa" in df.columns:
#         df = df[
#             df["zone_sa"].astype(str).str.strip() == str(filters.zone_sa).strip()
#         ]

#     if df.empty:
#         return OosListingContext(is_empty=True, message="Aucun POS en rupture pour ces filtres.")

#     # ---------- 4. Nettoyage Taux OOS & Garde-fou final ----------
#     if "oos_pct" in df.columns:
#         df["oos_pct"] = pd.to_numeric(df["oos_pct"], errors="coerce").fillna(0).astype(int)

def _build_listing_context_uncached(
    filters: OosHvcFilters,
    hvc_msisdns: set,
) -> OosListingContext:
    snapshot_date = filters.snapshot_date
    if not snapshot_date:
        snapshot_date = get_latest_snapshot_in_range(
            filters.date_start, filters.date_end, filters.hour_min, filters.hour_max
        )
        if not snapshot_date:
            options = get_oos_filter_options()
            snapshot_date = options.get("latest_snapshot_date")
        
    ref_df = get_all_pos()
    try:
        df = get_oos_listing(
            snapshot_date=snapshot_date,
            date_start=filters.date_start,
            date_end=filters.date_end,
            zone=filters.zone if filters.zone != "Toutes" else None,
            zone_sa=filters.zone_sa if filters.zone_sa != "Toutes" else None,
            territory=filters.territory if filters.territory != "Toutes" else None,
            cluster=filters.cluster if filters.cluster != "Tous" else None,
            segment_group=filters.segment_group if filters.segment_group != "Tous" else None,
            hour_min=filters.hour_min,
            hour_max=filters.hour_max,
        )
    except Exception as exc:
        return OosListingContext(is_empty=True, message=f"Erreur chargement OOS : {exc}")

    if df.empty:
        return OosListingContext(is_empty=True, message="Aucun POS en rupture pour ces filtres.")

    # Nettoyage MSISDN initial
    if "msisdn" in df.columns:
        df["msisdn"] = df["msisdn"].astype(str).str.strip()

    # ---------- 1. Enrichissement Zone SA & Ref POS ----------
    if not ref_df.empty and "msisdn" in df.columns:
        name_col = next((c for c in ["full_name", "profile", "nom_pos", "Full name"] if c in ref_df.columns), None)
        msisdn_ref = next((c for c in ["msisdn", "agent_msisdn"] if c in ref_df.columns), None)
        zone_sa_col = next((c for c in ["zone_sa", "Zone_SA", "sa_incharge"] if c in ref_df.columns), None)

        if msisdn_ref:
            cols_to_merge = [msisdn_ref]
            if name_col:
                cols_to_merge.append(name_col)
            if zone_sa_col:
                cols_to_merge.append(zone_sa_col)

            ref_sub = ref_df[cols_to_merge].copy()
            ref_sub[msisdn_ref] = ref_sub[msisdn_ref].astype(str).str.strip()
            
            # Renommage explicite & dédoublonnage strict
            rename_map = {msisdn_ref: "msisdn"}
            if name_col:
                rename_map[name_col] = "full_name"
            if zone_sa_col:
                rename_map[zone_sa_col] = "zone_sa_ref"

            ref_clean = ref_sub.rename(columns=rename_map).drop_duplicates(subset=["msisdn"], keep="last")

            if "zone_sa" in df.columns:
                df["zone_sa"] = df["zone_sa"].fillna(df["msisdn"].map(ref_clean.set_index("msisdn")["zone_sa_ref"]))
            else:
                df = df.merge(ref_clean[["msisdn", "zone_sa_ref"]], on="msisdn", how="left").rename(columns={"zone_sa_ref": "zone_sa"})

            if "full_name" not in df.columns and "full_name" in ref_clean.columns:
                df = df.merge(ref_clean[["msisdn", "full_name"]], on="msisdn", how="left")

    # ---------- 2. Enrichissement Commercial ----------
    try:
        mapping = get_hvc_commercial_mapping()
        if not mapping.empty and "msisdn" in df.columns:
            mapping = mapping.copy()
            mapping["hvc_msisdn"] = mapping["hvc_msisdn"].astype(str).str.strip()
            mapping_clean = mapping[["hvc_msisdn", "commercial"]].drop_duplicates(subset=["hvc_msisdn"])

            df = df.merge(
                mapping_clean.rename(columns={"hvc_msisdn": "msisdn"}),
                on="msisdn",
                how="left",
            )
            df["commercial"] = df["commercial"].fillna("Non attribué")
    except Exception:
        df["commercial"] = "Non attribué"

    # ---------- 3. Application du filtre Zone SA ----------
    if filters.zone_sa not in (None, "Toutes", "") and "zone_sa" in df.columns:
        target_sa = str(filters.zone_sa).strip().upper()
        df = df[df["zone_sa"].astype(str).str.strip().str.upper() == target_sa]

    # ---------- 4. Filtre Heures ----------
    df = _filter_by_hour_range(df, filters)

    if df.empty:
        return OosListingContext(is_empty=True, message="Aucun POS en rupture pour ces filtres.")

    if "oos_pct" in df.columns:
        df["oos_pct"] = pd.to_numeric(df["oos_pct"], errors="coerce").fillna(0).astype(int)

    df = df.drop_duplicates(subset=["msisdn"]).reset_index(drop=True)
    df = enrich_oos_with_history(df, filters)
    par_cluster = _compute_cluster_coverage(df, ref_df, filters)

    return OosListingContext(table=df, par_cluster=par_cluster)


def _filter_ref(ref_df: pd.DataFrame, filters: OosHvcFilters) -> pd.DataFrame:
    """Filtre le référentiel POS avec alignement insensible à la casse sur Zone SA."""
    if ref_df is None or ref_df.empty:
        return pd.DataFrame()

    df = ref_df.copy()

    zone_col = next((c for c in ["zone", "zone_centre", "Zone", "Centre"] if c in df.columns), None)
    territory_col = next((c for c in ["territory", "zone_territoire", "Territoire", "Territory"] if c in df.columns), None)
    cluster_col = next((c for c in ["cluster", "secteur_cluster", "Cluster", "quartier"] if c in df.columns), None)
    zone_sa_col = next((c for c in ["zone_sa", "Zone_SA", "sa_incharge"] if c in df.columns), None)
    segment_col = next((c for c in ["segment_group", "Segment_group", "Segment"] if c in df.columns), None)

    if filters.zone not in (None, "Toutes", "") and zone_col:
        df = df[df[zone_col].astype(str).str.strip() == str(filters.zone).strip()]

    if filters.territory not in (None, "Toutes", "") and territory_col:
        df = df[df[territory_col].astype(str).str.strip() == str(filters.territory).strip()]

    if filters.cluster not in (None, "Tous", "") and cluster_col:
        df = df[df[cluster_col].astype(str).str.strip() == str(filters.cluster).strip()]

    if filters.zone_sa not in (None, "Toutes", "") and zone_sa_col:
        target_sa = str(filters.zone_sa).strip().upper()
        df = df[df[zone_sa_col].astype(str).str.strip().str.upper() == target_sa]

    if filters.segment_group not in (None, "Tous", "Toutes", "") and segment_col:
        df = df[df[segment_col].astype(str).str.strip() == str(filters.segment_group).strip()]

    return df

@st.cache_data(ttl=300, show_spinner=False)
def compute_coverage(
    oos_df: pd.DataFrame,
    ref_df: pd.DataFrame,
    filters: OosHvcFilters,
    group_level: str = "Cluster",
) -> pd.DataFrame:
    """Calcule la couverture OOS selon le niveau de regroupement (Cluster, Zone SA, Territoire)."""
    if group_level == "Zone SA":
        ref_col = next((c for c in ["zone_sa", "sa_incharge", "Zone_SA_Normalisee"] if c in ref_df.columns), None)
        oos_col = next((c for c in ["zone_sa", "Zone_SA"] if c in oos_df.columns), None)
        display_col = "Zone SA"
    elif group_level == "Territoire":
        ref_col = next((c for c in ["zone_territoire", "territory", "Territoire"] if c in ref_df.columns), None)
        oos_col = next((c for c in ["territory", "Territory"] if c in oos_df.columns), None)
        display_col = "Territoire"
    else:  # Cluster
        ref_col = next((c for c in ["secteur_cluster", "quartier", "cluster"] if c in ref_df.columns), None)
        oos_col = next((c for c in ["cluster", "Cluster"] if c in oos_df.columns), None)
        display_col = "Cluster"

    if ref_df is None or ref_df.empty or not ref_col:
        return pd.DataFrame()

    ref_filtered = _filter_ref(ref_df, filters)
    if ref_filtered.empty:
        return pd.DataFrame()

    ref_clean = ref_filtered.copy()
    ref_clean[ref_col] = ref_clean[ref_col].astype(str).str.strip()
    ref_counts = ref_clean.groupby(ref_col).size().reset_index(name="nb_total")
    ref_counts = ref_counts[~ref_counts[ref_col].isin(["None", "nan", "Inconnu", ""])]

    if oos_df is None or oos_df.empty:
        cov = ref_counts.copy()
        cov["nb_oos"] = 0
        cov["taux_oos_pct"] = 0.0
        return cov.rename(columns={
            ref_col: display_col,
            "nb_oos": "POS en rupture",
            "nb_total": "Total referentiel",
            "taux_oos_pct": "Taux OOS (%)",
        }).sort_values(display_col).reset_index(drop=True)

    oos_clean = oos_df.copy()

    # Enrichir zone_sa si manquant
    if group_level == "Zone SA" and (oos_col not in oos_clean.columns or oos_clean[oos_col].isna().all()):
        r_sa = next((c for c in ["zone_sa", "sa_incharge", "Zone_SA_Normalisee"] if c in ref_filtered.columns), None)
        r_m = next((c for c in ["agent_msisdn", "msisdn"] if c in ref_filtered.columns), None)
        if r_sa and r_m and "msisdn" in oos_clean.columns:
            m_map = ref_filtered.dropna(subset=[r_sa, r_m]).drop_duplicates(subset=[r_m]).set_index(r_m)[r_sa].to_dict()
            oos_clean["zone_sa"] = oos_clean["msisdn"].astype(str).str.strip().map(m_map)
            oos_col = "zone_sa"

    if oos_col not in oos_clean.columns:
        cov = ref_counts.copy()
        cov["nb_oos"] = 0
        cov["taux_oos_pct"] = 0.0
        return cov.rename(columns={
            ref_col: display_col,
            "nb_oos": "POS en rupture",
            "nb_total": "Total referentiel",
            "taux_oos_pct": "Taux OOS (%)",
        }).sort_values(display_col).reset_index(drop=True)

    oos_clean[oos_col] = oos_clean[oos_col].astype(str).str.strip()
    oos_clean["day_target"] = pd.to_numeric(oos_clean.get("day_target", 0), errors="coerce").fillna(0)
    oos_clean["float_amount"] = pd.to_numeric(oos_clean.get("float_amount", 0), errors="coerce").fillna(0)

    oos_grp = oos_clean.groupby(oos_col).agg(
        nb_oos=("msisdn", "nunique"),
        sum_float=("float_amount", "sum"),
        sum_day_target=("day_target", "sum"),
    ).reset_index()

    merged = pd.merge(ref_counts, oos_grp, left_on=ref_col, right_on=oos_col, how="left")
    merged["nb_oos"] = merged["nb_oos"].fillna(0).astype(int)
    merged["sum_float"] = merged["sum_float"].fillna(0.0)
    merged["sum_day_target"] = merged["sum_day_target"].fillna(0.0)

    merged["taux_oos_pct"] = np.where(
        merged["nb_total"] > 0,
        (merged["nb_oos"] / merged["nb_total"] * 100.0).round(1),
        0.0
    )

    res = merged[[ref_col, "nb_oos", "nb_total", "taux_oos_pct"]].rename(columns={
        ref_col: display_col,
        "nb_oos": "POS en rupture",
        "nb_total": "Total referentiel",
        "taux_oos_pct": "Taux OOS (%)",
    }).sort_values("Taux OOS (%)", ascending=False).reset_index(drop=True)

    return res


@st.cache_data(ttl=300, show_spinner=False)
def _compute_cluster_coverage(
    oos_df: pd.DataFrame,
    ref_df: pd.DataFrame,
    filters: OosHvcFilters,
) -> pd.DataFrame:
    return compute_coverage(oos_df, ref_df, filters, group_level="Cluster")


# ---------------------------------------------------------------------------
# HVC Variation
# ---------------------------------------------------------------------------

def _build_progression_from_listing_oos(filters: OosHvcFilters) -> pd.DataFrame:
    """
    Série horaire à partir de listing_oos via agrégation SQLite directe.
    Taux OOS = nb POS en rupture / total référentiel * 100.
    """
    try:
        df_prog = get_oos_progression_series(
            zone=filters.zone if filters.zone != "Toutes" else None,
            territory=filters.territory if filters.territory != "Toutes" else None,
            cluster=filters.cluster if filters.cluster != "Tous" else None,
            segment_group=filters.segment_group if filters.segment_group not in ("Tous", "Toutes", "") else None,
            date_start=filters.date_start,
            date_end=filters.date_end,
            hour_min=filters.hour_min,
            hour_max=filters.hour_max,
        )
    except Exception:
        return pd.DataFrame()

    if df_prog.empty:
        return pd.DataFrame()

    if filters.hour_min > 0 or filters.hour_max < 23:
        try:
            df_prog = df_prog[df_prog["h"].astype(int).between(filters.hour_min, filters.hour_max)].copy()
        except Exception:
            pass

    total_ref = get_pos_referentiel_count(
        zone=filters.zone if filters.zone not in ("Toutes", "") else None,
        territory=filters.territory if filters.territory not in ("Toutes", "") else None,
        cluster=filters.cluster if filters.cluster not in ("Tous", "") else None,
        zone_sa=filters.zone_sa if filters.zone_sa not in ("Toutes", "") else None,
        segment_group=filters.segment_group if filters.segment_group not in ("Tous", "Toutes", "") else None,
    ) or 1

    df_prog["day_hvc"] = 0.0
    df_prog["oos_pct"] = (df_prog["nb"] / total_ref * 100).round(1)
    df_prog["nb_sites"] = df_prog["nb"]
    df_prog["snapshot_timestamp"] = df_prog["d"] + " " + df_prog["h"].apply(lambda h: f"{int(h):02d}:00:00")
    df_prog["date"] = df_prog["d"]
    df_prog["hour"] = df_prog["h"]
    df_prog["label"] = df_prog["d"].str.slice(8, 10) + "/" + df_prog["d"].str.slice(5, 7) + " " + df_prog["h"].apply(lambda h: f"{int(h):02d}h")

    return df_prog[["snapshot_timestamp", "date", "hour", "day_hvc", "oos_pct", "nb_sites", "label"]].sort_values(["date", "hour"]).reset_index(drop=True)

@st.cache_data(ttl=300, show_spinner=False)
def _build_variation_context(filters: OosHvcFilters) -> HvcVariationContext:
    available = get_hvc_snapshot_timestamps()
    empty = HvcVariationContext(available_snapshots=available)

    # Serie complete pour le graphe de progression (tous snapshots disponibles)
    progression = _build_progression_series(filters)
    if progression.empty or progression["date"].nunique() < 1:
        progression = _build_progression_from_listing_oos(filters)

    # Comparaison T1 vs T2 pour top10/flop10 et KPIs de variation
    if not filters.snapshot_t1 or not filters.snapshot_t2:
        return HvcVariationContext(
            available_snapshots=available,
            progression=progression,
            is_empty=len(available) < 2,
            message="" if len(available) >= 2 else "Chargez au moins deux snapshots pour comparer.",
        )

    if filters.snapshot_t1 == filters.snapshot_t2:
        return HvcVariationContext(
            available_snapshots=available, progression=progression,
            is_empty=True, message="Les deux snapshots doivent etre differents.",
        )

    try:
        df_t1 = _load_hvc_snapshot(filters.snapshot_t1, filters)
        df_t2 = _load_hvc_snapshot(filters.snapshot_t2, filters)
    except Exception as exc:
        return HvcVariationContext(
            available_snapshots=available, progression=progression,
            is_empty=True, message=f"Erreur chargement snapshots : {exc}",
        )

    if df_t1.empty or df_t2.empty:
        return HvcVariationContext(
            available_snapshots=available, progression=progression,
            is_empty=True, message="Donnees insuffisantes pour un des snapshots.",
        )

    merged = df_t1.merge(
        df_t2[["site_key", "day_hvc", "oos_pct"]],
        on="site_key", how="inner", suffixes=("_t1", "_t2"),
    )
    if merged.empty:
        return HvcVariationContext(
            available_snapshots=available, progression=progression,
            is_empty=True, message="Aucun site commun entre les deux snapshots.",
        )

    # Normalise oos_pct en pourcentage
    for col in ["oos_pct_t1", "oos_pct_t2"]:
        merged[col] = merged[col].apply(lambda v: v * 100 if pd.notna(v) and v <= 1.0 else v).round(1)

    merged["delta_day_hvc"] = (merged["day_hvc_t2"] - merged["day_hvc_t1"]).round(2)
    merged["delta_oos_pct"] = (merged["oos_pct_t2"] - merged["oos_pct_t1"]).round(1)

    kpis_variation = {
        "day_hvc_t1": round(df_t1["day_hvc"].mean(), 2),
        "day_hvc_t2": round(df_t2["day_hvc"].mean(), 2),
        "delta_day_hvc_global": round(df_t2["day_hvc"].mean() - df_t1["day_hvc"].mean(), 2),
        "oos_t1_pct": round(df_t1["oos_pct"].apply(lambda v: v * 100 if v <= 1.0 else v).mean(), 1),
        "oos_t2_pct": round(df_t2["oos_pct"].apply(lambda v: v * 100 if v <= 1.0 else v).mean(), 1),
        "sites_ameliores": int((merged["delta_day_hvc"] > 0).sum()),
        "sites_deteriores": int((merged["delta_day_hvc"] < 0).sum()),
        "nb_sites": len(merged),
    }

    top10 = merged.nlargest(10, "delta_day_hvc")[
        ["site_key", "day_hvc_t1", "day_hvc_t2", "delta_day_hvc", "oos_pct_t1", "oos_pct_t2", "delta_oos_pct"]
    ].reset_index(drop=True)

    flop10 = merged.nsmallest(10, "delta_day_hvc")[
        ["site_key", "day_hvc_t1", "day_hvc_t2", "delta_day_hvc", "oos_pct_t1", "oos_pct_t2", "delta_oos_pct"]
    ].reset_index(drop=True)

    return HvcVariationContext(
        table=merged, top10=top10, flop10=flop10,
        progression=progression, kpis_variation=kpis_variation,
        available_snapshots=available,
    )


def _load_hvc_snapshot(snapshot_ts: str, filters: OosHvcFilters) -> pd.DataFrame:
    """Charge un snapshot HVC avec filtres geo."""
    df = get_hvc_variations(snapshot_timestamp=snapshot_ts)
    if df.empty:
        return df
    # Filtre heure sur snapshot_timestamp
    if filters.hour_min > 0 or filters.hour_max < 23:
        try:
            df["_hour"] = pd.to_datetime(df["snapshot_timestamp"], errors="coerce").dt.hour
            df = df[df["_hour"].between(filters.hour_min, filters.hour_max)].drop(columns=["_hour"])
        except Exception:
            pass
    return df


@st.cache_data(ttl=300, show_spinner=False)
def _build_progression_series(filters: OosHvcFilters) -> pd.DataFrame:
    available = get_hvc_snapshot_timestamps()
    rows = []
    for ts in available:
        df = _load_hvc_snapshot(ts, filters)
        if df.empty:
            continue
        dt = pd.to_datetime(ts, errors="coerce")
        row = {
            "snapshot_timestamp": ts,
            "date": dt.strftime("%Y-%m-%d") if pd.notna(dt) else "",
            "hour": dt.hour if pd.notna(dt) else 0,
            "day_hvc": round(df["day_hvc"].mean(), 2) if "day_hvc" in df.columns else 0.0,
            "oos_pct": round(
                df["oos_pct"].apply(lambda v: v * 100 if pd.notna(v) and v <= 1.0 else v).mean(), 1
            ) if "oos_pct" in df.columns else 0.0,
            "nb_sites": len(df),
        }
        rows.append(row)
    if not rows:
        return pd.DataFrame()
    result = pd.DataFrame(rows).sort_values("snapshot_timestamp").reset_index(drop=True)
    result["label"] = pd.to_datetime(result["snapshot_timestamp"], errors="coerce").dt.strftime("%d/%m %Hh%M")
    return result


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------

def _load_filter_options() -> dict:
    options = get_oos_filter_options()
    options["snapshots"] = get_hvc_snapshot_timestamps()
    return options


def _get_hvc_msisdns() -> set:
    try:
        from models.hvc_model import get_hvc_msisdns
        return set(get_hvc_msisdns())
    except Exception:
        return set()


# def _filter_ref(ref_df: pd.DataFrame, filters: OosHvcFilters) -> pd.DataFrame:
#     """Filtre le référentiel POS avec les bons noms de colonnes.

#     Le filtrage doit être strictement aligné sur les filtres actifs pour que
#     total_pos_referentiel (dénominateur du taux OOS global) soit cohérent
#     avec nb_pos_oos (numérateur extrait de listing_oos déjà filtré).
#     """
#     if ref_df is None or ref_df.empty:
#         return pd.DataFrame()

#     df = ref_df.copy()

#     # Mapping flexible des colonnes possibles
#     zone_col = next((c for c in ["zone", "zone_centre", "Zone", "Centre"] if c in df.columns), None)
#     territory_col = next((c for c in ["territory", "zone_territoire", "Territoire", "Territory"] if c in df.columns), None)
#     cluster_col = next((c for c in ["cluster", "secteur_cluster", "Cluster", "quartier"] if c in df.columns), None)
#     zone_sa_col = next((c for c in ["zone_sa", "Zone_SA", "sa_incharge"] if c in df.columns), None)
#     segment_col = next((c for c in ["segment_group", "Segment_group", "Segment"] if c in df.columns), None)

#     if filters.zone not in (None, "Toutes", "") and zone_col:
#         df = df[df[zone_col].astype(str).str.strip() == str(filters.zone).strip()]

#     if filters.territory not in (None, "Toutes", "") and territory_col:
#         df = df[df[territory_col].astype(str).str.strip() == str(filters.territory).strip()]

#     if filters.cluster not in (None, "Tous", "") and cluster_col:
#         df = df[df[cluster_col].astype(str).str.strip() == str(filters.cluster).strip()]

#     if filters.zone_sa not in (None, "Toutes", "") and zone_sa_col:
#         df = df[df[zone_sa_col].astype(str).str.strip() == str(filters.zone_sa).strip()]

#     # ⚠️ Filtre segment : OBLIGATOIRE pour aligner le dénominateur sur le numérateur
#     if filters.segment_group not in (None, "Tous", "Toutes", "") and segment_col:
#         df = df[df[segment_col].astype(str).str.strip() == str(filters.segment_group).strip()]

#     return df


@st.cache_data(ttl=120, show_spinner=False)  # 2 minutes
def build_hvc_frequently_oos(filters: OosHvcFilters, min_snapshots: int = 2) -> pd.DataFrame:
    try:
        return get_hvc_frequently_oos_data(
            zone=filters.zone if filters.zone != "Toutes" else None,
            territory=filters.territory if filters.territory != "Toutes" else None,
            cluster=filters.cluster if filters.cluster != "Tous" else None,
            min_snapshots=min_snapshots,
        )
    except Exception:
        return pd.DataFrame()

def build_hvc_variation_only(
    filters: OosHvcFilters,
    snapshot_t1: str,
    snapshot_t2: str,
) -> HvcVariationContext:
    """Reconstruit uniquement le contexte de variation avec T1/T2 choisis."""
    new_filters = OosHvcFilters(
        zone=filters.zone,
        territory=filters.territory,
        cluster=filters.cluster,
        zone_sa=filters.zone_sa,
        hour_min=filters.hour_min,
        hour_max=filters.hour_max,
        snapshot_t1=snapshot_t1,
        snapshot_t2=snapshot_t2,
    )
    return _build_variation_context(new_filters)

def enrich_oos_listing_with_deduced_commercials(
    df_listing: pd.DataFrame, 
    conn: Optional[sqlite3.Connection] = None
) -> pd.DataFrame:
    if df_listing.empty:
        return df_listing

    df_out = df_listing.copy()

    # Colonne MSISDN du POS dans la table de départ
    msisdn_col = next((c for c in ["Numero du POS", "agent_msisdn", "msisdn", "MSISDN"] if c in df_out.columns), None)
    if not msisdn_col:
        df_out["MSISDN Intervenant"] = None
        df_out["Commercial (via transactions)"] = None
        df_out["Type Intervenant"] = None
        df_out["Zone_SA (déduit)"] = None
        return df_out

    # Colonne pour le commercial actuel
    ccial_col = next((c for c in ["ccial_name", "commercial", "nom_ccial", "ccial_in_charge", "Ccial en charge"] if c in df_out.columns), None)

    if not ccial_col:
        df_out["MSISDN Intervenant"] = None
        df_out["Commercial (via transactions)"] = None
        df_out["Type Intervenant"] = None
        df_out["Zone_SA (déduit)"] = None
        return df_out

    # Repérage des POS non attribués
    is_unassigned_mask = (
        df_out[ccial_col].isna() | 
        df_out[ccial_col].astype(str).str.strip().str.upper().isin(["NON ATTRIBUÉ", "NON ATTRIBUE", "UNASSIGNED", "", "NONE", "NAN"])
    )

    unassigned_msisdns = [
        str(m).strip() for m in df_out.loc[is_unassigned_mask, msisdn_col].dropna().unique().tolist()
        if str(m).strip()
    ]

    if unassigned_msisdns:
        df_deduced = find_frequent_commercial_for_unassigned_pos(unassigned_msisdns, conn=conn)
        
        if not df_deduced.empty:
            df_out["_merge_key"] = df_out[msisdn_col].astype(str).str.strip()
            df_deduced["agent_msisdn"] = df_deduced["agent_msisdn"].astype(str).str.strip()

            # Merge
            df_out = df_out.merge(
                df_deduced[["agent_msisdn", "ccial_deduit_msisdn", "commercial_deduit", "type_acteur", "zone_sa_deduite"]],
                left_on="_merge_key",
                right_on="agent_msisdn",
                how="left"
            )

            # Affectation uniquement pour les POS 'Non attribué'
            df_out["MSISDN Intervenant"] = df_out["ccial_deduit_msisdn"].where(is_unassigned_mask, None)
            df_out["Commercial (via transactions)"] = df_out["commercial_deduit"].where(is_unassigned_mask, None)
            df_out["Type Intervenant"] = df_out["type_acteur"].where(is_unassigned_mask, None)
            df_out["Zone_SA (déduit)"] = df_out["zone_sa_deduite"].where(is_unassigned_mask, None)

            # Nettoyage des colonnes temporaires
            df_out.drop(
                columns=["_merge_key", "agent_msisdn", "ccial_deduit_msisdn", "commercial_deduit", "type_acteur", "zone_sa_deduite"], 
                inplace=True, 
                errors="ignore"
            )
        else:
            df_out["MSISDN Intervenant"] = None
            df_out["Commercial (via transactions)"] = None
            df_out["Type Intervenant"] = None
            df_out["Zone_SA (déduit)"] = None
    else:
        df_out["MSISDN Intervenant"] = None
        df_out["Commercial (via transactions)"] = None
        df_out["Type Intervenant"] = None
        df_out["Zone_SA (déduit)"] = None

    return df_out


def read_tx_files(files) -> pd.DataFrame:
    """Lit les fichiers uploadés en mémoire uniquement (pas de stockage)."""
    frames = []
    for f in files:
        try:
            if f.name.lower().endswith(".csv"):
                df = pd.read_csv(f)
            else:
                df = pd.read_excel(f)
            df["source_file"] = f.name
            frames.append(df)
        except Exception as e:
            raise ValueError(f"Erreur lecture {f.name}: {e}")
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out.columns = [str(c).strip() for c in out.columns]
    return out


def extract_hvc_low_balance_from_tx(
    tx_df: pd.DataFrame,
    ref_df: pd.DataFrame,
    return_diagnostics: bool = False,
) -> pd.DataFrame | tuple[pd.DataFrame, dict]:
    """
    1. Détecte émetteur (From) et bénéficiaire (To) dans les transactions (clean_phone)
    2. Garde uniquement les POS du segment HVC
    3. Détermine l'état final de chaque POS HVC en lisant la Balance du dernier événement :
       - Si la dernière transaction est un FROM (vente/émission) :
         Balance = solde émetteur après opération (colonne Balance de la ligne).
       - Si la dernière transaction est un TO (réception/rechargement float) :
         Balance = colonne Balance de CETTE même ligne, qui reflète déjà le solde
         actualisé du POS après réception. Pas de reconstruction via montants.
    4. Règle de décision OOS :
       Un POS est en rupture si son solde final <= 0 OU (oos_target > 0 et solde final < oos_target).
       Si sa dernière apparition est un TO et que son solde reconstitué >= oos_target, il n'est PAS en OOS.
    5. Fournit un diagnostic détaillé si return_diagnostics=True
    """
    diag = {
        "total_tx": 0,
        "unique_from": 0,
        "unique_to": 0,
        "hvc_tx": 0,
        "unique_hvc": 0,
        "hvc_with_target": 0,
        "oos_count": 0,
        "min_balance": None,
        "max_balance": None,
        "sample_matched": [],
    }

    if tx_df is None or tx_df.empty or ref_df is None or ref_df.empty:
        return (pd.DataFrame(), diag) if return_diagnostics else pd.DataFrame()

    df = tx_df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    # Colonnes transactions : 'From' (émetteur)
    from_col = next(
        (c for c in df.columns if str(c).lower() in ["from", "from_msisdn", "agent_msisdn", "num", "msisdn", "sender", "source"]),
        None,
    )
    if not from_col:
        raise ValueError("Colonne 'From' (ou numéro émetteur) absente des transactions")

    df["From_clean"] = df[from_col].apply(clean_phone)

    # Colonne 'To' (bénéficiaire / réception de float)
    to_col = next(
        (c for c in df.columns if str(c).lower() in ["to", "to_msisdn", "receiver", "recipient", "beneficiary", "destinataire", "pos"]),
        None,
    )
    if to_col:
        df["To_clean"] = df[to_col].apply(clean_phone)
    else:
        df["To_clean"] = None

    # Colonne 'Date'
    date_col = next(
        (c for c in df.columns if str(c).lower() in ["date", "tx_date", "timestamp", "datetime", "created_at", "time"]),
        None,
    )
    if date_col:
        df["Date"] = pd.to_datetime(df[date_col], errors="coerce")
    else:
        df["Date"] = pd.Timestamp.now()

    # Colonne 'Balance' (solde émetteur)
    balance_col = next(
        (c for c in df.columns if str(c).lower() in ["balance", "solde", "float_amount", "reste", "balance_after"]),
        None,
    )
    if balance_col is None:
        raise ValueError("Colonne 'Balance' (ou Solde) absente des transactions")
    df["Balance"] = pd.to_numeric(df[balance_col], errors="coerce")

    # Colonne 'Amount' (montant de la transaction)
    amount_col = next(
        (c for c in df.columns if str(c).lower() in ["amount", "montant", "value", "valeur"]),
        None,
    )
    if amount_col:
        df["Amount"] = pd.to_numeric(df[amount_col], errors="coerce").fillna(0.0).abs()
    else:
        df["Amount"] = 0.0

    diag["total_tx"] = len(df)
    diag["unique_from"] = int(df["From_clean"].dropna().nunique())
    diag["unique_to"] = int(df["To_clean"].dropna().nunique()) if df["To_clean"].notna().any() else 0

    # Référentiel POS
    ref = ref_df.copy()
    ref.columns = [str(c).strip() for c in ref.columns]

    msisdn_col = next(
        (c for c in ref.columns if str(c).lower() in ["agent_msisdn", "msisdn", "num", "phone", "telephone"]),
        None,
    )
    if not msisdn_col:
        raise ValueError("Colonne MSISDN absente du référentiel POS")
    ref["msisdn_clean"] = ref[msisdn_col].apply(clean_phone)

    # oos_target & day_target
    oos_target_col = next(
        (c for c in ref.columns if str(c).lower() in ["oos_target", "oos target", "oos_pct"]),
        None,
    )
    ref["oos_target"] = pd.to_numeric(ref[oos_target_col], errors="coerce").fillna(0.0) if oos_target_col else 0.0

    day_target_col = next(
        (c for c in ref.columns if str(c).lower() in ["day_target", "day target"]),
        None,
    )
    ref["day_target"] = pd.to_numeric(ref[day_target_col], errors="coerce").fillna(0.0) if day_target_col else 0.0

    # Auto-fallback cibles si toutes les cibles sont nulles dans ref
    if ref["oos_target"].max() == 0:
        try:
            from services.offline_data import get_offline_bundle

            offline_bundle = get_offline_bundle()
            if offline_bundle is not None:
                pt_df = offline_bundle.tables.get("pos_targets", pd.DataFrame())
            else:
                from utils.turso_storage import load_setting

                pt_df = load_setting("pos_targets")
            if pt_df is not None and not pt_df.empty:
                pt_m = next((c for c in pt_df.columns if str(c).lower() in ["msisdn", "agent_msisdn", "num"]), None)
                pt_o = next((c for c in pt_df.columns if "oos" in str(c).lower()), None)
                pt_d = next((c for c in pt_df.columns if "day" in str(c).lower()), None)
                if pt_m and (pt_o or pt_d):
                    pt_map = pd.DataFrame()
                    pt_map["msisdn_clean"] = pt_df[pt_m].apply(clean_phone)
                    if pt_o:
                        pt_map["_oos_fb"] = pd.to_numeric(pt_df[pt_o], errors="coerce")
                    if pt_d:
                        pt_map["_day_fb"] = pd.to_numeric(pt_df[pt_d], errors="coerce")
                    pt_map = pt_map.drop_duplicates("msisdn_clean")
                    ref = ref.merge(pt_map, on="msisdn_clean", how="left")
                    if "_oos_fb" in ref.columns:
                        ref["oos_target"] = ref["_oos_fb"].fillna(ref["oos_target"])
                    if "_day_fb" in ref.columns:
                        ref["day_target"] = ref["_day_fb"].fillna(ref["day_target"])
        except Exception:
            pass

    # Dédoublonnage strict par MSISDN AVANT le filtre HVC :
    # si un POS figure dans plusieurs fichiers maîtres (ex: migré en LVC dans Centre III),
    # sa dernière fiche écrase l'ancienne afin qu'un LVC ne soit jamais retenu comme HVC.
    ref = ref[ref["msisdn_clean"].notna()].drop_duplicates(subset=["msisdn_clean"], keep="last").copy()

    # Segment HVC
    seg_col = next((c for c in ref.columns if str(c).lower() in ["segment_group", "segment group", "segment"]), None)
    if seg_col:
        ref["_is_hvc"] = ref[seg_col].astype(str).str.upper().str.contains("HVC", na=False)
    else:
        ref["_is_hvc"] = True

    ref_hvc = ref[ref["_is_hvc"]].copy()

    # Colonnes utiles du référentiel
    keep_ref = ["msisdn_clean", "oos_target", "day_target"]
    for c in ["full_name", "profile", "zone", "territory", "cluster", "quartier", "site_key",
              "segment_group", "Zone", "Territory", "Cluster"]:
        if c in ref_hvc.columns and c not in keep_ref:
            keep_ref.append(c)
    ref_hvc = ref_hvc[keep_ref].drop_duplicates("msisdn_clean")

    hvc_msisdns = set(ref_hvc["msisdn_clean"].dropna().unique())
    if not hvc_msisdns:
        return (pd.DataFrame(), diag) if return_diagnostics else pd.DataFrame()

    # Construction des événements chronologiques pour chaque POS HVC (From et To)
    events_list = []

    # Événements FROM (émission/vente : solde exact)
    mask_from = df["From_clean"].isin(hvc_msisdns) & df["Date"].notna()
    if mask_from.any():
        df_from = df.loc[mask_from, ["From_clean", "Date", "Balance", "Amount"]].copy()
        df_from = df_from.rename(columns={"From_clean": "msisdn"})
        df_from["role"] = "FROM"
        events_list.append(df_from)

    # Événements TO (réception/rechargement : float entrant)
    if df["To_clean"].notna().any():
        mask_to = df["To_clean"].isin(hvc_msisdns) & df["Date"].notna()
        if mask_to.any():
            df_to = df.loc[mask_to, ["To_clean", "Date", "Balance", "Amount"]].copy()
            df_to = df_to.rename(columns={"To_clean": "msisdn"})
            df_to["role"] = "TO"
            events_list.append(df_to)

    if not events_list:
        return (pd.DataFrame(), diag) if return_diagnostics else pd.DataFrame()

    all_events = pd.concat(events_list, ignore_index=True)
    all_events = all_events.sort_values(["msisdn", "Date"])

    diag["hvc_tx"] = len(all_events)

    # Détermination de l'état final de chaque POS HVC
    pos_states = []
    for msisdn, group in all_events.groupby("msisdn", sort=False):
        last_row = group.iloc[-1]
        last_time = last_row["Date"]
        last_role = last_row["role"]

        if last_role == "FROM":
            # Le POS a terminé par une émission : sa balance exacte est enregistrée
            final_balance = last_row["Balance"] if pd.notna(last_row["Balance"]) else 0.0
        else:
            # Le POS a terminé par une réception (TO) :
            # La colonne Balance de cette même ligne contient déjà le solde
            # actualisé du POS après réception — on la lit directement.
            final_balance = last_row["Balance"] if pd.notna(last_row["Balance"]) else 0.0

        pos_states.append({
            "msisdn": msisdn,
            "last_trx_time": last_time,
            "last_role": last_role,
            "final_balance": final_balance,
        })

    df_states = pd.DataFrame(pos_states)
    diag["unique_hvc"] = len(df_states)

    # Jointure avec le référentiel HVC
    merged = df_states.merge(ref_hvc, left_on="msisdn", right_on="msisdn_clean", how="inner")
    diag["hvc_with_target"] = int((merged["oos_target"] > 0).sum())
    diag["min_balance"] = float(merged["final_balance"].min()) if not merged["final_balance"].dropna().empty else None
    diag["max_balance"] = float(merged["final_balance"].max()) if not merged["final_balance"].dropna().empty else None

    # Échantillon pour diagnostic
    sample_cols = [c for c in ["msisdn", "full_name", "final_balance", "oos_target", "day_target", "last_trx_time", "last_role"] if c in merged.columns]
    diag["sample_matched"] = merged[sample_cols].head(8).to_dict(orient="records")

    # Règle de décision OOS :
    # 1. Soit solde final <= 0 (rupture totale)
    # 2. Soit oos_target > 0 et solde final < oos_target (sous seuil)
    is_oos_mask = (merged["final_balance"].fillna(0) <= 0) | (
        (merged["oos_target"] > 0) & (merged["final_balance"] < merged["oos_target"])
    )
    oos_pos = merged[is_oos_mask].copy()

    diag["oos_count"] = len(oos_pos)

    if oos_pos.empty:
        return (pd.DataFrame(), diag) if return_diagnostics else pd.DataFrame()

    # Format de sortie type listing_oos
    result = pd.DataFrame({
        "msisdn": oos_pos["msisdn"],
        "full_name": oos_pos.get("full_name", oos_pos.get("profile", "N/A")),
        "float_amount": oos_pos["final_balance"].fillna(0).round(0).astype(int),
        "day_target": oos_pos["day_target"].fillna(0).round(0).astype(int),
        "oos_pct": oos_pos["oos_target"].fillna(0).round(0).astype(int),
        "last_trx_time": oos_pos["last_trx_time"],
        "zone": oos_pos.get("zone", oos_pos.get("Zone", "N/A")),
        "territory": oos_pos.get("territory", oos_pos.get("Territory", "N/A")),
        "cluster": oos_pos.get("cluster", oos_pos.get("Cluster", oos_pos.get("quartier", "N/A"))),
        "site_key": oos_pos["site_key"].values if "site_key" in oos_pos.columns else None,
        "segment_group": oos_pos.get("segment_group", "1-HVC"),
        "source": "transactions_upload",
    })

    final_df = result.reset_index(drop=True)
    return (final_df, diag) if return_diagnostics else final_df


def inject_into_listing_oos(pos_df: pd.DataFrame, snapshot_ts: Optional[datetime] = None) -> int:
    """
    Ajoute les POS dans listing_oos avec le snapshot de l'heure d'upload.
    Les fichiers transactions ne sont PAS stockés.
    """
    if pos_df.empty:
        return 0

    snapshot_ts = snapshot_ts or datetime.now()
    snapshot_date = snapshot_ts.strftime("%Y-%m-%d %H:%M:%S")
    snapshot_hour = snapshot_ts.strftime("%Y-%m-%d %H:%M:%S")

    rows = pos_df.copy()
    rows["snapshot_date"] = snapshot_ts.strftime("%Y-%m-%d %H:%M:%S")
    rows["snapshot_timestamp"] = snapshot_hour
    rows["is_oos"] = 1

    # Adapter à ta fonction d'insert réelle
    # Exemple :
    return insert_oos_rows(rows)


# ---------------------------------------------------------------------------
# Business Logic Revision — Classement Commerciaux & Métriques Avancées OOS
# ---------------------------------------------------------------------------

import numpy as np


@st.cache_data(ttl=120, show_spinner=False)  # 2 minutes — requête + enrichissement Polars
def get_oos_full_dataset(filters: OosHvcFilters) -> pd.DataFrame:
    """Charge l'ensemble des captures OOS selon les filtres (y compris la plage de dates)
    avec enrichissement complet du commercial et du nom POS via Polars."""
    try:
        df = get_oos_listing(
            snapshot_date=filters.snapshot_date if filters.snapshot_date else None,
            date_start=filters.date_start,
            date_end=filters.date_end,
            zone=filters.zone if filters.zone != "Toutes" else None,
            zone_sa=filters.zone_sa if filters.zone_sa != "Toutes" else None,
            territory=filters.territory if filters.territory != "Toutes" else None,
            cluster=filters.cluster if filters.cluster != "Tous" else None,
            segment_group=filters.segment_group if filters.segment_group != "Tous" else None,
            hour_min=filters.hour_min,
            hour_max=filters.hour_max,
        )
    except Exception:
        return pd.DataFrame()

    if df.empty or "msisdn" not in df.columns:
        return pd.DataFrame()

    df = _filter_by_hour_range(df, filters)
    if df.empty:
        return df

    lf = pl.from_pandas(df).lazy()
    lf = lf.with_columns(pl.col("msisdn").cast(pl.Utf8).str.strip_chars())
    lf = lf.filter(~pl.col("msisdn").str.to_uppercase().is_in(["TOTAL", "NONE", "NAN", ""]))

    # Enrichissement Nom POS et Zone SA depuis referentiel_pos
    ref_df = get_all_pos()
    name_col = None
    zone_sa_col = None
    if ref_df is not None and not ref_df.empty:
        msisdn_ref = next((c for c in ["msisdn", "agent_msisdn"] if c in ref_df.columns), None)
        name_col = next((c for c in ["full_name", "profile", "nom_pos", "Full name"] if c in ref_df.columns), None)
        zone_sa_col = next((c for c in ["zone_sa", "Zone_SA", "sa_incharge"] if c in ref_df.columns), None)
        if msisdn_ref:
            ref_lf = pl.from_pandas(ref_df).lazy()
            ref_select = [pl.col(msisdn_ref).cast(pl.Utf8).str.strip_chars().alias("msisdn")]
            if name_col:
                ref_select.append(pl.col(name_col).cast(pl.Utf8).alias("full_name_ref"))
            if zone_sa_col:
                ref_select.append(pl.col(zone_sa_col).cast(pl.Utf8).alias("zone_sa_ref"))
            
            ref_clean = ref_lf.select(ref_select).unique(subset=["msisdn"], keep="last")
            lf = lf.join(ref_clean, on="msisdn", how="left")
            
            if "full_name" not in df.columns and name_col:
                lf = lf.with_columns(pl.col("full_name_ref").alias("full_name"))
            elif "full_name" in df.columns and name_col:
                lf = lf.with_columns(pl.coalesce(["full_name", "full_name_ref"]).alias("full_name"))
            
            if "zone_sa" in df.columns and zone_sa_col:
                lf = lf.with_columns(pl.coalesce(["zone_sa", "zone_sa_ref"]).alias("zone_sa"))
            elif "zone_sa" not in df.columns and zone_sa_col:
                lf = lf.with_columns(pl.col("zone_sa_ref").alias("zone_sa"))

    # Fallback full_name
    if "full_name" in df.columns or (ref_df is not None and not ref_df.empty and name_col):
        lf = lf.with_columns(
            pl.coalesce([pl.col("full_name"), pl.concat_str([pl.lit("POS_"), pl.col("msisdn")])]).alias("full_name")
        )
    else:
        lf = lf.with_columns(pl.concat_str([pl.lit("POS_"), pl.col("msisdn")]).alias("full_name"))

    # Enrichissement Commercial
    try:
        mapping = get_hvc_commercial_mapping()
        if not mapping.empty and "hvc_msisdn" in mapping.columns and "commercial" in mapping.columns:
            map_lf = pl.from_pandas(mapping).lazy().select([
                pl.col("hvc_msisdn").cast(pl.Utf8).str.strip_chars().alias("msisdn"),
                pl.col("commercial").cast(pl.Utf8)
            ]).unique(subset=["msisdn"], keep="last")
            lf = lf.join(map_lf, on="msisdn", how="left").with_columns(
                pl.col("commercial").fill_null("Non attribué")
            )
        else:
            lf = lf.with_columns(pl.lit("Non attribué").alias("commercial"))
    except Exception:
        lf = lf.with_columns(pl.lit("Non attribué").alias("commercial"))

    # _day et _ts
    if "snapshot_date" in df.columns:
        lf = lf.with_columns([
            pl.col("snapshot_date").str.slice(0, 10).alias("_day"),
            pl.col("snapshot_date").str.to_datetime("%Y-%m-%d %H:%M:%S", strict=False).alias("_ts")
        ])

    collected = lf.collect()
    return collected.to_pandas()


def _format_hours_to_time_str(hours_float: float) -> str:
    """Convertit un nombre d'heures float (ex: 2.5) en format heure lisible (ex: '02h 30m')."""
    if pd.isna(hours_float) or hours_float <= 0:
        return "00h 00m"
    tot_minutes = int(round(float(hours_float) * 60))
    h = tot_minutes // 60
    m = tot_minutes % 60
    return f"{h:02d}h {m:02d}m"


def normalize_territory_name(terr: Any) -> str:
    """Harmonise les libellés de territoires (ex: BASTOS / Yaoundé Bastos -> YAOUNDE BASTOS)."""
    if terr is None or pd.isna(terr):
        return "N/A"
    s = str(terr).strip().upper()
    s = re.sub(r"\s+", " ", s)
    if s in ("NONE", "NAN", "N/A", "INCONNU", ""):
        return "N/A"

    for c_from, c_to in [("É", "E"), ("È", "E"), ("Ê", "E"), ("Ë", "E")]:
        s = s.replace(c_from, c_to)

    aliases = {
        "BASTOS": "YAOUNDE BASTOS",
        "YAOUNDE BASTOS": "YAOUNDE BASTOS",
        "ETOUDI": "YAOUNDE ETOUDI",
        "YAOUNDE ETOUDI": "YAOUNDE ETOUDI",
        "NGOUSSO": "YAOUNDE NGOUSSO",
        "YAOUNDE NGOUSSO": "YAOUNDE NGOUSSO",
        "MIMBOMAN": "YAOUNDE MIMBOMAN",
        "YAOUNDE MIMBOMAN": "YAOUNDE MIMBOMAN",
        "NKOABANG": "YAOUNDE NKOABANG",
        "YAOUNDE NKOABANG": "YAOUNDE NKOABANG",
    }
    if s in aliases:
        return aliases[s]

    for short_t, full_t in [
        ("BASTOS", "YAOUNDE BASTOS"),
        ("ETOUDI", "YAOUNDE ETOUDI"),
        ("NGOUSSO", "YAOUNDE NGOUSSO"),
        ("MIMBOMAN", "YAOUNDE MIMBOMAN"),
        ("NKOABANG", "YAOUNDE NKOABANG"),
    ]:
        if short_t in s and "YAOUNDE" not in s:
            return full_t

    return s


def normalize_sa_name(sa: Any) -> str:
    """Harmonise les libellés de Zone SA (espaces multiples, trim)."""
    if sa is None or pd.isna(sa):
        return "N/A"
    s = str(sa).strip().upper()
    s = re.sub(r"\s+", " ", s)
    if s in ("NONE", "NAN", "N/A", "INCONNU", ""):
        return "N/A"
    return s


def get_commercial_zone_mapping() -> dict[str, tuple[str, str]]:
    """Retourne un mapping normalisé nom_commercial -> (zone_territoire, zone_sa)."""
    mapping: dict[str, tuple[str, str]] = {}
    try:
        from models.db import get_connection
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT nom_ccial, zone_territoire, zone_sa FROM referentiel_commerciaux WHERE nom_ccial IS NOT NULL")
            for nom, terr, sa in cur.fetchall():
                key = re.sub(r"[^A-Z0-9]", "", str(nom).upper())
                if key:
                    mapping[key] = (normalize_territory_name(terr), normalize_sa_name(sa))
    except Exception:
        pass

    if not mapping:
        try:
            from utils.turso_storage import load_setting
            df_comm = load_setting("commerciaux")
            if df_comm is not None and not df_comm.empty:
                for _, r in df_comm.iterrows():
                    nom = r.get("Nom_Ccial")
                    if pd.notna(nom):
                        key = re.sub(r"[^A-Z0-9]", "", str(nom).upper())
                        terr = normalize_territory_name(r.get("Zone_Territoire", "N/A"))
                        sa = normalize_sa_name(r.get("Zone_SA", "N/A"))
                        if key:
                            mapping[key] = (terr, sa)
        except Exception:
            pass
    return mapping


def export_ranking_to_excel_by_zone(df_ranking: pd.DataFrame) -> bytes:
    """Génère un classeur Excel richement stylé pour le classement des commerciaux :
    - Onglet 1 : Classement Global (avec indicateurs de performance)
    - Onglets Territoires : Classement spécifique par Territoire (Rang propre 🥇 1, 🥈 2...)
    - Onglets Zone SA : Classement spécifique par Zone SA (Rang propre 🥇 1, 🥈 2...)
    - Indicateurs visuels, couleurs conditionnelles et bordures professionnelles (OpenPyXL).
    """
    import openpyxl
    from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    buf = io.BytesIO()
    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # Retirer la feuille vide par défaut

    # Styles réutilisables
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")

    score_green_fill = PatternFill(start_color="D4EDDA", end_color="D4EDDA", fill_type="solid")
    score_green_font = Font(name="Calibri", size=10, bold=True, color="155724")

    score_yellow_fill = PatternFill(start_color="FFF3CD", end_color="FFF3CD", fill_type="solid")
    score_yellow_font = Font(name="Calibri", size=10, bold=True, color="856404")

    score_red_fill = PatternFill(start_color="F8D7DA", end_color="F8D7DA", fill_type="solid")
    score_red_font = Font(name="Calibri", size=10, bold=True, color="721C24")

    rupture_fill = PatternFill(start_color="F8D7DA", end_color="F8D7DA", fill_type="solid")
    rupture_font = Font(name="Calibri", size=10, bold=True, color="721C24")

    sains_fill = PatternFill(start_color="D4EDDA", end_color="D4EDDA", fill_type="solid")
    sains_font = Font(name="Calibri", size=10, bold=True, color="155724")

    border_thin = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    def _style_sheet(ws):
        ws.row_dimensions[1].height = 26
        for col_num in range(1, ws.max_column + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        score_col = None
        rupture_col = None
        sains_col = None
        res_col = None
        redondants_col = None
        rank_cols = set()

        headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        for idx, h in enumerate(headers, start=1):
            if h == "Score Final (/100)": score_col = idx
            elif h == "POS Rupture Actuelle": rupture_col = idx
            elif h == "POS Sains (Période)": sains_col = idx
            elif h == "Taux Résolution (%)": res_col = idx
            elif h == "POS Redondants": redondants_col = idx
            elif h in ("Rang Territoire", "Rang Zone SA"): rank_cols.add(idx)

        for r in range(2, ws.max_row + 1):
            ws.row_dimensions[r].height = 20
            for c in range(1, ws.max_column + 1):
                cell = ws.cell(row=r, column=c)
                cell.border = border_thin
                cell.font = Font(name="Calibri", size=10)
                cell.alignment = Alignment(vertical="center", horizontal="left" if c in (2, 11) else "center")

                if c in rank_cols and cell.value:
                    rank_text = str(cell.value)
                    if "🥇" in rank_text:
                        cell.fill = PatternFill(start_color="FFF3CD", end_color="FFF3CD", fill_type="solid")
                        cell.font = Font(name="Calibri", size=10, bold=True, color="856404")
                    elif "🥈" in rank_text:
                        cell.fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
                        cell.font = Font(name="Calibri", size=10, bold=True, color="334155")
                    elif "🥉" in rank_text:
                        cell.fill = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
                        cell.font = Font(name="Calibri", size=10, bold=True, color="9A3412")

                # Indicateur Score Final (/100)
                if c == score_col and cell.value is not None:
                    try:
                        val = float(cell.value)
                        if val >= 80:
                            cell.fill = score_green_fill
                            cell.font = score_green_font
                        elif val >= 50:
                            cell.fill = score_yellow_fill
                            cell.font = score_yellow_font
                        else:
                            cell.fill = score_red_fill
                            cell.font = score_red_font
                    except Exception:
                        pass

                # Indicateur POS Rupture Actuelle
                if c == rupture_col and cell.value is not None:
                    try:
                        val = int(cell.value)
                        if val > 0:
                            cell.fill = rupture_fill
                            cell.font = rupture_font
                        else:
                            cell.fill = sains_fill
                            cell.font = sains_font
                    except Exception:
                        pass

                # Indicateur POS Sains (Période)
                if c == sains_col and cell.value is not None:
                    try:
                        val = int(cell.value)
                        if val > 0:
                            cell.fill = sains_fill
                            cell.font = sains_font
                    except Exception:
                        pass

                # Indicateur Taux Résolution (%)
                if c == res_col and cell.value is not None:
                    try:
                        val = float(cell.value)
                        if val >= 70:
                            cell.fill = score_green_fill
                            cell.font = score_green_font
                        elif val < 40:
                            cell.fill = score_red_fill
                            cell.font = score_red_font
                    except Exception:
                        pass

                if c == redondants_col and cell.value is not None:
                    try:
                        val = int(cell.value)
                        if val >= 2:
                            cell.fill = score_red_fill
                            cell.font = score_red_font
                        elif val == 1:
                            cell.fill = score_yellow_fill
                            cell.font = score_yellow_font
                    except Exception:
                        pass

        for col_num in range(1, ws.max_column + 1):
            col_letter = get_column_letter(col_num)
            max_len = max(len(str(ws.cell(row=r, column=col_num).value or "")) for r in range(1, ws.max_row + 1))
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 11), 45)

    # 1. Vue complète avec rangs indépendants par territoire et par SA
    global_ranking = df_ranking.drop(columns=["Rang"], errors="ignore").sort_values(
        ["Territoire Commercial", "Score Final (/100)", "Total POS Accumulés"],
        ascending=[True, False, False],
        kind="stable",
    )
    ws_global = wb.create_sheet(title="Tous - rangs locaux")
    ws_global.append(list(global_ranking.columns))
    for r in global_ranking.itertuples(index=False):
        ws_global.append(list(r))
    _style_sheet(ws_global)

    # 2. Onglets par Territoire Commercial (Rang propre recalculé)
    if "Territoire Commercial" in df_ranking.columns:
        for terr, sub in df_ranking.groupby("Territoire Commercial"):
            norm_terr = normalize_territory_name(terr)
            if norm_terr in ("N/A", "INCONNU", ""):
                continue
            sub_sorted = sub.sort_values(["Score Final (/100)", "Total POS Accumulés"], ascending=[False, False]).reset_index(drop=True)
            sub_copy = sub_sorted.drop(columns=["Rang"], errors="ignore")

            clean_name = re.sub(r'[\/\\?*:[\]]', '_', f"T - {norm_terr}").strip()[:30]
            ws_t = wb.create_sheet(title=clean_name)
            ws_t.append(list(sub_copy.columns))
            for r in sub_copy.itertuples(index=False):
                ws_t.append(list(r))
            _style_sheet(ws_t)

    # 3. Onglets par Zone SA Commercial (Rang propre recalculé)
    if "Zone SA Commercial" in df_ranking.columns:
        for sa, sub in df_ranking.groupby("Zone SA Commercial"):
            norm_sa = normalize_sa_name(sa)
            if norm_sa in ("N/A", "INCONNU", ""):
                continue
            sub_sorted = sub.sort_values(["Score Final (/100)", "Total POS Accumulés"], ascending=[False, False]).reset_index(drop=True)
            sub_copy = sub_sorted.drop(columns=["Rang"], errors="ignore")

            clean_name = re.sub(r'[\/\\?*:[\]]', '_', f"SA - {norm_sa}").strip()[:30]
            if clean_name in wb.sheetnames:
                clean_name = f"{clean_name[:26]}_{len(wb.sheetnames)}"
            ws_sa = wb.create_sheet(title=clean_name)
            ws_sa.append(list(sub_copy.columns))
            for r in sub_copy.itertuples(index=False):
                ws_sa.append(list(r))
            _style_sheet(ws_sa)

    wb.save(buf)
    return buf.getvalue()


@st.cache_data(ttl=120, show_spinner=False)
def compute_commercial_ranking(df_full: pd.DataFrame) -> pd.DataFrame:
    """Calcul du classement des commerciaux avec vision portefeuille, récurrence et pires POS."""
    if df_full.empty or "msisdn" not in df_full.columns:
        return pd.DataFrame(columns=[
            "Rang", "Commercial", "Territoire Commercial", "Zone SA Commercial",
            "Rang Territoire", "Rang Zone SA",
            "Portefeuille Total", "POS Sains (Période)", "POS Rupture Actuelle",
            "Total POS Accumulés", "Nouveaux POS", "POS Redondants", "3 Pires POS", "Cumul Apparitions OOS",
            "Fréquence Moy.", "POS Corrigés", "Taux Résolution (%)", "Score Final (/100)"
        ])

    unassigned = {"NON ATTRIBUÉ", "NON ATTRIBUE", "UNASSIGNED", "N/A", "NONE", "NAN", ""}

    # 1. Portefeuille mapping
    portfolio_map = {}
    try:
        mapping = get_hvc_commercial_mapping()
        if not mapping.empty and "hvc_msisdn" in mapping.columns and "commercial" in mapping.columns:
            m_clean = mapping.dropna(subset=["commercial"]).copy()
            m_clean["commercial"] = m_clean["commercial"].astype(str).str.strip()
            m_clean = m_clean[~m_clean["commercial"].str.upper().isin(unassigned)]
            portfolio_map = m_clean.groupby("commercial")["hvc_msisdn"].nunique().to_dict()
    except Exception:
        portfolio_map = {}

    df = df_full.copy()
    df["msisdn"] = df["msisdn"].astype(str).str.strip()
    if "commercial" not in df.columns:
        df["commercial"] = "Non attribué"
    else:
        df["commercial"] = df["commercial"].astype(str).str.strip()

    df = df[~df["commercial"].str.upper().isin(unassigned)]
    if df.empty:
        return pd.DataFrame()

    has_snap = "snapshot_date" in df.columns and df["snapshot_date"].notna().any()
    latest_snap = df["snapshot_date"].max() if has_snap else None

    # Calcul des résolutions (POS corrigés) par jour via Polars
    pos_corrected_df = {}
    if has_snap:
        try:
            lf = pl.from_pandas(df[["msisdn", "commercial", "snapshot_date"]]).lazy()
            lf = lf.with_columns(pl.col("snapshot_date").str.slice(0, 10).alias("_day"))
            max_day_snap = lf.group_by("_day").agg(pl.col("snapshot_date").max().alias("_max_snap"))
            lf = lf.join(max_day_snap, on="_day", how="left").with_columns(
                (pl.col("snapshot_date") == pl.col("_max_snap")).alias("is_last_snap")
            )
            pos_day = lf.group_by(["msisdn", "_day", "commercial"]).agg(
                pl.col("is_last_snap").any().alias("in_last_snap")
            )
            pos_corrected_df = pos_day.filter(~pl.col("in_last_snap")).group_by("commercial").agg(
                pl.col("msisdn").n_unique().alias("pos_corriges")
            ).collect().to_pandas().set_index("commercial")["pos_corriges"].to_dict()
        except Exception:
            pos_corrected_df = {}

    comm_zone_map = get_commercial_zone_mapping()

    rows = []
    for ccial, df_c in df.groupby("commercial"):
        total_accumule = df_c["msisdn"].nunique()
        cumul_apparitions = len(df_c)
        pos_counts = df_c["msisdn"].value_counts()

        # Résolution du Territoire et de la Zone SA du commercial
        comm_norm = re.sub(r"[^A-Z0-9]", "", str(ccial).upper())
        terr_comm, sa_comm = comm_zone_map.get(comm_norm, ("N/A", "N/A"))
        if (terr_comm == "N/A" or not terr_comm) and "territory" in df_c.columns:
            m_t = df_c["territory"].dropna()
            m_t = m_t[~m_t.astype(str).str.upper().isin(["NONE", "NAN", "INCONNU", "N/A", ""])]
            if not m_t.empty:
                terr_comm = str(m_t.mode().iloc[0]).strip()
        if (sa_comm == "N/A" or not sa_comm) and "zone_sa" in df_c.columns:
            m_sa = df_c["zone_sa"].dropna()
            m_sa = m_sa[~m_sa.astype(str).str.upper().isin(["NONE", "NAN", "INCONNU", "N/A", ""])]
            if not m_sa.empty:
                sa_comm = str(m_sa.mode().iloc[0]).strip()

        terr_comm = normalize_territory_name(terr_comm)
        sa_comm = normalize_sa_name(sa_comm)

        # POS Redondants (>= 2 apparitions)
        pos_redondants = int((pos_counts >= 2).sum())

        # Dernier snapshot et Nouveaux POS
        if latest_snap:
            df_latest = df_c[df_c["snapshot_date"] == latest_snap]
            pos_latest = set(df_latest["msisdn"])
            nouveaux_pos = sum(1 for m in pos_latest if pos_counts.get(m, 0) == 1)
            pos_actifs = len(pos_latest)
        else:
            nouveaux_pos = int((pos_counts == 1).sum())
            pos_actifs = total_accumule

        # Portefeuille et Double Vision POS Sains / En Rupture (Option 2)
        portefeuille = portfolio_map.get(ccial, 0)
        if portefeuille < total_accumule:
            portefeuille = total_accumule

        pos_sains_periode = max(0, portefeuille - total_accumule)
        pos_rupture_actuelle = pos_actifs

        # 3 Pires POS
        worst_pos_list = []
        top3_msisdns = pos_counts.head(3).index.tolist()
        for m in top3_msisdns:
            cnt = pos_counts[m]
            sub_m = df_c[df_c["msisdn"] == m]
            name = sub_m["full_name"].iloc[0] if "full_name" in sub_m.columns and pd.notna(sub_m["full_name"].iloc[0]) else f"POS_{m}"
            if name.startswith("POS_") and len(name) > 15:
                name = m
            worst_pos_list.append(f"{name} ({m}: {cnt}x)")
        trois_pires_pos = " | ".join(worst_pos_list) if worst_pos_list else "-"

        # Performance & Score
        pos_corriges = pos_corrected_df.get(ccial, 0)
        freq_moy = round(cumul_apparitions / total_accumule, 2) if total_accumule > 0 else 1.0
        taux_res = round(pos_corriges / total_accumule * 100.0, 1) if total_accumule > 0 else 0.0
        score_final = round((taux_res * 0.70) + max(0.0, 30.0 - (freq_moy * 10.0)), 2)

        rows.append({
            "Commercial": ccial,
            "Territoire Commercial": terr_comm,
            "Zone SA Commercial": sa_comm,
            "Portefeuille Total": portefeuille,
            "POS Sains (Période)": pos_sains_periode,
            "POS Rupture Actuelle": pos_rupture_actuelle,
            "Total POS Accumulés": total_accumule,
            "POS Redondants": pos_redondants,
            "3 Pires POS": trois_pires_pos,
            "Cumul Apparitions OOS": cumul_apparitions,
            "Fréquence Moy.": freq_moy,
            "POS Corrigés": pos_corriges,
            "Taux Résolution (%)": taux_res,
            "Score Final (/100)": score_final,
        })

    res = pd.DataFrame(rows)
    if res.empty:
        return res

    res = res.sort_values(["Score Final (/100)", "Total POS Accumulés"], ascending=[False, False]).reset_index(drop=True)

    def _format_rank(idx: int) -> str:
        if idx == 0: return "🥇 1"
        if idx == 1: return "🥈 2"
        if idx == 2: return "🥉 3"
        return str(idx + 1)

    res.insert(0, "Rang", [_format_rank(i) for i in range(len(res))])

    for group_column, rank_column in (
        ("Territoire Commercial", "Rang Territoire"),
        ("Zone SA Commercial", "Rang Zone SA"),
    ):
        ordered = res.sort_values(
            [group_column, "Score Final (/100)", "Total POS Accumulés", "Commercial"],
            ascending=[True, False, False, True],
            kind="stable",
        )
        local_ranks = ordered.groupby(group_column, dropna=False, sort=False).cumcount()
        res[rank_column] = local_ranks.map(_format_rank).reindex(res.index)

    return res


@st.cache_data(ttl=120, show_spinner=False)
def compute_worst_sites_ranking(
    df_full: pd.DataFrame,
    ref_df: pd.DataFrame,
    filters: OosHvcFilters
) -> pd.DataFrame:
    """Analyse des pires sites en rupture avec classement intra-cluster et taux OOS."""
    if df_full.empty:
        return pd.DataFrame()

    df = df_full.copy()
    site_col = "sitename" if "sitename" in df.columns and df["sitename"].notna().any() else "site_key"
    if site_col not in df.columns:
        return pd.DataFrame()

    df[site_col] = df[site_col].fillna("Inconnu").astype(str).str.strip()
    df = df[~df[site_col].str.upper().isin(["INCONNU", "NONE", "NAN", "", "N/A"])]
    if df.empty:
        return pd.DataFrame()

    ref_filtered = _filter_ref(ref_df, filters) if ref_df is not None and not ref_df.empty else pd.DataFrame()
    site_pos_ref_map = {}
    site_sa_map = {}
    if not ref_filtered.empty:
        r_site_col = next((c for c in ["sitename", "site_key"] if c in ref_filtered.columns), None)
        r_msisdn = next((c for c in ["agent_msisdn", "msisdn"] if c in ref_filtered.columns), None)
        r_sa = next((c for c in ["zone_sa", "sa_incharge", "Zone_SA_Normalisee"] if c in ref_filtered.columns), None)
        if r_site_col and r_msisdn:
            ref_clean = ref_filtered.dropna(subset=[r_site_col, r_msisdn]).copy()
            ref_clean[r_site_col] = ref_clean[r_site_col].astype(str).str.strip()
            site_pos_ref_map = ref_clean.groupby(r_site_col)[r_msisdn].nunique().to_dict()
        if r_site_col and r_sa:
            ref_clean_sa = ref_filtered.dropna(subset=[r_site_col, r_sa]).copy()
            ref_clean_sa[r_site_col] = ref_clean_sa[r_site_col].astype(str).str.strip()
            site_sa_map = ref_clean_sa.groupby(r_site_col)[r_sa].first().to_dict()

    df["day_target"] = pd.to_numeric(df["day_target"], errors="coerce").fillna(0) if "day_target" in df.columns else 0.0
    df["float_amount"] = pd.to_numeric(df["float_amount"], errors="coerce").fillna(0) if "float_amount" in df.columns else 0.0
    df["deficit"] = np.maximum(0, df["day_target"] - df["float_amount"]) if "deficit" not in df.columns else pd.to_numeric(df["deficit"], errors="coerce").fillna(0)

    rows = []
    for site, df_s in df.groupby(site_col):
        pos_rupture = df_s["msisdn"].nunique()
        cumul_ruptures = len(df_s)
        total_site = site_pos_ref_map.get(site, pos_rupture)
        if total_site < pos_rupture:
            total_site = pos_rupture

        taux_oos = round(pos_rupture / total_site * 100.0, 1) if total_site > 0 else 0.0

        deficit_total = int(round(df_s["deficit"].sum()))

        cluster = df_s["cluster"].iloc[0] if "cluster" in df_s.columns and pd.notna(df_s["cluster"].iloc[0]) else "N/A"
        territory = df_s["territory"].iloc[0] if "territory" in df_s.columns and pd.notna(df_s["territory"].iloc[0]) else "N/A"
        zone_sa = df_s["zone_sa"].iloc[0] if "zone_sa" in df_s.columns and pd.notna(df_s["zone_sa"].iloc[0]) and str(df_s["zone_sa"].iloc[0]).strip() not in ("None", "nan", "N/A", "") else site_sa_map.get(site, "N/A")

        # Pire POS du Site
        pos_counts = df_s["msisdn"].value_counts()
        if not pos_counts.empty:
            worst_m = pos_counts.index[0]
            worst_cnt = pos_counts.iloc[0]
            sub_w = df_s[df_s["msisdn"] == worst_m]
            name = sub_w["full_name"].iloc[0] if "full_name" in sub_w.columns and pd.notna(sub_w["full_name"].iloc[0]) else f"POS_{worst_m}"
            if name.startswith("POS_") and len(name) > 15:
                name = worst_m
            pire_pos = f"{name} ({worst_m}: {worst_cnt}x)"
        else:
            pire_pos = "-"

        rows.append({
            "Site": site,
            "Cluster": cluster,
            "Territoire": territory,
            "Zone SA": zone_sa,
            "POS en Rupture": pos_rupture,
            "Total POS Site": total_site,
            "Taux OOS Site (%)": taux_oos,
            "Cumul Ruptures": cumul_ruptures,
            "Déficit Float Estimé": deficit_total,
            "Pire POS du Site": pire_pos,
        })

    res = pd.DataFrame(rows)
    if res.empty:
        return res

    # Classement intra-cluster
    res["_cluster_total_sites"] = res.groupby("Cluster")["Site"].transform("count")
    res["_cluster_rank_num"] = res.groupby("Cluster")["Taux OOS Site (%)"].rank(ascending=False, method="min").astype(int)
    res["Rang dans le Cluster"] = "#" + res["_cluster_rank_num"].astype(str) + " / " + res["_cluster_total_sites"].astype(str)

    # Tri global par sévérité
    res = res.sort_values(["Taux OOS Site (%)", "Cumul Ruptures", "POS en Rupture"], ascending=[False, False, False]).reset_index(drop=True)

    def _format_rank(idx: int) -> str:
        if idx == 0: return "🥇 1"
        if idx == 1: return "🥈 2"
        if idx == 2: return "🥉 3"
        return str(idx + 1)

    res.insert(0, "Rang Global", [_format_rank(i) for i in range(len(res))])

    cols_order = [
        "Rang Global", "Rang dans le Cluster", "Site", "Cluster", "Territoire", "Zone SA",
        "POS en Rupture", "Total POS Site", "Taux OOS Site (%)",
        "Cumul Ruptures", "Déficit Float Estimé", "Pire POS du Site"
    ]
    return res[cols_order]


def compute_pos_status(
    rupture_count: int,
    nb_days: int,
    avg_daily_app: float,
    pct_oos: float,
    streak: int,
    is_latest: bool,
    total_snaps: int = 1,
) -> str:
    """Détermine le statut d'un POS en rupture OOS :
    - 'Chronique' : Rupture lourde / persistante (streak >= 3, ou >= 35% de temps en OOS avec >= 3 apparitions, ou >= 3.0 apparitions/jour sur plusieurs jours, ou >= 3 apparitions sur courte période <= 3 snaps).
    - 'Récurrent' : Ruptures fréquentes mais intermittentes (>= 2 jours distincts, ou >= 1.8 apparitions/j, ou >= 2 apparitions totales, ou streak == 2).
    - 'Nouveau' : POS apparu en rupture uniquement sur le dernier snapshot (1ère apparition).
    - 'Occasionnel' : Rupture ponctuelle et isolée (1 seule apparition sur la période, résolue par la suite).
    """
    if streak >= 3 or (total_snaps >= 3 and pct_oos >= 35.0 and rupture_count >= 3) or (nb_days >= 2 and avg_daily_app >= 3.0) or (total_snaps <= 3 and rupture_count >= 3):
        return "Chronique"
    if nb_days >= 2 or avg_daily_app >= 1.8 or rupture_count >= 2 or streak >= 2:
        return "Récurrent"
    if rupture_count == 1 and is_latest:
        return "Nouveau"
    return "Occasionnel"


@st.cache_data(ttl=120, show_spinner=False)  # 2 minutes
def compute_frequently_oos_metrics(
    df_full: pd.DataFrame,
    behavior_filter: str = "Tous",
    hour_filter: Optional[int] = None
) -> pd.DataFrame:
    """Calcul des métriques avancées pour le tableau POS Fréquemment en OOS avec Polars."""
    if df_full.empty or "msisdn" not in df_full.columns or "snapshot_date" not in df_full.columns:
        return pd.DataFrame(columns=[
            "Nom POS", "Numéro POS", "Site", "Zone_SA", "Commercial Attribué",
            "Nombre d'apparitions (Jour)", "%OOS Moyen", "Durée Moyenne OOS (Heures)",
            "Float Moyen OOS", "Statut"
        ])

    if hour_filter is not None:
        ts_col = pd.to_datetime(df_full["snapshot_date"], errors="coerce")
        df_full = df_full[ts_col.dt.hour == hour_filter]
        if df_full.empty:
            return pd.DataFrame(columns=[
                "Nom POS", "Numéro POS", "Site", "Zone_SA", "Commercial Attribué",
                "Nombre d'apparitions (Jour)", "%OOS Moyen", "Durée Moyenne OOS (Heures)",
                "Float Moyen OOS", "Statut"
            ])

    lf = pl.from_pandas(df_full).lazy()

    lf = lf.with_columns([
        pl.col("msisdn").cast(pl.Utf8).str.strip_chars(),
        pl.col("snapshot_date").str.slice(0, 10).alias("_day"),
        pl.col("snapshot_date").str.to_datetime("%Y-%m-%d %H:%M:%S", strict=False).alias("_ts"),
        pl.col("float_amount").cast(pl.Float64, strict=False).fill_null(0.0),
    ])

    # Évite le partitionnement coûteux over("_day") : join avec le nombre de snapshots par jour
    day_snaps_agg = lf.group_by("_day").agg(pl.col("snapshot_date").n_unique().alias("total_day_snaps"))
    lf = lf.join(day_snaps_agg, on="_day", how="left")

    site_expr = pl.col("sitename").first().alias("site") if "sitename" in df_full.columns else pl.col("site").first().alias("site") if "site" in df_full.columns else pl.lit("N/A").alias("site")
    zone_sa_expr = pl.col("zone_sa").first() if "zone_sa" in df_full.columns else pl.lit("N/A").alias("zone_sa")
    cluster_expr = pl.col("cluster").first() if "cluster" in df_full.columns else pl.lit("N/A").alias("cluster")
    territory_expr = pl.col("territory").first() if "territory" in df_full.columns else pl.lit("N/A").alias("territory")
    comm_expr = pl.col("commercial").first() if "commercial" in df_full.columns else pl.lit("Non attribué").alias("commercial")

    pos_daily = lf.group_by(["msisdn", "_day"]).agg([
        pl.col("full_name").first(),
        site_expr,
        zone_sa_expr,
        cluster_expr,
        territory_expr,
        comm_expr,
        pl.col("snapshot_date").n_unique().alias("appearances"),
        pl.len().alias("raw_appearances"),
        pl.col("_ts").min().alias("min_ts"),
        pl.col("_ts").max().alias("max_ts"),
        pl.col("float_amount").sum().alias("float_sum"),
        pl.col("float_amount").count().alias("float_count"),
        pl.col("snapshot_date").max().alias("last_snap"),
        pl.col("total_day_snaps").first().alias("total_day_snaps"),
    ]).with_columns([
        (pl.col("raw_appearances") / pl.col("total_day_snaps").replace(0, 1) * 100.0).alias("daily_oos_pct"),
        ((pl.col("max_ts") - pl.col("min_ts")).dt.total_seconds() / 3600.0).fill_null(0.0).alias("daily_duration_hours")
    ])

    all_snaps = sorted([s for s in df_full["snapshot_date"].dropna().unique()])
    total_snaps_count = len(all_snaps)
    latest_snap_dt = all_snaps[-1] if all_snaps else None

    true_apps = lf.group_by("msisdn").agg([
        pl.col("snapshot_date").n_unique().alias("total_apparitions")
    ])

    pos_summary = pos_daily.group_by("msisdn").agg([
        pl.col("full_name").first(),
        pl.col("site").first(),
        pl.col("zone_sa").first(),
        pl.col("cluster").first(),
        pl.col("territory").first(),
        pl.col("commercial").first(),
        pl.col("_day").n_unique().alias("nb_jours_oos"),
        pl.col("appearances").mean().alias("avg_apparitions_jour"),
        pl.col("daily_oos_pct").mean().alias("pct_oos_moyen"),
        pl.col("daily_duration_hours").mean().alias("duree_moyenne_heures"),
        pl.col("float_sum").sum().alias("total_float_sum"),
        pl.col("float_count").sum().alias("total_float_count"),
        pl.col("last_snap").max().alias("last_snap"),
    ]).join(true_apps, on="msisdn", how="left").with_columns(
        pl.when(pl.col("total_float_count") > 0)
        .then(pl.col("total_float_sum") / pl.col("total_float_count"))
        .otherwise(0.0)
        .alias("float_moyen_oos")
    ).collect()

    # Calcul de streak optimisé : vérifie seulement les 5 derniers snapshots récents
    recent_check_snaps = list(reversed(all_snaps[-5:])) if len(all_snaps) >= 5 else list(reversed(all_snaps))
    recent_oos_by_snap = {s: set(df_full.loc[df_full["snapshot_date"] == s, "msisdn"].astype(str).str.strip()) for s in recent_check_snaps}

    def _calc_streak_fast(m: str) -> int:
        c = 0
        for s in recent_check_snaps:
            if m in recent_oos_by_snap[s]:
                c += 1
            else:
                break
        return c

    streaks = [_calc_streak_fast(m) for m in pos_summary["msisdn"].to_list()]

    pos_summary = pos_summary.with_columns([
        pl.Series("streak", streaks, dtype=pl.Int64),
        pl.col("avg_apparitions_jour").round(0).cast(pl.Int64).alias("avg_apparitions_jour_int"),
        pl.col("pct_oos_moyen").round(0).cast(pl.Int64).alias("pct_oos_moyen_int"),
        pl.col("float_moyen_oos").round(0).cast(pl.Int64).alias("float_moyen_oos_int"),
    ])

    pos_summary = pos_summary.with_columns(
        pl.when(
            (pl.col("streak") >= 3) |
            ((total_snaps_count >= 3) & (pl.col("pct_oos_moyen") >= 35.0) & (pl.col("total_apparitions") >= 3)) |
            ((pl.col("nb_jours_oos") >= 2) & (pl.col("avg_apparitions_jour") >= 3.0)) |
            ((total_snaps_count <= 3) & (pl.col("total_apparitions") >= 3))
        ).then(pl.lit("Chronique"))
        .when(
            (pl.col("nb_jours_oos") >= 2) |
            (pl.col("avg_apparitions_jour") >= 1.8) |
            (pl.col("total_apparitions") >= 2) |
            (pl.col("streak") >= 2)
        ).then(pl.lit("Récurrent"))
        .when(
            (pl.col("total_apparitions") == 1) &
            (pl.col("last_snap") == latest_snap_dt)
        ).then(pl.lit("Nouveau"))
        .otherwise(pl.lit("Occasionnel"))
        .alias("Statut")
    )

    if "Chronique" in behavior_filter:
        pos_summary = pos_summary.filter(pl.col("Statut") == "Chronique")
    elif "Récurrent" in behavior_filter:
        pos_summary = pos_summary.filter(pl.col("Statut") == "Récurrent")
    elif "Nouveau" in behavior_filter:
        pos_summary = pos_summary.filter(pl.col("Statut") == "Nouveau")
    elif "Occasionnel" in behavior_filter:
        pos_summary = pos_summary.filter(pl.col("Statut") == "Occasionnel")

    pos_summary = pos_summary.sort(["total_apparitions", "pct_oos_moyen"], descending=[True, True])

    res = pos_summary.to_pandas()
    res["Durée Moyenne OOS (Heures)"] = res["duree_moyenne_heures"].apply(_format_hours_to_time_str)

    return pd.DataFrame({
        "Nom POS": res["full_name"],
        "Numéro POS": res["msisdn"],
        "Site": res["site"],
        "Zone_SA": res["zone_sa"].fillna("N/A"),
        "Cluster": res["cluster"].fillna("N/A"),
        "Territory": res["territory"].fillna("N/A"),
        "Commercial Attribué": res["commercial"],
        "Jours en OOS": res["nb_jours_oos"],
        "Total Apparitions": res["total_apparitions"],
        "Apparitions / Jour": res["avg_apparitions_jour_int"],
        "%OOS Moyen": res["pct_oos_moyen_int"],
        "Durée Moyenne OOS (Heures)": res["Durée Moyenne OOS (Heures)"],
        "Float Moyen OOS": res["float_moyen_oos_int"],
        "Statut": res["Statut"]
    })


def enrich_oos_with_history(df: pd.DataFrame, filters: Optional[OosHvcFilters] = None) -> pd.DataFrame:
    """Enrichit un DataFrame de POS OOS avec les colonnes Rupture, Statut, Historique via requête ciblée."""
    if df is None or df.empty or "msisdn" not in df.columns:
        return df

    out = df.copy()
    out["msisdn"] = out["msisdn"].astype(str).str.strip()
    msisdns = [m for m in out["msisdn"].unique() if m]
    if not msisdns:
        out["Rupture"] = 1
        out["Statut"] = "Occasionnel"
        out["Historique"] = "🟥"
        return out

    try:
        date_start = filters.date_start if filters else None
        date_end = filters.date_end if filters else None

        all_oos = get_oos_history_for_msisdns(msisdns, date_start=date_start, date_end=date_end)
        if not all_oos.empty and "msisdn" in all_oos.columns and "snapshot_date" in all_oos.columns:
            all_oos["msisdn"] = all_oos["msisdn"].astype(str).str.strip()
            recent_snaps = sorted([s for s in all_oos["snapshot_date"].unique() if s])
            total_snaps = len(recent_snaps)
            latest_snap = recent_snaps[-1] if recent_snaps else None

            # Calculs ciblés par POS
            recent_oos_by_snap = {s: set(all_oos.loc[all_oos["snapshot_date"] == s, "msisdn"]) for s in recent_snaps[-5:]}
            all_lf = pl.from_pandas(all_oos).lazy()
            all_lf = all_lf.with_columns(
                pl.col("snapshot_date").str.slice(0, 10).alias("_day")
            )

            pos_daily_counts = all_lf.group_by(["msisdn", "_day"]).agg(pl.len().alias("daily_app"))
            pos_avg_daily = pos_daily_counts.group_by("msisdn").agg(pl.col("daily_app").mean().alias("avg_daily_app"))

            grp = all_lf.group_by("msisdn").agg([
                pl.col("snapshot_date").n_unique().alias("rupture_count"),
                pl.col("_day").n_unique().alias("nb_days"),
                pl.col("snapshot_date").max().alias("last_snap")
            ]).join(pos_avg_daily, on="msisdn", how="left").with_columns(
                pl.col("avg_daily_app").fill_null(1.0),
                (pl.col("rupture_count") / max(1, total_snaps) * 100.0).alias("pct_oos")
            ).collect()

            recent_check = list(reversed(recent_snaps[-5:]))
            def _get_streak_fast(m: str) -> int:
                c = 0
                for s in recent_check:
                    if m in recent_oos_by_snap.get(s, set()):
                        c += 1
                    else:
                        break
                return c

            streaks = [_get_streak_fast(m) for m in grp["msisdn"].to_list()]
            grp = grp.with_columns(pl.Series("streak", streaks, dtype=pl.Int64))

            grp = grp.with_columns(
                pl.when(
                    (pl.col("streak") >= 3) |
                    ((total_snaps >= 3) & (pl.col("pct_oos") >= 35.0) & (pl.col("rupture_count") >= 3)) |
                    ((pl.col("nb_days") >= 2) & (pl.col("avg_daily_app") >= 3.0)) |
                    ((total_snaps <= 3) & (pl.col("rupture_count") >= 3))
                ).then(pl.lit("Chronique"))
                .when(
                    (pl.col("nb_days") >= 2) |
                    (pl.col("avg_daily_app") >= 1.8) |
                    (pl.col("rupture_count") >= 2) |
                    (pl.col("streak") >= 2)
                ).then(pl.lit("Récurrent"))
                .when(
                    (pl.col("rupture_count") == 1) &
                    (pl.col("last_snap") == latest_snap)
                ).then(pl.lit("Nouveau"))
                .otherwise(pl.lit("Occasionnel"))
                .alias("statut_calc")
            )

            # Historique visuel sur les 10 derniers snapshots max pour éviter les carrés infinis
            display_snaps = recent_snaps[-10:] if len(recent_snaps) > 10 else recent_snaps
            snap_pos_map = {s: set(all_oos.loc[all_oos["snapshot_date"] == s, "msisdn"]) for s in display_snaps}

            def _build_hist_fast(m: str) -> str:
                return " ".join(["🟥" if m in snap_pos_map[s] else "🟩" for s in display_snaps])

            hist_map = {m: _build_hist_fast(m) for m in out["msisdn"].unique()}
            grp_df = grp.to_pandas()
            stat_map = dict(zip(grp_df["msisdn"], grp_df["statut_calc"]))
            rup_map = dict(zip(grp_df["msisdn"], grp_df["rupture_count"]))

            out["Rupture"] = out["msisdn"].map(rup_map).fillna(1).astype(int)
            out["Statut"] = out["msisdn"].map(stat_map).fillna("Occasionnel")
            out["Historique"] = out["msisdn"].map(hist_map).fillna("🟥")
        else:
            out["Rupture"] = 1
            out["Statut"] = "Occasionnel"
            out["Historique"] = "🟥"
    except Exception:
        out["Rupture"] = 1
        out["Statut"] = "Occasionnel"
        out["Historique"] = "🟥"

    return out


def compute_night_pos_overview(
    filters: OosHvcFilters,
    segment_override: Optional[str] = None
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Retourne l'analyse des POS de nuit et les indicateurs synthétiques de cadrage."""
    from models.night_pos_model import get_night_pos_analytics
    from models.pos_model import get_all_pos

    seg = segment_override if segment_override and segment_override != "Tous" else filters.segment_group
    df_night = get_night_pos_analytics(
        segment=seg,
        zone=filters.zone,
        territory=filters.territory,
        cluster=filters.cluster,
        date_start=filters.date_start,
        date_end=filters.date_end,
    )

    # Référentiel global filtré pour calculer le parc total sous les mêmes filtres
    ref_df = get_all_pos()
    filtered_ref = ref_df.copy()
    if filters.zone and filters.zone not in ("Toutes", "Tous"):
        filtered_ref = filtered_ref[filtered_ref["zone"].astype(str).str.upper() == str(filters.zone).upper()]
    if filters.territory and filters.territory not in ("Tous", "Toutes"):
        filtered_ref = filtered_ref[filtered_ref["territory"].astype(str).str.upper() == str(filters.territory).upper()]
    if filters.cluster and filters.cluster not in ("Tous", "Toutes"):
        filtered_ref = filtered_ref[filtered_ref["cluster"].astype(str).str.upper() == str(filters.cluster).upper()]
    if seg and seg not in ("Tous", "Toutes"):
        s_clean = seg.replace("1-", "").replace("2-", "").replace("3-", "").strip().upper()
        if "segment_clean" in filtered_ref.columns:
            filtered_ref = filtered_ref[filtered_ref["segment_clean"] == s_clean]
        elif "segment" in filtered_ref.columns:
            filtered_ref = filtered_ref[filtered_ref["segment"].astype(str).str.upper().str.contains(s_clean)]

    total_parc = len(filtered_ref)
    nb_night = len(df_night) if not df_night.empty else 0
    taux_night = (nb_night / total_parc * 100.0) if total_parc > 0 else 0.0

    nb_oos_night = 0
    taux_oos_night = 0.0
    vol_total_night = 0
    if not df_night.empty:
        nb_oos_night = int((df_night["Ruptures Nuit (7j)"] > 0).sum())
        taux_oos_night = (nb_oos_night / nb_night * 100.0) if nb_night > 0 else 0.0
        vol_total_night = int(df_night["Volumétrie Nocturne (FCFA)"].sum())

    kpis = {
        "total_parc": total_parc,
        "nb_night_pos": nb_night,
        "taux_night_pos": taux_night,
        "nb_oos_night": nb_oos_night,
        "taux_oos_night": taux_oos_night,
        "vol_total_night": vol_total_night,
    }
    return df_night, kpis
