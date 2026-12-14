# models/oos_model.py
import sqlite3
import pandas as pd
from typing import Optional, List
import streamlit as st
from models.db import get_connection
from services.offline_data import get_offline_bundle


def _offline_oos_frame() -> pd.DataFrame | None:
    bundle = get_offline_bundle()
    if bundle is None:
        return None
    frame = bundle.tables.get("oos_history", pd.DataFrame()).copy()
    pos = bundle.tables.get("pos_referentiel", pd.DataFrame())
    if not frame.empty and not pos.empty and "agent_msisdn" in pos.columns:
        columns = [column for column in ("agent_msisdn", "zone_sa") if column in pos.columns]
        mapping = pos[columns].drop_duplicates("agent_msisdn").rename(
            columns={"agent_msisdn": "msisdn", "zone_sa": "_ref_zone_sa"}
        )
        frame = frame.merge(mapping, on="msisdn", how="left")
        if "zone_sa" in frame.columns:
            frame["zone_sa"] = frame["zone_sa"].fillna(frame["_ref_zone_sa"])
        else:
            frame["zone_sa"] = frame["_ref_zone_sa"]
        frame = frame.drop(columns=["_ref_zone_sa"], errors="ignore")
    return frame


def _filter_offline_oos(
    frame: pd.DataFrame,
    snapshot_date: Optional[str] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    zone: Optional[str] = None,
    zone_sa: Optional[str] = None,
    territory: Optional[str] = None,
    cluster: Optional[str] = None,
    segment_group: Optional[str] = None,
    sitename: Optional[str] = None,
    is_oos: Optional[int] = None,
    hour_min: Optional[int] = None,
    hour_max: Optional[int] = None,
) -> pd.DataFrame:
    if frame.empty:
        return frame
    result = frame.copy()
    timestamps = pd.to_datetime(result["snapshot_date"], errors="coerce")
    if snapshot_date:
        result = result[result["snapshot_date"].astype(str) == str(snapshot_date)]
        timestamps = pd.to_datetime(result["snapshot_date"], errors="coerce")
    if date_start:
        result = result[timestamps >= pd.to_datetime(date_start)]
        timestamps = pd.to_datetime(result["snapshot_date"], errors="coerce")
    if date_end:
        end = pd.to_datetime(date_end)
        if len(str(date_end)) <= 10:
            end = end + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
        result = result[timestamps <= end]
        timestamps = pd.to_datetime(result["snapshot_date"], errors="coerce")
    for column, selected in (("zone", zone), ("zone_sa", zone_sa), ("territory", territory), ("cluster", cluster), ("segment_group", segment_group)):
        if selected and selected not in ("Tous", "Toutes", "") and column in result.columns:
            result = result[result[column].astype(str).str.casefold() == str(selected).casefold()]
            timestamps = pd.to_datetime(result["snapshot_date"], errors="coerce")
    if sitename and sitename not in ("Tous", "Toutes") and "site_key" in result.columns:
        result = result[result["site_key"].astype(str) == str(sitename)]
        timestamps = pd.to_datetime(result["snapshot_date"], errors="coerce")
    if is_oos is not None and "is_oos" in result.columns:
        result = result[pd.to_numeric(result["is_oos"], errors="coerce").fillna(0).astype(int) == is_oos]
    if hour_min is not None or hour_max is not None:
        hours = timestamps.dt.hour
        result = result[hours.between(0 if hour_min is None else hour_min, 23 if hour_max is None else hour_max)]
    result = result.copy()
    result["sitename"] = result.get("site_key", pd.Series("", index=result.index))
    result["locality"] = result["sitename"]
    return result.reset_index(drop=True)


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_oos_filter_options() -> dict:
    conn = get_connection()
    try:
        cursor = conn.cursor()

        def distinct(col: str) -> list[str]:
            cursor.execute(
                f"SELECT DISTINCT {col} FROM listing_oos WHERE {col} IS NOT NULL AND {col} <> ''"
            )
            return sorted({str(r[0]).strip() for r in cursor.fetchall() if r[0]})

        cursor.execute("SELECT MAX(snapshot_date) AS latest, MIN(snapshot_date) AS earliest FROM listing_oos")
        row = cursor.fetchone()

        cursor.execute("SELECT DISTINCT zone_sa FROM referentiel_pos WHERE zone_sa IS NOT NULL AND zone_sa <> ''")
        zone_sa_list = sorted({str(r[0]).strip() for r in cursor.fetchall() if r[0]})

        latest_val = row["latest"] if row else None
        earliest_val = row["earliest"] if row else None

        min_date = earliest_val[:10] if earliest_val and len(earliest_val) >= 10 else None
        max_date = latest_val[:10] if latest_val and len(latest_val) >= 10 else None

        return {
            "latest_snapshot_date": latest_val,
            "min_date": min_date,
            "max_date": max_date,
            "zone": distinct("zone"),
            "territory": distinct("territory"),
            "cluster": distinct("cluster"),
            "zone_sa": zone_sa_list,
            "segment_group": distinct("segment_group"),
        }
    finally:
        conn.close()


