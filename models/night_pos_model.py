"""models/night_pos_model.py

Module de données et d'analyse pour :
1. La détection et le pilotage des POS de Nuit (20h00 - 06h00).
2. L'agrégation géospatiale par cluster/quartier à Yaoundé.
3. Le flux météo en temps réel (Open-Meteo) pour Yaoundé avec alertes intempéries.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
import streamlit as st

from models.db import get_connection
from utils.helpers import clean_phone

logger = logging.getLogger(__name__)

# Coordonnées géographiques des clusters et pôles clés de Yaoundé et environs
CLUSTER_COORDINATES: Dict[str, Tuple[float, float]] = {
    "Bastos": (3.8900, 11.5120),
    "Briquetrie - Grand Messa": (3.8720, 11.5030),
    "Mont Febe": (3.9050, 11.4980),
    "Nkomkana": (3.8820, 11.4960),
    "Etoudi": (3.9120, 11.5280),
    "Emana": (3.9280, 11.5300),
    "Nkolbong": (3.9100, 11.5450),
    "Nkozoa_Olembe": (3.9550, 11.5250),
    "Essos_Nkolmesseng 1": (3.8700, 11.5420),
    "Essos_Nkolmesseng 2": (3.8780, 11.5580),
    "Mimboman": (3.8610, 11.5560),
    "Mballa3": (3.8980, 11.5350),
    "Nkolfoulou": (3.9350, 11.5750),
    "Soa": (3.9850, 11.5950),
    "Nkoabang": (3.8450, 11.6050),
    "Awae_Esse": (3.8250, 11.6250),
    "Akonolinga": (3.7750, 12.2500),
    "Ayos": (3.9050, 12.5250),
    "Bafia": (4.7500, 11.2333),
}

YAOUNDE_CENTER = (3.8480, 11.5021)


# ---------------------------------------------------------------------------
# 1. Flux Météo en Temps Réel (Open-Meteo Yaoundé)
# ---------------------------------------------------------------------------

@st.cache_data(ttl=600, show_spinner=False)
def get_yaounde_live_weather() -> Dict[str, Any]:
    """Interroge l'API Open-Meteo pour Yaoundé avec fallback hors-ligne gracieux."""
    url = (
        "https://api.open-meteo.com/v1/forecast"
        "?latitude=3.8480&longitude=11.5021"
        "&current=temperature_2m,relative_humidity_2m,precipitation,rain,weather_code,wind_speed_10m"
        "&hourly=precipitation_probability,rain"
        "&timezone=Africa%2FDouala"
    )
    try:
        resp = requests.get(url, timeout=2.5)
        if resp.status_code == 200:
            data = resp.json()
            curr = data.get("current", {})
            temp = float(curr.get("temperature_2m", 26.5))
            humidity = int(curr.get("relative_humidity_2m", 75))
            rain_mm = float(curr.get("rain", curr.get("precipitation", 0.0)))
            wind_speed = float(curr.get("wind_speed_10m", 8.0))
            code = int(curr.get("weather_code", 0))

            # Interprétation du code météo WMO
            if code == 0:
                desc = "Ciel dégagé"
            elif code in (1, 2, 3):
                desc = "Partiellement nuageux"
            elif code in (51, 53, 55, 61, 63, 65):
                desc = "Pluie modérée"
            elif code in (80, 81, 82, 95, 96, 99):
                desc = "Averses orageuses"
            else:
                desc = "Nuageux / Brumeux"

            # Alertes logistiques et impact tournées
            if rain_mm >= 5.0 or code in (95, 96, 99):
                alert = "⛈️ Fortes précipitations en cours – Risque de perturbation majeure des tournées de réapprovisionnement"
                risk_level = "Critique"
                status_color = "#dc3545"
            elif rain_mm > 0.5:
                alert = "🌧️ Pluie légère / modérée – Circulation ralentie sur les axes non bitumés"
                risk_level = "Vigilance"
                status_color = "#ffc107"
            else:
                alert = "☀️ Conditions favorables – Tournées de distribution praticables sans perturbation"
                risk_level = "Normal"
                status_color = "#28a745"

            return {
                "temperature": temp,
                "humidity": humidity,
                "rain_mm": rain_mm,
                "wind_speed": wind_speed,
                "weather_desc": desc,
                "alert": alert,
                "risk_level": risk_level,
                "status_color": status_color,
                "is_live": True,
                "timestamp": curr.get("time", datetime.now().strftime("%H:%M")),
            }
    except Exception as exc:
        logger.debug("Météo live indisponible (%s), fallback local activé", exc)

    # Fallback représentatif du climat de Yaoundé
    return {
        "temperature": 27.0,
        "humidity": 78,
        "rain_mm": 0.0,
        "wind_speed": 6.5,
        "weather_desc": "Nuageux / Climat tropical",
        "alert": "🌤️ Données météo prévisionnelles (Mode Hors-Ligne) – Tournées praticables",
        "risk_level": "Normal",
        "status_color": "#28a745",
        "is_live": False,
        "timestamp": datetime.now().strftime("%H:%M"),
    }


