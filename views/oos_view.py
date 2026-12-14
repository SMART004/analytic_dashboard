"""views/oos_hvc_view.py

Page fusionnee OOS & Variations HVC.

Structure :
  Barre de statut globale (KPIs transverses, fraicheur des donnees)
  Filtres communs (zone, territoire, cluster, SA, heure)
  Onglet 1 — Listing OOS
    - Filtre supplementaire : snapshot_date, segment_group
    - Couverture OOS par cluster (tableau)
    - Tableau de listing colore par ligne
    - Export CSV / Excel / Image / ZIP par cluster
  Onglet 2 — Variations HVC
    - Filtres supplementaires : snapshot T1 / T2
    - Graphe de progression (series temporelle, barres Day HVC + ligne %OOS)
    - KPIs de variation (delta T1->T2)
    - Top 10 / Flop 10 en barres horizontales (sites en Y, valeurs en X)
    - Tableau complet de comparaison
    - Export CSV / Excel
"""

from __future__ import annotations

from typing import Any, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots
from datetime import datetime

import io
import re
import zipfile


import matplotlib

from models.pos_model import get_all_pos
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle


from controllers.oos_controller import (
    OosHvcContext, OosHvcFilters, OosKpis,
    OosListingContext, HvcVariationContext,
    build_oos_hvc_context, load_filter_options,
    build_hvc_variation_only, _load_hvc_snapshot,
    build_hvc_frequently_oos,
    enrich_oos_listing_with_deduced_commercials,
    read_tx_files,
    extract_hvc_low_balance_from_tx,
    inject_into_listing_oos,
    get_oos_full_dataset,
    compute_commercial_ranking,
    compute_frequently_oos_metrics,
    compute_coverage,
    compute_worst_sites_ranking,
    compute_night_pos_overview,
    export_ranking_to_excel_by_zone
)
from ingestion.upload_sync import sync_oos_to_sqlite, sync_hvc_variation_to_sqlite
from services.export_service import to_csv, to_excel, to_grouped_zip, to_image
from utils.helpers_hvc_oos_variation import (
    compute_multiindex_variation,
    get_formatted_styler,
    render_plotly_top_flops,
    export_df_to_excel_by_territory,
    render_table_image,
    export_images_by_territories_zip,
    export_images_by_clusters_zip,
    load_zones_mapping_from_setting,
    load_dsm_mapping_from_settings,
    generate_download_link,
)
from scripts.clear_listing_oos import clear_listing_oos
from models.oos_model import get_oos_snapshot_options, delete_oos_snapshot

# Seuils visuels — coherents avec variations_hvc.py original
_OOS_SEUIL_VERT = 20.0      # % OOS < 20 -> ok
_OOS_SEUIL_JAUNE = 40.0     # % OOS 20-40 -> surveillance
_DAY_HVC_VERT = 1.0
_DAY_HVC_JAUNE = 0.8

# ==========================================================================
# Rendu image — même design que le tableau à l'écran (colonnes colorées),
# rendu 100% matplotlib (pas de dépendance à Chrome), avec pagination pour
# éviter tout MemoryError sur de grands tableaux.
# ==========================================================================
_HEADER_BG = "#374151"
_HEADER_FG = "white"
_ROW_EVEN = "#ffffff"
_ROW_ODD = "#f3f4f6"
_BORDER = "#d1d5db"
_TEXT = "#111827"

_COL_BG = {
    "Day_Target": "#C8E6C9",   # vert
    "OOS": "#FFF9C4",          # jaune
    "Float": "#FFCDD2",        # rouge
}
_COL_FG = {
    "Day_Target": "#2E7D32",
    "OOS": "#F57F17",
    "Float": "#C62828",
}
_COL_WIDTHS = {
    "Numero du POS": 1.7,
    "Nom du POS": 3.2,
    "Ccial en charge": 2.2,
    "Locality": 1.9,
    "Cluster": 1.4,
    "Territory": 1.7,
    "Zone": 1.2,
    "Segment group": 1.3,
    "Rupture": 1.1,
    "Statut": 1.3,
    "Historique": 1.8,
    "Day_Target": 1.1,
    "OOS": 1.0,
    "Float": 1.0,
    "Date dernière balance": 1.7,
}

_CELL_FONTSIZE = 7.6
_AVG_CHAR_WIDTH_FACTOR = 0.56  # largeur moyenne d'un caractère ≈ 0.56 * taille de police (points), pour DejaVu Sans
_CELL_PADDING_PT = 6.0
MAX_ROWS_PER_IMAGE = 25  # garde-fou mémoire : évite un MemoryError matplotlib sur de gros clusters


def _fit_text(text: str, max_chars: int) -> str:
    """Tronque le texte avec une ellipse s'il dépasse le nombre de caractères
    estimé pour tenir dans la cellule."""
    text = str(text)
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]
    return text[: max_chars - 1].rstrip() + "…"


def _render_pos_table_page(df: pd.DataFrame, title: str = "") -> bytes:
    cols = list(df.columns)
    if df.empty or not cols:
        fig, ax = plt.subplots(figsize=(6, 2))
        ax.text(0.5, 0.5, "Aucune donnée à exporter", ha="center", va="center")
        ax.axis("off")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight")
        plt.close(fig)
        return buf.getvalue()

    # Calcul de la largeur dynamique de la colonne Historique selon le nb max de snapshots
    if "Historique" in cols and not df.empty and "Historique" in df.columns:
        max_syms = df["Historique"].dropna().apply(lambda v: len(str(v).split())).max()
        max_syms = max(1, int(max_syms))
        # 0.20 par carré + 0.04 de gap, minimum 1.0, plafond 8.0
        hist_width = min(8.0, max(1.0, max_syms * 0.24))
        widths = [hist_width if c == "Historique" else _COL_WIDTHS.get(c, 1.3) for c in cols]
    else:
        widths = [_COL_WIDTHS.get(c, 1.3) for c in cols]
    total_w = sum(widths)
    n_rows = len(df)

    fig_w = max(9, total_w * 0.75)
    fig_h = max(2.0, (n_rows + 1) * 0.32 + (0.5 if title else 0.2))
    dpi = 200
    if fig_h * dpi > 6000:  # garde-fou mémoire, quel que soit le nb de lignes
        dpi = max(60, int(6000 / fig_h))

    pts_per_unit = (fig_w / total_w) * 72
    max_chars_per_col = {
        c: max(3, int((w * pts_per_unit - _CELL_PADDING_PT) / (_CELL_FONTSIZE * _AVG_CHAR_WIDTH_FACTOR)))
        for c, w in zip(cols, widths)
    }

    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=dpi)
    ax.set_xlim(0, total_w)
    ax.set_ylim(0, n_rows + 1)
    ax.invert_yaxis()
    ax.axis("off")

    if title:
        ax.text(total_w / 2, -0.4, title, ha="center", va="bottom",
                 fontsize=11, fontweight="bold", color=_TEXT)

    # en-tête
    x = 0.0
    for c, w in zip(cols, widths):
        rect = Rectangle((x, 0), w, 1, facecolor=_HEADER_BG, edgecolor=_BORDER, linewidth=0.6)
        ax.add_patch(rect)
        txt = ax.text(x + w / 2, 0.5, _fit_text(c, max_chars_per_col[c]), ha="center", va="center",
                       fontsize=8.3, fontweight="bold", color=_HEADER_FG)
        txt.set_clip_path(rect)
        x += w

    # données
    for r in range(n_rows):
        y = 1 + r
        x = 0.0
        row_bg_default = _ROW_EVEN if r % 2 == 0 else _ROW_ODD
        for c, w in zip(cols, widths):
            val = df.iloc[r][c]
            cell_bg = _COL_BG.get(c, row_bg_default)
            text_color = _COL_FG.get(c, _TEXT)
            raw_text = "-" if pd.isna(val) else str(val)
            ha = "left" if c in ("Nom du POS", "Locality", "Ccial en charge") else "center"

            rect = Rectangle((x, y), w, 1, facecolor=cell_bg, edgecolor=_BORDER, linewidth=0.5)
            ax.add_patch(rect)

            if str(c) == "Historique":
                symbols = raw_text.split()
                if symbols:
                    n_sym = len(symbols)
                    box_w = min(0.22, (w * 0.7) / max(1, n_sym))
                    box_h = 0.45
                    gap = 0.05
                    total_boxes_w = n_sym * box_w + (n_sym - 1) * gap
                    start_x = x + (w - total_boxes_w) / 2.0
                    by = y + (1.0 - box_h) / 2.0
                    for idx_sym, sym in enumerate(symbols):
                        bx = start_x + idx_sym * (box_w + gap)
                        color = "#e74c3c" if "🟥" in sym else ("#2ecc71" if "🟩" in sym else "#d1d5db")
                        patch = Rectangle((bx, by), box_w, box_h, facecolor=color, edgecolor="#ffffff", linewidth=0.6)
                        ax.add_patch(patch)
            else:
                tx = x + 0.08 if ha == "left" else x + w / 2
                max_chars = max(3, max_chars_per_col[c] - (1 if ha == "left" else 0))
                text = _fit_text(raw_text, max_chars)
                txt = ax.text(tx, y + 0.5, text, ha=ha, va="center", fontsize=_CELL_FONTSIZE, color=text_color)
                txt.set_clip_path(rect)

            x += w

    fig.tight_layout(pad=0.6)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def _render_pos_table_pages(df: pd.DataFrame, title_prefix: str) -> list:
    if df.empty:
        return [_render_pos_table_page(df, title_prefix)]
    n_pages = (len(df) + MAX_ROWS_PER_IMAGE - 1) // MAX_ROWS_PER_IMAGE
    pages = []
    for p in range(n_pages):
        chunk = df.iloc[p * MAX_ROWS_PER_IMAGE:(p + 1) * MAX_ROWS_PER_IMAGE]
        t = f"{title_prefix} (page {p + 1}/{n_pages})" if n_pages > 1 else title_prefix
        pages.append(_render_pos_table_page(chunk, t))
    return pages


# ---------------------------------------------------------------------------
# Point d'entree
# ---------------------------------------------------------------------------

def render_oos_hvc_hub() -> None:
    st.title("OOS & Variations HVC")

    options = load_filter_options()
    filters, tab_listing, tab_variation, tab_tx, tab_upload, tab_priorisation = _render_layout(options)

    context = build_oos_hvc_context(filters)

    # KPI
    _render_global_status_bar(context.global_kpis)

    # Graphiques globaux (hors tabs)
    _render_global_dashboard(context.global_kpis, context.variation.progression)

    st.markdown("---")
    render_reset_oos_button()

    st.markdown("---")

    # Onglets
    with tab_listing:
        _render_listing_tab(context.listing, filters)

    with tab_variation:
        _render_variation_tab(context.variation, filters, options)

    with tab_tx:
        _render_tx_to_oos_tab()

    with tab_upload:
        _render_upload_section()
        
    with tab_priorisation:
        _render_priorisation_float_tab()

