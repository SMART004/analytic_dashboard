"""Read uploaded CSV/Excel files into session-scoped DataFrames without a database."""

from __future__ import annotations

import hashlib
from datetime import datetime
from io import BytesIO
import re
import unicodedata
from typing import Any, Callable, Iterable

import pandas as pd
import polars as pl
import streamlit as st

from utils.helpers import clean_phone


_REFERENCE_ALIASES = {
    "commercial_referentiel": {
        "ccial_msisdn": ("ccial_msisdn", "commercial_msisdn", "numero_commercial", "msisdn_commercial", "numero", "telephone", "msisdn"),
        "nom_ccial": ("nom_ccial", "nom_commercial", "commercial", "nom", "ccial"),
        "zone_centre": ("zone_centre", "centre", "zone", "centre_commercial"),
        "zone_territoire": ("zone_territoire", "territoire", "territory"),
        "zone_sa": ("zone_sa", "sa", "zone_sa_normalisee"),
    },
    "cds_referentiel": {
        "cds_msisdn": ("cds_msisdn", "numero_cds", "num_cds", "numero", "num", "msisdn", "telephone"),
        "nom_cds": ("nom_cds", "cds", "nom", "name"),
    },
    "pr_referentiel": {
        "msisdn_pr": ("msisdn_pr", "numero_pr", "numero", "num", "msisdn", "telephone"),
        "nom": ("nom", "nom_pr", "nom_point", "nom_du_point", "name"),
        "territoire": ("territoire", "territory", "zone_territoire"),
        "localisation": ("localisation", "location", "site"),
        "type_point": ("type_point", "type", "categorie", "category"),
    },
    "pos_referentiel": {
        "agent_msisdn": ("agent_msisdn", "msisdn", "numero", "num", "telephone", "pos_msisdn"),
        "full_name": ("full_name", "nom_complet", "nom", "agent_name"),
        "zone_centre": ("zone_centre", "centre", "zone"),
        "zone_territoire": ("zone_territoire", "territoire", "territory"),
        "zone_sa": ("zone_sa", "sa", "sa_incharge"),
        "secteur_cluster": ("secteur_cluster", "cluster", "quartier", "secteur"),
        "site_key": ("site_key", "sitename", "site", "locality", "locality_name"),
        "segment_group": ("segment_group", "segment", "segment_group_name"),
        "day_target": ("day_target", "day_target_value", "target_day"),
        "oos_target": ("oos_target", "oos_target_value", "target_oos"),
    },
    "exclusions": {
        "msisdn": ("msisdn", "numero", "num", "telephone", "agent_msisdn"),
        "category": ("category", "categorie", "type_compte", "account_type"),
        "label": ("label", "nom", "name"),
        "territoire": ("territoire", "territory"),
        "localisation": ("localisation", "location", "site"),
    },
    "hvc_commercial_mapping": {
        "hvc_msisdn": ("hvc_msisdn", "hvc_msisdn", "numero_hvc", "num_hvc", "pos_msisdn"),
        "ccial_msisdn": ("ccial_msisdn", "commercial_msisdn", "numero_commercial", "msisdn_commercial"),
        "ccial_en_charge": ("ccial_en_charge", "commercial", "nom_ccial", "commercial_en_charge"),
    },
    "hvc_cds_assignments": {
        "hvc_msisdn": ("hvc_msisdn", "numero_hvc", "num_hvc", "msisdn"),
        "cds_nom": ("cds_nom", "nom_cds", "cds"),
    },
    "pr_pos_mapping": {
        "numero_du_point": ("numero_du_point", "msisdn_pr", "numero_pr", "numero_point"),
        "numero_pos": ("numero_pos", "pos_msisdn", "agent_msisdn", "msisdn_pos", "numero"),
    },
    "pos_targets": {
        "msisdn": ("msisdn", "agent_msisdn", "numero", "num", "telephone"),
        "oos_target": ("oos_target", "oos target", "cible_oos", "target_oos"),
        "day_target": ("day_target", "day target", "cible_jour", "target_day"),
    },
}