# ---------------------------------------------------------------------------
# 2. Extraction & Analyse des POS de Nuit
# ---------------------------------------------------------------------------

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


def _normalize_segment(val: Any) -> str:
    """Normalise les segments '1-HVC', '2-MVC', '3-LVC' en 'HVC', 'MVC', 'LVC'."""
    s = str(val).strip().upper()
    if "HVC" in s:
        return "HVC"
    if "MVC" in s:
        return "MVC"
    if "LVC" in s:
        return "LVC"
    return "Autre"


@st.cache_data(ttl=300, show_spinner=False)
def get_night_pos_analytics(
    segment: str = "Tous",
    zone: str = "Toutes",
    territory: str = "Toutes",
    cluster: str = "Tous",
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
) -> pd.DataFrame:
    """Extrait les POS ayant une activité nocturne (20h00 - 06h00) avec croisement

    référentiel, historique OOS, volumétrie et affectation commerciale / CDS.
    """
    try:
        conn = get_connection()
    except Exception as exc:
        logger.warning("Connexion base indisponible pour les POS de nuit (%s)", exc)
        return pd.DataFrame()

    try:
        # 1. Référentiel complet des POS
        query_ref = """
        SELECT 
            p.agent_msisdn AS msisdn,
            p.full_name,
            p.segment_group,
            p.zone_centre AS zone,
            p.zone_territoire AS territory,
            p.secteur_cluster AS cluster,
            COALESCE(s.sitename, p.site_key, 'N/A') AS quartier,
            s.dsm_name,
            p.day_target
        FROM referentiel_pos p
        LEFT JOIN sites s ON p.site_key = s.site_key
        """
        ref_df = pd.read_sql_query(query_ref, conn)
        if ref_df.empty:
            return pd.DataFrame()

        ref_df["msisdn"] = ref_df["msisdn"].astype(str).str.strip()
        ref_df["segment_clean"] = ref_df["segment_group"].apply(_normalize_segment)

        # Filtrage Référentiel
        if segment not in (None, "Tous", "Toutes", ""):
            seg_target = _normalize_segment(segment)
            ref_df = ref_df[ref_df["segment_clean"] == seg_target]

        if zone not in (None, "Toutes", "Tous", ""):
            ref_df = ref_df[ref_df["zone"].astype(str).str.strip().str.upper() == str(zone).strip().upper()]

        if territory not in (None, "Toutes", "Tous", ""):
            ref_df = ref_df[ref_df["territory"].astype(str).str.strip().str.upper() == str(territory).strip().upper()]

        if cluster not in (None, "Tous", "Toutes", ""):
            ref_df = ref_df[ref_df["cluster"].astype(str).str.strip().str.upper() == str(cluster).strip().upper()]

        if ref_df.empty:
            return pd.DataFrame()

        ref_msisdns = set(ref_df["msisdn"].dropna().unique())

        # 2. Extraction des transactions nocturnes (heures 20, 21, 22, 23, 0, 1, 2, 3, 4, 5)
        where_tx = ["t.hour IN (20, 21, 22, 23, 0, 1, 2, 3, 4, 5)"]
        params_tx: list = []
        if date_start:
            where_tx.append("t.date_only >= ?")
            params_tx.append(str(date_start)[:10])
        if date_end:
            where_tx.append("t.date_only <= ?")
            params_tx.append(str(date_end)[:10])

        where_tx_str = " AND ".join(where_tx)

        query_tx = f"""
        SELECT 
            t.to_msisdn,
            t.from_msisdn,
            t.amount,
            t.hour,
            t.tx_date,
            t.balance
        FROM transactions t
        WHERE {where_tx_str}
        """
        tx_night = pd.read_sql_query(query_tx, conn, params=params_tx)

        # Normaliser les numéros dans les transactions
        night_pos_dict: Dict[str, Dict[str, Any]] = {}

        if not tx_night.empty:
            # Traiter les réceptions (to_msisdn)
            to_sub = tx_night[tx_night["to_msisdn"].isin(ref_msisdns)]
            for row in to_sub.itertuples():
                m = str(row.to_msisdn).strip()
                if m not in night_pos_dict:
                    night_pos_dict[m] = {
                        "vol_nuit": 0.0,
                        "nb_tx": 0,
                        "hours": [],
                        "last_tx": row.tx_date,
                        "last_balance": float(row.balance) if pd.notna(row.balance) else None
                    }
                d = night_pos_dict[m]
                d["vol_nuit"] += float(row.amount or 0)
                d["nb_tx"] += 1
                d["hours"].append(int(row.hour))
                if row.tx_date and (d["last_tx"] is None or str(row.tx_date) > str(d["last_tx"])):
                    d["last_tx"] = row.tx_date
                    if pd.notna(row.balance):
                        d["last_balance"] = float(row.balance)

            # Traiter les émissions (from_msisdn)
            from_sub = tx_night[tx_night["from_msisdn"].isin(ref_msisdns)]
            for row in from_sub.itertuples():
                m = str(row.from_msisdn).strip()
                if m not in night_pos_dict:
                    night_pos_dict[m] = {
                        "vol_nuit": 0.0,
                        "nb_tx": 0,
                        "hours": [],
                        "last_tx": row.tx_date,
                        "last_balance": float(row.balance) if pd.notna(row.balance) else None
                    }
                d = night_pos_dict[m]
                d["vol_nuit"] += float(row.amount or 0)
                d["nb_tx"] += 1
                d["hours"].append(int(row.hour))
                if row.tx_date and (d["last_tx"] is None or str(row.tx_date) > str(d["last_tx"])):
                    d["last_tx"] = row.tx_date
                    if pd.notna(row.balance):
                        d["last_balance"] = float(row.balance)

        # 3. Extraction de l'historique des ruptures nocturnes depuis listing_oos (heures 20h-07h)
        query_oos_night = """
        SELECT 
            msisdn,
            COUNT(*) AS ruptures_nuit_7j,
            SUM(CASE WHEN CAST(strftime('%w', snapshot_date) AS INTEGER) IN (0, 6) THEN 1 ELSE 0 END) AS ruptures_weekend,
            AVG(float_amount) AS avg_float_nuit,
            MIN(float_amount) AS min_float_nuit
        FROM listing_oos
        WHERE CAST(SUBSTR(snapshot_date, 12, 2) AS INTEGER) IN (20, 21, 22, 23, 0, 1, 2, 3, 4, 5, 6, 7)
        GROUP BY msisdn
        """
        df_oos_night = pd.read_sql_query(query_oos_night, conn)
        oos_night_map = {}
        if not df_oos_night.empty:
            df_oos_night["msisdn"] = df_oos_night["msisdn"].astype(str).str.strip()
            oos_night_map = df_oos_night.set_index("msisdn").to_dict(orient="index")

        # 4. Récupération des mappings Commerciaux et CDS
        comm_map = {}
        try:
            cur = conn.cursor()
            cur.execute("SELECT hvc_msisdn, commercial FROM hvc_commercial_mapping WHERE commercial IS NOT NULL")
            for h_m, c_n in cur.fetchall():
                comm_map[str(h_m).strip()] = str(c_n).strip()
        except Exception:
            pass

        cds_map = {}
        try:
            cur = conn.cursor()
            cur.execute("SELECT hvc_msisdn, cds_nom FROM hvc_cds_assignments WHERE cds_nom IS NOT NULL")
            for h_m, cds_n in cur.fetchall():
                cds_map[str(h_m).strip()] = str(cds_n).strip()
        except Exception:
            pass

        # 5. Consolidation des lignes pour chaque POS ayant eu une activité nocturne
        # Note : On inclut aussi les POS ayant eu des relevés de rupture de nuit si les transactions ne sont pas chargées
        all_night_msisdns = set(night_pos_dict.keys())
        if not all_night_msisdns and oos_night_map:
            # Fallback si seules les données OOS sont disponibles
            all_night_msisdns = set(oos_night_map.keys()).intersection(ref_msisdns)

        rows = []
        for row in ref_df.itertuples():
            m = str(row.msisdn).strip()
            is_active_night = m in night_pos_dict
            has_oos_night = m in oos_night_map

            if not (is_active_night or has_oos_night):
                continue

            t_data = night_pos_dict.get(m, {})
            vol_nuit = t_data.get("vol_nuit", 0.0)
            nb_tx = t_data.get("nb_tx", 0)
            hours = t_data.get("hours", [])
            last_hour = max(hours) if hours else None
            last_balance = t_data.get("last_balance")

            oos_info = oos_night_map.get(m, {})
            nb_rup_7j = int(oos_info.get("ruptures_nuit_7j", 0))
            nb_rup_we = int(oos_info.get("ruptures_weekend", 0))
            float_matin = last_balance if last_balance is not None else oos_info.get("min_float_nuit", 0.0)

            # Heure d'activité formatée
            if last_hour is not None:
                heure_str = f"{last_hour:02d}h00"
            else:
                heure_str = "04h - 06h (Snapshot)"

            # Badge de classification
            if nb_rup_7j >= 4:
                badge = "🔴 Chronique"
            elif nb_rup_7j >= 2:
                badge = "🟠 Récurrent"
            elif nb_rup_7j == 1:
                badge = "🟡 Occasionnel"
            else:
                badge = "🟢 Résilient"

            commercial_nom = comm_map.get(m, "Non attribué")
            cds_nom = cds_map.get(m, row.dsm_name if pd.notna(row.dsm_name) else "Non attribué")

            rows.append({
                "MSISDN": m,
                "Nom POS": row.full_name or f"POS_{m}",
                "Segment": row.segment_clean,
                "Territoire": row.territory or "N/A",
                "Cluster": row.cluster or "N/A",
                "Quartier": row.quartier or "N/A",
                "Volumétrie Nocturne (FCFA)": int(round(vol_nuit)),
                "Nb Transactions Nuit": nb_tx,
                "Dernière Heure Active": heure_str,
                "Solde Float Actuel (FCFA)": int(round(float_matin or 0.0)),
                "Ruptures Nuit (7j)": nb_rup_7j,
                "Ruptures Week-end": nb_rup_we,
                "Classification": badge,
                "Commercial en charge": commercial_nom,
                "Chef de Secteur (CDS)": cds_nom,
            })

        df_result = pd.DataFrame(rows)
        if df_result.empty:
            return pd.DataFrame()

        # Tri par sévérité : Ruptures Nuit (7j) descendant, puis Volumétrie Nocturne descendante
        return df_result.sort_values(
            ["Ruptures Nuit (7j)", "Volumétrie Nocturne (FCFA)"],
            ascending=[False, False]
        ).reset_index(drop=True)

    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Synthèse Spatiale par Cluster / Quartier