def _render_tx_to_oos_tab() -> None:
    """Onglet : upload transactions → HVC balance < oos_target → listing OOS."""
    st.markdown("### Transactions → Listing OOS (HVC sous cible)")
    st.caption(
        "Les fichiers ne sont **pas** stockés. "
        "Dès l'upload, on extrait directement les HVC dont la dernière balance (From) est < oos_target, "
        "puis on les injecte dans le listing OOS."
    )

    files = st.file_uploader(
        "Fichiers de transactions (.xlsx, .xls, .csv)",
        type=["xlsx", "xls", "csv"],
        accept_multiple_files=True,
        key="tx_to_oos_upload",
    )

    if not files:
        # Nettoyer l'état si l'utilisateur retire les fichiers
        st.session_state.pop("last_tx_oos_result", None)
        st.session_state.pop("last_processed_tx_files", None)
        st.info("Chargez un ou plusieurs fichiers de transactions.")
        return

    c_btn1, c_btn2 = st.columns([3, 1])
    with c_btn2:
        if st.button("🔄 Réanalyser les fichiers", key="btn_reprocess_tx"):
            st.session_state["last_processed_tx_files"] = []
            st.session_state.pop("last_tx_oos_result", None)
            st.rerun()

    tx_keys = [f"tx_{f.name}_{f.size}" for f in files]
    last_tx_keys = st.session_state.get("last_processed_tx_files", [])
    new_tx_files = [f for f, k in zip(files, tx_keys) if k not in last_tx_keys]

    if new_tx_files:
        with st.spinner("Traitement des transactions et analyse des ruptures HVC…"):
            try:
                tx_df = read_tx_files(new_tx_files)
                if tx_df.empty:
                    st.warning("Aucune transaction valide trouvée dans les fichiers chargés.")
                    st.session_state["last_processed_tx_files"] = list(set(last_tx_keys + tx_keys))
                    return

                ref_df = get_all_pos()
                if ref_df is None or ref_df.empty:
                    st.error("Référentiel POS vide. Chargez-le dans Paramètres.")
                    return

                pos_oos, diag = extract_hvc_low_balance_from_tx(tx_df, ref_df, return_diagnostics=True)
                snapshot_ts = datetime.now()

                if pos_oos.empty:
                    st.session_state["last_tx_oos_result"] = {
                        "status": "empty",
                        "snapshot_ts": snapshot_ts,
                        "diag": diag,
                        "files_count": len(files),
                    }
                    st.session_state["last_processed_tx_files"] = list(set(last_tx_keys + tx_keys))
                else:
                    n = inject_into_listing_oos(pos_oos, snapshot_ts=snapshot_ts)
                    st.session_state["last_processed_tx_files"] = list(set(last_tx_keys + tx_keys))
                    st.cache_data.clear()
                    st.session_state["last_tx_oos_result"] = {
                        "status": "success",
                        "snapshot_ts": snapshot_ts,
                        "count": n,
                        "df": pos_oos,
                        "diag": diag,
                        "files_count": len(files),
                    }

                    # Mise à jour automatique de la plage de dates pour englober le nouveau snapshot
                    new_date = snapshot_ts.date()
                    cur_dates = st.session_state.get("ohv_dates")
                    if isinstance(cur_dates, (tuple, list)) and len(cur_dates) == 2:
                        s_d = min(cur_dates[0], new_date) if cur_dates[0] else new_date
                        e_d = max(cur_dates[1], new_date) if cur_dates[1] else new_date
                        st.session_state["ohv_dates_pending"] = (s_d, e_d)
                    elif isinstance(cur_dates, (tuple, list)) and len(cur_dates) == 1:
                        st.session_state["ohv_dates_pending"] = (cur_dates[0], new_date)
                    else:
                        st.session_state["ohv_dates_pending"] = None
                    st.session_state.pop("oos_snapshot", None)

                    # Rerun immédiat pour mettre à jour la page complète (KPIs, filtres, Listing OOS)
                    st.rerun()

            except Exception as e:
                st.session_state["last_tx_oos_result"] = {
                    "status": "error",
                    "error": str(e),
                }

    # Affichage du résultat persistant
    result = st.session_state.get("last_tx_oos_result")
    if result:
        status = result.get("status")
        if status == "error":
            st.error(f"❌ Erreur lors du traitement : {result.get('error')}")
        elif status == "empty":
            diag = result.get("diag", {})
            st.info(
                f"ℹ️ **Analyse terminée ({result.get('files_count', 1)} fichier(s)) : Aucun POS HVC en rupture sous cible.**"
            )

            # Métriques de diagnostic
            kpi1, kpi2, kpi3, kpi4 = st.columns(4)
            with kpi1:
                st.metric("Transactions lues", f"{diag.get('total_tx', 0):,}".replace(",", " "))
            with kpi2:
                st.metric("POS HVC identifiés", f"{diag.get('unique_hvc', 0)}")
            with kpi3:
                st.metric("HVC avec Cible OOS", f"{diag.get('hvc_with_target', 0)}")
            with kpi4:
                min_b = diag.get("min_balance")
                st.metric("Solde Min HVC", f"{min_b:,.0f} FCFA".replace(",", " ") if min_b is not None else "N/A")

            # Explications
            if diag.get("unique_hvc", 0) == 0:
                st.warning("⚠️ Aucun émetteur ('From') des transactions ne correspond à un POS identifié comme HVC dans le référentiel.")
            elif diag.get("hvc_with_target", 0) == 0:
                st.warning("⚠️ Les POS HVC trouvés n'ont pas d'objectif OOS configuré (oos_target = 0). Veuillez charger le fichier des cibles dans Paramètres.")
            else:
                st.success("✅ Tous les POS HVC identifiés dans ces transactions possèdent un solde supérieur à leur seuil d'alerte OOS.")

            sample = diag.get("sample_matched", [])
            if sample:
                with st.expander("🔍 Voir les POS HVC analysés et leurs soldes constatés"):
                    sample_df = pd.DataFrame(sample)
                    st.dataframe(sample_df, use_container_width=True)

        elif status == "success":
            diag = result.get("diag", {})
            snapshot_str = result["snapshot_ts"].strftime("%Y-%m-%d %H:%M:%S")
            n = result.get("count", 0)
            df = result.get("df", pd.DataFrame())

            st.success(
                f"✅ **{n} POS HVC en rupture détectés et ajoutés au listing OOS** "
                f"(snapshot : {snapshot_str})."
            )

            # Métriques
            kpi1, kpi2, kpi3, kpi4 = st.columns(4)
            with kpi1:
                st.metric("Transactions lues", f"{diag.get('total_tx', 0):,}".replace(",", " "))
            with kpi2:
                st.metric("POS HVC analysés", f"{diag.get('unique_hvc', 0)}")
            with kpi3:
                st.metric("POS HVC en rupture", f"{n}")
            with kpi4:
                pct = (n / diag.get('unique_hvc', 1) * 100) if diag.get('unique_hvc', 0) > 0 else 0
                st.metric("Taux de rupture HVC", f"{pct:.1f}%")

            # Tableau
            st.dataframe(df, use_container_width=True, height=350)

            # Bouton de téléchargement
            csv_data = df.to_csv(index=False).encode("utf-8")
            st.download_button(
                "📥 Télécharger la liste des POS en rupture (CSV)",
                data=csv_data,
                file_name=f"hvc_oos_{result['snapshot_ts'].strftime('%Y%m%d_%H%M%S')}.csv",
                mime="text/csv",
                key="btn_download_tx_oos",
            )

def render_reset_oos_button():
    st.warning("⚠️ Zone de danger")

    # Bouton avec confirmation pour éviter les fausses manipulations
    if st.button("🗑️ Vider tout l'historique OOS", key="btn_clear_oos"):
        st.session_state["confirm_clear_oos"] = True

    if st.session_state.get("confirm_clear_oos", False):
        st.error("Êtes-vous sûr de vouloir supprimer TOUTES les données de la table listing_oos ? Cette action est irréversible.")

        col1, col2 = st.columns(2)
        with col1:
            if st.button("✅ Oui, tout vider", key="btn_confirm_yes"):
                count = clear_listing_oos()
                st.cache_data.clear()
                st.session_state["last_ingested_oos_file"] = None
                st.session_state["last_ingested_hvc_files"] = []
                st.session_state["last_processed_tx_files"] = []
                st.success(f"La table a été vidée ({count} enregistrements supprimés).")
                st.session_state["confirm_clear_oos"] = False
                st.rerun()

        with col2:
            if st.button("❌ Annuler", key="btn_confirm_no"):
                st.session_state["confirm_clear_oos"] = False
                st.rerun()

    st.markdown("### Supprimer un snapshot précis")
    snapshots = get_oos_snapshot_options()
    if not snapshots:
        st.info("Aucun snapshot OOS disponible.")
        return

    snapshot_values = [item["snapshot_date"] for item in snapshots]
    selected_snapshot = st.selectbox(
        "Heure d'injection à supprimer",
        snapshot_values,
        format_func=lambda value: next(
            f"{value} ({item['row_count']} lignes)"
            for item in snapshots
            if item["snapshot_date"] == value
        ),
        key="oos_snapshot_to_delete",
    )

    if st.button("🗑️ Préparer la suppression de ce snapshot", key="btn_delete_oos_snapshot"):
        st.session_state["confirm_delete_oos_snapshot"] = selected_snapshot

    pending_snapshot = st.session_state.get("confirm_delete_oos_snapshot")
    if pending_snapshot:
        st.warning(
            f"Suppression irréversible du snapshot **{pending_snapshot}**. "
            "Toutes ses lignes seront supprimées, les autres snapshots resteront inchangés."
        )
        confirm_col, cancel_col = st.columns(2)
        with confirm_col:
            if st.button("✅ Confirmer la suppression", key="confirm_delete_snapshot"):
                deleted = delete_oos_snapshot(pending_snapshot)
                st.cache_data.clear()
                st.session_state["confirm_delete_oos_snapshot"] = None
                st.success(f"Snapshot supprimé : {deleted} lignes.")
                st.rerun()
        with cancel_col:
            if st.button("❌ Annuler la suppression", key="cancel_delete_snapshot"):
                st.session_state["confirm_delete_oos_snapshot"] = None
                st.rerun()

# ---------------------------------------------------------------------------
# Layout et filtres
# ---------------------------------------------------------------------------

def _render_layout(options: dict, offline: bool = False):
    """Filtres communs en haut, puis onglets."""
    st.markdown("### Filtres")

    min_d_str = options.get("min_date")
    max_d_str = options.get("max_date")
    try:
        min_d = datetime.strptime(min_d_str, "%Y-%m-%d").date() if min_d_str else datetime.now().date()
        max_d = datetime.strptime(max_d_str, "%Y-%m-%d").date() if max_d_str else datetime.now().date()
    except Exception:
        min_d = datetime.now().date()
        max_d = datetime.now().date()

    from datetime import timedelta
    default_start = max(min_d, max_d - timedelta(days=7)) if max_d else min_d

    c0, c1, c2, c3, c4, c5, c6 = st.columns([1.8, 1.2, 1.2, 1.2, 1.2, 1.2, 1.4])

    with c0:
        if "ohv_dates_pending" in st.session_state:
            pending_dates = st.session_state.pop("ohv_dates_pending")
            if pending_dates is None:
                st.session_state.pop("ohv_dates", None)
            else:
                st.session_state["ohv_dates"] = pending_dates

        dates_selected = st.date_input(
            "Plage de dates",
            value=(default_start, max_d),
            min_value=min_d,
            max_value=max_d,
            key="ohv_dates",
        )
        if isinstance(dates_selected, (tuple, list)) and len(dates_selected) == 2:
            date_start = dates_selected[0].strftime("%Y-%m-%d")
            date_end = dates_selected[1].strftime("%Y-%m-%d")
        elif isinstance(dates_selected, (tuple, list)) and len(dates_selected) == 1:
            date_start = dates_selected[0].strftime("%Y-%m-%d")
            date_end = dates_selected[0].strftime("%Y-%m-%d")
        else:
            date_start = default_start.strftime("%Y-%m-%d")
            date_end = max_d_str

    with c1:
        zone = st.selectbox("Zone", ["Toutes"] + options.get("zone", []), key="ohv_zone")
    with c2:
        territory = st.selectbox("Territoire", ["Toutes"] + options.get("territory", []),
                                  key="ohv_territory")
    with c3:
        cluster = st.selectbox("Cluster", ["Tous"] + options.get("cluster", []), key="ohv_cluster")
    with c4:
        zone_sa = st.selectbox("Zone SA", ["Toutes"] + options.get("zone_sa", []), key="ohv_zone_sa")
    with c5:
        segment_opts = ["Tous"] + options.get("segment_group", [])
        segment_group = st.selectbox("Segment", segment_opts, index=0, key="ohv_segment")
    with c6:
        hour_range = st.slider("Plage horaire", 0, 23, (0, 23), key="ohv_hour")

    if offline:
        tab_listing, tab_variation, tab_tx = st.tabs([
            "Listing OOS", "Variations HVC", "Transactions → OOS"
        ])
    else:
        tab_listing, tab_variation, tab_tx, tab_upload, tab_priorisation = st.tabs([
            "Listing OOS",
            "Variations HVC",
            "Transactions → OOS",
            "Upload / Sync",
            "Priorisation Float"
        ])

    filters = OosHvcFilters(
        zone=zone, territory=territory, cluster=cluster, zone_sa=zone_sa,
        segment_group=segment_group,
        date_start=date_start, date_end=date_end,
        hour_min=hour_range[0], hour_max=hour_range[1],
    )
    if offline:
        return filters, tab_listing, tab_variation, tab_tx
    return filters, tab_listing, tab_variation, tab_tx, tab_upload, tab_priorisation


# ---------------------------------------------------------------------------
# Barre de statut globale
# ---------------------------------------------------------------------------

def _render_global_dashboard(kpis: OosKpis, progression_df: Optional[pd.DataFrame] = None) -> None:
    """
    Affiche les graphiques globaux au-dessus des tabs.
    """

    col1, col2 = st.columns([2, 1])

    with col1:

        fig = _build_progression_chart(
            progression_df=progression_df,
            current_oos=kpis.pct_oos_global,
            previous_oos=kpis.pct_oos_previous,
        )

        st.plotly_chart(
            fig,
            use_container_width=True
        )

    with col2:

        gauge = _build_oos_gauge(
            kpis.pct_oos_global
        )

        st.plotly_chart(
            gauge,
            use_container_width=True
        )