def get_oos_filter_options(conn: Optional[sqlite3.Connection] = None) -> dict:
    """Dernier snapshot disponible + listes de filtres geo/segment/SA pour la vue OOS."""
    offline = _offline_oos_frame()
    if offline is not None:
        snapshots = offline["snapshot_date"].dropna().astype(str) if "snapshot_date" in offline.columns else pd.Series(dtype=str)
        distinct = lambda column: sorted(offline[column].dropna().astype(str).str.strip().loc[lambda values: values.ne("")].unique().tolist()) if column in offline.columns else []
        return {
            "latest_snapshot_date": snapshots.max() if not snapshots.empty else None,
            "min_date": snapshots.min()[:10] if not snapshots.empty else None,
            "max_date": snapshots.max()[:10] if not snapshots.empty else None,
            "zone": distinct("zone"),
            "territory": distinct("territory"),
            "cluster": distinct("cluster"),
            "zone_sa": distinct("zone_sa"),
            "segment_group": distinct("segment_group"),
        }
    if conn is None:
        return _fetch_oos_filter_options()
    cursor = conn.cursor()

    def distinct(col: str) -> list[str]:
        cursor.execute(
            f"SELECT DISTINCT {col} FROM listing_oos WHERE {col} IS NOT NULL AND {col} <> ''"
        )
        return sorted({str(r[0]).strip() for r in cursor.fetchall() if r[0]})

    cursor.execute("SELECT MAX(snapshot_date) AS latest, MIN(snapshot_date) AS earliest FROM listing_oos")
    row = cursor.fetchone()

    cursor.execute("SELECT DISTINCT zone_sa FROM referentiel_pos WHERE zone_sa IS NOT NULL AND zone_sa <> ''")
    zone_sa_list = sorted({str(r[0]).strip() for r in cursor.fetchall() if r[0]})

    latest_val = row["latest"] if row else None
    earliest_val = row["earliest"] if row else None

    min_date = earliest_val[:10] if earliest_val and len(earliest_val) >= 10 else None
    max_date = latest_val[:10] if latest_val and len(latest_val) >= 10 else None

    return {
        "latest_snapshot_date": latest_val,
        "min_date": min_date,
        "max_date": max_date,
        "zone": distinct("zone"),
        "territory": distinct("territory"),
        "cluster": distinct("cluster"),
        "zone_sa": zone_sa_list,
        "segment_group": distinct("segment_group"),
    }


@st.cache_data(ttl=300, show_spinner=False)
def _fetch_oos_listing(
    snapshot_date: Optional[str] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    zone: Optional[str] = None,
    zone_sa: Optional[str] = None,
    territory: Optional[str] = None,
    cluster: Optional[str] = None,
    segment_group: Optional[str] = None,
    sitename: Optional[str] = None,
    is_oos: Optional[int] = None,
    hour_min: Optional[int] = None,
    hour_max: Optional[int] = None,
) -> pd.DataFrame:
    conn = get_connection()
    try:
        where_clauses = ["1=1"]
        params = []

        if snapshot_date:
            where_clauses.append("l.snapshot_date = ?")
            params.append(snapshot_date)
        if date_start:
            start_str = str(date_start) if len(str(date_start)) > 10 else f"{date_start} 00:00:00"
            where_clauses.append("l.snapshot_date >= ?")
            params.append(start_str)
        if date_end:
            end_str = str(date_end) if len(str(date_end)) > 10 else f"{date_end} 23:59:59"
            where_clauses.append("l.snapshot_date <= ?")
            params.append(end_str)
        if (hour_min is not None and hour_min > 0) or (hour_max is not None and hour_max < 23):
            h_min = 0 if hour_min is None else int(hour_min)
            h_max = 23 if hour_max is None else int(hour_max)
            where_clauses.append("CAST(SUBSTR(l.snapshot_date, 12, 2) AS INTEGER) BETWEEN ? AND ?")
            params.extend([h_min, h_max])
        if zone and zone not in ("Tous", "Toutes"):
            where_clauses.append("l.zone = ?")
            params.append(zone)
        has_zone_sa = bool(zone_sa and zone_sa not in ("Tous", "Toutes"))
        if has_zone_sa:
            where_clauses.append("p.zone_sa = ?")
            params.append(zone_sa)
        if territory and territory not in ("Tous", "Toutes"):
            where_clauses.append("l.territory = ?")
            params.append(territory)
        if cluster and cluster not in ("Tous", "Toutes"):
            where_clauses.append("l.cluster = ?")
            params.append(cluster)
        if sitename and sitename not in ("Tous", "Toutes"):
            where_clauses.append("(s.sitename = ? OR l.site_key = ?)")
            params.extend([sitename, sitename])
        if segment_group and segment_group not in ("Tous", "Toutes"):
            where_clauses.append("l.segment_group = ?")
            params.append(segment_group)
        if is_oos is not None:
            where_clauses.append("l.is_oos = ?")
            params.append(is_oos)

        where_str = " AND ".join(where_clauses)
        sa_join = """
        LEFT JOIN (
            SELECT agent_msisdn, MAX(zone_sa) AS zone_sa
            FROM referentiel_pos
            GROUP BY agent_msisdn
        ) p ON l.msisdn = p.agent_msisdn
        """ if has_zone_sa else ""
        sa_col = "p.zone_sa AS zone_sa" if has_zone_sa else "NULL AS zone_sa"

        query = f"""
        SELECT l.msisdn, l.day_target, l.float_amount, l.oos_pct, l.is_oos, l.last_trx_time,
               l.site_key, COALESCE(s.sitename, l.site_key) AS sitename, COALESCE(s.sitename, l.site_key) AS locality,
               l.cluster, l.territory, l.zone, {sa_col}, l.segment_group, l.snapshot_date
        FROM listing_oos l
        LEFT JOIN sites s ON l.site_key = s.site_key
        {sa_join}
        WHERE {where_str}
        """
        df = pd.read_sql_query(query, conn, params=params)
        if "snapshot_date" in df.columns and ((hour_min is not None and hour_min > 0) or (hour_max is not None and hour_max < 23)):
            h_min = 0 if hour_min is None else int(hour_min)
            h_max = 23 if hour_max is None else int(hour_max)
            s_hours = pd.to_datetime(df["snapshot_date"], errors="coerce").dt.hour
            if s_hours.notna().any():
                df = df[s_hours.between(h_min, h_max)].reset_index(drop=True)
        return df
    finally:
        conn.close()