# ---------------------------------------------------------------------------

@st.cache_data(ttl=300, show_spinner=False)
def get_cluster_night_geo_summary(
    df_night_pos: pd.DataFrame,
    segment: str = "Tous",
    zone: str = "Toutes",
    territory: str = "Toutes",
    cluster: str = "Tous",
) -> pd.DataFrame:
    """Agrège les métriques des POS de nuit à l'échelle des clusters pour le rendu cartographique."""
    try:
        conn = get_connection()
    except Exception as exc:
        logger.warning("Connexion base indisponible pour les POS de nuit (%s)", exc)
        return pd.DataFrame()

    try:
        # Référentiel total par cluster avec filtre de segment
        query = "SELECT secteur_cluster AS cluster, zone_territoire AS territory, segment_group FROM referentiel_pos WHERE secteur_cluster IS NOT NULL"
        ref_all = pd.read_sql_query(query, conn)
        ref_all["segment_clean"] = ref_all["segment_group"].apply(_normalize_segment)

        if segment not in (None, "Tous", "Toutes", ""):
            seg_target = _normalize_segment(segment)
            ref_all = ref_all[ref_all["segment_clean"] == seg_target]

        if territory not in (None, "Toutes", "Tous", ""):
            ref_all = ref_all[ref_all["territory"].astype(str).str.strip().str.upper() == str(territory).strip().upper()]

        if cluster not in (None, "Tous", "Toutes", ""):
            ref_all = ref_all[ref_all["cluster"].astype(str).str.strip().str.upper() == str(cluster).strip().upper()]

        ref_counts = ref_all.groupby(["cluster", "territory"]).size().reset_index(name="Total_POS")

        if df_night_pos is None or df_night_pos.empty:
            ref_counts["POS_Nuit"] = 0
            ref_counts["Taux_POS_Nuit"] = 0.0
            ref_counts["POS_Nuit_OOS"] = 0
            ref_counts["Taux_OOS_Nuit"] = 0.0
            night_summary = ref_counts
        else:
            # Agrégation des données POS de nuit
            night_grp = df_night_pos.groupby("Cluster").agg(
                POS_Nuit=("MSISDN", "count"),
                POS_Nuit_OOS=("Ruptures Nuit (7j)", lambda s: (s > 0).sum()),
                Vol_Total_Nuit=("Volumétrie Nocturne (FCFA)", "sum"),
            ).reset_index().rename(columns={"Cluster": "cluster"})

            night_summary = pd.merge(ref_counts, night_grp, on="cluster", how="left")
            night_summary["POS_Nuit"] = night_summary["POS_Nuit"].fillna(0).astype(int)
            night_summary["POS_Nuit_OOS"] = night_summary["POS_Nuit_OOS"].fillna(0).astype(int)
            night_summary["Vol_Total_Nuit"] = night_summary["Vol_Total_Nuit"].fillna(0).astype(int)

            night_summary["Taux_POS_Nuit"] = np.where(
                night_summary["Total_POS"] > 0,
                (night_summary["POS_Nuit"] / night_summary["Total_POS"] * 100.0).round(1),
                0.0
            )
            night_summary["Taux_OOS_Nuit"] = np.where(
                night_summary["POS_Nuit"] > 0,
                (night_summary["POS_Nuit_OOS"] / night_summary["POS_Nuit"] * 100.0).round(1),
                0.0
            )

        # Ajout des coordonnées géographiques
        rows_geo = []
        for row in night_summary.itertuples():
            cl_name = str(row.cluster).strip()
            coords = CLUSTER_COORDINATES.get(cl_name, None)
            if not coords:
                # Approximation autour de Yaoundé pour les clusters non répertoriés
                coords = (YAOUNDE_CENTER[0] + np.random.uniform(-0.04, 0.04), YAOUNDE_CENTER[1] + np.random.uniform(-0.04, 0.04))

            # Détection zone d'hyper-activité nocturne (taux >= 20% ou pôles stratégiques)
            is_hyper = (row.Taux_POS_Nuit >= 20.0) or (cl_name in ("Briquetrie - Grand Messa", "Etoudi", "Bastos", "Essos_Nkolmesseng 1", "Soa"))

            rows_geo.append({
                "Cluster": cl_name,
                "Territoire": row.territory,
                "Total POS": row.Total_POS,
                "POS de Nuit": row.POS_Nuit,
                "Taux POS Nuit (%)": row.Taux_POS_Nuit,
                "POS Nuit en Rupture": row.POS_Nuit_OOS,
                "Taux OOS Nuit (%)": row.Taux_OOS_Nuit,
                "Volume Nocturne (FCFA)": getattr(row, "Vol_Total_Nuit", 0),
                "Latitude": coords[0],
                "Longitude": coords[1],
                "Zone Hyper-Activité": is_hyper,
            })

        return pd.DataFrame(rows_geo).sort_values("Taux POS Nuit (%)", ascending=False).reset_index(drop=True)

    finally:
        conn.close()