def _render_global_status_bar(kpis: OosKpis) -> None:
    """Bande de KPIs transverses, independante des filtres d'onglet."""
    fresh = f"Snapshot : {kpis.latest_snapshot or 'N/A'} — {kpis.latest_nb_lignes:,} POS"
    st.caption(f"🕐 {fresh}")

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Total POS referentiel", f"{kpis.total_pos_referentiel:,}")
    c2.metric("POS en rupture", f"{kpis.nb_pos_oos:,}")
    c3.metric(
        "% OOS global",
        f"{kpis.pct_oos_global:.1f}%",
        delta=None,
        delta_color="inverse",
    )
    c4.metric("HVC en rupture", f"{kpis.nb_hvc_oos:,}")
    c5.metric("Day HVC moyen", f"{kpis.day_hvc_moyen:.2f}")
    c6.metric("Freq. OOS moy.", f"{kpis.frequence_oos:.1f} snapshots")


# ---------------------------------------------------------------------------
# Composants UI — Classement Commerciaux & POS Fréquemment en Rupture
# ---------------------------------------------------------------------------

def _day_stock_cell_color(val: Any) -> str:
    """Coloration de Day_Stock selon les seuils:
    - 0.0 à 0.8 : Rouge (#ffd6d6)
    - > 0.8 à 0.9 : Jaune (#fff3bf)
    - > 0.9 : Vert (#d8f3dc)
    """
    try:
        v = float(val)
        if v <= 0.8:
            return "background-color: #ffd6d6; color: #9c0006; font-weight: bold;"
        elif v <= 0.9:
            return "background-color: #fff3bf; color: #7d6608; font-weight: bold;"
        else:
            return "background-color: #d8f3dc; color: #155724; font-weight: bold;"
    except (ValueError, TypeError):
        return ""


def _build_commercial_ranking_chart(df_ranking: pd.DataFrame) -> go.Figure:
    """Graphique à barres horizontales du Top 10 des commerciaux par Score Final.
    Badges / codes couleurs:
    - Vert: Score >= 80 (#27ae60)
    - Orange: Score 50 - 79.9 (#f39c12)
    - Rouge: Score < 50 (#e74c3c)
    """
    if df_ranking.empty or "Score Final (/100)" not in df_ranking.columns:
        return go.Figure()

    top10 = df_ranking.head(10).iloc[::-1]  # Inverser pour affichage descendant dans Plotly
    commerciaux = top10["Commercial"].tolist()
    scores = top10["Score Final (/100)"].tolist()

    bar_colors = []
    for s in scores:
        if s >= 80:
            bar_colors.append("#27ae60")  # Vert
        elif s >= 50:
            bar_colors.append("#f39c12")  # Orange
        else:
            bar_colors.append("#e74c3c")  # Rouge

    fig = go.Figure(go.Bar(
        x=scores,
        y=commerciaux,
        orientation="h",
        marker=dict(color=bar_colors),
        text=[f"<b>{s:.2f} pts</b>" for s in scores],
        textposition="outside",
        hovertemplate="<b>%{y}</b><br>Score Final : %{x:.2f} / 100<extra></extra>",
    ))

    fig.update_layout(
        title="<b>Top 10 Commerciaux par Score Final (/100)</b>",
        xaxis=dict(title="Score Final (/100)", range=[0, 110]),
        yaxis=dict(title=""),
        height=380,
        margin=dict(l=20, r=40, t=50, b=30),
        template="plotly_white",
        showlegend=False,
    )
    return fig


def _render_commercial_ranking_section(df_full: pd.DataFrame) -> None:
    st.markdown("### 🏆 Classement des Commerciaux")
    st.caption(
        "Évaluation complète de la performance commerciale : suivi du portefeuille, POS sains restants, "
        "nouveaux POS, récurrence, les 3 pires POS, résolutions effectives et Score Final (/100). "
        "Les rangs sont recalculés séparément par territoire et par Zone SA."
    )

    df_ranking = compute_commercial_ranking(df_full)

    if df_ranking.empty:
        st.info("Aucune donnée disponible pour établir le classement des commerciaux.")
        return

    c_chart, c_kpi = st.columns([1.5, 1.0])
    with c_chart:
        fig_ranking = _build_commercial_ranking_chart(df_ranking)
        st.plotly_chart(fig_ranking, use_container_width=True)
        st.caption("🟢 **Vert (>= 80)**: Excellent | 🟠 **Orange (50-79)**: Moyen | 🔴 **Rouge (< 50)**: À améliorer")
    with c_kpi:
        st.markdown("##### 📌 Synthèse Force de Vente")
        total_ccials = len(df_ranking)
        score_moyen = df_ranking["Score Final (/100)"].mean() if "Score Final (/100)" in df_ranking.columns else 0.0
        tot_portefeuille = int(df_ranking["Portefeuille Total"].sum()) if "Portefeuille Total" in df_ranking.columns else 0
        tot_sains = int(df_ranking["POS Sains (Période)"].sum()) if "POS Sains (Période)" in df_ranking.columns else 0
        tot_actuels = int(df_ranking["POS Rupture Actuelle"].sum()) if "POS Rupture Actuelle" in df_ranking.columns else 0
        tot_nouveaux = int(df_ranking["Nouveaux POS"].sum()) if "Nouveaux POS" in df_ranking.columns else 0
        tot_redondants = int(df_ranking["POS Redondants"].sum()) if "POS Redondants" in df_ranking.columns else 0

        st.metric("Score Moyen Force de Vente", f"{score_moyen:.1f} / 100")
        st.metric("Commerciaux Actifs", f"{total_ccials}")
        st.caption(
            f"💼 Portefeuille Global : **{tot_portefeuille:,} POS** | "
            f"✅ Sains (Période) : **{tot_sains:,}** | "
            f"⚡ En Rupture Actuelle : **{tot_actuels:,}** | "
            f"🆕 Nouveaux OOS : **{tot_nouveaux:,}** | "
            f"🔁 Redondants : **{tot_redondants:,}**"
        )

    st.markdown("#### 📋 Détail du Classement des Commerciaux")

    c_f1, c_f2 = st.columns(2)
    with c_f1:
        terr_opts = ["Tous"] + sorted([t for t in df_ranking["Territoire Commercial"].dropna().unique() if t not in ("N/A", "Inconnu", "")])
        sel_terr = st.selectbox("Filtrer par Territoire Commercial :", terr_opts, index=0, key="ranking_terr_filter")
    with c_f2:
        sa_opts = ["Toutes"] + sorted([s for s in df_ranking["Zone SA Commercial"].dropna().unique() if s not in ("N/A", "Inconnu", "")])
        sel_sa = st.selectbox("Filtrer par Zone SA Commercial :", sa_opts, index=0, key="ranking_sa_filter")

    df_display = df_ranking.copy()
    if sel_terr != "Tous":
        df_display = df_display[df_display["Territoire Commercial"] == sel_terr].reset_index(drop=True)
    if sel_sa != "Toutes":
        df_display = df_display[df_display["Zone SA Commercial"] == sel_sa].reset_index(drop=True)

    if sel_terr != "Tous":
        df_display = df_display.sort_values(["Score Final (/100)", "Total POS Accumulés"], ascending=[False, False]).reset_index(drop=True)
    elif sel_sa != "Toutes":
        df_display = df_display.sort_values(["Score Final (/100)", "Total POS Accumulés"], ascending=[False, False]).reset_index(drop=True)
    else:
        df_display = df_display.sort_values(
            ["Territoire Commercial", "Score Final (/100)", "Total POS Accumulés"],
            ascending=[True, False, False],
            kind="stable",
        ).reset_index(drop=True)
    df_display = df_display.drop(columns=["Rang"], errors="ignore")

    # Indicateurs visuels et colorations conditionnelles sur les colonnes clés
    def _style_score(val):
        try:
            v = float(val)
            if v >= 80: return "background-color: #d4edda; color: #155724; font-weight: bold;"
            elif v >= 50: return "background-color: #fff3cd; color: #856404; font-weight: bold;"
            else: return "background-color: #f8d7da; color: #721c24; font-weight: bold;"
        except Exception: return ""

    def _style_rupture(val):
        try:
            v = int(val)
            if v > 0: return "background-color: #f8d7da; color: #721c24; font-weight: bold;"
            return "background-color: #d4edda; color: #155724;"
        except Exception: return ""

    def _style_sains(val):
        try:
            v = int(val)
            if v > 0: return "background-color: #d4edda; color: #155724; font-weight: bold;"
            return ""
        except Exception: return ""

    def _style_resolution(val):
        try:
            v = float(val)
            if v >= 70: return "background-color: #d4edda; color: #155724; font-weight: bold;"
            elif v < 40: return "background-color: #f8d7da; color: #721c24; font-weight: bold;"
            return "background-color: #fff3cd; color: #856404;"
        except Exception: return ""

    def _style_redondants(val):
        try:
            v = int(val)
            if v >= 2: return "background-color: #f8d7da; color: #721c24; font-weight: bold;"
            elif v == 1: return "background-color: #fff3cd; color: #856404;"
            return ""
        except Exception: return ""

    def _style_local_rank(val):
        rank = str(val)
        if "🥇" in rank: return "background-color: #fff3cd; color: #856404; font-weight: bold;"
        if "🥈" in rank: return "background-color: #e2e8f0; color: #334155; font-weight: bold;"
        if "🥉" in rank: return "background-color: #fce4d6; color: #9a3412; font-weight: bold;"
        return ""

    styled = (
        df_display.style
        .map(_style_score, subset=["Score Final (/100)"])
        .map(_style_rupture, subset=["POS Rupture Actuelle"])
        .map(_style_sains, subset=["POS Sains (Période)"])
        .map(_style_resolution, subset=["Taux Résolution (%)"])
        .map(_style_redondants, subset=["POS Redondants"])
        .map(_style_local_rank, subset=["Rang Territoire", "Rang Zone SA"])
    )
    st.dataframe(styled, use_container_width=True, hide_index=True, height=450)

    c1, c2, c3 = st.columns(3)
    with c1:
        st.download_button(
            "📄 CSV Ranking Commerciaux",
            to_csv(df_display),
            "classement_commerciaux_oos.csv",
            "text/csv",
            key="btn_exp_ranking_csv",
            help="Rangs indépendants par territoire et par Zone SA."
        )
    with c2:
        st.download_button(
            "📊 Excel — vue complète (rangs locaux)",
            to_excel(df_display, sheet_name="Ranking Commerciaux"),
            "classement_commerciaux_oos.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="btn_exp_ranking_xlsx",
            help="Classeur avec les rangs par territoire et par Zone SA, sans rang global continu."
        )
    with c3:
        st.download_button(
            "📑 Excel (par Territoire & Zone SA)",
            export_ranking_to_excel_by_zone(df_ranking),
            "classement_commerciaux_par_territoire_sa.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="btn_exp_ranking_by_zone_xlsx",
            help="Classeur Excel multi-onglets ventilé par Territoire Commercial."
        )


def _render_worst_sites_section(df_full: pd.DataFrame, ref_df: pd.DataFrame, filters: OosHvcFilters) -> None:
    st.markdown("---")
    st.markdown("### 📡 Analyse des Pires Sites en Rupture (Intra-Cluster & Réseau)")
    st.caption(
        "Cartographie des sites sous forte tension : classement de chaque site dans son cluster, "
        "taux de pénétration OOS et déficit estimé de liquidité."
    )

    sites_df = compute_worst_sites_ranking(df_full, ref_df, filters)
    if sites_df.empty:
        st.info("Aucun site sous tension identifié pour ces filtres.")
        return

    c_top, c_search = st.columns([1.5, 2])
    with c_top:
        top_opt = st.selectbox(
            "Afficher les pires sites :",
            ["Top 15", "Top 30", "Top 50", "Tous"],
            index=0,
            key="worst_sites_top_selector"
        )
    with c_search:
        clusters_available = ["Tous"] + sorted([c for c in sites_df["Cluster"].dropna().unique() if c not in ("N/A", "Inconnu", "")])
        sel_cluster = st.selectbox("Filtrer par Cluster :", clusters_available, index=0, key="worst_sites_cluster_filter")

    filtered_sites = sites_df.copy()
    if sel_cluster != "Tous":
        filtered_sites = filtered_sites[filtered_sites["Cluster"] == sel_cluster]

    limit_map = {"Top 15": 15, "Top 30": 30, "Top 50": 50, "Tous": len(filtered_sites)}
    lim = limit_map.get(top_opt, len(filtered_sites))
    display_sites = filtered_sites.head(lim).reset_index(drop=True)

    display_formatted = display_sites.copy()
    if "Déficit Float Estimé" in display_formatted.columns:
        display_formatted["Déficit Float Estimé"] = display_formatted["Déficit Float Estimé"].apply(
            lambda v: f"{int(v):,} FCFA".replace(",", " ") if pd.notna(v) else "0 FCFA"
        )

    styled_sites = (
        display_formatted.style
            .map(_oos_cell_color, subset=["Taux OOS Site (%)"])
    )
    st.dataframe(styled_sites, use_container_width=True, hide_index=True, height=420)

    c_csv, c_xlsx = st.columns(2)
    with c_csv:
        st.download_button(
            "📄 CSV Pires Sites",
            to_csv(display_sites),
            "pires_sites_oos.csv",
            "text/csv",
            key="btn_exp_worst_sites_csv"
        )
    with c_xlsx:
        st.download_button(
            "📊 Excel Pires Sites",
            to_excel(display_sites, sheet_name="Pires Sites OOS"),
            "pires_sites_oos.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="btn_exp_worst_sites_xlsx"
        )