def get_latest_snapshot_in_range(
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    hour_min: int = 0,
    hour_max: int = 23,
) -> Optional[str]:
    """Trouve le snapshot le plus récent correspondant à la plage de dates et d'heures."""
    offline = _offline_oos_frame()
    if offline is not None:
        filtered = _filter_offline_oos(
            offline, date_start=date_start, date_end=date_end,
            hour_min=hour_min, hour_max=hour_max,
        )
        snapshots = filtered["snapshot_date"].dropna().astype(str) if "snapshot_date" in filtered.columns else pd.Series(dtype=str)
        return snapshots.max() if not snapshots.empty else None
    conn = get_connection()
    try:
        where = ["1=1"]
        params = []
        if date_start:
            s_start = str(date_start) if len(str(date_start)) > 10 else f"{date_start} 00:00:00"
            where.append("snapshot_date >= ?")
            params.append(s_start)
        if date_end:
            s_end = str(date_end) if len(str(date_end)) > 10 else f"{date_end} 23:59:59"
            where.append("snapshot_date <= ?")
            params.append(s_end)
        if hour_min > 0 or hour_max < 23:
            where.append("CAST(SUBSTR(snapshot_date, 12, 2) AS INTEGER) BETWEEN ? AND ?")
            params.extend([hour_min, hour_max])
        cursor = conn.cursor()
        cursor.execute(f"SELECT MAX(snapshot_date) FROM listing_oos WHERE {' AND '.join(where)}", params)
        row = cursor.fetchone()
        return row[0] if row and row[0] else None
    except Exception:
        return None
    finally:
        conn.close()


