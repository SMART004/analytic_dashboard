# models/performance_model.py
"""
Couche d'accès données pour les pages de performance (Tâche 5).

Un seul point d'entrée par segment ("commercial", "pr_caisse", "cds") pour ne
plus dupliquer trois fois la même logique de lecture (cf. cds_perf.py /
pr_caisse_perf.py / perf.py avant fusion). Le filtrage (date, heure, montant,
acteur) est fait en SQL ; seule l'agrégation métier spécifique à chaque
segment (dotations, fenêtres Work Progress, quota HVC) reste au niveau du
controller, sur un volume de lignes déjà réduit.
"""

import logging
import re
import sqlite3
from typing import Any, Literal, Optional

import pandas as pd

from models.db import get_connection
from services.offline_data import get_offline_bundle
from utils.helpers import clean_phone

logger = logging.getLogger(__name__)

Segment = Literal["commercial", "pr_caisse", "cds"]


def _offline_table(name: str) -> Optional[pd.DataFrame]:
    bundle = get_offline_bundle()
    if bundle is None:
        return None
    frame = bundle.tables.get(name)
    return frame.copy() if isinstance(frame, pd.DataFrame) else pd.DataFrame()


def _offline_transactions(segment: Segment) -> Optional[pd.DataFrame]:
    bundle = get_offline_bundle()
    if bundle is None:
        return None
    frame = bundle.transactions.get(segment)
    return frame if isinstance(frame, pd.DataFrame) else pd.DataFrame()


def _offline_actor_frame(segment: Segment) -> pd.DataFrame:
    if segment == "commercial":
        frame = get_commercial_referentiel()
        return frame.rename(columns={
            "ccial_msisdn": "Actor_MSISDN", "nom_ccial": "Actor_Nom",
        })
    if segment == "cds":
        frame = get_cds_referentiel()
        return frame.rename(columns={"cds_msisdn": "Actor_MSISDN", "nom_cds": "Actor_Nom"})
    frame = get_point_relay_referentiel()
    return frame.rename(columns={"msisdn_pr": "Actor_MSISDN", "nom": "Actor_Nom"})

_ACTOR_TABLES: dict[Segment, dict[str, str]] = {
    "commercial": {
        "table": "referentiel_commerciaux",
        "id_col": "ccial_msisdn",
        "name_col": "nom_ccial",
    },
    "cds": {
        "table": "cds_referentiel",
        "id_col": "cds_msisdn",
        "name_col": "nom_cds",
    },
    "pr_caisse": {
        "table": "point_relay_referentiel",
        "id_col": "msisdn_pr",
        "name_col": "nom",
    },
}


def _with_conn(conn: Optional[sqlite3.Connection]):
    """Return (connection, should_close)."""
    if conn is None:
        return get_connection(), True
    return conn, False


def _safe_read_sql(query: str, conn: sqlite3.Connection, params: list[Any]) -> pd.DataFrame:
    """Exécute une requête SQL avec repli automatique sans INDEXED BY si une erreur I/O ou index survient."""
    try:
        return pd.read_sql_query(query, conn, params=params)
    except Exception as exc:
        msg = str(exc).lower()
        if "indexed by" in query.lower() and (
            "disk i/o error" in msg or "no such index" in msg or "operationalerror" in msg
        ):
            logger.warning(
                "Alerte index SQLite sur la requête (%s). Exécution automatique de secours sans INDEXED BY.",
                exc,
            )
            fallback_query = re.sub(r"INDEXED\s+BY\s+\w+", "", query, flags=re.IGNORECASE)
            return pd.read_sql_query(fallback_query, conn, params=params)
        raise


# ---------------------------------------------------------------------------
# Référentiels par segment
# ---------------------------------------------------------------------------