def _render_frequently_oos_section(df_full: pd.DataFrame) -> None:
    st.markdown("---")
    st.markdown("### 🚨 POS Fréquemment en Rupture (OOS Frequently)")
    st.caption(
        "Suivi des POS en rupture fréquente avec segmentation par comportement (%OOS Moyen, Durée Moyenne OOS, Float Moyen et Site de rattachement)."
    )

    c1, c2, c3 = st.columns([2, 1.5, 2])
    with c1:
        behavior_filter = st.selectbox(
            "Filtre de Comportement OOS (Slicing)",
            [
                "Tous",
                "OOS Chroniques",
                "OOS Récurrents",
                "OOS Nouveaux",
                "OOS Occasionnels",
            ],
            key="oos_freq_slicing_select",
            help="Chronique = Rupture lourde ou persistante (>= 3 snapshots consécutifs ou >= 35% du temps). Récurrent = Ruptures répétées sur plusieurs jours ou >= 1.8 fois/jour. Nouveau = 1ère apparition sur le dernier snapshot. Occasionnel = Rupture ponctuelle isolée."
        )
    with c2:
        hour_filter_opts = ["Toutes"] + [f"{h:02d}h" for h in range(24)]
        freq_hour_filter = st.selectbox(
            "Heure de rupture",
            hour_filter_opts,
            key="oos_freq_hour_select",
            help="Filtrer les POS fréquemment en rupture à une heure précise."
        )
    with c3:
        weekend_filter = st.selectbox(
            "Analyse ciblée Week-end (Anticipation)",
            ["Désactivée", "Dimanche seul (via Lundi 06h)", "Samedi uniquement (+Vendredi soir)"],
            key="oos_freq_weekend_filter",
            help="Filtre l'historique sur les périodes du week-end pour repérer les POS qui tombent systématiquement en rupture ces jours-là (afin d'anticiper le réapprovisionnement)."
        )

    hour_val = None if freq_hour_filter == "Toutes" else int(freq_hour_filter.replace("h", ""))
    
    if weekend_filter != "Désactivée":
        hour_val = None  # On annule le filtre horaire manuel car le mode Week-end prend le relais
        if not df_full.empty and "snapshot_date" in df_full.columns:
            ts = pd.to_datetime(df_full["snapshot_date"], errors="coerce")
            if weekend_filter == "Dimanche seul (via Lundi 06h)":
                # Dimanche déduit via Lundi matin 6h
                df_full = df_full[(ts.dt.dayofweek == 0) & (ts.dt.hour == 6)]
            elif weekend_filter == "Samedi uniquement (+Vendredi soir)":
                # Samedi toutes les heures (5) + Vendredi à partir de 18h (4)
                df_full = df_full[
                    (ts.dt.dayofweek == 5) | 
                    ((ts.dt.dayofweek == 4) & (ts.dt.hour >= 18))
                ]

    df_freq = compute_frequently_oos_metrics(df_full, behavior_filter=behavior_filter, hour_filter=hour_val)

    if df_freq.empty:
        st.info("Aucun POS trouvé pour ce filtre de comportement.")
        return

    st.caption(f"📊 **{len(df_freq):,} POS** listés.")

    def _style_freq(row):
        styles = [""] * len(row)
        for i, col in enumerate(row.index):
            if col == "Statut":
                val = str(row[col])
                if val == "Chronique":
                    styles[i] = "background-color: #f8d7da; color: #721c24; font-weight: bold;"
                elif val == "Récurrent":
                    styles[i] = "background-color: #ffe8cc; color: #d9480f; font-weight: bold;"
                elif val == "Nouveau":
                    styles[i] = "background-color: #d0ebff; color: #1864ab; font-weight: bold;"
                else:
                    styles[i] = "background-color: #fff3cd; color: #856404;"
            elif col == "%OOS Moyen":
                try:
                    v = float(row[col])
                    if v >= 40:
                        styles[i] = "background-color: #ffd6d6; color: #9C0006; font-weight: bold;"
                    elif v >= 20:
                        styles[i] = "background-color: #fff3bf; color: #7d6608;"
                except Exception:
                    pass
        return styles

    styled = df_freq.style.apply(_style_freq, axis=1)
    st.dataframe(styled, use_container_width=True, hide_index=True, height=450)

    df_export = df_freq.rename(columns={
        "Numéro POS": "Numero du POS",
        "Nom POS": "Nom du POS",
        "Commercial Attribué": "Ccial en charge"
    })

    c1, c2 = st.columns(2)
    with c1:
        st.markdown(generate_download_link("📄 CSV OOS Frequently", to_csv(df_freq), "pos_frequently_oos.csv", "text/csv"), unsafe_allow_html=True)
    with c2:
        st.markdown(generate_download_link("📊 Excel OOS Frequently", to_excel(df_freq, sheet_name="POS Frequently OOS"), "pos_frequently_oos.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"), unsafe_allow_html=True)

    with st.expander("📸 Fiches images haute résolution (Génération ZIP à la demande)", expanded=False):
        st.caption("💡 Pour accélérer l'affichage de la page, les archives ZIP d'images sont générées uniquement sur demande.")
        cz1, cz2 = st.columns(2)
        with cz1:
            if st.button("🖼️ Générer ZIP par Cluster", key="btn_gen_zip_cluster"):
                with st.spinner("Génération des images par Cluster en cours..."):
                    zip_cluster = _export_images_by_cluster_zip(df_export, cluster_col="Cluster")
                    if zip_cluster:
                        st.markdown(generate_download_link("⬇️ Télécharger ZIP par Cluster", zip_cluster, "frequently_oos_par_cluster.zip", "application/zip"), unsafe_allow_html=True)
                    else:
                        st.warning("Aucune image générée pour les clusters.")
        with cz2:
            if st.button("🖼️ Générer ZIP ETOUDI par Ccial", key="btn_gen_zip_etoudi"):
                df_etoudi = df_export[df_export.get("Territory", "").str.upper() == "YAOUNDE ETOUDI"] if "Territory" in df_export.columns else pd.DataFrame()
                if not df_etoudi.empty:
                    with st.spinner("Génération des images ETOUDI en cours..."):
                        zip_etoudi = _export_images_by_commercial_zip(df_etoudi, ccial_col="Ccial en charge")
                        if zip_etoudi:
                            st.markdown(generate_download_link("⬇️ Télécharger ZIP ETOUDI par Ccial", zip_etoudi, "frequently_oos_etoudi_par_ccial.zip", "application/zip"), unsafe_allow_html=True)
                        else:
                            st.warning("Aucune image générée pour Etoudi.")
                else:
                    st.info("Aucune donnée Etoudi disponible.")


def _style_night_classification(val: Any) -> str:
    s = str(val)
    if "Chronique" in s:
        return "background-color: #f8d7da; color: #721c24; font-weight: bold;"
    elif "Récurrent" in s:
        return "background-color: #fff3cd; color: #856404; font-weight: bold;"
    elif "Occasionnel" in s:
        return "background-color: #e2e3e5; color: #383d41; font-weight: bold;"
    elif "Résilient" in s:
        return "background-color: #d4edda; color: #155724; font-weight: bold;"
    return ""


def _style_night_rupture_count(val: Any) -> str:
    try:
        v = int(val)
        if v >= 4:
            return "background-color: #f8d7da; color: #721c24; font-weight: bold;"
        elif v >= 2:
            return "background-color: #fff3cd; color: #856404; font-weight: bold;"
        elif v == 1:
            return "background-color: #d1ecf1; color: #0c5460;"
        return "color: #28a745;"
    except Exception:
        return ""


def _build_night_oos_gauge(taux_oos_night: float) -> go.Figure:
    fig = go.Figure(go.Indicator(
        mode="gauge+number",
        value=float(taux_oos_night),
        number={"suffix": "%", "valueformat": ".1f", "font": {"size": 30, "color": "#1e293b"}},
        title={
            "text": "<b>Taux de Rupture Nocturne</b><br><span style='font-size:0.8em;color:gray'>% OOS constaté la nuit (20h-06h)</span>",
            "font": {"size": 13}
        },
        gauge={
            "axis": {"range": [0, 100], "ticksuffix": "%", "tickwidth": 1},
            "bar": {"color": "#dc3545" if taux_oos_night >= 40 else ("#ffc107" if taux_oos_night >= 20 else "#28a745")},
            "bgcolor": "white",
            "borderwidth": 1,
            "bordercolor": "#e2e8f0",
            "steps": [
                {"range": [0, 20], "color": "rgba(40, 167, 69, 0.12)"},
                {"range": [20, 40], "color": "rgba(255, 193, 7, 0.15)"},
                {"range": [40, 100], "color": "rgba(220, 53, 69, 0.15)"},
            ],
            "threshold": {
                "line": {"color": "#b91c1c", "width": 4},
                "thickness": 0.8,
                "value": 40.0
            }
        }
    ))
    fig.update_layout(
        height=210,
        margin=dict(l=20, r=20, t=45, b=15),
        paper_bgcolor="rgba(0,0,0,0)",
        font={"family": "sans-serif"}
    )
    return fig


