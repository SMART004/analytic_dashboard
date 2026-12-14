"""Standalone local-only app using uploaded files and in-memory calculations."""

from __future__ import annotations

import os
from datetime import date, time

import pandas as pd

os.environ["APP_FILES_ONLY"] = "1"

import streamlit as st

from pages.offline_views import render_offline_oos, render_offline_performance
from services.offline_bundle import build_offline_bundle
from services.offline_data import OfflineDataBundle


st.set_page_config(
    page_title="Analytique — Hors DB",
    layout="wide",
    initial_sidebar_state="expanded",
)
st.title("Tableau de bord analytique — Hors DB")
st.caption("Données chargées depuis des fichiers en mémoire. Aucun accès SQLite ou Turso.")

with st.expander("Données à importer", expanded=True):
    st.markdown("#### Transactions de performance")
    transaction_columns = st.columns(3)
    commercial_tx = transaction_columns[0].file_uploader(
        "Transactions Commerciaux", type=["csv", "xlsx", "xls"], accept_multiple_files=True,
        key="offline_upload_tx_commercial",
    )
    cds_tx = transaction_columns[1].file_uploader(
        "Transactions CDS", type=["csv", "xlsx", "xls"], accept_multiple_files=True,
        key="offline_upload_tx_cds",
    )
    pr_tx = transaction_columns[2].file_uploader(
        "Transactions Points Relais / Caisses", type=["csv", "xlsx", "xls"], accept_multiple_files=True,
        key="offline_upload_tx_pr",
    )

    st.markdown("#### Référentiels")
    reference_columns = st.columns(3)
    pos_master_ii = reference_columns[0].file_uploader(
        "Maître POS Centre II", type=["csv", "xlsx", "xls"], key="offline_upload_pos_master_ii"
    )
    pos_master_iii = reference_columns[1].file_uploader(
        "Maître POS Centre III", type=["csv", "xlsx", "xls"], key="offline_upload_pos_master_iii"
    )
    commercial_ref = reference_columns[2].file_uploader(
        "Référentiel commerciaux", type=["csv", "xlsx", "xls"], key="offline_upload_commercial_ref"
    )
    cds_ref = reference_columns[0].file_uploader(
        "Référentiel CDS", type=["csv", "xlsx", "xls"], key="offline_upload_cds_ref"
    )
    pr_ref = reference_columns[1].file_uploader(
        "Référentiel Points Relais / Caisses", type=["csv", "xlsx", "xls"], key="offline_upload_pr_ref"
    )
    st.markdown("#### Comptes internes (fichiers séparés par catégorie)")
    exclusion_columns = st.columns(5)
    exclusions_by_category = {
        "master": exclusion_columns[0].file_uploader(
            "Masters", type=["csv", "xlsx", "xls"], key="offline_upload_exclusions_master"
        ),
        "caisse": exclusion_columns[1].file_uploader(
            "Caisses", type=["csv", "xlsx", "xls"], key="offline_upload_exclusions_caisse"
        ),
        "commercial": exclusion_columns[2].file_uploader(
            "Commerciaux", type=["csv", "xlsx", "xls"], key="offline_upload_exclusions_commercial"
        ),
        "cds": exclusion_columns[3].file_uploader(
            "CDS", type=["csv", "xlsx", "xls"], key="offline_upload_exclusions_cds"
        ),
        "pos_relay_caisse": exclusion_columns[4].file_uploader(
            "Points Relais / Caisses", type=["csv", "xlsx", "xls"], key="offline_upload_exclusions_pr"
        ),
    }
    hvc_commercial = reference_columns[0].file_uploader(
        "Mapping HVC ↔ commerciaux", type=["csv", "xlsx", "xls"], key="offline_upload_hvc_commercial"
    )
    hvc_cds = reference_columns[1].file_uploader(
        "Affectation HVC ↔ CDS", type=["csv", "xlsx", "xls"], key="offline_upload_hvc_cds"
    )
    pr_pos = reference_columns[2].file_uploader(
        "Portefeuille Points Relais ↔ POS", type=["csv", "xlsx", "xls"], key="offline_upload_pr_pos"
    )

    st.markdown("#### OOS et Listing OOS")
    oos_snapshots = st.file_uploader(
        "Snapshots OOS / listings OOS (un ou plusieurs fichiers)",
        type=["csv", "xlsx", "xls"],
        accept_multiple_files=True,
        key="offline_upload_oos_snapshots",
    )
    st.caption("ℹ️ *Si vous n'avez pas de fichier snapshot OOS, laissez ce champ vide et rendez-vous sur la page **OOS** (onglet **Transactions → OOS**) pour détecter automatiquement les ruptures à partir de vos fichiers de transactions.*")
    fallback_snapshot_date = st.date_input(
        "Date attribuée aux fichiers OOS sans date intégrée",
        value=date.today(),
        key="offline_oos_fallback_date",
    )
    pos_targets = st.file_uploader(
        "Cibles OOS / Day par POS (optionnel)",
        type=["csv", "xlsx", "xls"],
        key="offline_upload_pos_targets",
    )
    hvc_variations = st.file_uploader(
        "Snapshots HVC Variation (SITENAME, #day HVC, %OOS HVC)",
        type=["csv", "xlsx", "xls"],
        accept_multiple_files=True,
        key="offline_upload_hvc_variations",
    )
    fallback_variation_date = st.date_input(
        "Date des variations sans timestamp", value=date.today(), key="offline_variation_fallback_date"
    )
    fallback_variation_time = st.time_input(
        "Heure des variations sans timestamp", value=time(12, 0), key="offline_variation_fallback_time"
    )

bundle = build_offline_bundle(
    transactions={
        "commercial": commercial_tx,
        "cds": cds_tx,
        "pr_caisse": pr_tx,
    },
    references={
        "pos_master_ii": pos_master_ii,
        "pos_master_iii": pos_master_iii,
        "commercial_referentiel": commercial_ref,
        "cds_referentiel": cds_ref,
        "pr_referentiel": pr_ref,
        "exclusions_by_category": exclusions_by_category,
        "hvc_commercial_mapping": hvc_commercial,
        "hvc_cds_assignments": hvc_cds,
        "pr_pos_mapping": pr_pos,
        "pos_targets": pos_targets,
    },
    oos_snapshots=oos_snapshots,
    fallback_snapshot_date=fallback_snapshot_date.isoformat(),
    hvc_variations=hvc_variations,
    fallback_variation_timestamp=(
        f"{fallback_variation_date.isoformat()} {fallback_variation_time.strftime('%H:%M:%S')}"
    ),
)

generated_oos = st.session_state.get("offline_tx_oos_history")
if isinstance(generated_oos, pd.DataFrame) and not generated_oos.empty:
    bundle.tables["oos_history"] = pd.concat(
        [bundle.tables.get("oos_history", pd.DataFrame()), generated_oos],
        ignore_index=True,
        sort=False,
    ).drop_duplicates(["msisdn", "snapshot_date"], keep="last")

if st.session_state.get("offline_bundle_signature") != bundle.signature:
    st.cache_data.clear()
    st.session_state["offline_bundle_signature"] = bundle.signature

section = st.sidebar.radio(
    "Page",
    ["OOS", "Listing OOS", "Performances"],
    key="offline_navigation",
)

if section == "OOS":
    render_offline_oos(bundle)
elif section == "Listing OOS":
    render_offline_oos(bundle, listing_only=True)
else:
    render_offline_performance(bundle)