def get_commercial_referentiel(
    zone_centre: Optional[str] = None,
    zone_territoire: Optional[str] = None,
    zone_sa: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """Référentiel commerciaux, filtré au niveau SQL."""
    offline = _offline_table("commercial_referentiel")
    if offline is not None:
        required = ["ccial_msisdn", "nom_ccial", "zone_centre", "zone_territoire", "zone_sa"]
        for column in required:
            if column not in offline.columns:
                offline[column] = None
        if zone_centre and zone_centre not in ("Tous", "Toutes"):
            offline = offline[offline["zone_centre"].astype(str) == zone_centre]
        if zone_territoire and zone_territoire not in ("Tous", "Toutes"):
            offline = offline[offline["zone_territoire"].astype(str) == zone_territoire]
        if zone_sa and zone_sa not in ("Tous", "Toutes"):
            offline = offline[offline["zone_sa"].astype(str) == zone_sa]
        return offline[required].drop_duplicates("ccial_msisdn")
    conn, close = _with_conn(conn)
    try:
        where, params = ["1=1"], []
        if zone_centre and zone_centre not in ("Tous", "Toutes"):
            where.append("zone_centre = ?")
            params.append(zone_centre)
        if zone_territoire and zone_territoire not in ("Tous", "Toutes"):
            where.append("zone_territoire = ?")
            params.append(zone_territoire)
        if zone_sa and zone_sa not in ("Tous", "Toutes"):
            where.append("zone_sa = ?")
            params.append(zone_sa)
        query = f"""
            SELECT ccial_msisdn, nom_ccial, zone_centre, zone_territoire, zone_sa
            FROM referentiel_commerciaux
            WHERE {' AND '.join(where)}
        """
        return pd.read_sql_query(query, conn, params=params)
    finally:
        if close:
            conn.close()


def get_cds_referentiel(conn: Optional[sqlite3.Connection] = None) -> pd.DataFrame:
    """Référentiel CDS (cds_msisdn, nom_cds)."""
    offline = _offline_table("cds_referentiel")
    if offline is not None:
        for column in ("cds_msisdn", "nom_cds"):
            if column not in offline.columns:
                offline[column] = None
        return offline[["cds_msisdn", "nom_cds"]].drop_duplicates("cds_msisdn")
    conn, close = _with_conn(conn)
    try:
        return pd.read_sql_query("SELECT cds_msisdn, nom_cds FROM cds_referentiel", conn)
    finally:
        if close:
            conn.close()


def get_point_relay_referentiel(
    type_point: Optional[str] = None,
    territoire: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """Référentiel Point Relais & Caisses, filtrable par type et territoire."""
    offline = _offline_table("pr_referentiel")
    if offline is not None:
        required = ["msisdn_pr", "nom", "territoire", "localisation", "type_point"]
        for column in required:
            if column not in offline.columns:
                offline[column] = None
        if type_point and type_point not in ("Tous",):
            offline = offline[offline["type_point"].astype(str) == type_point]
        if territoire and territoire not in ("Tous", "Toutes"):
            offline = offline[offline["territoire"].astype(str) == territoire]
        return offline[required].drop_duplicates("msisdn_pr")
    conn, close = _with_conn(conn)
    try:
        where, params = ["1=1"], []
        if type_point and type_point not in ("Tous",):
            where.append("type_point = ?")
            params.append(type_point)
        if territoire and territoire not in ("Tous", "Toutes"):
            where.append("territoire = ?")
            params.append(territoire)
        query = f"""
            SELECT msisdn_pr, nom, territoire, localisation, type_point
            FROM point_relay_referentiel
            WHERE {' AND '.join(where)}
        """
        return pd.read_sql_query(query, conn, params=params)
    finally:
        if close:
            conn.close()


def get_actor_referentiel(segment: Segment, conn: Optional[sqlite3.Connection] = None) -> pd.DataFrame:
    """Référentiel générique par segment, colonnes normalisées (msisdn, nom)."""
    offline = _offline_table({
        "commercial": "commercial_referentiel",
        "cds": "cds_referentiel",
        "pr_caisse": "pr_referentiel",
    }[segment])
    if offline is not None:
        id_col, name_col = _ACTOR_TABLES[segment]["id_col"], _ACTOR_TABLES[segment]["name_col"]
        if id_col not in offline.columns:
            offline[id_col] = None
        if name_col not in offline.columns:
            offline[name_col] = None
        return offline[[id_col, name_col]].rename(columns={id_col: "msisdn", name_col: "nom"})
    conn, close = _with_conn(conn)
    try:
        meta = _ACTOR_TABLES[segment]
        query = f"SELECT {meta['id_col']} AS msisdn, {meta['name_col']} AS nom FROM {meta['table']}"
        return pd.read_sql_query(query, conn)
    finally:
        if close:
            conn.close()


# ---------------------------------------------------------------------------
# Segmentation HVC / Others (issue de referentiel_pos.segment_group)
# ---------------------------------------------------------------------------

def get_hvc_msisdns(conn: Optional[sqlite3.Connection] = None) -> set[str]:
    """MSISDN des POS segment HVC ('1-HVC')."""
    offline = _offline_table("pos_referentiel")
    if offline is not None:
        if not {"agent_msisdn", "segment_group"}.issubset(offline.columns):
            return set()
        mask = offline["segment_group"].astype(str).str.upper().str.contains("HVC", na=False)
        return {phone for phone in offline.loc[mask, "agent_msisdn"].map(clean_phone) if phone}
    conn, close = _with_conn(conn)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT agent_msisdn FROM referentiel_pos "
            "WHERE UPPER(TRIM(segment_group)) LIKE '%HVC%'"
        )
        return {row["agent_msisdn"] for row in cursor.fetchall() if row["agent_msisdn"]}
    finally:
        if close:
            conn.close()


def get_mvc_lvc_msisdns(conn: Optional[sqlite3.Connection] = None) -> set[str]:
    """MSISDN des POS segment MVC/LVC (segment 'Others' des pages perf)."""
    offline = _offline_table("pos_referentiel")
    if offline is not None:
        if not {"agent_msisdn", "segment_group"}.issubset(offline.columns):
            return set()
        mask = offline["segment_group"].astype(str).str.strip().str.upper().isin(
            {"2-MVC", "3-LVC", "MVC", "LVC"}
        )
        return {phone for phone in offline.loc[mask, "agent_msisdn"].map(clean_phone) if phone}
    conn, close = _with_conn(conn)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT agent_msisdn FROM referentiel_pos "
            "WHERE UPPER(TRIM(segment_group)) IN ('2-MVC', '3-LVC', 'MVC', 'LVC')"
        )
        return {row["agent_msisdn"] for row in cursor.fetchall() if row["agent_msisdn"]}
    finally:
        if close:
            conn.close()