def _render_night_pos_section(base_filters: OosHvcFilters) -> None:
    st.markdown("---")
    st.markdown("### 🌙 Pilotage des POS de Nuit & Tournée Préventive (18h)")
    st.caption(
        "Cartographie opérationnelle des points de vente actifs la nuit (20h00 – 06h00). "
        "Suivi de leur historique de rupture, évaluation du float au petit matin et calage "
        "d'une tournée de fin de journée (avant 18h00) dédiée à leur approvisionnement préventif."
    )

    # 1. Filtres interactifs transversaux
    c_seg, c_class, c_search = st.columns([1.2, 1.2, 2.0])
    with c_seg:
        default_idx = 0
        if base_filters.segment_group:
            up_s = base_filters.segment_group.upper()
            if "HVC" in up_s:
                default_idx = 1
            elif "MVC" in up_s:
                default_idx = 2
            elif "LVC" in up_s:
                default_idx = 3
        seg_filter = st.selectbox(
            "Segment de valeur",
            ["Tous", "HVC", "MVC", "LVC"],
            index=default_idx,
            key="night_oos_seg_sel",
            help="S'applique de manière cohérente à l'ensemble des requêtes sous-jacentes."
        )

    with c_class:
        class_filter = st.selectbox(
            "Classification Rupture",
            ["Toutes", "🔴 Chronique", "🟠 Récurrent", "🟡 Occasionnel", "🟢 Résilient"],
            index=0,
            key="night_oos_class_sel",
            help="Chronique (>=4 ruptures/7j), Récurrent (2-3), Occasionnel (1), Résilient (0)."
        )

    with c_search:
        search_query = st.text_input(
            "🔍 Recherche rapide",
            placeholder="MSISDN, Nom POS, Commercial, CDS, Quartier...",
            key="night_oos_search_input"
        ).strip()

    # 2. Récupération des données consolidées et KPIs
    with st.spinner("Analyse des flux et ruptures nocturnes en cours..."):
        df_night, kpis = compute_night_pos_overview(base_filters, segment_override=seg_filter)

    if df_night.empty:
        st.info("Aucune donnée d'activité nocturne disponible pour les filtres sélectionnés.")
        return

    # 3. Indicateurs synthétiques (Jauge + KPI Cards)
    c_gauge, c_kpi = st.columns([1.3, 2.0])
    with c_gauge:
        fig_g = _build_night_oos_gauge(kpis.get("taux_oos_night", 0.0))
        st.plotly_chart(fig_g, use_container_width=True)
        st.caption("🟢 **Vert (< 20%)**: Maîtrisé | 🟠 **Jaune (20-40%)**: Surveillance | 🔴 **Rouge (>= 40%)**: Alerte Nuit")

    with c_kpi:
        st.markdown("##### 📌 Synthèse Force de Vente & Activité Nocturne")
        k1, k2 = st.columns(2)
        with k1:
            st.metric(
                label="🌙 Taux POS de Nuit",
                value=f"{kpis.get('taux_night_pos', 0.0):.1f}%",
                help=f"{kpis.get('nb_night_pos', 0):,} POS actifs sur un parc total de {kpis.get('total_parc', 0):,} POS filtrés."
            )
            st.metric(
                label="📱 Parc Total Filtré",
                value=f"{kpis.get('total_parc', 0):,} POS",
                help=f"Nombre total de POS dans le référentiel pour le segment '{seg_filter}'."
            )
        with k2:
            st.metric(
                label="⚠️ POS Nuit en Rupture",
                value=f"{kpis.get('nb_oos_night', 0):,} POS",
                help=f"{kpis.get('taux_oos_night', 0.0):.1f}% des POS actifs de nuit ont subi au moins 1 rupture."
            )
            st.metric(
                label="💰 Volume Nocturne Global",
                value=f"{kpis.get('vol_total_night', 0):,.0f} FCFA",
                help="Cumul des transactions enregistrées entre 20h00 et 06h00."
            )

    # 4. Filtrage dynamique local
    df_filtered = df_night.copy()
    if class_filter != "Toutes":
        df_filtered = df_filtered[df_filtered["Classification"] == class_filter]

    if search_query:
        sq = search_query.lower()
        mask = (
            df_filtered["MSISDN"].astype(str).str.lower().str.contains(sq) |
            df_filtered["Nom POS"].astype(str).str.lower().str.contains(sq) |
            df_filtered["Commercial en charge"].astype(str).str.lower().str.contains(sq) |
            df_filtered["Chef de Secteur (CDS)"].astype(str).str.lower().str.contains(sq) |
            df_filtered["Cluster"].astype(str).str.lower().str.contains(sq) |
            df_filtered["Quartier"].astype(str).str.lower().str.contains(sq)
        )
        df_filtered = df_filtered[mask]

    st.markdown("#### 📋 Tableau Détaillé des POS de Nuit & Historique des Ruptures")
    if df_filtered.empty:
        st.warning("Aucun POS ne correspond aux filtres de recherche.")
    else:
        # Ordre strict des colonnes selon le cahier des charges
        cols_order = [
            "MSISDN", "Nom POS", "Segment", "Territoire", "Cluster", "Quartier",
            "Volumétrie Nocturne (FCFA)", "Dernière Heure Active", "Solde Float Actuel (FCFA)",
            "Ruptures Nuit (7j)", "Ruptures Week-end", "Classification",
            "Commercial en charge", "Chef de Secteur (CDS)"
        ]
        cols_present = [c for c in cols_order if c in df_filtered.columns]
        display_df = df_filtered[cols_present].reset_index(drop=True)

        st.caption(
            f"📊 **Affichage : {len(display_df):,} POS de nuit** | "
            f"Segment : **{seg_filter}** | "
            f"🔴 Chroniques : **{(display_df['Classification'] == '🔴 Chronique').sum():,}** | "
            f"🟠 Récurrents : **{(display_df['Classification'] == '🟠 Récurrent').sum():,}** | "
            f"🟡 Occasionnels : **{(display_df['Classification'] == '🟡 Occasionnel').sum():,}** | "
            f"🟢 Résilients : **{(display_df['Classification'] == '🟢 Résilient').sum():,}**"
        )

        styled_night = (
            display_df.style
            .format({
                "Volumétrie Nocturne (FCFA)": "{:,.0f}",
                "Solde Float Actuel (FCFA)": "{:,.0f}",
                "Ruptures Nuit (7j)": "{:,.0f}",
                "Ruptures Week-end": "{:,.0f}",
            })
            .map(_style_night_classification, subset=["Classification"])
            .map(_style_night_rupture_count, subset=["Ruptures Nuit (7j)"])
        )
        st.dataframe(styled_night, use_container_width=True, hide_index=True, height=520)

        # 5. Export direct CSV & Excel pour tournée 18h
        st.markdown("##### 🚐 Export Tournée Préventive (Avant 18h00)")
        st.caption(
            "Export direct de la liste ciblée des POS de nuit pour permettre aux équipes terrain et aux CDS "
            "de caler une tournée de fin de journée (avant 18h00) dédiée à leur approvisionnement préventif."
        )
        ec1, ec2 = st.columns(2)
        with ec1:
            st.download_button(
                "📄 Télécharger CSV Tournée 18h (pos_de_nuit_oos.csv)",
                to_csv(display_df),
                "pos_de_nuit_oos.csv",
                "text/csv",
                key="btn_exp_night_oos_csv",
            )
        with ec2:
            st.download_button(
                "📊 Télécharger Excel Tournée 18h (pos_de_nuit_oos.xlsx)",
                to_excel(display_df, sheet_name="Tournée 18h POS Nuit"),
                "pos_de_nuit_oos.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="btn_exp_night_oos_xlsx",
            )


# ---------------------------------------------------------------------------
# Onglet Listing OOS
# ---------------------------------------------------------------------------

def _render_listing_tab(listing: OosListingContext, base_filters: OosHvcFilters) -> None:
    # Charge le dataset complet pour la plage temporelle sélectionnée
    df_full = get_oos_full_dataset(base_filters)
    ref_df = get_all_pos()

    st.caption(
        "📸 Captures de référence : 9h50 → snapshot 10h, 13h50 → 14h et 17h50 → 18h. "
        "Le listing OOS ne contient que les POS en rupture : un POS non listé peut être sain, "
        "donc son absence individuelle de capture ne peut pas être déterminée sans fichier exhaustif de présence."
    )

    # Section 1 : Classement des Commerciaux
    _render_commercial_ranking_section(df_full)

    # Section 2 : Analyse des Pires Sites en Rupture
    _render_worst_sites_section(df_full, ref_df, base_filters)

    # Section 3 : POS Fréquemment en Rupture avec Métriques Avancées & Slicing
    _render_frequently_oos_section(df_full)

    # Section 4 : Pilotage des POS de Nuit & Tournée Préventive 18h
    _render_night_pos_section(base_filters)

    st.markdown("---")
    st.markdown("### 📸 Détail du Snapshot Instantané & Couverture")

    # Filtres supplementaires propres a cet onglet
    c1, c2, c3 = st.columns(3)
    with c1:
        snapshot_date = st.text_input(
            "Snapshot spécifique (YYYY-MM-DD HH:MM:SS)", value="", key="oos_snapshot",
            help="Laisser vide pour le dernier snapshot disponible."
        )
    with c2:
        segment_options = ["Tous", "1-HVC", "2-MVC", "3-LVC", "4-Others"]
        segment_group = st.selectbox("Segment (listing uniquement)", segment_options, index=0, key="oos_segment")
    with c3:
        status_filter = st.selectbox(
            "Filtrer par Statut",
            ["Tous", "Chronique", "Récurrent", "Nouveau", "Occasionnel"],
            index=0,
            key="oos_status_filter",
            help="Filtrer le listing des POS par gravité de rupture."
        )

    if listing.is_empty:
        st.warning(listing.message or "Aucune donnée OOS pour ce snapshot.")
        return

    # Couverture OOS interactive
    st.markdown("#### Couverture OOS")
    cov_level = st.radio(
        "Niveau de regroupement de la couverture :",
        ["Cluster", "Zone SA", "Territoire"],
        horizontal=True,
        key="oos_cov_level_selector",
    )
    cov_df = compute_coverage(listing.table, ref_df, base_filters, group_level=cov_level)
    if not cov_df.empty:
        st.dataframe(
            cov_df.style
                .map(_oos_cell_color, subset=["Taux OOS (%)"]),
            use_container_width=True,
            hide_index=True,
        )

    st.markdown("#### Détail des POS en rupture")
    display = _build_oos_display(listing.table)
    if status_filter != "Tous" and "Statut" in display.columns:
        display = display[display["Statut"] == status_filter].reset_index(drop=True)

    # Affichage du récapitulatif dynamique des statuts
    if not display.empty and "Statut" in display.columns:
        counts = display["Statut"].value_counts().to_dict()
        st.caption(
            f"📊 **Affichés : {len(display):,} POS** | "
            f"🔴 **{counts.get('Chronique', 0):,} Chroniques** | "
            f"🟠 **{counts.get('Récurrent', 0):,} Récurrents** | "
            f"🔵 **{counts.get('Nouveau', 0):,} Nouveaux** | "
            f"🟡 **{counts.get('Occasionnel', 0):,} Occasionnels**"
        )

    styled = display.style.apply(_oos_column_color, axis=1)
    st.dataframe(styled, use_container_width=True, hide_index=True, height=650)

    st.markdown("#### Export")
    styles = _oos_styles()
    group_col = "Cluster" if "Cluster" in display.columns else None
    _render_exports_oos(display, styles, group_col)

    # Deduction du commercial pour les POS Non attribués
    _render_deduced_commercials_section(display)

    # ------------------------------------------------------------------
    # HVC Fréquemment en OOS (alerte chronique)
    # ------------------------------------------------------------------
    _render_hvc_frequently_oos(base_filters)


def _render_deduced_commercials_section(display: pd.DataFrame) -> None:
    """Affiche le tableau d'attribution des commerciaux enrichi avec la déduction SQL
    (nombre de transactions max avec tie-break sur la date) pour les POS marqués 'Non attribué'."""
    st.markdown("---")
    st.markdown("#### 🤝 Commerciaux & Zone SA Déduits (POS Non Attribués)")
    st.caption(
        "Recherche SQL exécutée sur les MSISDNs 'Non attribué' dans le listing OOS pour déterminer "
        "l'intervenant le plus fréquent (mode / nombre de transactions max) avec tie-break sur la date la plus récente."
    )

    if display.empty:
        st.info("Aucune donnée OOS à analyser.")
        return

    # Utilisation de la fonction enrich_oos_listing_with_deduced_commercials du controller
    enriched_df = enrich_oos_listing_with_deduced_commercials(display)

    # Construction du tableau spécifique avec les colonnes enrichies
    deduced_df = pd.DataFrame()
    deduced_df["Numero du POS"] = enriched_df.get("Numero du POS", enriched_df.get("msisdn", ""))
    deduced_df["Nom du POS"] = enriched_df.get("Nom du POS", enriched_df.get("full_name", ""))

    # --- Nouvelles Colonnes Ajoutées ---
    deduced_df["MSISDN Intervenant"] = enriched_df["MSISDN Intervenant"].fillna("-")
    deduced_df["Nom du commercial / Intervenant"] = (
        enriched_df["Commercial (via transactions)"]
        .fillna(enriched_df.get("Ccial en charge", "Non attribué"))
    )
    deduced_df["Type Intervenant"] = enriched_df["Type Intervenant"].fillna("N/A")
    deduced_df["Zone_SA du commercial"] = enriched_df["Zone_SA (déduit)"].fillna("N/A")

    # Masque des POS déduits via transactions
    is_deduced_mask = enriched_df["Commercial (via transactions)"].notna() & (
        enriched_df["Commercial (via transactions)"].astype(str).str.strip() != ""
    )
    deduced_df["Statut"] = is_deduced_mask.map(
        {True: "Déduit via transactions", False: "Initialement attribué"}
    )

    c_opt, c_btn = st.columns([3, 1])
    with c_opt:
        only_unassigned = st.checkbox(
            "Afficher uniquement les POS déduits (initialement 'Non attribué')",
            value=True,
            key="chk_only_deduced_pos",
        )

    if only_unassigned:
        final_table = deduced_df[is_deduced_mask].reset_index(drop=True)
    else:
        final_table = deduced_df.reset_index(drop=True)

    if final_table.empty:
        if only_unassigned:
            st.info("Aucun POS 'Non attribué' n'a pu être associé à un intervenant via l'historique des transactions.")
        else:
            st.info("Aucune donnée disponible.")
    else:
        st.dataframe(final_table, use_container_width=True, hide_index=True)

    with c_btn:
        excel_bytes = to_excel(final_table, sheet_name="Commerciaux Déduits")
        st.download_button(
            label="📊 Export Excel Unique",
            data=excel_bytes,
            file_name="pos_oos_commerciaux_deduits.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="btn_export_deduced_excel",
        )