def get_oos_listing(
    snapshot_date: Optional[str] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    zone: Optional[str] = None,
    zone_sa: Optional[str] = None,
    territory: Optional[str] = None,
    cluster: Optional[str] = None,
    segment_group: Optional[str] = None,
    sitename: Optional[str] = None,
    is_oos: Optional[int] = None,
    hour_min: Optional[int] = None,
    hour_max: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> pd.DataFrame:
    """Récupère les données listing_oos avec enrichissement du nom de site (sitename/locality)."""
    offline = _offline_oos_frame()
    if offline is not None:
        return _filter_offline_oos(
            offline, snapshot_date=snapshot_date, date_start=date_start,
            date_end=date_end, zone=zone, zone_sa=zone_sa,
            territory=territory, cluster=cluster, segment_group=segment_group,
            sitename=sitename, is_oos=is_oos, hour_min=hour_min, hour_max=hour_max,
        )
    if conn is None:
        return _fetch_oos_listing(
            snapshot_date=snapshot_date,
            date_start=date_start,
            date_end=date_end,
            zone=zone,
            zone_sa=zone_sa,
            territory=territory,
            cluster=cluster,
            segment_group=segment_group,
            sitename=sitename,
            is_oos=is_oos,
            hour_min=hour_min,
            hour_max=hour_max,
        )
    where_clauses = ["1=1"]
    params = []

    if snapshot_date:
        where_clauses.append("l.snapshot_date = ?")
        params.append(snapshot_date)
    if date_start:
        start_str = str(date_start) if len(str(date_start)) > 10 else f"{date_start} 00:00:00"
        where_clauses.append("l.snapshot_date >= ?")
        params.append(start_str)
    if date_end:
        end_str = str(date_end) if len(str(date_end)) > 10 else f"{date_end} 23:59:59"
        where_clauses.append("l.snapshot_date <= ?")
        params.append(end_str)
    if (hour_min is not None and hour_min > 0) or (hour_max is not None and hour_max < 23):
        h_min = 0 if hour_min is None else int(hour_min)
        h_max = 23 if hour_max is None else int(hour_max)
        where_clauses.append("CAST(SUBSTR(l.snapshot_date, 12, 2) AS INTEGER) BETWEEN ? AND ?")
        params.extend([h_min, h_max])
    if zone and zone not in ("Tous", "Toutes"):
        where_clauses.append("l.zone = ?")
        params.append(zone)
    has_zone_sa = bool(zone_sa and zone_sa not in ("Tous", "Toutes"))
    if has_zone_sa:
        where_clauses.append("p.zone_sa = ?")
        params.append(zone_sa)
    if territory and territory not in ("Tous", "Toutes"):
        where_clauses.append("l.territory = ?")
        params.append(territory)
    if cluster and cluster not in ("Tous", "Toutes"):
        where_clauses.append("l.cluster = ?")
        params.append(cluster)
    if sitename and sitename not in ("Tous", "Toutes"):
        where_clauses.append("(s.sitename = ? OR l.site_key = ?)")
        params.extend([sitename, sitename])
    if segment_group and segment_group not in ("Tous", "Toutes"):
        where_clauses.append("l.segment_group = ?")
        params.append(segment_group)
    if is_oos is not None:
        where_clauses.append("l.is_oos = ?")
        params.append(is_oos)

    where_str = " AND ".join(where_clauses)
    sa_join = """
    LEFT JOIN (
        SELECT agent_msisdn, MAX(zone_sa) AS zone_sa
        FROM referentiel_pos
        GROUP BY agent_msisdn
    ) p ON l.msisdn = p.agent_msisdn
    """ if has_zone_sa else ""
    sa_col = "p.zone_sa AS zone_sa" if has_zone_sa else "NULL AS zone_sa"

    query = f"""
    SELECT l.msisdn, l.day_target, l.float_amount, l.oos_pct, l.is_oos, l.last_trx_time,
           l.site_key, COALESCE(s.sitename, l.site_key) AS sitename, COALESCE(s.sitename, l.site_key) AS locality,
           l.cluster, l.territory, l.zone, {sa_col}, l.segment_group, l.snapshot_date
    FROM listing_oos l
    LEFT JOIN sites s ON l.site_key = s.site_key
    {sa_join}
    WHERE {where_str}
    """
    df = pd.read_sql_query(query, conn, params=params)
    if "snapshot_date" in df.columns and ((hour_min is not None and hour_min > 0) or (hour_max is not None and hour_max < 23)):
        h_min = 0 if hour_min is None else int(hour_min)
        h_max = 23 if hour_max is None else int(hour_max)
        s_hours = pd.to_datetime(df["snapshot_date"], errors="coerce").dt.hour
        if s_hours.notna().any():
            df = df[s_hours.between(h_min, h_max)].reset_index(drop=True)
    return df


@st.cache_data(ttl=300, show_spinner=False)
def get_oos_average_frequency(
    zone: Optional[str] = None,
    territory: Optional[str] = None,
    cluster: Optional[str] = None,
    zone_sa: Optional[str] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
) -> float:
    """Calcule la fréquence OOS moyenne directement via SQLite sans charger les lignes en RAM."""
    offline = _offline_oos_frame()
    if offline is not None:
        filtered = _filter_offline_oos(
            offline, date_start=date_start, date_end=date_end,
            zone=zone, zone_sa=zone_sa, territory=territory, cluster=cluster,
        )
        if filtered.empty:
            return 0.0
        counts = filtered.groupby("msisdn")["snapshot_date"].nunique()
        return round(float(counts.mean()), 1) if not counts.empty else 0.0
    conn = get_connection()
    try:
        where_clauses = ["1=1"]
        params = []
        if date_start:
            start_str = str(date_start) if len(str(date_start)) > 10 else f"{date_start} 00:00:00"
            where_clauses.append("snapshot_date >= ?")
            params.append(start_str)
        if date_end:
            end_str = str(date_end) if len(str(date_end)) > 10 else f"{date_end} 23:59:59"
            where_clauses.append("snapshot_date <= ?")
            params.append(end_str)
        if zone and zone not in ("Tous", "Toutes"):
            where_clauses.append("zone = ?")
            params.append(zone)
        if territory and territory not in ("Tous", "Toutes"):
            where_clauses.append("territory = ?")
            params.append(territory)
        if cluster and cluster not in ("Tous", "Toutes"):
            where_clauses.append("cluster = ?")
            params.append(cluster)

        where_str = " AND ".join(where_clauses)
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT AVG(cnt) FROM (SELECT COUNT(DISTINCT snapshot_date) as cnt FROM listing_oos WHERE {where_str} GROUP BY msisdn)",
            params
        )
        row = cursor.fetchone()
        return round(float(row[0]), 1) if row and row[0] is not None else 0.0
    except Exception:
        return 0.0
    finally:
        conn.close()