# ---------------------------------------------------------------------------
# Quota HVC par CDS
# ---------------------------------------------------------------------------

def get_hvc_quota_by_cds(conn: Optional[sqlite3.Connection] = None) -> pd.DataFrame:
    """
    Quota HVC attribué à chaque CDS : nb_HVC = COUNT(*) des HVC assignés à ce
    CDS dans hvc_cds_assignments. Calculé à la volée, jamais stocké en dur.
    """
    conn, close = _with_conn(conn)
    offline = _offline_table("hvc_cds_assignments")
    if offline is not None:
        if not {"cds_nom", "hvc_msisdn"}.issubset(offline.columns):
            return pd.DataFrame(columns=["nom_cds", "nb_hvc_attribue"])
        return (
            offline.groupby("cds_nom")["hvc_msisdn"]
            .nunique()
            .reset_index(name="nb_hvc_attribue")
            .rename(columns={"cds_nom": "nom_cds"})
        )
    try:
        query = """
            SELECT cds_nom AS nom_cds, COUNT(*) AS nb_hvc_attribue
            FROM hvc_cds_assignments
            GROUP BY cds_nom
        """
        return pd.read_sql_query(query, conn)
    finally:
        if close:
            conn.close()


def get_hvc_cds_assignments(conn: Optional[sqlite3.Connection] = None) -> pd.DataFrame:
    """Détail brut des assignations HVC -> CDS (hvc_msisdn, cds_nom)."""
    offline = _offline_table("hvc_cds_assignments")
    if offline is not None:
        for column in ("hvc_msisdn", "cds_nom"):
            if column not in offline.columns:
                offline[column] = None
        return offline[["hvc_msisdn", "cds_nom"]].dropna(subset=["hvc_msisdn"])
    conn, close = _with_conn(conn)
    try:
        return pd.read_sql_query(
            "SELECT hvc_msisdn, cds_nom FROM hvc_cds_assignments", conn
        )
    finally:
        if close:
            conn.close()