def _column_key(value: Any) -> str:
    normalized = unicodedata.normalize("NFKD", str(value).strip().lower())
    ascii_text = "".join(char for char in normalized if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", ascii_text)


def normalize_reference_frame(frame: pd.DataFrame, kind: str) -> pd.DataFrame:
    """Map common French/English header variants onto the in-memory schema."""
    aliases = _REFERENCE_ALIASES[kind]
    lookup = {_column_key(column): column for column in frame.columns}
    rename = {}
    for output, candidates in aliases.items():
        for candidate in candidates:
            source = lookup.get(_column_key(candidate))
            if source is not None:
                rename[source] = output
                break

    result = frame.rename(columns=rename).copy()
    required = list(aliases)
    for column in required:
        if column not in result.columns:
            result[column] = None
    result = result[required]

    phone_columns = {
        "commercial_referentiel": ["ccial_msisdn"],
        "cds_referentiel": ["cds_msisdn"],
        "pr_referentiel": ["msisdn_pr"],
        "pos_referentiel": ["agent_msisdn"],
        "exclusions": ["msisdn"],
        "hvc_commercial_mapping": ["hvc_msisdn", "ccial_msisdn"],
        "hvc_cds_assignments": ["hvc_msisdn"],
        "pr_pos_mapping": ["numero_du_point", "numero_pos"],
        "pos_targets": ["msisdn"],
    }[kind]
    for column in phone_columns:
        result[column] = result[column].map(clean_phone)

    if kind == "pr_referentiel" and "type_point" in result.columns:
        result["type_point"] = result["type_point"].replace({"PR": "Point Relais", "Caisse": "Caisses"})
    if kind == "exclusions":
        result["category"] = result["category"].astype("string").str.strip().str.lower().replace({
            "commerciaux": "commercial", "commercant": "commercial", "masters": "master",
            "caisses": "caisse", "cds": "cds", "point relais": "pos_relay_caisse",
        })
    return result


def _extract_datetime_from_filename(filename: str, fallback_date_str: str | None = None) -> str | None:
    """Extrait une date (et éventuellement une heure) depuis le nom du fichier."""
    s = str(filename)
    # 1. Date complète YYYY-MM-DD ou YYYYMMDD avec heure optionnelle (ex: 2026-11-02_07h30, 20261102_070000)
    m = re.search(
        r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})(?:[T_\s-]+(\d{1,2})[hH:-]?(\d{2})?(?:[:-]?(\d{2}))?)?",
        s,
    )
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        try:
            if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
                if hh is not None and 0 <= int(hh) <= 23:
                    mm_val = int(mm) if mm is not None and int(mm) <= 59 else 0
                    ss_val = int(ss) if ss is not None and int(ss) <= 59 else 0
                    return f"{y}-{mo}-{d} {int(hh):02d}:{mm_val:02d}:{ss_val:02d}"
                return f"{y}-{mo}-{d}"
        except ValueError:
            pass

    # 2. Heure seule dans le nom du fichier (ex: "oos_7h.xlsx", "listing_08h30.csv") combinée avec fallback_date
    m_hour = re.search(r"(?:^|[_\s-])([01]?\d|2[0-3])[hH](\d{2})?(?:$|[_\s.-])", s)
    if m_hour and fallback_date_str:
        hh, mm = m_hour.groups()
        mm_val = int(mm) if mm is not None else 0
        base_d = str(fallback_date_str)[:10]
        return f"{base_d} {int(hh):02d}:{mm_val:02d}:00"

    return None