@st.cache_data(ttl=300, show_spinner=False)
def get_oos_progression_series(
    zone: Optional[str] = None,
    territory: Optional[str] = None,
    cluster: Optional[str] = None,
    segment_group: Optional[str] = None,
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
    hour_min: Optional[int] = None,
    hour_max: Optional[int] = None,
) -> pd.DataFrame:
    """Agrégation horaire ultra-rapide directement en SQLite pour la série temporelle de progression."""
    offline = _offline_oos_frame()
    if offline is not None:
        filtered = _filter_offline_oos(
            offline, date_start=date_start, date_end=date_end,
            zone=zone, territory=territory, cluster=cluster,
            segment_group=segment_group, hour_min=hour_min, hour_max=hour_max,
        )
        if filtered.empty:
            return pd.DataFrame(columns=["d", "h", "nb"])
        timestamps = pd.to_datetime(filtered["snapshot_date"], errors="coerce")
        filtered = filtered.assign(d=timestamps.dt.strftime("%Y-%m-%d"), h=timestamps.dt.hour)
        return filtered.groupby(["d", "h"])["msisdn"].nunique().reset_index(name="nb").sort_values(["d", "h"])
    conn = get_connection()
    try:
        where_clauses = ["1=1"]
        params = []
        if date_start:
            start_str = str(date_start) if len(str(date_start)) > 10 else f"{date_start} 00:00:00"
            where_clauses.append("snapshot_date >= ?")
            params.append(start_str)
        if date_end:
            end_str = str(date_end) if len(str(date_end)) > 10 else f"{date_end} 23:59:59"
            where_clauses.append("snapshot_date <= ?")
            params.append(end_str)
        if (hour_min is not None and hour_min > 0) or (hour_max is not None and hour_max < 23):
            h_min = 0 if hour_min is None else int(hour_min)
            h_max = 23 if hour_max is None else int(hour_max)
            where_clauses.append("CAST(SUBSTR(snapshot_date, 12, 2) AS INTEGER) BETWEEN ? AND ?")
            params.extend([h_min, h_max])
        if zone and zone not in ("Tous", "Toutes"):
            where_clauses.append("zone = ?")
            params.append(zone)
        if territory and territory not in ("Tous", "Toutes"):
            where_clauses.append("territory = ?")
            params.append(territory)
        if cluster and cluster not in ("Tous", "Toutes"):
            where_clauses.append("cluster = ?")
            params.append(cluster)
        if segment_group and segment_group not in ("Tous", "Toutes", ""):
            where_clauses.append("segment_group = ?")
            params.append(segment_group)

        where_str = " AND ".join(where_clauses)
        query = f"""
        SELECT SUBSTR(snapshot_date, 1, 10) as d,
               CAST(SUBSTR(snapshot_date, 12, 2) AS INTEGER) as h,
               COUNT(DISTINCT msisdn) as nb
        FROM listing_oos
        WHERE {where_str}
        GROUP BY d, h
        ORDER BY d, h
        """
        return pd.read_sql_query(query, conn, params=params)
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