@st.cache_data(ttl=300, show_spinner=False)
def get_standard_oos_geo_summary(
    snapshot_date: str,
    segment: str = "Tous",
    zone: str = "Toutes",
    territory: str = "Toutes",
    cluster: str = "Tous",
) -> pd.DataFrame:
    """Agrège le taux OOS d'un snapshot par cluster, avec le référentiel comme dénominateur."""
    from models.oos_model import get_oos_listing
    from models.pos_model import get_all_pos

    ref_all = get_all_pos()
    if ref_all is None or ref_all.empty:
        return pd.DataFrame()

    ref = ref_all.copy()
    msisdn_column = next((column for column in ("agent_msisdn", "msisdn") if column in ref.columns), None)
    if msisdn_column is None or "quartier" not in ref.columns:
        return pd.DataFrame()

    ref["msisdn"] = ref[msisdn_column].astype(str).str.strip()
    ref = ref[~ref["msisdn"].str.upper().isin(("", "NAN", "NONE"))].copy()
    if "segment_group" in ref.columns and segment not in (None, "Tous", "Toutes", ""):
        segment_clean = ref["segment_group"].apply(_normalize_segment)
        ref = ref[segment_clean == _normalize_segment(segment)]
    if "zone" in ref.columns and zone not in (None, "Tous", "Toutes", ""):
        ref = ref[ref["zone"].astype(str).str.strip().str.casefold() == str(zone).strip().casefold()]
    if "territory" in ref.columns:
        ref["territory_group"] = ref["territory"].apply(normalize_territory_name)
        if territory not in (None, "Tous", "Toutes", ""):
            selected_territory = normalize_territory_name(territory)
            ref = ref[ref["territory_group"] == selected_territory]
    else:
        ref["territory_group"] = "N/A"
    if cluster not in (None, "Tous", "Toutes", ""):
        ref = ref[ref["quartier"].astype(str).str.strip().str.casefold() == str(cluster).strip().casefold()]

    if ref.empty:
        return pd.DataFrame()

    ref = ref.drop_duplicates("msisdn").copy()
    ref["cluster"] = ref["quartier"].fillna("N/A").astype(str).str.strip()
    ref["is_oos"] = False

    oos = get_oos_listing(snapshot_date=snapshot_date)
    if oos is not None and not oos.empty and "msisdn" in oos.columns:
        oos_msisdns = set(oos["msisdn"].astype(str).str.strip())
        ref["is_oos"] = ref["msisdn"].isin(oos_msisdns)

    summary = ref.groupby(["cluster", "territory_group"], dropna=False).agg(
        total_pos=("msisdn", "nunique"),
        pos_oos=("is_oos", "sum"),
    ).reset_index()
    summary["taux_oos"] = np.where(
        summary["total_pos"] > 0,
        (summary["pos_oos"] / summary["total_pos"] * 100.0).round(1),
        0.0,
    )

    rows = []
    for row in summary.itertuples(index=False):
        cluster_name = str(row.cluster).strip()
        coords = CLUSTER_COORDINATES.get(cluster_name, YAOUNDE_CENTER)
        rows.append({
            "Cluster": cluster_name,
            "Territoire": row.territory_group,
            "Total POS": int(row.total_pos),
            "POS en Rupture": int(row.pos_oos),
            "Taux OOS (%)": float(row.taux_oos),
            "Snapshot": str(snapshot_date),
            "Latitude": coords[0],
            "Longitude": coords[1],
            "Zone Hyper-Activité": False,
        })

    return pd.DataFrame(rows).sort_values(
        "Taux OOS (%)", ascending=False
    ).reset_index(drop=True)