def normalize_oos_history(frame: pd.DataFrame, fallback_snapshot_date: str | None = None) -> pd.DataFrame:
    """Normalize one or more uploaded OOS snapshots without database access."""
    aliases = {
        "msisdn": ("msisdn", "agent_msisdn", "numero_du_pos", "numero_pos", "hvc_msisdn", "numero"),
        "day_target": ("day_target", "day_target_value"),
        "float_amount": ("float_amount", "float", "balance", "solde"),
        "oos_pct": ("oos_pct", "oos", "oos_target"),
        "last_trx_time": ("last_trx_time", "last_trx", "date_derniere_balance", "date_derniere_transaction"),
        "site_key": ("site_key", "sitename", "locality", "site"),
        "cluster": ("cluster", "secteur_cluster", "quartier"),
        "territory": ("territory", "territoire", "zone_territoire"),
        "zone": ("zone", "zone_centre", "centre"),
        "zone_sa": ("zone_sa", "sa", "zone_sa_normalisee"),
        "segment_group": ("segment_group", "segment", "segment_group_name"),
        "snapshot_date": ("snapshot_date", "snapshot_timestamp", "date_snapshot", "date"),
        "is_oos": ("is_oos", "oos_flag", "rupture"),
    }
    if frame.empty:
        return pd.DataFrame(columns=[*aliases, "source_file"])

    work = frame.copy()
    work.columns = [str(column).strip() for column in work.columns]
    lookup = {_column_key(column): column for column in work.columns}
    rename = {}
    for output, candidates in aliases.items():
        for candidate in candidates:
            source = lookup.get(_column_key(candidate))
            if source is not None:
                rename[source] = output
                break
    work = work.rename(columns=rename)
    if "msisdn" not in work.columns:
        raise ValueError("Le fichier OOS doit contenir une colonne MSISDN/Numéro POS.")

    if "source_file" not in work.columns:
        work["source_file"] = ""
    work["msisdn"] = work["msisdn"].map(clean_phone)
    work = work.dropna(subset=["msisdn"])

    for column in ("day_target", "float_amount", "oos_pct"):
        if column not in work.columns:
            work[column] = 0
        work[column] = pd.to_numeric(work[column], errors="coerce").fillna(0)
    if "is_oos" not in work.columns:
        work["is_oos"] = 1
    else:
        work["is_oos"] = pd.to_numeric(work["is_oos"], errors="coerce").fillna(1).astype(int)
    if "snapshot_date" not in work.columns:
        work["snapshot_date"] = None

    if "_import_ts" not in work.columns:
        work["_import_ts"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    snapshot_dates = pd.to_datetime(work["snapshot_date"], errors="coerce", format="mixed", dayfirst=True)

    # Priorité 2 : date/heure dans le nom du fichier (avant le fallback_snapshot_date !)
    missing_dates = snapshot_dates.isna()
    if missing_dates.any():
        extracted_strs = work.loc[missing_dates, "source_file"].apply(
            lambda fn: _extract_datetime_from_filename(fn, fallback_snapshot_date)
        )
        # Si le nom du fichier ne contient qu'une date (YYYY-MM-DD sans heure), on lui attache l'heure d'import du fichier
        def _complete_with_import_time(row_idx: Any) -> str | None:
            ext = extracted_strs.loc[row_idx]
            imp = str(work.loc[row_idx, "_import_ts"])
            imp_time = imp[11:19] if len(imp) >= 19 else "00:00:00"
            if ext:
                if len(ext) == 10:
                    return f"{ext} {imp_time}"
                return ext
            if fallback_snapshot_date:
                fb = str(fallback_snapshot_date).strip()
                if len(fb) == 10:
                    return f"{fb} {imp_time}"
                return fb
            return imp

        resolved = [
            _complete_with_import_time(idx) for idx in work.loc[missing_dates].index
        ]
        snapshot_dates.loc[missing_dates] = pd.to_datetime(resolved, errors="coerce")

    # Si snapshot_date existait dans le fichier mais n'avait que la date (00:00:00) et qu'une heure d'import distincte existe
    # uniquement lorsque la colonne source ne précisait pas d'heure explicite : on conserve tel quel si c'est dans le fichier.
    work["snapshot_date"] = snapshot_dates.dt.strftime("%Y-%m-%d %H:%M:%S")
    work = work.dropna(subset=["snapshot_date"])

    for column in ("last_trx_time", "site_key", "cluster", "territory", "zone", "zone_sa", "segment_group"):
        if column not in work.columns:
            work[column] = None
    return work[[*aliases, "source_file"]].reset_index(drop=True)


def normalize_hvc_variations(
    frame: pd.DataFrame,
    fallback_snapshot_timestamp: str | None = None,
) -> pd.DataFrame:
    """Normalize HVC variation exports (site, #day HVC, %OOS HVC, timestamp)."""
    columns = ["site_key", "day_hvc", "oos_pct", "snapshot_timestamp", "source_file"]
    if frame.empty:
        return pd.DataFrame(columns=columns)
    work = frame.copy()
    work.columns = [str(column).strip() for column in work.columns]
    lookup = {_column_key(column): column for column in work.columns}

    def find(*candidates: str) -> str | None:
        return next((lookup[_column_key(candidate)] for candidate in candidates if _column_key(candidate) in lookup), None)

    site_col = find("SITENAME", "site_key", "site", "locality")
    day_col = find("#day HVC", "day_hvc", "#HVC")
    oos_col = find("%OOS HVC", "oos_pct", "OOS HVC")
    timestamp_col = find("snapshot_timestamp", "snapshot_date", "date")
    if site_col is None:
        raise ValueError("Le fichier HVC Variation doit contenir une colonne SITENAME/site.")

    result = pd.DataFrame(index=work.index)
    result["site_key"] = work[site_col].astype("string").str.strip().str.upper()
    result["day_hvc"] = pd.to_numeric(work[day_col], errors="coerce").fillna(0) if day_col else 0.0
    result["oos_pct"] = pd.to_numeric(work[oos_col], errors="coerce").fillna(0) if oos_col else 0.0
    if "source_file" in work.columns:
        result["source_file"] = work["source_file"].astype(str)
    else:
        result["source_file"] = ""

    if timestamp_col:
        timestamps = pd.to_datetime(work[timestamp_col], errors="coerce", format="mixed", dayfirst=True)
    else:
        timestamps = pd.Series(pd.NaT, index=work.index, dtype="datetime64[ns]")
    missing = timestamps.isna()
    if missing.any():
        filename_dates = result.loc[missing, "source_file"].str.extract(
            r"(\d{4}-\d{2}-\d{2}T\d{6}|\d{8}_\d{6}|\d{4}-\d{2}-\d{2})", expand=False
        )
        parsed = pd.to_datetime(filename_dates, errors="coerce", format="mixed")
        timestamps.loc[missing] = parsed
    missing = timestamps.isna()
    if missing.any() and fallback_snapshot_timestamp:
        timestamps.loc[missing] = pd.to_datetime(fallback_snapshot_timestamp, errors="coerce")
    result["snapshot_timestamp"] = timestamps.dt.strftime("%Y-%m-%d %H:%M:%S")
    result = result.dropna(subset=["snapshot_timestamp"])
    result = result[result["site_key"].notna() & result["site_key"].ne("") & result["site_key"].ne("TOTAL")]
    return result[columns].reset_index(drop=True)


def normalize_transaction_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize a raw transaction export to the in-memory performance schema."""
    if frame.empty:
        return pd.DataFrame(
            columns=[
                "Date", "Date_only", "Hour", "Type", "Amount", "From_clean",
                "To_clean", "From_name", "To_name", "Balance",
            ]
        )

    frame = frame.copy()
    frame.columns = [str(column).strip() for column in frame.columns]
    lookup = {str(column).strip().lower().replace(" ", "").replace("_", ""): column for column in frame.columns}

    def find_column(*candidates: str) -> str | None:
        for candidate in candidates:
            key = candidate.lower().replace(" ", "").replace("_", "")
            if key in lookup:
                return lookup[key]
        return None

    date_col = find_column("Date", "tx_date", "Date_Time", "Timestamp")
    type_col = find_column("Type", "tx_type", "Transaction Type")
    amount_col = find_column("Amount", "Montant", "Value")
    from_col = find_column("From", "from_msisdn", "From_MSISDN", "Sender")
    to_col = find_column("To", "to_msisdn", "To_MSISDN", "Receiver")
    from_name_col = find_column("From Name", "From_Name", "from_name")
    to_name_col = find_column("To Name", "To_Name", "to_name")
    balance_col = find_column("Balance", "Solde")
    missing = [
        label for label, column in (("Date", date_col), ("Amount", amount_col), ("From", from_col), ("To", to_col))
        if column is None
    ]
    if missing:
        raise ValueError(f"Colonnes transaction manquantes: {', '.join(missing)}")

    dates = pd.to_datetime(frame[date_col], errors="coerce", format="mixed", dayfirst=True)
    result = pd.DataFrame(index=frame.index)
    result["Date"] = dates
    result["Date_only"] = dates.dt.strftime("%Y-%m-%d")
    result["Hour"] = dates.dt.hour.fillna(0).astype("int16")
    raw_types = frame[type_col].fillna("").astype(str).str.strip() if type_col else pd.Series("", index=frame.index)
    type_map = {"cash out": "Cash out", "cash_out": "Cash out", "cash in": "Cash in", "cash_in": "Cash in", "transfer": "Transfer"}
    result["Type"] = raw_types.str.lower().map(type_map).fillna(raw_types)
    result["Amount"] = pd.to_numeric(frame[amount_col], errors="coerce").fillna(0).abs()
    result["From_clean"] = frame[from_col].map(clean_phone)
    result["To_clean"] = frame[to_col].map(clean_phone)
    result["From_name"] = frame[from_name_col] if from_name_col else ""
    result["To_name"] = frame[to_name_col] if to_name_col else ""
    result["Balance"] = pd.to_numeric(frame[balance_col], errors="coerce") if balance_col else pd.NA
    return result.dropna(subset=["Date"]).reset_index(drop=True)

def load_uploaded_frames(
    files: Iterable[Any] | Any | None,
    state_key: str,
    transform: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
    cache_variant: Any = None,
) -> pd.DataFrame:
    """Load a set of Streamlit uploads once per session, keyed by their content."""
    if files is None:
        empty = pd.DataFrame()
        return transform(empty) if transform else empty
    if not isinstance(files, (list, tuple)):
        files = [files]
    if not files:
        empty = pd.DataFrame()
        return transform(empty) if transform else empty

    identities = [
        (str(file.name), int(getattr(file, "size", 0)), getattr(file, "file_id", None))
        for file in files
    ]
    signature = hashlib.sha256(repr((identities, cache_variant)).encode("utf-8")).hexdigest()

    cached = st.session_state.get(state_key)
    if isinstance(cached, dict) and cached.get("signature") == signature:
        frame = cached.get("frame")
        if isinstance(frame, pd.DataFrame):
            return frame

    import_ts_registry = st.session_state.setdefault("offline_file_import_timestamps", {})
    frames = []
    for idx_f, file in enumerate(files):
        name = str(file.name)
        content = file.getvalue()
        file_hash = hashlib.md5(content).hexdigest()[:12]
        file_key = f"{state_key}::{name}::{len(content)}::{file_hash}"
        if file_key not in import_ts_registry:
            now_dt = datetime.now().replace(microsecond=0)
            ts_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            # Garantit un horodatage unique si plusieurs fichiers sans date sont chargés au même instant
            existing_ts = set(import_ts_registry.values())
            while ts_str in existing_ts:
                now_dt = now_dt + pd.Timedelta(seconds=1)
                ts_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            import_ts_registry[file_key] = ts_str
        file_import_ts = import_ts_registry[file_key]

        suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if suffix == "csv":
            frame = pd.read_csv(BytesIO(content))
        elif suffix in {"xlsx", "xls"}:
            frame = pl.read_excel(BytesIO(content), engine="calamine").to_pandas()
        else:
            raise ValueError(f"Format non pris en charge pour {name}.")
        frame["source_file"] = name
        frame["_import_ts"] = file_import_ts
        frames.append(frame)

    combined = pd.concat(frames, ignore_index=True, sort=False) if frames else pd.DataFrame()
    combined.columns = [str(column).strip() for column in combined.columns]
    if transform:
        combined = transform(combined)
    st.session_state[state_key] = {"signature": signature, "frame": combined}
    return combined