@st.cache_data(ttl=120, show_spinner=False)
def get_hvc_frequently_oos_data(
    zone: Optional[str] = None,
    territory: Optional[str] = None,
    cluster: Optional[str] = None,
    min_snapshots: int = 2,
) -> pd.DataFrame:
    """Agrège les POS HVC fréquemment en rupture directement en base SQLite."""
    offline = _offline_oos_frame()
    if offline is not None:
        filtered = _filter_offline_oos(offline, zone=zone, territory=territory, cluster=cluster)
        if filtered.empty or "segment_group" not in filtered.columns:
            return pd.DataFrame()
        filtered = filtered[filtered["segment_group"].astype(str).str.upper().str.contains("HVC", na=False)]
        if filtered.empty:
            return pd.DataFrame()
        grouped = filtered.groupby("msisdn").agg(
            nb_snapshots_oos=("snapshot_date", "nunique"),
            pct_oos_moy=("oos_pct", "mean"),
            last_snapshot_date=("snapshot_date", "max"),
            territory=("territory", "last"),
            cluster=("cluster", "last"),
            segment_group=("segment_group", "last"),
        ).reset_index()
        grouped["pct_oos_moy"] = grouped["pct_oos_moy"].round(1)
        return grouped[grouped["nb_snapshots_oos"] >= min_snapshots].sort_values(
            ["nb_snapshots_oos", "pct_oos_moy"], ascending=[False, False]
        ).reset_index(drop=True)
    conn = get_connection()
    try:
        where_clauses = ["UPPER(segment_group) LIKE '%HVC%'"]
        params = []
        if zone and zone not in ("Tous", "Toutes"):
            where_clauses.append("zone = ?")
            params.append(zone)
        if territory and territory not in ("Tous", "Toutes"):
            where_clauses.append("territory = ?")
            params.append(territory)
        if cluster and cluster not in ("Tous", "Toutes"):
            where_clauses.append("cluster = ?")
            params.append(cluster)

        where_str = " AND ".join(where_clauses)
        params.append(min_snapshots)
        query = f"""
        SELECT msisdn,
               COUNT(DISTINCT COALESCE(last_trx_time, snapshot_date)) AS nb_snapshots_oos,
               ROUND(AVG(oos_pct), 1) AS pct_oos_moy,
               MAX(snapshot_date) AS last_snapshot_date,
               territory, cluster, segment_group
        FROM listing_oos
        WHERE {where_str}
        GROUP BY msisdn
        HAVING nb_snapshots_oos >= ?
        ORDER BY nb_snapshots_oos DESC, pct_oos_moy DESC
        """
        return pd.read_sql_query(query, conn, params=params)
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def get_oos_history_for_msisdns(
    msisdns: list[str],
    date_start: Optional[str] = None,
    date_end: Optional[str] = None,
) -> pd.DataFrame:
    """Charge l'historique de snapshots UNIQUEMENT pour la liste des POS demandés (léger en mémoire)."""
    if not msisdns:
        return pd.DataFrame()
    offline = _offline_oos_frame()
    if offline is not None:
        selected = _filter_offline_oos(offline, date_start=date_start, date_end=date_end)
        return selected[selected["msisdn"].astype(str).isin({str(value) for value in msisdns})][
            ["msisdn", "snapshot_date", "last_trx_time"]
        ].reset_index(drop=True)
    conn = get_connection()
    try:
        where_clauses = []
        params = []
        if date_start:
            start_str = str(date_start) if len(str(date_start)) > 10 else f"{date_start} 00:00:00"
            where_clauses.append("snapshot_date >= ?")
            params.append(start_str)
        if date_end:
            end_str = str(date_end) if len(str(date_end)) > 10 else f"{date_end} 23:59:59"
            where_clauses.append("snapshot_date <= ?")
            params.append(end_str)

        date_clause = f" AND {' AND '.join(where_clauses)}" if where_clauses else ""
        
        # Découpage par lots pour éviter de dépasser la limite SQLITE_MAX_VARIABLE_NUMBER
        batch_size = 900
        frames = []
        for i in range(0, len(msisdns), batch_size):
            batch = msisdns[i:i + batch_size]
            placeholders = ",".join("?" for _ in batch)
            q = f"""
            SELECT msisdn, snapshot_date, last_trx_time
            FROM listing_oos
            WHERE msisdn IN ({placeholders}) {date_clause}
            """
            batch_params = list(batch) + params
            df_batch = pd.read_sql_query(q, conn, params=batch_params)
            if not df_batch.empty:
                frames.append(df_batch)

        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    except Exception:
        return pd.DataFrame()
    finally:
        conn.close()