def get_cds_commercial_flows(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    min_amount: Optional[float] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """Montant CDS -> commerciaux et commerciaux distincts servis par CDS."""
    offline = _offline_transactions("cds")
    if offline is not None:
        transactions = get_performance_transactions(
            "cds", start_date=start_date, end_date=end_date,
            tx_types=["Transfer"], min_amount=min_amount,
        )
        commercials = get_commercial_referentiel()
        if transactions.empty or commercials.empty:
            return pd.DataFrame(columns=["Actor_MSISDN", "FD_Commercial", "Ccial_Serve"])
        commercial_numbers = set(commercials["ccial_msisdn"].map(clean_phone).dropna())
        transactions = transactions[transactions["To_clean"].isin(commercial_numbers)]
        return transactions.groupby("Actor_MSISDN").agg(
            FD_Commercial=("Amount", "sum"),
            Ccial_Serve=("To_clean", "nunique"),
        ).reset_index()
    conn, close = _with_conn(conn)
    try:
        where, params = ["t.tx_type = 'Transfer'"], []
        if start_date:
            where.append("t.date_only >= ?")
            params.append(start_date)
        if end_date:
            where.append("t.date_only <= ?")
            params.append(end_date)
        if min_amount is not None:
            where.append("t.amount >= ?")
            params.append(min_amount)

        # Index seek ultra-rapide pour CDS
        cursor = conn.cursor()
        cursor.execute("SELECT cds_msisdn FROM cds_referentiel")
        cds_msisdns = [r[0] for r in cursor.fetchall() if r[0]]
        if cds_msisdns:
            placeholders = ",".join(["?"] * len(cds_msisdns))
            where.append(f"t.from_msisdn IN ({placeholders})")
            params.extend(cds_msisdns)

        query = f"""
            SELECT
                cds.cds_msisdn AS Actor_MSISDN,
                SUM(t.amount) AS FD_Commercial,
                COUNT(DISTINCT c.ccial_msisdn) AS Ccial_Serve
            FROM transactions t INDEXED BY idx_tx_from_date
            INNER JOIN cds_referentiel cds ON t.from_msisdn = cds.cds_msisdn
            INNER JOIN referentiel_commerciaux c ON t.to_msisdn = c.ccial_msisdn
            WHERE {' AND '.join(where)}
            GROUP BY cds.cds_msisdn
        """
        return _safe_read_sql(query, conn, params=params)
    finally:
        if close:
            conn.close()


# ---------------------------------------------------------------------------
# Transactions par segment (filtrage SQL complet : date, heure, montant, acteur)
# ---------------------------------------------------------------------------

def get_performance_transactions(
    segment: Segment,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    hour_start: Optional[int] = None,
    hour_end: Optional[int] = None,
    tx_types: Optional[list[str]] = None,
    min_amount: Optional[float] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """
    Transactions dont l'acteur (From) appartient au référentiel du segment
    demandé, enrichies avec le nom/zone de l'acteur et les infos du POS
    destinataire (segment_group, site). Le filtrage heure n'a de sens que
    pour les segments 'commercial' et 'pr_caisse' (Work Progress) ; il reste
    disponible ici pour 'cds' mais le controller ne doit pas l'exposer côté UI.
    """
    offline = _offline_transactions(segment)
    if offline is not None:
        actors = _offline_actor_frame(segment)
        if offline.empty or actors.empty:
            return pd.DataFrame()
        offline = offline.copy()

        for column, default in (("Date", pd.NaT), ("Date_only", ""), ("Hour", 0), ("Type", ""), ("Amount", 0), ("From_clean", None), ("To_clean", None), ("From_name", ""), ("To_name", "")):
            if column not in offline.columns:
                offline[column] = default
        offline["From_clean"] = offline["From_clean"].map(clean_phone)
        offline["To_clean"] = offline["To_clean"].map(clean_phone)
        offline["Amount"] = pd.to_numeric(offline["Amount"], errors="coerce").fillna(0)
        offline["Hour"] = pd.to_numeric(offline["Hour"], errors="coerce").fillna(0).astype(int)
        if start_date:
            offline = offline[offline["Date_only"].astype(str) >= str(start_date)]
        if end_date:
            offline = offline[offline["Date_only"].astype(str) <= str(end_date)]
        if hour_start is not None and hour_end is not None:
            offline = offline[offline["Hour"].between(hour_start, hour_end)]
        if tx_types:
            offline = offline[offline["Type"].isin(tx_types)]
        if min_amount is not None:
            offline = offline[offline["Amount"] >= min_amount]
        if offline.empty:
            return pd.DataFrame()

        actors["Actor_MSISDN"] = actors["Actor_MSISDN"].map(clean_phone)
        offline = offline.merge(
            actors.dropna(subset=["Actor_MSISDN"]).drop_duplicates("Actor_MSISDN"),
            left_on="From_clean", right_on="Actor_MSISDN", how="inner",
        )
        pos = _offline_table("pos_referentiel")
        if not offline.empty and pos is not None and not pos.empty and "agent_msisdn" in pos.columns:
            pos = pos.copy()
            pos["agent_msisdn"] = pos["agent_msisdn"].map(clean_phone)
            pos = pos.drop_duplicates("agent_msisdn")
            pos_cols = [column for column in ("agent_msisdn", "segment_group", "site_key") if column in pos.columns]
            pos = pos[pos_cols].rename(columns={"segment_group": "POS_Segment", "site_key": "POS_Site_Key"})
            offline = offline.merge(pos, left_on="To_clean", right_on="agent_msisdn", how="left")
        else:
            offline["POS_Segment"] = None
            offline["POS_Site_Key"] = None

        if segment == "commercial":
            offline = offline.rename(columns={"zone_centre": "Zone_Centre", "zone_territoire": "Zone_Territoire", "zone_sa": "Zone_SA"})
        elif segment == "pr_caisse":
            offline = offline.rename(columns={"territoire": "Actor_Territoire", "localisation": "Actor_Localisation", "type_point": "Type_Point"})

        offline["id"] = range(len(offline))
        return offline

    conn, close = _with_conn(conn)
    try:
        meta = _ACTOR_TABLES[segment]
        actor_table, actor_id, actor_name = meta["table"], meta["id_col"], meta["name_col"]

        where, params = ["1=1"], []
        if start_date:
            where.append("t.date_only >= ?")
            params.append(start_date)
        if end_date:
            where.append("t.date_only <= ?")
            params.append(end_date)
        if hour_start is not None and hour_end is not None:
            where.append("t.hour >= ? AND t.hour <= ?")
            params.extend([hour_start, hour_end])
        if tx_types:
            placeholders = ",".join(["?"] * len(tx_types))
            where.append(f"t.tx_type IN ({placeholders})")
            params.extend(tx_types)
        if min_amount is not None:
            where.append("t.amount >= ?")
            params.append(min_amount)

        if segment == "cds":
            cursor = conn.cursor()
            cursor.execute(f"SELECT {actor_id} FROM {actor_table}")
            actor_msisdns = [r[0] for r in cursor.fetchall() if r[0]]
            if actor_msisdns:
                placeholders = ",".join(["?"] * len(actor_msisdns))
                where.append(f"t.from_msisdn IN ({placeholders})")
                params.extend(actor_msisdns)

        extra_cols = ""
        if segment == "pr_caisse":
            extra_cols = ", a.territoire AS Actor_Territoire, a.localisation AS Actor_Localisation, a.type_point AS Type_Point"
        elif segment == "commercial":
            extra_cols = ", a.zone_centre AS Zone_Centre, a.zone_territoire AS Zone_Territoire, a.zone_sa AS Zone_SA"

        idx_clause = "INDEXED BY idx_tx_from_date" if segment == "cds" else ""
        query = f"""
            SELECT
                t.id, t.tx_date AS Date, t.date_only AS Date_only, t.hour AS Hour,
                t.tx_type AS Type, t.amount AS Amount,
                t.from_msisdn AS From_clean, t.to_msisdn AS To_clean,
                a.{actor_id} AS Actor_MSISDN, a.{actor_name} AS Actor_Nom,
                p.segment_group AS POS_Segment, p.site_key AS POS_Site_Key
                {extra_cols}
            FROM transactions t {idx_clause}
            INNER JOIN {actor_table} a ON t.from_msisdn = a.{actor_id}
            LEFT JOIN referentiel_pos p ON t.to_msisdn = p.agent_msisdn
            WHERE {' AND '.join(where)}
        """
        df = _safe_read_sql(query, conn, params=params)
        if not df.empty and "Date" in df.columns:
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        return df
    finally:
        if close:
            conn.close()


def get_dotation_transactions(
    segment: Segment,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    hour_max: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """
    Transactions de dotation reçues par les acteurs du segment (Transfer où
    To = acteur du segment, From = source de dotation quelconque, filtré
    ensuite côté controller selon les catégories d'exclusion pertinentes :
    Master/Caisse -> Commercial ou CDS, Commercial/CDS -> PR).
    """
    offline = _offline_transactions(segment)
    if offline is not None:
        actors = _offline_actor_frame(segment)
        if offline.empty or actors.empty:
            return pd.DataFrame()
        work = offline.copy()
        for column, default in (("To_clean", None), ("From_clean", None), ("Type", ""), ("Date_only", ""), ("Hour", 0), ("Amount", 0), ("Date", pd.NaT)):
            if column not in work.columns:
                work[column] = default
        work["To_clean"] = work["To_clean"].map(clean_phone)
        work["From_clean"] = work["From_clean"].map(clean_phone)
        if start_date:
            work = work[work["Date_only"].astype(str) >= str(start_date)]
        if end_date:
            work = work[work["Date_only"].astype(str) <= str(end_date)]
        if hour_max is not None:
            work = work[pd.to_numeric(work["Hour"], errors="coerce").fillna(0) < hour_max]
        work = work[work["Type"].astype(str).str.lower().eq("transfer")]
        actors["Actor_MSISDN"] = actors["Actor_MSISDN"].map(clean_phone)
        work = work.merge(
            actors.dropna(subset=["Actor_MSISDN"]).drop_duplicates("Actor_MSISDN"),
            left_on="To_clean", right_on="Actor_MSISDN", how="inner",
        )
        work["id"] = range(len(work))
        return work
    conn, close = _with_conn(conn)
    try:
        meta = _ACTOR_TABLES[segment]
        actor_table, actor_id, actor_name = meta["table"], meta["id_col"], meta["name_col"]

        where, params = ["t.tx_type = 'Transfer'"], []
        if start_date:
            where.append("t.date_only >= ?")
            params.append(start_date)
        if end_date:
            where.append("t.date_only <= ?")
            params.append(end_date)
        if hour_max is not None:
            where.append("t.hour < ?")
            params.append(hour_max)

        if segment == "cds":
            cursor = conn.cursor()
            cursor.execute(f"SELECT {actor_id} FROM {actor_table}")
            actor_msisdns = [r[0] for r in cursor.fetchall() if r[0]]
            if actor_msisdns:
                placeholders = ",".join(["?"] * len(actor_msisdns))
                where.append(f"t.to_msisdn IN ({placeholders})")
                params.extend(actor_msisdns)

        idx_clause = "INDEXED BY idx_tx_to_date" if segment == "cds" else ""
        query = f"""
            SELECT
                t.id, t.tx_date AS Date, t.date_only AS Date_only, t.hour AS Hour,
                t.amount AS Amount, t.from_msisdn AS From_clean, t.to_msisdn AS To_clean,
                a.{actor_id} AS Actor_MSISDN, a.{actor_name} AS Actor_Nom
            FROM transactions t {idx_clause}
            INNER JOIN {actor_table} a ON t.to_msisdn = a.{actor_id}
            WHERE {' AND '.join(where)}
        """
        df = _safe_read_sql(query, conn, params=params)
        if not df.empty and "Date" in df.columns:
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        return df
    finally:
        if close:
            conn.close()


def get_float_up_transactions(
    segment: Segment,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    hour_start: Optional[int] = None,
    hour_end: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """
    Transactions de Float Up (retour de float / délestage) émises par les acteurs du segment:
    - Commerciaux -> Masters
    - CDS -> Masters
    - Point Relais -> Masters ou Commerciaux (Caisses = 0 / pas de retour)
    """
    offline = _offline_transactions(segment)
    if offline is not None:
        actors = _offline_actor_frame(segment)
        exclusions = _offline_table("exclusions")
        if offline.empty or actors.empty:
            return pd.DataFrame()
        work = offline.copy()
        for column, default in (("To_clean", None), ("From_clean", None), ("Type", ""), ("Date_only", ""), ("Hour", 0), ("Amount", 0)):
            if column not in work.columns:
                work[column] = default
        work["To_clean"] = work["To_clean"].map(clean_phone)
        work["From_clean"] = work["From_clean"].map(clean_phone)
        actors["Actor_MSISDN"] = actors["Actor_MSISDN"].map(clean_phone)
        work = work.merge(
            actors.dropna(subset=["Actor_MSISDN"]).drop_duplicates("Actor_MSISDN"),
            left_on="From_clean", right_on="Actor_MSISDN", how="inner",
        )
        work = work[work["Type"].astype(str).str.lower().eq("transfer")]
        if start_date:
            work = work[work["Date_only"].astype(str) >= str(start_date)]
        if end_date:
            work = work[work["Date_only"].astype(str) <= str(end_date)]
        if hour_start is not None:
            work = work[pd.to_numeric(work["Hour"], errors="coerce").fillna(0) >= hour_start]
        if hour_end is not None:
            work = work[pd.to_numeric(work["Hour"], errors="coerce").fillna(0) <= hour_end]

        categories = {"master"}
        targets: set[str] = set()
        if segment == "pr_caisse":
            categories.add("commercial")
            work = work[work.get("type_point", pd.Series(index=work.index, dtype="object")) == "Point Relais"]
            commercials = get_commercial_referentiel()
            if not commercials.empty:
                targets.update(commercials["ccial_msisdn"].map(clean_phone).dropna())
        if exclusions is not None and not exclusions.empty and {"category", "msisdn"}.issubset(exclusions.columns):
            targets.update(
                exclusions.loc[exclusions["category"].isin(categories), "msisdn"]
                .map(clean_phone).dropna()
            )
        work = work[work["To_clean"].isin(targets)].copy()
        work["id"] = range(len(work))
        return work
    conn, close = _with_conn(conn)
    try:
        meta = _ACTOR_TABLES[segment]
        actor_table, actor_id, actor_name = meta["table"], meta["id_col"], meta["name_col"]

        where, params = ["LOWER(t.tx_type) = 'transfer'"], []
        if start_date:
            where.append("t.date_only >= ?")
            params.append(start_date)
        if end_date:
            where.append("t.date_only <= ?")
            params.append(end_date)
        if hour_start is not None:
            where.append("t.hour >= ?")
            params.append(hour_start)
        if hour_end is not None:
            where.append("t.hour <= ?")
            params.append(hour_end)

        if segment in ("commercial", "cds"):
            # Commerciaux et CDS retournent aux masters
            where.append(
                "t.to_msisdn IN (SELECT msisdn FROM exclusions_reference WHERE category = 'master')"
            )
        elif segment == "pr_caisse":
            # Point relais uniquement (caisses ne retournent pas)
            # Retournent chez les masters ou commerciaux
            where.append("a.type_point = 'Point Relais'")
            where.append(
                """
                (
                    t.to_msisdn IN (SELECT msisdn FROM exclusions_reference WHERE category = 'master')
                    OR t.to_msisdn IN (SELECT ccial_msisdn FROM referentiel_commerciaux)
                    OR t.to_msisdn IN (SELECT msisdn FROM exclusions_reference WHERE category = 'commercial')
                )
                """
            )

        query = f"""
            SELECT
                t.id, t.tx_date AS Date, t.date_only AS Date_only, t.hour AS Hour,
                t.amount AS Amount, t.from_msisdn AS From_clean, t.to_msisdn AS To_clean,
                a.{actor_id} AS Actor_MSISDN, a.{actor_name} AS Actor_Nom
            FROM transactions t
            INNER JOIN {actor_table} a ON t.from_msisdn = a.{actor_id}
            WHERE {' AND '.join(where)}
        """
        df = pd.read_sql_query(query, conn, params=params)
        if not df.empty and "Date" in df.columns:
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        return df
    finally:
        if close:
            conn.close()


def get_performance_filter_options(
    segment: Segment,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, Any]:
    """Bornes de dates et valeurs de filtres disponibles pour un segment."""
    offline = _offline_transactions(segment)
    if offline is not None:
        actors = _offline_actor_frame(segment)
        actor_numbers = set(actors.get("Actor_MSISDN", pd.Series(dtype="object")).map(clean_phone).dropna())
        work = offline.copy()
        if "From_clean" in work.columns:
            work["From_clean"] = work["From_clean"].map(clean_phone)
            work = work[work["From_clean"].isin(actor_numbers)]
        dates = work.get("Date_only", pd.Series(dtype="object")).dropna().astype(str)
        options: dict[str, Any] = {
            "min_date": dates.min() if not dates.empty else None,
            "max_date": dates.max() if not dates.empty else None,
        }
        if segment == "commercial":
            ref = get_commercial_referentiel()
            options["zone_territoire"] = sorted(ref["zone_territoire"].dropna().astype(str).unique())
            options["zone_sa"] = sorted(ref["zone_sa"].dropna().astype(str).unique())
        elif segment == "pr_caisse":
            ref = get_point_relay_referentiel()
            options["territoire"] = sorted(ref["territoire"].dropna().astype(str).unique())
        return options
    conn, close = _with_conn(conn)
    try:
        meta = _ACTOR_TABLES[segment]
        actor_table, actor_id = meta["table"], meta["id_col"]

        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT MIN(t.date_only) AS min_date, MAX(t.date_only) AS max_date
            FROM transactions t
            INNER JOIN {actor_table} a ON t.from_msisdn = a.{actor_id}
            """
        )
        row = cursor.fetchone()

        options: dict[str, Any] = {
            "min_date": row["min_date"] if row else None,
            "max_date": row["max_date"] if row else None,
        }

        if segment == "commercial":
            cursor.execute("SELECT DISTINCT zone_territoire FROM referentiel_commerciaux WHERE zone_territoire IS NOT NULL")
            options["zone_territoire"] = sorted({r["zone_territoire"] for r in cursor.fetchall() if r["zone_territoire"]})
            cursor.execute("SELECT DISTINCT zone_sa FROM referentiel_commerciaux WHERE zone_sa IS NOT NULL")
            options["zone_sa"] = sorted({r["zone_sa"] for r in cursor.fetchall() if r["zone_sa"]})
        elif segment == "pr_caisse":
            cursor.execute("SELECT DISTINCT territoire FROM point_relay_referentiel WHERE territoire IS NOT NULL")
            options["territoire"] = sorted({r["territoire"] for r in cursor.fetchall() if r["territoire"]})

        return options
    finally:
        if close:
            conn.close()