def _build_oos_display(df: pd.DataFrame) -> pd.DataFrame:
    """Construit le tableau avec le même design que pos_oos_listing.py."""
    display = pd.DataFrame()

    display["Numero du POS"] = df.get("msisdn", df.get("MSISDN", ""))
    display["Nom du POS"] = df.get("full_name", df.get("Nom du POS", "Non trouvé"))
    display["Ccial en charge"] = df.get("commercial", df.get("Ccial en charge", "Non attribué"))
    display["Locality"] = df.get("sitename", df.get("locality", df.get("Locality", df.get("site_key", "N/A"))))
    display["Cluster"] = df.get("cluster", df.get("Cluster", "N/A"))
    display["Territory"] = df.get("territory", df.get("Territory", "N/A"))
    display["Zone"] = df.get("zone", df.get("Zone", "N/A"))
    display["Segment group"] = df.get("segment_group", df.get("Segment Group", "N/A"))

    # Nouvelles colonnes demandées: Rupture, Statut, Historique (carrés d'évolution)
    display["Rupture"] = pd.to_numeric(df.get("Rupture", df.get("appearances", 1)), errors="coerce").fillna(1).astype(int)
    display["Statut"] = df.get("Statut", "Occasionnel")
    display["Historique"] = df.get("Historique", "🟥")

    display["Day_Target"] = pd.to_numeric(df.get("day_target", df.get("Day_Target", 0)), errors="coerce").fillna(0).astype(int)
    display["OOS"] = pd.to_numeric(df.get("oos_pct", df.get("OOS", 0)), errors="coerce").fillna(0).astype(int)
    display["Float"] = pd.to_numeric(df.get("float_amount", df.get("Float", 0)), errors="coerce").fillna(0).astype(int)

    # Recherche dynamique de la colonne contenant la date
    date_col = next((c for c in df.columns if c.strip().lower() in ["last_trx_time", "last trx time", "date dernière balance", "tx_date", "created_at"]), None)

    if date_col:
        # Conversion flexible avec format mixte et support des formats FR
        last_dt = pd.to_datetime(df[date_col], errors="coerce", format="mixed", dayfirst=True)
        display["Date dernière balance"] = last_dt.dt.strftime("%d/%m/%Y %H:%M").fillna("N/A")
    else:
        display["Date dernière balance"] = "N/A"

    return display.reset_index(drop=True)

def _oos_column_color(row: pd.Series) -> list[str]:
    styles = [""] * len(row)
    for i, col in enumerate(row.index):
        if col == "Day_Target":
            styles[i] = "background-color: #C8E6C9; color: #2E7D32"
        elif col == "OOS":
            styles[i] = "background-color: #FFF9C4; color: #F57F17"
        elif col == "Float":
            styles[i] = "background-color: #FFCDD2; color: #C62828"
        elif col == "Statut":
            val = str(row[col])
            if val == "Chronique":
                styles[i] = "background-color: #f8d7da; color: #721c24; font-weight: bold;"
            elif val == "Récurrent":
                styles[i] = "background-color: #ffe8cc; color: #d9480f; font-weight: bold;"
            elif val == "Nouveau":
                styles[i] = "background-color: #d0ebff; color: #1864ab; font-weight: bold;"
            else:
                styles[i] = "background-color: #fff3cd; color: #856404;"
        elif col == "Rupture":
            styles[i] = "font-weight: bold;"
    return styles


def _oos_cell_color(val: Any) -> str:
    try:
        v = float(val)
        if v >= _OOS_SEUIL_JAUNE:
            return "background-color: #ffd6d6"
        if v >= _OOS_SEUIL_VERT:
            return "background-color: #fff3bf"
        return "background-color: #d8f3dc"
    except Exception:
        return ""


def _oos_styles() -> dict:
    return {
        "sheet_name": "Listing OOS",
        "formats": {"Float": "#,##0", "Day Target": "#,##0"},
        "rules": [
            {"columns": ["OOS"], "op": ">=", "value": _OOS_SEUIL_JAUNE, "style": {"fill": "#ffd6d6"}},
            {"columns": ["OOS"], "op": "between", "value": (_OOS_SEUIL_VERT, _OOS_SEUIL_JAUNE - 0.01), "style": {"fill": "#fff3bf"}},
            {"columns": ["OOS"], "op": "<", "value": _OOS_SEUIL_VERT, "style": {"fill": "#d8f3dc"}},
        ],
    }


def _render_hvc_frequently_oos(filters: OosHvcFilters) -> None:
    """Affiche la liste des HVC en OOS chronique (plusieurs snapshots consécutifs).

    Avertissement BI : un HVC présent dans listing_oos sur plusieurs snapshots
    successifs est un signal fort de défaillance structurelle (float insuffisant,
    approvisionnement manquant, désengagement du POS). Cette liste permet au
    chef de zone d'agir en priorité.
    """
    with st.expander("🚨 HVC en rupture fréquente (chroniquement OOS)", expanded=False):
        min_snap = st.slider(
            "Nombre minimum de snapshots en OOS", 1, 10, 2,
            key="oos_hvc_min_snap",
            help="Un HVC qui apparaît en rupture sur X snapshots consécutifs ou plus est considéré chroniquement OOS.",
        )
        df = build_hvc_frequently_oos(filters, min_snapshots=min_snap)
        if df.empty:
            st.info(
                f"Aucun HVC en rupture sur {min_snap}+ snapshots pour ces filtres. "
                "Le parc HVC est en bonne santé sur la période analysée."
            )
            return

        st.caption(
            f"📊 **{len(df)} HVC** en rupture sur au moins **{min_snap} snapshot(s)** — "
            f"OOS moyen : **{df['pct_oos_moy'].mean():.1f}%**"
        )

        # Renommage pour affichage
        display = df.rename(columns={
            "msisdn":            "MSISDN HVC",
            "territory":         "Territoire",
            "cluster":           "Cluster",
            "segment_group":     "Segment",
            "nb_snapshots_oos":  "Nb snapshots en OOS",
            "pct_oos_moy":       "% OOS moyen",
            "last_snapshot_date": "Dernier snapshot OOS",
        })

        def _color_oos(val: Any) -> str:
            try:
                v = float(val)
                if v >= _OOS_SEUIL_JAUNE:
                    return "background-color:#ffd6d6;color:#9C0006;font-weight:bold"
                if v >= _OOS_SEUIL_VERT:
                    return "background-color:#fff3bf;color:#7d6608"
                return "background-color:#d8f3dc;color:#155724"
            except Exception:
                return ""

        def _color_snaps(val: Any) -> str:
            try:
                v = int(val)
                if v >= 5:
                    return "background-color:#ffd6d6;color:#9C0006;font-weight:bold"
                if v >= 3:
                    return "background-color:#fff3bf"
                return ""
            except Exception:
                return ""

        styled = (
            display.style
            .map(_color_oos, subset=["% OOS moyen"])
            .map(_color_snaps, subset=["Nb snapshots en OOS"])
        )
        st.dataframe(styled, width="stretch", hide_index=True)

        # Export rapide
        col_csv, col_xlsx = st.columns(2)
        col_csv.download_button(
            "📄 CSV", to_csv(display), "hvc_frequently_oos.csv",
            "text/csv", key="hvc_freq_oos_csv"
        )
        col_xlsx.download_button(
            "📊 Excel", to_excel(display, sheet_name="HVC Freq OOS"),
            "hvc_frequently_oos.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="hvc_freq_oos_xlsx"
        )

@st.cache_data(show_spinner=False, ttl=300)
def _export_images_by_cluster_zip(df: pd.DataFrame, cluster_col: str = "Cluster") -> Optional[bytes]:
    if df.empty or cluster_col not in df.columns:
        return None
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for cluster in sorted(df[cluster_col].dropna().unique().tolist()):
            df_c = df[df[cluster_col] == cluster]
            if df_c.empty:
                continue
            if "Ccial en charge" in df_c.columns:
                df_c = df_c.sort_values(by="Ccial en charge", ascending=True)
            pages = _render_pos_table_pages(df_c, f"POS OOS — {cluster}")
            clean_name = re.sub(r'[^\w\-_\. ]', '_', str(cluster))
            for i, png in enumerate(pages, start=1):
                suffix = f"_p{i}" if len(pages) > 1 else ""
                zf.writestr(f"pos_oos_{clean_name}{suffix}.png", png)
    return zip_buffer.getvalue()

@st.cache_data(show_spinner=False, ttl=300)
def _export_images_by_commercial_zip(df: pd.DataFrame, ccial_col: str = "Ccial en charge") -> Optional[bytes]:
    if df.empty or ccial_col not in df.columns:
        return None
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for ccial in sorted(df[ccial_col].dropna().unique().tolist()):
            df_c = df[df[ccial_col] == ccial]
            if df_c.empty:
                continue
            pages = _render_pos_table_pages(df_c, f"POS OOS — {ccial}")
            clean_name = re.sub(r'[^\w\-_\. ]', '_', str(ccial))
            for i, png in enumerate(pages, start=1):
                suffix = f"_p{i}" if len(pages) > 1 else ""
                zf.writestr(f"pos_oos_{clean_name}{suffix}.png", png)
    return zip_buffer.getvalue()


def _render_exports_oos(df: pd.DataFrame, styles: dict, group_col: Optional[str]) -> None:
    has_group = bool(group_col) and group_col in df.columns
    df_etoudi = df[df.get("Territory", "").str.upper() == "YAOUNDE ETOUDI"] if "Territory" in df.columns else pd.DataFrame()
    has_etoudi = not df_etoudi.empty

    num_cols = 2
    if has_group: num_cols += 1
    if has_etoudi: num_cols += 1

    cols = st.columns(num_cols)
    col_idx = 0

    cols[col_idx].download_button("CSV", to_csv(df), "oos_listing.csv", "text/csv", key="oos_csv")
    col_idx += 1

    cols[col_idx].download_button(
        "Excel", to_excel(df, styles=styles, sheet_name="Listing OOS"),
        "oos_listing.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="oos_xlsx",
    )
    col_idx += 1

    if has_group:
        zip_file = _export_images_by_cluster_zip(df, cluster_col=group_col)
        if zip_file:
            cols[col_idx].download_button(
                "ZIP par cluster", zip_file, "oos_listing_by_cluster.zip", "application/zip",
                key="oos_zip",
            )
        col_idx += 1
        
    if has_etoudi:
        zip_etoudi = _export_images_by_commercial_zip(df_etoudi)
        if zip_etoudi:
            cols[col_idx].download_button(
                "📸 ETOUDI par Ccial (ZIP)", zip_etoudi, "oos_etoudi_par_ccial.zip", "application/zip",
                key="oos_etoudi_zip",
            )
        col_idx += 1


# ---------------------------------------------------------------------------
# Onglet Variations HVC
# ---------------------------------------------------------------------------

