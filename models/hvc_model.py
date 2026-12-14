# models/hvc_model.py
from __future__ import annotations

import sqlite3
from typing import Optional, Set

import pandas as pd

from models.db import get_connection
from services.offline_data import get_offline_bundle


def get_hvc_snapshot_timestamps(conn: Optional[sqlite3.Connection] = None) -> list[str]:
    """Tous les horodatages de snapshot disponibles, triés chronologiquement."""
    bundle = get_offline_bundle()
    if bundle is not None:
        frame = bundle.tables.get("hvc_variations", pd.DataFrame())
        if "snapshot_timestamp" not in frame.columns:
            return []
        return sorted(frame["snapshot_timestamp"].dropna().astype(str).unique().tolist())
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT snapshot_timestamp FROM hvc_variations ORDER BY snapshot_timestamp"
        )
        return [r["snapshot_timestamp"] for r in cursor.fetchall()]
    finally:
        if close:
            conn.close()


def get_hvc_variations(
    site_key: Optional[str] = None,
    snapshot_timestamp: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """Récupère les données de variations HVC."""
    bundle = get_offline_bundle()
    if bundle is not None:
        frame = bundle.tables.get("hvc_variations", pd.DataFrame()).copy()
        if snapshot_timestamp and "snapshot_timestamp" in frame.columns:
            frame = frame[frame["snapshot_timestamp"].astype(str) == str(snapshot_timestamp)]
        if site_key and "site_key" in frame.columns:
            frame = frame[frame["site_key"].astype(str) == str(site_key)]
        return frame.reset_index(drop=True)
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        where_clauses = ["1=1"]
        params: list = []

        if site_key:
            where_clauses.append("site_key = ?")
            params.append(site_key)
        if snapshot_timestamp:
            where_clauses.append("snapshot_timestamp = ?")
            params.append(snapshot_timestamp)

        where_str = " AND ".join(where_clauses)
        query = (
            "SELECT id, site_key, day_hvc, oos_pct, snapshot_timestamp, source_file "
            f"FROM hvc_variations WHERE {where_str}"
        )
        return pd.read_sql_query(query, conn, params=params)
    finally:
        if close:
            conn.close()


def get_hvc_msisdns(conn: Optional[sqlite3.Connection] = None) -> Set[str]:
    """Retourne l'ensemble des MSISDN HVC (pour le KPI 'HVC en rupture')."""
    bundle = get_offline_bundle()
    if bundle is not None:
        mapping = bundle.tables.get("hvc_commercial_mapping", pd.DataFrame())
        if not mapping.empty and "hvc_msisdn" in mapping.columns:
            values = mapping["hvc_msisdn"].dropna().astype(str).str.strip()
            if not values.empty:
                return set(values)
        pos = bundle.tables.get("pos_referentiel", pd.DataFrame())
        if {"agent_msisdn", "segment_group"}.issubset(pos.columns):
            mask = pos["segment_group"].astype(str).str.upper().str.contains("HVC", na=False)
            return set(pos.loc[mask, "agent_msisdn"].dropna().astype(str).str.strip())
        return set()
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        # Priorité 1 : table de mapping dédiée
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT hvc_msisdn FROM hvc_commercial_mapping WHERE hvc_msisdn IS NOT NULL")
            rows = cursor.fetchall()
            if rows:
                return {str(r["hvc_msisdn"]).strip() for r in rows if r["hvc_msisdn"]}
        except Exception:
            pass

        # Priorité 2 : référentiel POS avec segment HVC
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT msisdn
                FROM referentiel_pos
                WHERE UPPER(COALESCE(segment_group, '')) LIKE '%HVC%'
                   OR UPPER(COALESCE(segment_group, '')) LIKE '%1-HVC%'
                """
            )
            rows = cursor.fetchall()
            return {str(r["msisdn"]).strip() for r in rows if r["msisdn"]}
        except Exception:
            return set()
    finally:
        if close:
            conn.close()


def get_hvc_commercial_mapping(conn: Optional[sqlite3.Connection] = None) -> pd.DataFrame:
    """Mapping HVC → Commercial (utilise le nom même sans MSISDN ccial)."""
    bundle = get_offline_bundle()
    if bundle is not None:
        mapping = bundle.tables.get("hvc_commercial_mapping", pd.DataFrame()).copy()
        if mapping.empty:
            return pd.DataFrame(columns=["hvc_msisdn", "ccial_msisdn", "commercial"])
        ref = bundle.tables.get("commercial_referentiel", pd.DataFrame())
        if not ref.empty and {"ccial_msisdn", "nom_ccial"}.issubset(ref.columns):
            names = ref[["ccial_msisdn", "nom_ccial"]].drop_duplicates("ccial_msisdn").rename(
                columns={"nom_ccial": "_commercial_ref"}
            )
            mapping = mapping.merge(names, on="ccial_msisdn", how="left")
            if "ccial_en_charge" in mapping.columns:
                mapping["commercial"] = mapping["ccial_en_charge"].fillna(mapping["_commercial_ref"])
            else:
                mapping["commercial"] = mapping["_commercial_ref"]
        else:
            mapping["commercial"] = mapping.get("ccial_en_charge", None)
        return mapping[[column for column in ("hvc_msisdn", "ccial_msisdn", "commercial") if column in mapping.columns]]
    close = False
    if conn is None:
        conn = get_connection()
        close = True
    try:
        query = """
            SELECT
                m.hvc_msisdn,
                m.ccial_msisdn,
                COALESCE(m.ccial_en_charge, c.nom_ccial) AS commercial
            FROM hvc_commercial_mapping m
            LEFT JOIN referentiel_commerciaux c
                ON m.ccial_msisdn = c.ccial_msisdn
        """
        df = pd.read_sql_query(query, conn)
        return df
    except Exception:
        return pd.DataFrame(columns=["hvc_msisdn", "ccial_msisdn", "commercial"])
    finally:
        if close:
            conn.close()