def get_oos_snapshot_options(conn: Optional[sqlite3.Connection] = None) -> list[dict]:
    """Retourne les snapshots OOS disponibles, du plus récent au plus ancien."""
    offline = _offline_oos_frame()
    if offline is not None:
        if offline.empty or "snapshot_date" not in offline.columns:
            return []
        counts = offline.groupby("snapshot_date").size().sort_index(ascending=False)
        return [
            {"snapshot_date": str(snapshot_date), "row_count": int(row_count)}
            for snapshot_date, row_count in counts.items()
        ]

    should_close = conn is None
    if conn is None:
        conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT snapshot_date, COUNT(*) AS row_count
            FROM listing_oos
            GROUP BY snapshot_date
            ORDER BY snapshot_date DESC
            """
        ).fetchall()
        return [
            {"snapshot_date": row[0], "row_count": row[1]}
            for row in rows
        ]
    finally:
        if should_close:
            conn.close()


def delete_oos_snapshot(snapshot_date: str, conn: Optional[sqlite3.Connection] = None) -> int:
    """Supprime exactement un snapshot OOS horodaté."""
    if not snapshot_date or len(snapshot_date) > 32:
        raise ValueError("Horodatage de snapshot invalide.")

    should_close = conn is None
    if conn is None:
        conn = get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM listing_oos WHERE snapshot_date = ?",
            (snapshot_date,),
        )
        deleted = cursor.rowcount
        conn.commit()
        return deleted
    finally:
        if should_close:
            conn.close()


def find_frequent_commercial_for_unassigned_pos(
    unassigned_msisdns: List[str], 
    conn: Optional[sqlite3.Connection] = None
) -> pd.DataFrame:
    """
    Pour une liste de MSISDNs POS "Non attribué", recherche dans 'transactions'
    l'acteur qui a le plus fréquemment approvisionné le POS (Transfert).
    
    Retourne un DataFrame avec :
    ['agent_msisdn', 'ccial_deduit_msisdn', 'commercial_deduit', 'type_acteur', 'zone_sa_deduite', 'nb_trx']
    """
    if not unassigned_msisdns:
        return pd.DataFrame(columns=[
            "agent_msisdn", "ccial_deduit_msisdn", 
            "commercial_deduit", "type_acteur", "zone_sa_deduite", "nb_trx"
        ])

    bundle = get_offline_bundle()
    if bundle is not None:
        frames = [frame for frame in bundle.transactions.values() if isinstance(frame, pd.DataFrame) and not frame.empty]
        if not frames:
            return pd.DataFrame(columns=[
                "agent_msisdn", "ccial_deduit_msisdn",
                "commercial_deduit", "type_acteur", "zone_sa_deduite", "nb_trx"
            ])
        tx = pd.concat(frames, ignore_index=True, sort=False)
        if not {"From_clean", "To_clean"}.issubset(tx.columns):
            return pd.DataFrame()
        target_set = {str(value).strip() for value in unassigned_msisdns}
        tx = tx[tx["To_clean"].astype(str).str.strip().isin(target_set)].copy()
        tx = tx[tx.get("Type", pd.Series("", index=tx.index)).astype(str).str.lower().eq("transfer")]
        if tx.empty:
            return pd.DataFrame()

        commercials = bundle.tables.get("commercial_referentiel", pd.DataFrame())
        pr_refs = bundle.tables.get("pr_referentiel", pd.DataFrame())
        pos_refs = bundle.tables.get("pos_referentiel", pd.DataFrame())
        comm_map = commercials.set_index("ccial_msisdn").to_dict("index") if not commercials.empty and "ccial_msisdn" in commercials.columns else {}
        pr_map = pr_refs.set_index("msisdn_pr").to_dict("index") if not pr_refs.empty and "msisdn_pr" in pr_refs.columns else {}
        pos_map = pos_refs.set_index("agent_msisdn").to_dict("index") if not pos_refs.empty and "agent_msisdn" in pos_refs.columns else {}
        tx["_date"] = pd.to_datetime(tx.get("Date"), errors="coerce")
        grouped = tx.groupby(["To_clean", "From_clean"], dropna=False).agg(
            nb_trx=("From_clean", "size"), max_tx_date=("_date", "max"),
        ).reset_index()
        grouped = grouped.sort_values(["To_clean", "nb_trx", "max_tx_date"], ascending=[True, False, False])
        best = grouped.drop_duplicates("To_clean", keep="first")
        rows = []
        for _, row in best.iterrows():
            actor = str(row["From_clean"])
            if actor in comm_map:
                reference = comm_map[actor]
                actor_name = reference.get("nom_ccial")
                actor_type = "Commercial"
                zone_sa = reference.get("zone_sa")
            elif actor in pr_map:
                reference = pr_map[actor]
                actor_name = reference.get("nom")
                actor_type = "PR / Caisse"
                zone_sa = reference.get("territoire")
            elif actor in pos_map:
                reference = pos_map[actor]
                actor_name = reference.get("full_name")
                actor_type = "POS"
                zone_sa = reference.get("zone_sa")
            else:
                actor_name = None
                actor_type = "Inconnu"
                zone_sa = "N/A"
            rows.append({
                "agent_msisdn": row["To_clean"],
                "ccial_deduit_msisdn": actor,
                "commercial_deduit": actor_name or "Inconnu",
                "type_acteur": actor_type,
                "zone_sa_deduite": zone_sa or "N/A",
                "nb_trx": int(row["nb_trx"]),
            })
        return pd.DataFrame(rows)

    should_close = False
    if conn is None:
        conn = get_connection()
        should_close = True

    try:
        placeholders = ",".join(["?"] * len(unassigned_msisdns))
        
        query = f"""
            WITH pos_ccial_stats AS (
                SELECT 
                    t.to_msisdn AS agent_msisdn,
                    t.from_msisdn AS ccial_msisdn,
                    COALESCE(c.nom_ccial, pr.nom, p.full_name, t.from_name, 'Inconnu') AS nom_ccial,
                    CASE 
                        WHEN c.ccial_msisdn IS NOT NULL THEN 'Commercial'
                        WHEN pr.msisdn_pr IS NOT NULL THEN 'PR / Caisse'
                        WHEN p.agent_msisdn IS NOT NULL THEN 'POS'
                        ELSE 'Inconnu'
                    END AS type_acteur,
                    COALESCE(c.zone_sa, pr.territoire, t.zone_sa_snapshot, 'N/A') AS zone_sa,
                    COUNT(t.id) AS nb_trx,
                    MAX(t.tx_date) AS max_tx_date
                FROM transactions t
                LEFT JOIN referentiel_commerciaux c ON t.from_msisdn = c.ccial_msisdn
                LEFT JOIN point_relay_referentiel pr ON t.from_msisdn = pr.msisdn_pr
                LEFT JOIN referentiel_pos p ON t.from_msisdn = p.agent_msisdn
                WHERE t.to_msisdn IN ({placeholders})
                GROUP BY t.to_msisdn, t.from_msisdn
            ),
            ranked_ccials AS (
                SELECT 
                    agent_msisdn,
                    ccial_msisdn,
                    nom_ccial,
                    type_acteur,
                    zone_sa,
                    nb_trx,
                    ROW_NUMBER() OVER (
                        PARTITION BY agent_msisdn 
                        ORDER BY nb_trx DESC, max_tx_date DESC
                    ) AS rn
                FROM pos_ccial_stats
            )
            SELECT 
                agent_msisdn,
                ccial_msisdn AS ccial_deduit_msisdn,
                nom_ccial AS commercial_deduit,
                type_acteur,
                zone_sa AS zone_sa_deduite,
                nb_trx
            FROM ranked_ccials
            WHERE rn = 1
        """
        
        df_result = pd.read_sql_query(query, conn, params=unassigned_msisdns)
        return df_result

    finally:
        if should_close:
            conn.close()

def insert_oos_rows(df: pd.DataFrame) -> int:
    """Insert/replace des lignes dans listing_oos (schéma réel uniquement)."""
    if df is None or df.empty:
        return 0

    # Colonnes réellement présentes dans la table
    TABLE_COLS = [
        "msisdn",
        "day_target",
        "float_amount",
        "oos_pct",
        "is_oos",
        "last_trx_time",
        "site_key",
        "cluster",
        "territory",
        "zone",
        "segment_group",
        "snapshot_date",
    ]

    work = df.copy()

    # Normalisation minimale
    if "msisdn" not in work.columns:
        raise ValueError("Colonne msisdn obligatoire")

    work["msisdn"] = work["msisdn"].astype(str).str.strip()

    if "snapshot_date" not in work.columns:
        from datetime import datetime
        work["snapshot_date"] = datetime.now().strftime("%Y-%m-%d")

    if "is_oos" not in work.columns:
        work["is_oos"] = 1

    # last_trx_time → texte ISO si datetime
    if "last_trx_time" in work.columns:
        work["last_trx_time"] = (
            pd.to_datetime(work["last_trx_time"], errors="coerce")
            .dt.strftime("%Y-%m-%d %H:%M:%S")
        )

    for col in ["day_target", "float_amount", "oos_pct"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce")

    # Garder uniquement les colonnes de la table
    available = [c for c in TABLE_COLS if c in work.columns]
    work = work[available].drop_duplicates(subset=["msisdn", "snapshot_date"], keep="last")

    conn = get_connection()
    try:
        cursor = conn.cursor()
        inserted = 0

        placeholders = ", ".join(["?"] * len(available))
        col_names = ", ".join(available)

        # Upsert : si (msisdn, snapshot_date) existe déjà → update
        update_sets = ", ".join(
            f"{c}=excluded.{c}" for c in available if c not in ("msisdn", "snapshot_date")
        )
        sql = f"""
            INSERT INTO listing_oos ({col_names})
            VALUES ({placeholders})
            ON CONFLICT(msisdn, snapshot_date) DO UPDATE SET
                {update_sets}
        """

        rows_data = [
            [None if pd.isna(row[c]) else row[c] for c in available]
            for _, row in work.iterrows()
        ]
        cursor.executemany(sql, rows_data)
        inserted = len(rows_data)

        conn.commit()

        # Ajout immédiat dans Turso sans remplacement si connecté
        try:
            from models.db import get_remote_connection
            remote_conn = get_remote_connection()
            if remote_conn:
                with remote_conn:
                    remote_conn.cursor().executemany(
                        f"""
                        INSERT OR IGNORE INTO listing_oos ({col_names})
                        VALUES ({placeholders})
                        """,
                        rows_data,
                    )
                    remote_conn.commit()
        except Exception as remote_err:
            import logging
            logging.getLogger(__name__).debug("Ajout direct OOS vers Turso ignoré: %s", remote_err)

        return inserted
    finally:
        conn.close()