def _render_variation_tab(
    variation: HvcVariationContext,
    base_filters: OosHvcFilters,
    options: dict,
) -> None:
    """Onglet Variations HVC — design identique à hvc_oos_variation.py."""

    snapshots = variation.available_snapshots
    if len(snapshots) < 2:
        st.info("Chargez au moins deux snapshots pour comparer (onglet Upload / Sync).")
        return

    # ---------- Sélection T1 / T2 ----------
    c1, c2 = st.columns(2)
    with c1:
        t1 = st.selectbox("Snapshot T1 (référence)", snapshots, index=0, key="hvc_t1")
    with c2:
        t2 = st.selectbox(
            "Snapshot T2 (cible)",
            snapshots,
            index=len(snapshots) - 1,
            key="hvc_t2",
        )

    if t1 == t2:
        st.warning("Les deux snapshots doivent être différents.")
        return

    # Labels courts (ex: 10h, 14h)
    def _short_label(ts: str) -> str:
        try:
            dt = pd.to_datetime(ts)
            return f"{dt.hour}h"
        except Exception:
            return ts[-5:] if len(ts) > 5 else ts

    old_label = _short_label(t1)
    new_label = _short_label(t2)

    st.markdown(f"### 🔄 Comparaison : **{old_label}** ➔ **{new_label}**")

    # ---------- Chargement des deux snapshots ----------
    try:
        df_t1 = _load_hvc_snapshot(t1, base_filters)
        df_t2 = _load_hvc_snapshot(t2, base_filters)
    except Exception as e:
        st.error(f"Erreur chargement snapshots : {e}")
        return

    if df_t1.empty or df_t2.empty:
        st.warning("Données insuffisantes pour un des deux snapshots.")
        return

    # Adapter au format attendu par compute_multiindex_variation
    def _to_original_format(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        if "site_key" not in out.columns and "SITENAME" in out.columns:
            out["site_key"] = out["SITENAME"].astype(str).str.strip().str.upper()
        if "SITENAME" not in out.columns and "site_key" in out.columns:
            out["SITENAME"] = out["site_key"]
        # Colonnes attendues
        rename = {}
        if "day_hvc" in out.columns:
            rename["day_hvc"] = "#day HVC"
        if "oos_pct" in out.columns:
            # oos_pct est souvent une fraction 0-1
            out["oos_pct"] = pd.to_numeric(out["oos_pct"], errors="coerce").fillna(0)
            out["oos_pct"] = out["oos_pct"].apply(lambda v: v if v > 1 else v)  # déjà en fraction ou %
            rename["oos_pct"] = "%OOS HVC"
        out = out.rename(columns=rename)
        keep = [c for c in ["site_key", "SITENAME", "#day HVC", "%OOS HVC"] if c in out.columns]
        return out[keep].drop_duplicates(subset=["site_key"], keep="last")

    old_df = _to_original_format(df_t1)
    new_df = _to_original_format(df_t2)

    # Zones + DSM (comme l'original)
    zones_df = load_zones_mapping_from_setting()
    dsm_df = load_dsm_mapping_from_settings()

    if zones_df.empty:
        st.warning("Fichier Zones manquant dans Settings — les territoires/clusters seront incomplets.")

    multi_df = compute_multiindex_variation(
        old_df, new_df, zones_df, dsm_df, old_label, new_label
    )

    if multi_df.empty:
        st.info("Aucun site commun entre les deux snapshots.")
        return

    # ---------- Filtres ----------
    col_f1, col_f2, col_f3 = st.columns(3)

    territory_col = ("Informations", "TERRITORY")
    cluster_col = ("Informations", "Cluster")
    site_col = ("Informations", "SITENAME")

    with col_f1:
        all_terrs = sorted(multi_df[territory_col].dropna().unique().tolist()) if territory_col in multi_df.columns else []
        selected_terrs = st.multiselect(
            "🌍 Filtre Territoire",
            options=all_terrs,
            default=all_terrs,
            key="var_territory",
        )

    with col_f2:
        if territory_col in multi_df.columns and selected_terrs:
            sub = multi_df[multi_df[territory_col].isin(selected_terrs)]
            cluster_list = sorted(sub[cluster_col].dropna().unique().tolist())
        else:
            cluster_list = sorted(multi_df[cluster_col].dropna().unique().tolist()) if cluster_col in multi_df.columns else []
        selected_clusters = st.multiselect(
            "📍 Filtre Cluster",
            options=cluster_list,
            default=cluster_list,
            key="var_cluster",
        )

    with col_f3:
        search_query = st.text_input("🔍 Rechercher un site...", key="var_search").strip()

    # Application des filtres
    filtered_df = multi_df.copy()
    if territory_col in filtered_df.columns and selected_terrs:
        filtered_df = filtered_df[filtered_df[territory_col].isin(selected_terrs)]
    if cluster_col in filtered_df.columns and selected_clusters:
        filtered_df = filtered_df[filtered_df[cluster_col].isin(selected_clusters)]
    if search_query and site_col in filtered_df.columns:
        filtered_df = filtered_df[
            filtered_df[site_col].astype(str).str.contains(search_query, case=False, na=False)
        ]

    # ---------- KPIs ----------
    tot_day_old = filtered_df[(f"🕒 {old_label}", "#day HVC")].sum()
    tot_day_new = filtered_df[(f"🕒 {new_label}", "#day HVC")].sum()
    avg_oos_old = filtered_df[(f"🕒 {old_label}", "%OOS HVC")].mean()
    avg_oos_new = filtered_df[(f"🕒 {new_label}", "%OOS HVC")].mean()
    n_sites = len(filtered_df)

    k1, k2, k3 = st.columns(3)
    k1.metric("Nombre de sites", n_sites)
    k2.metric(
        "Moyenne #day HVC",
        f"{tot_day_new / max(1, n_sites):.2f}",
        delta=f"{(tot_day_new - tot_day_old) / max(1, n_sites):+.2f}",
    )
    k3.metric(
        "%OOS HVC Moyen Global",
        f"{avg_oos_new:.2f}%",
        delta=f"{avg_oos_new - avg_oos_old:+.2f}%",
        delta_color="inverse",
    )

    # ---------- Top 5 / Flop 5 ----------
    render_plotly_top_flops(filtered_df)

    # ---------- Tableau MultiIndex formaté ----------
    st.dataframe(
        get_formatted_styler(filtered_df, old_label, new_label),
        use_container_width=True,
        hide_index=True,
        height=520,
    )

    # ---------- Exports ----------
    st.markdown("#### Export")
    c_exp1, c_exp2 = st.columns(2)

    with c_exp1:
        excel_bytes = export_df_to_excel_by_territory(filtered_df, old_label, new_label)
        st.download_button(
            label="📊 Excel (par Territoires)",
            data=excel_bytes,
            file_name=f"variation_hvc_oos_{old_label}_to_{new_label}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="hvc_excel_terr",
        )

    # with c_exp2:
    #     png_bytes = render_table_image(
    #         filtered_df,
    #         old_label,
    #         new_label,
    #         title=f"Variation %OOS HVC — {old_label} → {new_label}",
    #     )
    #     st.download_button(
    #         label="🖼️ Image PNG (vue actuelle)",
    #         data=png_bytes,
    #         file_name=f"variation_hvc_oos_{old_label}_to_{new_label}.png",
    #         mime="image/png",
    #         key="hvc_png_current",
    #     )

    with c_exp2:
        zip_cluster_bytes = export_images_by_clusters_zip(filtered_df, old_label, new_label)
        if zip_cluster_bytes:
            st.download_button(
                label="📸 Images PNG par Cluster (ZIP)",
                data=zip_cluster_bytes,
                file_name=f"captures_clusters_{old_label}_to_{new_label}.zip",
                mime="application/zip",
                key="hvc_zip_cluster",
            )
        else:
            st.caption("Aucune donnée par cluster.")

    # with c_exp3:
    #     zip_bytes = export_images_by_territories_zip(filtered_df, old_label, new_label)
    #     if zip_bytes:
    #         st.download_button(
    #             label="📸 Images PNG par Territoire (ZIP)",
    #             data=zip_bytes,
    #             file_name=f"captures_territoires_{old_label}_to_{new_label}.zip",
    #             mime="application/zip",
    #             key="hvc_zip_terr",
    #         )

def _render_variation_kpis(kpis: dict) -> None:
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Day HVC T1", f"{kpis.get('day_hvc_t1', 0):.2f}")
    c2.metric(
        "Day HVC T2",
        f"{kpis.get('day_hvc_t2', 0):.2f}",
        delta=f"{kpis.get('delta_day_hvc_global', 0):+.2f}",
    )
    c3.metric("% OOS T1", f"{kpis.get('oos_t1_pct', 0):.1f}%")
    c4.metric(
        "% OOS T2",
        f"{kpis.get('oos_t2_pct', 0):.1f}%",
        delta=f"{kpis.get('oos_t2_pct', 0) - kpis.get('oos_t1_pct', 0):+.1f} pp",
        delta_color="inverse",
    )
    c5.metric(
        "Sites ameliores / deteriores",
        f"{kpis.get('sites_ameliores', 0)} / {kpis.get('sites_deteriores', 0)}",
    )


# ---------------------------------------------------------------------------
# Graphes Plotly
# ---------------------------------------------------------------------------

def _build_progression_chart(
    progression_df: Optional[pd.DataFrame] = None,
    current_oos: float = 0.0,
    previous_oos: float = 0.0,
) -> go.Figure:
    fig = go.Figure()
    hours_labels = [f"{h:02d}h" for h in range(24)]

    has_real_data = (
        progression_df is not None
        and not progression_df.empty
        and "date" in progression_df.columns
        and "hour" in progression_df.columns
        and "oos_pct" in progression_df.columns
    )

    if has_real_data:
        dates = sorted([d for d in progression_df["date"].dropna().unique() if str(d).strip()])
        latest_date = dates[-1] if dates else None
        previous_date = dates[-2] if len(dates) >= 2 else None

        j_data = progression_df[progression_df["date"] == latest_date] if latest_date else pd.DataFrame()
        j1_data = progression_df[progression_df["date"] == previous_date] if previous_date else pd.DataFrame()

        j_map = j_data.groupby("hour")["oos_pct"].last().to_dict() if not j_data.empty else {}
        j1_map = j1_data.groupby("hour")["oos_pct"].last().to_dict() if not j1_data.empty else {}

        y_j = [j_map.get(h) for h in range(24)]
        y_j1 = [j1_map.get(h) for h in range(24)]

        # Si une seule date : utiliser previous_oos comme point de reference J-1
        if previous_date is None and previous_oos is not None:
            # Place previous_oos sur les heures ou J a une valeur (reference plate)
            y_j1 = [previous_oos if y_j[h] is not None else None for h in range(24)]
            label_j1 = f"J-1 (ref KPI {previous_oos:.1f}%)"
        else:
            label_j1 = f"J-1 ({previous_date})" if previous_date else "J-1"

        label_j = f"J ({latest_date})" if latest_date else "J"

        fig.add_trace(go.Scatter(
            x=hours_labels, y=y_j1, name=label_j1,
            mode="lines+markers",
            line=dict(color="#95a5a6", width=2, dash="dash"),
            marker=dict(size=6), connectgaps=True,
            hovertemplate="%{x}<br>J-1: %{y:.1f}%<extra></extra>",
        ))
        fig.add_trace(go.Scatter(
            x=hours_labels, y=y_j, name=label_j,
            mode="lines+markers",
            line=dict(color="#e74c3c", width=2.5),
            marker=dict(size=7), connectgaps=True,
            hovertemplate="%{x}<br>J: %{y:.1f}%<extra></extra>",
        ))

    elif current_oos or previous_oos:
        # Fallback : 2 points KPI (pas de serie horaire)
        now_h = datetime.now().hour
        y_j = [None] * 24
        y_j1 = [None] * 24
        y_j[now_h] = current_oos
        y_j1[now_h] = previous_oos

        fig.add_trace(go.Scatter(
            x=hours_labels, y=y_j1, name=f"J-1 ({previous_oos:.1f}%)",
            mode="markers", marker=dict(size=10, color="#95a5a6"),
        ))
        fig.add_trace(go.Scatter(
            x=hours_labels, y=y_j, name=f"J ({current_oos:.1f}%)",
            mode="markers", marker=dict(size=12, color="#e74c3c"),
        ))
        fig.add_annotation(
            text="Historique horaire insuffisant — affichage des KPIs courant / précédent",
            xref="paper", yref="paper", x=0.5, y=0.95, showarrow=False,
            font=dict(size=11, color="#7f8c8d"),
        )
    else:
        fig.add_annotation(
            text="Pas encore assez d'historique de snapshots horodatés pour tracer l'évolution horaire.",
            xref="paper", yref="paper", x=0.5, y=0.5, showarrow=False,
            font=dict(size=13, color="#7f8c8d"),
        )

    fig.update_layout(
        title="Progression OOS (J vs J-1) par heure",
        height=330,
        margin=dict(l=20, r=20, t=60, b=20),
        yaxis_title="Taux OOS (%)",
        xaxis_title="Heures de la journée",
        template="plotly_white",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
    )
    return fig


def _build_oos_gauge(current_oos: float) -> go.Figure:
    """
    Gauge radial moderne inspiré de Power BI.
    """

    if current_oos <= 20:
        value_color = "#2ecc71"
    elif current_oos < 30:
        value_color = "#f39c12"
    else:
        value_color = "#e74c3c"

    fig = go.Figure(
        go.Indicator(
            mode="gauge+number",

            value=current_oos,

            number={
                "suffix": "%",
                "font": {
                    "size": 64,          # << beaucoup plus gros
                    "color": value_color,
                    "family": "Arial Black",
                },
            },

            title={
                "text": "<b>OOS ACTUEL</b>",
                "font": {
                    "size": 24,
                },
            },

            gauge={

                "shape": "angular",

                "axis": {
                    "range": [0, 100],
                    "tickwidth": 2,
                    "tickcolor": "#777",
                    "tickfont": {"size": 14},
                },

                "bar": {
                    "color": "#2c3e50",
                    "thickness": 0.18,
                },

                "bgcolor": "white",

                "borderwidth": 0,

                "steps": [

                    {
                        "range": [0, 20],
                        "color": "#2ecc71",
                    },

                    {
                        "range": [20, 30],
                        "color": "#f4d03f",
                    },

                    {
                        "range": [30, 100],
                        "color": "#e74c3c",
                    },

                ],

                "threshold": {
                    "line": {
                        "color": "#2c3e50",
                        "width": 6,
                    },
                    "thickness": 0.85,
                    "value": current_oos,
                },

            },
        )
    )

    fig.update_layout(

        height=360,

        margin=dict(
            l=20,
            r=20,
            t=60,
            b=10,
        ),

        paper_bgcolor="white",
        plot_bgcolor="white",

        font=dict(
            family="Arial",
        ),

    )

    return fig

def _build_ranking_chart(
    df: pd.DataFrame,
    metric: str = "delta_day_hvc",
    title: str = "Top 10",
    color: str = "#4CAF50",
) -> go.Figure:
    """Barres horizontales : sites en Y, Δ Day HVC en X."""
    if df.empty or metric not in df.columns:
        return go.Figure()

    df_sorted = df.sort_values(metric, ascending=True).tail(10)
    sites = df_sorted["site_key"].astype(str).tolist()
    values = pd.to_numeric(df_sorted[metric], errors="coerce").fillna(0).tolist()
    text_labels = [f"{v:+.2f}" for v in values]

    bar_colors = [
        "#4CAF50" if v > 0 else ("#F44336" if v < 0 else "#FFC107")
        for v in values
    ]

    fig = go.Figure(
        go.Bar(
            x=values,
            y=sites,
            orientation="h",
            marker_color=bar_colors,
            text=text_labels,
            textposition="inside",
            insidetextanchor="middle",
            hovertemplate="%{y}<br>Δ Day HVC : %{x:+.2f}<extra></extra>",
        )
    )

    fig.update_layout(
        title=title,
        xaxis_title="Δ Day HVC",
        yaxis_title="",
        plot_bgcolor="#ffffff",
        paper_bgcolor="#ffffff",
        margin=dict(l=10, r=20, t=50, b=30),
        height=400,
        showlegend=False,
    )
    fig.add_vline(x=0, line_width=1.2, line_color="#333")

    return fig

# ---------------------------------------------------------------------------
# Construction du tableau de variation
# ---------------------------------------------------------------------------

def _build_variation_display(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    return pd.DataFrame({
        "Site": df.get("site_key", ""),
        "Day HVC T1": pd.to_numeric(df.get("day_hvc_t1", 0), errors="coerce").fillna(0).round(2),
        "Day HVC T2": pd.to_numeric(df.get("day_hvc_t2", 0), errors="coerce").fillna(0).round(2),
        "Δ Day HVC": pd.to_numeric(df.get("delta_day_hvc", 0), errors="coerce").fillna(0).round(2),
        "OOS T1 (%)": pd.to_numeric(df.get("oos_pct_t1", 0), errors="coerce").fillna(0).round(1),
        "OOS T2 (%)": pd.to_numeric(df.get("oos_pct_t2", 0), errors="coerce").fillna(0).round(1),
        "Δ OOS (pp)": pd.to_numeric(df.get("delta_oos_pct", 0), errors="coerce").fillna(0).round(1),
    }).sort_values("Δ Day HVC", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Styles tableau variation
# ---------------------------------------------------------------------------

def _day_hvc_cell_color(val: Any) -> str:
    try:
        v = float(val)
        if v >= _DAY_HVC_VERT:
            return "background-color: #d8f3dc"
        if v >= _DAY_HVC_JAUNE:
            return "background-color: #fff3bf"
        return "background-color: #ffd6d6"
    except Exception:
        return ""


def _delta_cell_color(val: Any) -> str:
    try:
        v = float(val)
        if v > 0:
            return "background-color: #d8f3dc"
        if v < 0:
            return "background-color: #ffd6d6"
        return ""
    except Exception:
        return ""


def _variation_styles() -> dict:
    return {
        "sheet_name": "Variations HVC",
        "formats": {
            "Day HVC T1": "0.00", "Day HVC T2": "0.00", "Δ Day HVC": "0.00",
            "OOS T1 (%)": "0.0", "OOS T2 (%)": "0.0", "Δ OOS (pp)": "0.0",
        },
        "rules": [
            {"columns": ["Day HVC T1", "Day HVC T2"], "op": ">=", "value": _DAY_HVC_VERT, "style": {"fill": "#d8f3dc"}},
            {"columns": ["Day HVC T1", "Day HVC T2"], "op": "between",
             "value": (_DAY_HVC_JAUNE, _DAY_HVC_VERT - 0.001), "style": {"fill": "#fff3bf"}},
            {"columns": ["Day HVC T1", "Day HVC T2"], "op": "<", "value": _DAY_HVC_JAUNE, "style": {"fill": "#ffd6d6"}},
            {"columns": ["Δ Day HVC"], "op": ">", "value": 0, "style": {"fill": "#d8f3dc"}},
            {"columns": ["Δ Day HVC"], "op": "<", "value": 0, "style": {"fill": "#ffd6d6"}},
        ],
    }


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------

def _render_upload_section() -> None:
    st.subheader("Upload OOS")
    st.caption("Snapshot instantané des POS en rupture. Vous pouvez forcer la date du snapshot (utile en cas d'oubli de chargement).")
    
    c1, c2 = st.columns([1, 1])
    with c1:
        manual_date = st.date_input("Date du snapshot (Optionnel)", value=None, key="oos_manual_date", help="Laissez vide pour utiliser la date du jour ou celle du fichier.")
    with c2:
        manual_time = st.time_input("Heure du snapshot (Optionnel)", value=None, key="oos_manual_time")

    oos_files = st.file_uploader(
        "Fichier(s) OOS (.xlsx / .csv)",
        type=["xlsx", "csv"],
        key="oos_upload_files",
        accept_multiple_files=True,
    )

    if oos_files:
        if st.button(f"Lancer l'ingestion de {len(oos_files)} fichier(s) OOS", type="primary"):
            manual_snapshot_date = None
            if manual_date:
                t = manual_time.strftime("%H:%M:%S") if manual_time else "00:00:00"
                manual_snapshot_date = f"{manual_date.strftime('%Y-%m-%d')} {t}"
                if len(oos_files) > 1:
                    st.warning("⚠️ Attention : La date forcée sera appliquée à TOUS les fichiers de ce lot. Si vous souhaitez des dates différentes, laissez les champs vides pour utiliser la date des noms de fichiers.")

            with st.spinner(f"Ingestion directe de {len(oos_files)} fichier(s) OOS (Polars)..."):
                total_lignes = 0
                for oos_file in oos_files:
                    result = sync_oos_to_sqlite(oos_file, manual_snapshot_date)
                    
                    if result.get("error"):
                        st.error(f"Erreur d'ingestion pour {oos_file.name} : {result['error']}")
                    else:
                        inserted = result.get('lignes_inserees', 0)
                        total_lignes += inserted
                        st.success(
                            f"✅ {oos_file.name} ingéré avec succès : {inserted} lignes "
                            f"| snapshot : {result.get('snapshot_date')}"
                        )
                
                if total_lignes > 0:
                    st.cache_data.clear()
                    st.session_state["ohv_dates_pending"] = None
                    st.session_state.pop("oos_snapshot", None)
                    st.info(f"🎉 Ingestion du lot terminée ! Total : {total_lignes} lignes insérées.")
                    st.rerun()

    st.markdown("---")
    st.subheader("Upload HVC Variations")
    st.caption("Chaque fichier constitue un snapshot horodaté. Ingestion automatique dès l'upload.")
    hvc_files = st.file_uploader(
        "Fichier(s) HVC (.xlsx / .csv)",
        type=["xlsx", "csv"],
        key="hvc_upload_files",
        accept_multiple_files=True,
    )

    if hvc_files:
        hvc_keys = [f"hvc_{f.name}_{f.size}" for f in hvc_files]
        last_ingested_hvc = st.session_state.get("last_ingested_hvc_files", [])
        new_files = [f for f, k in zip(hvc_files, hvc_keys) if k not in last_ingested_hvc]

        if new_files:
            with st.spinner(f"Ingestion directe de {len(new_files)} nouveau(x) fichier(s) HVC (Polars)..."):
                results = [sync_hvc_variation_to_sqlite(f) for f in new_files]
            errors = [r.get("error") for r in results if r.get("error")]
            inserted = sum(r.get("lignes_inserees", 0) for r in results)

            st.session_state["last_ingested_hvc_files"] = list(set(last_ingested_hvc + hvc_keys))
            st.cache_data.clear()

            if errors:
                st.error(f"Erreurs : {'; '.join(str(e) for e in errors)}")
            if inserted:
                st.success(f"✅ Ingestion automatique réussie : {inserted} lignes insérées sur {len(new_files)} fichier(s).")
                st.rerun()

# ---------------------------------------------------------------------------
# Onglet Priorisation Float
# ---------------------------------------------------------------------------

def _render_priorisation_float_tab() -> None:
    st.subheader("Priorisation HVC Float")
    st.caption("Produire une liste priorisée des agents en rupture de float ou sur le point de l'être, restreinte aux segments HVC.")
    
    float_file = st.file_uploader(
        "Fichier de suivi float agents (.xlsx / .csv)",
        type=["xlsx", "csv"],
        key="float_priorisation_file"
    )
    
    if float_file:
        try:
            if float_file.name.endswith('.csv'):
                df_float = pd.read_csv(float_file)
            else:
                df_float = pd.read_excel(float_file)
                
            st.success(f"Fichier chargé avec succès : {len(df_float)} lignes.")
            
            # Mapping columns UI
            st.markdown("#### Correspondance des colonnes")
            cols = list(df_float.columns)
            
            # Auto-detect defaults
            def get_default(candidates):
                return next((c for c in cols if any(cand.lower() in c.lower() for cand in candidates)), cols[0])
                
            c1, c2, c3 = st.columns(3)
            with c1:
                col_msisdn = st.selectbox("Agent MSISDN", cols, index=cols.index(get_default(['msisdn', 'number', 'agent'])))
                col_name = st.selectbox("Agent Name", cols, index=cols.index(get_default(['name', 'nom'])))
                col_status = st.selectbox("Status", cols, index=cols.index(get_default(['status', 'statut'])))
            with c2:
                col_balance = st.selectbox("Balance", cols, index=cols.index(get_default(['balance', 'solde'])))
                col_float_req = st.selectbox("Float Required", cols, index=cols.index(get_default(['required', 'requis'])))
                col_avg_hourly = st.selectbox("Average Hourly Float", cols, index=cols.index(get_default(['hourly', 'average', 'variation'])))
            
            with c3:
                threshold_proche = st.number_input("Seuil 'Rupture Proche' (heures)", value=24, min_value=1)
                threshold_surveiller = st.number_input("Seuil 'À Surveiller' (heures)", value=72, min_value=1)
                
            if st.button("Lancer la Priorisation", type="primary"):
                with st.spinner("Traitement en cours..."):
                    import datetime
                    from controllers.oos_priorisation_controller import process_float_priorisation, create_excel_report
                    from ingestion.upload_sync import _extract_date_from_filename
                    
                    snapshot_date = _extract_date_from_filename(float_file.name)
                    if not snapshot_date:
                        snapshot_date = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        
                    result = process_float_priorisation(
                        df_float, col_msisdn, col_name, col_status, 
                        col_balance, col_float_req, col_avg_hourly,
                        threshold_proche, threshold_surveiller
                    )
                    
                    df_final = result['df_final']
                    
                    if df_final.empty:
                        st.warning("Aucun agent HVC trouvé après filtrage.")
                    else:
                        st.success(f"Traitement terminé ! {len(df_final)} agents HVC trouvés.")
                        
                        excel_data = create_excel_report(result, snapshot_date)
                        
                        st.download_button(
                            label="📥 Télécharger le rapport Excel complet",
                            data=excel_data,
                            file_name=f"priorisation_float_hvc_{snapshot_date.replace(':', '').replace(' ', '_')}.xlsx",
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        )
                        
                        # Generate ZIP of lists per cluster
                        import io
                        import zipfile
                        
                        zip_buffer = io.BytesIO()
                        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                            clusters = df_final['Cluster'].unique()
                            for cl in clusters:
                                if pd.isna(cl) or cl == 'N/A': continue
                                df_cl = df_final[df_final['Cluster'] == cl]
                                if df_cl.empty: continue
                                
                                df_cl = df_cl.sort_values(['Classification', 'Heures Avant Rupture'], ascending=[True, True])
                                csv_str = df_cl.to_csv(index=False, sep=';', encoding='utf-8-sig')
                                # Clean cluster name for filename
                                safe_cl = str(cl).replace('/', '_').replace('\\', '_')
                                zf.writestr(f"Priorisation_Cluster_{safe_cl}.csv", csv_str)
                                
                        st.download_button(
                            label="🗜️ Télécharger les listes par cluster (ZIP)",
                            data=zip_buffer.getvalue(),
                            file_name="listes_clusters_float.zip",
                            mime="application/zip"
                        )
                        
                        st.markdown("### Aperçu des Urgences (RUPTURE & RUPTURE_PROCHE)")
                        urgents = df_final[df_final['Classification'].isin(['RUPTURE', 'RUPTURE_PROCHE'])]
                        st.dataframe(urgents, use_container_width=True)
                        
        except Exception as e:
            st.error(f"Erreur lors du traitement : {e}")
