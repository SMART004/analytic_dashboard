"""Views for the separate file-only OOS and Performance application."""

from __future__ import annotations

from datetime import date, datetime
from io import BytesIO
from typing import Any

import pandas as pd
import streamlit as st

from controllers.performance_controller import (
    PerformanceFilters,
    build_performance_context,
    count_working_days_6j,
)
from models.performance_model import get_performance_filter_options
from services.offline_bundle import missing_performance_inputs
from services.offline_data import OfflineDataBundle, use_offline_bundle
from utils.helpers import clean_phone


_SEGMENT_LABELS = {
    "commercial": "Commerciaux",
    "pr_caisse": "Points relais et caisses",
    "cds": "CDS",
}


def render_offline_performance(bundle: OfflineDataBundle) -> None:
    st.subheader("Performances terrain")
    segment = st.selectbox(
        "Segment",
        options=list(_SEGMENT_LABELS),
        format_func=lambda value: _SEGMENT_LABELS[value],
        key="offline_performance_segment",
    )
    missing = missing_performance_inputs(bundle, segment)
    if missing:
        st.warning("Fichiers requis manquants: " + ", ".join(missing))
        return

    with use_offline_bundle(bundle):
        options = get_performance_filter_options(segment)
        min_date = pd.to_datetime(options.get("min_date"), errors="coerce")
        max_date = pd.to_datetime(options.get("max_date"), errors="coerce")
        start = min_date.date() if pd.notna(min_date) else date.today()
        end = max_date.date() if pd.notna(max_date) else start

        col_date, col_a, col_b, col_c = st.columns(4)
        selected_dates = col_date.date_input(
            "Période",
            value=(start, end),
            min_value=start,
            max_value=end,
            key=f"offline_{segment}_period",
        )
        if isinstance(selected_dates, (tuple, list)) and len(selected_dates) == 2:
            start_date, end_date = (value.isoformat() for value in selected_dates)
        elif isinstance(selected_dates, (tuple, list)) and len(selected_dates) == 1:
            start_date = end_date = selected_dates[0].isoformat()
        else:
            start_date = end_date = None

        zone_centre = "Toutes"
        zone_territoire = "Toutes"
        zone_sa = "Toutes"
        type_point = "Tous"
        territoire = "Toutes"
        hour_start = hour_end = None
        tr_mode = "actifs"

        if segment == "commercial":
            zone_centre = col_a.selectbox("Centre", ["Toutes", "Centre II", "Centre III"], key="offline_perf_centre")
            zone_territoire = col_b.selectbox(
                "Territoire",
                ["Toutes"] + options.get("zone_territoire", []),
                key="offline_perf_territoire",
            )
            zone_sa = col_c.selectbox(
                "Zone SA", ["Toutes"] + options.get("zone_sa", []), key="offline_perf_zone_sa"
            )
            tr_mode = st.radio(
                "Mode de calcul du taux de rotation",
                ["actifs", "ouvres_26j"],
                format_func=lambda mode: "Jours actifs" if mode == "actifs" else "Jours ouvrés 6j/7",
                horizontal=True,
                key="offline_perf_tr_mode",
            )
        elif segment == "pr_caisse":
            type_point = col_a.selectbox("Type", ["Tous", "Point Relais", "Caisses"], key="offline_perf_type_point")
            territoire = col_b.selectbox(
                "Territoire", ["Toutes"] + options.get("territoire", []), key="offline_perf_pr_territoire"
            )

        if segment != "cds" and start_date and start_date == end_date:
            hour_start, hour_end = st.slider(
                "Plage horaire",
                min_value=0,
                max_value=23,
                value=(0, 23),
                key=f"offline_{segment}_hours",
            )

        manual_mapping = None
        if segment == "commercial":
            mapping_file = st.file_uploader(
                "Mapping manuel POS ↔ commercial (optionnel)",
                type=["csv", "xlsx", "xls"],
                key="offline_manual_commercial_mapping",
            )
            if mapping_file is not None:
                manual_mapping = _read_manual_mapping(mapping_file)
                if manual_mapping.empty:
                    st.warning("Le mapping doit contenir au moins une colonne POS et une colonne commercial.")

        filters = PerformanceFilters(
            segment=segment,
            start_date=start_date,
            end_date=end_date,
            hour_start=hour_start,
            hour_end=hour_end,
            zone_centre=zone_centre,
            zone_territoire=zone_territoire,
            zone_sa=zone_sa,
            type_point=type_point,
            territoire=territoire,
            tr_mode=tr_mode,
        )
        context = build_performance_context(filters, manual_mapping=manual_mapping)
        from views.performance_view import render_performance

        render_performance(context)


def _read_manual_mapping(uploaded_file: Any) -> pd.DataFrame:
    content = uploaded_file.getvalue()
    if uploaded_file.name.lower().endswith(".csv"):
        frame = pd.read_csv(BytesIO(content))
    else:
        frame = pd.read_excel(BytesIO(content))
    lookup = {_header_key(column): column for column in frame.columns}

    def find(*candidates: str) -> str | None:
        return next((lookup[_header_key(candidate)] for candidate in candidates if _header_key(candidate) in lookup), None)

    pos_col = find("To_clean", "POS_MSISDN", "MSISDN_POS", "AGENT MSISDN", "Numero POS", "POS", "MSISDN", "HVC_MSISDN")
    name_col = find("Commercial", "Nom_Ccial", "Ccial en charge", "Nom commercial")
    number_col = find("Commercial_MSISDN", "Ccial_MSISDN", "MSISDN_Commercial", "Numero commercial")
    if not pos_col or not name_col and not number_col:
        return pd.DataFrame()
    result = pd.DataFrame({"To_clean": frame[pos_col].map(clean_phone)})
    result["Commercial"] = frame[name_col].astype(str).str.strip() if name_col else ""
    result["Commercial_MSISDN"] = frame[number_col].map(clean_phone) if number_col else None
    return result.dropna(subset=["To_clean"]).drop_duplicates("To_clean").reset_index(drop=True)


def _header_key(value: Any) -> str:
    import re
    import unicodedata

    normalized = unicodedata.normalize("NFKD", str(value).strip().lower())
    ascii_text = "".join(character for character in normalized if not unicodedata.combining(character))
    return re.sub(r"[^a-z0-9]", "", ascii_text)


def render_offline_oos(bundle: OfflineDataBundle, listing_only: bool = False) -> None:
    if not listing_only:
        _render_offline_oos_hub(bundle)
        return

    history = bundle.tables.get("oos_history", pd.DataFrame())
    has_history = not history.empty
    if history.empty:
        st.info(
            "💡 **Aucun snapshot OOS disponible pour le listing.**\n\n"
            "- Si vous avez des fichiers de snapshot OOS, importez-les dans l'expander **'Données à importer'** en haut.\n"
            "- Si vous n'avez **pas** de fichier snapshot OOS, rendez-vous sur la page **'OOS'** dans le menu latéral, "
            "puis ouvrez l'onglet **'Transactions → OOS'** pour détecter automatiquement les POS en rupture à partir de vos fichiers de transactions."
        )
        return

    dates = sorted(history["snapshot_date"].dropna().astype(str).unique())
    if not dates:
        st.warning("Aucune date de snapshot valide n'a été détectée.")
        return

    if listing_only:
        st.subheader("Listing OOS")
        selected_snapshot = st.selectbox("Snapshot", dates, index=len(dates) - 1, key="offline_listing_snapshot")
    else:
        st.subheader("Analyse OOS")
        first_day = pd.to_datetime(dates[0]).date()
        last_day = pd.to_datetime(dates[-1]).date()
        selected_range = st.date_input(
            "Période des snapshots",
            value=(first_day, last_day),
            min_value=first_day,
            max_value=last_day,
            key="offline_oos_period",
        )
        if isinstance(selected_range, (tuple, list)) and len(selected_range) == 2:
            range_start, range_end = selected_range
            filtered_history = history[
                pd.to_datetime(history["snapshot_date"], errors="coerce").dt.date.between(range_start, range_end)
            ]
        else:
            filtered_history = history
        if filtered_history.empty:
            st.info("Aucun snapshot dans cette période.")
            return
        dates = sorted(filtered_history["snapshot_date"].dropna().astype(str).unique())
        selected_snapshot = dates[-1]
        current = filtered_history[filtered_history["snapshot_date"] == selected_snapshot].copy()
        previous_dates = [value for value in dates if value < selected_snapshot]
        previous_count = (
            filtered_history[filtered_history["snapshot_date"] == previous_dates[-1]]["msisdn"].nunique()
            if previous_dates else 0
        )
        _render_oos_metrics(current, previous_count, len(dates))
        timeline = filtered_history.groupby("snapshot_date")["msisdn"].nunique().sort_index()
        st.line_chart(timeline.rename("POS en OOS"), height=220)
        frequency = filtered_history.groupby("msisdn")["snapshot_date"].nunique().sort_values(ascending=False)
        st.markdown("#### POS les plus fréquemment en rupture")
        st.dataframe(frequency.head(100).rename("Snapshots OOS").reset_index(), use_container_width=True, hide_index=True)

    if listing_only:
        current = history[history["snapshot_date"] == selected_snapshot].copy()
    current = _enrich_oos_listing(current, bundle)
    _render_oos_filters_and_table(current, selected_snapshot, listing_only)


def _render_offline_oos_hub(bundle: OfflineDataBundle) -> None:
    history = bundle.tables.get("oos_history", pd.DataFrame())
    has_history = not history.empty
    has_history = not history.empty

    if not has_history:
        st.info(
            "💡 **Aucun fichier de snapshot OOS chargé.** "
            "Si vous n'avez pas de snapshot OOS, rendez-vous directement sur l'onglet **'Transactions → OOS'** ci-dessous "
            "pour uploader vos fichiers de transactions et détecter automatiquement les POS HVC en rupture."
        )

    from controllers.oos_controller import build_oos_hvc_context, load_filter_options
    from views.oos_view import (
        _render_global_dashboard,
        _render_global_status_bar,
        _render_layout,
        _render_listing_tab,
        _render_variation_tab,
    )

    with use_offline_bundle(bundle):
        options = load_filter_options()
        filters, tab_listing, tab_variation, tab_tx = _render_layout(options, offline=True)
        # Synchroniser les filtres spécifiques de l'onglet Listing (snapshot spécifique / segment) s'ils sont renseignés
        snap_specific = str(st.session_state.get("oos_snapshot", "")).strip() or None
        seg_specific = st.session_state.get("oos_segment", "Tous")
        if snap_specific or (seg_specific and seg_specific != "Tous" and filters.segment_group == "Tous"):
            from dataclasses import replace
            filters = replace(
                filters,
                snapshot_date=snap_specific if snap_specific else filters.snapshot_date,
                segment_group=seg_specific if filters.segment_group == "Tous" else filters.segment_group,
            )
        context = build_oos_hvc_context(filters)

        if has_history:
            _render_global_status_bar(context.global_kpis)
            _render_global_dashboard(context.global_kpis, context.variation.progression)
            st.markdown("---")

        with tab_listing:
            if has_history:
                _render_listing_tab(context.listing, filters)
            else:
                st.info(
                    "Aucun snapshot OOS disponible pour le listing. "
                    "Générez un snapshot via l'onglet **'Transactions → OOS'** ou chargez des snapshots dans **'Données à importer'**."
                )

        with tab_variation:
            if has_history:
                _render_variation_tab(context.variation, filters, options)
            else:
                st.info("Aucun snapshot disponible pour comparer les variations HVC.")

        with tab_tx:
            _render_offline_tx_to_oos(bundle)


def _render_offline_tx_to_oos(bundle: OfflineDataBundle) -> None:
    st.subheader("Transactions → OOS")
    st.caption("Les transactions sont analysées en mémoire et le snapshot obtenu reste dans cette session uniquement.")

    from models.pos_model import get_all_pos
    pos_reference = get_all_pos()
    if pos_reference is None or pos_reference.empty:
        st.warning(
            "⚠️ **Référentiel Maître POS absent.** "
            "Pour identifier les POS HVC et leurs cibles OOS, veuillez charger au moins un fichier "
            "**Maître POS (Centre II ou Centre III)** dans la section **'Données à importer' > 'Référentiels'** ci-dessus."
        )

    existing_commercial_tx = bundle.transactions.get("commercial")
    has_bundle_tx = existing_commercial_tx is not None and not existing_commercial_tx.empty

    files = st.file_uploader(
        "Fichiers de transactions (.xlsx, .xls, .csv)",
        type=["xlsx", "xls", "csv"],
        accept_multiple_files=True,
        key="offline_tx_to_oos_upload",
    )

    use_bundle_tx = False
    if not files and has_bundle_tx:
        use_bundle_tx = st.checkbox(
            f"Utiliser les {len(existing_commercial_tx)} transactions commerciaux déjà chargées dans 'Données à importer'",
            value=True,
            key="offline_tx_use_bundle_tx",
        )

    snapshot_date = st.date_input(
        "Date du snapshot généré", value=date.today(), key="offline_tx_to_oos_snapshot_date"
    )

    can_process = bool(files or use_bundle_tx)
    if not can_process:
        st.info("Chargez un ou plusieurs fichiers de transactions (ou cochez les transactions déjà importées).")
    elif st.button("Analyser les transactions", type="primary", key="offline_btn_process_tx_oos"):
        from controllers.oos_controller import extract_hvc_low_balance_from_tx, read_tx_files

        try:
            with st.spinner("Analyse en mémoire des dernières balances HVC..."):
                with use_offline_bundle(bundle):
                    if files:
                        transactions = read_tx_files(files)
                    else:
                        transactions = existing_commercial_tx
                    if pos_reference is None or pos_reference.empty:
                        pos_reference = get_all_pos()
                    oos_rows, diagnostics = extract_hvc_low_balance_from_tx(
                        transactions, pos_reference, return_diagnostics=True
                    )

            snapshot_timestamp = datetime.combine(snapshot_date, datetime.now().time()).replace(microsecond=0)
            snapshot_text = snapshot_timestamp.strftime("%Y-%m-%d %H:%M:%S")
            oos_rows = oos_rows.copy()
            if not oos_rows.empty:
                oos_rows["snapshot_date"] = snapshot_text
                oos_rows["snapshot_timestamp"] = snapshot_text
                oos_rows["is_oos"] = 1
                existing = st.session_state.get("offline_tx_oos_history", pd.DataFrame())
                updated_history = pd.concat(
                    [existing, oos_rows], ignore_index=True, sort=False
                ).drop_duplicates(["msisdn", "snapshot_date"], keep="last")
                st.session_state["offline_tx_oos_history"] = updated_history
                bundle.tables["oos_history"] = pd.concat(
                    [bundle.tables.get("oos_history", pd.DataFrame()), updated_history],
                    ignore_index=True,
                    sort=False,
                ).drop_duplicates(["msisdn", "snapshot_date"], keep="last")
                st.cache_data.clear()

            st.session_state["offline_tx_oos_result"] = {
                "status": "success",
                "snapshot": snapshot_text,
                "rows": oos_rows,
                "diagnostics": diagnostics,
            }
        except Exception as exc:
            st.session_state["offline_tx_oos_result"] = {"status": "error", "error": str(exc)}

    result = st.session_state.get("offline_tx_oos_result")
    if not result:
        return
    if result.get("status") == "error":
        st.error(f"Erreur lors du traitement : {result.get('error', 'Erreur inconnue')}")
        return

    rows = result.get("rows", pd.DataFrame())
    diagnostics = result.get("diagnostics", {})
    col1, col2, col3 = st.columns(3)
    col1.metric("Transactions lues", f"{diagnostics.get('total_tx', 0):,}".replace(",", " "))
    col2.metric("HVC analysés", f"{diagnostics.get('unique_hvc', 0):,}".replace(",", " "))
    col3.metric("POS en OOS", f"{diagnostics.get('oos_count', len(rows)):,}".replace(",", " "))
    st.caption(f"Snapshot en mémoire: {result.get('snapshot', 'N/A')}")
    if rows.empty:
        st.success("Aucun POS HVC en rupture selon les transactions fournies.")
        return

    display = rows.rename(columns={
        "msisdn": "Numero du POS",
        "full_name": "Nom du POS",
        "float_amount": "Float",
        "day_target": "Day_Target",
        "oos_pct": "OOS",
        "last_trx_time": "Date dernière balance",
        "territory": "Territory",
        "cluster": "Cluster",
        "zone": "Zone",
        "segment_group": "Segment group",
    })
    st.dataframe(display, use_container_width=True, hide_index=True)
    excel = BytesIO()
    with pd.ExcelWriter(excel, engine="openpyxl") as writer:
        display.to_excel(writer, index=False, sheet_name="Transactions OOS")
    st.download_button(
        "Télécharger le snapshot Excel",
        data=excel.getvalue(),
        file_name=f"transactions_oos_{snapshot_date.isoformat()}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="offline_tx_oos_download",
    )


def _render_oos_metrics(current: pd.DataFrame, previous_count: int, snapshot_count: int) -> None:
    pos_count = current["msisdn"].nunique()
    hvc_count = (
        current["segment_group"].astype(str).str.upper().str.contains("HVC", na=False).sum()
        if "segment_group" in current.columns else 0
    )
    cols = st.columns(4)
    cols[0].metric("Snapshot courant", pd.to_datetime(current["snapshot_date"].iloc[0]).strftime("%d/%m/%Y %H:%M"))
    cols[1].metric("POS en OOS", f"{pos_count:,}".replace(",", " "))
    cols[2].metric("POS HVC", f"{hvc_count:,}".replace(",", " "))
    cols[3].metric("Snapshots analysés", snapshot_count, delta=f"vs précédent: {pos_count - previous_count:+,}".replace(",", " "))


def _enrich_oos_listing(frame: pd.DataFrame, bundle: OfflineDataBundle) -> pd.DataFrame:
    result = frame.copy()
    pos = bundle.tables.get("pos_referentiel", pd.DataFrame())
    if not pos.empty and "agent_msisdn" in pos.columns:
        pos_cols = [column for column in ("agent_msisdn", "full_name", "zone_centre", "zone_territoire", "zone_sa", "secteur_cluster", "site_key", "segment_group") if column in pos.columns]
        pos = pos[pos_cols].drop_duplicates("agent_msisdn").rename(columns={
            "agent_msisdn": "msisdn", "full_name": "pos_name", "zone_centre": "pos_zone",
            "zone_territoire": "pos_territory", "zone_sa": "pos_zone_sa",
            "secteur_cluster": "pos_cluster", "site_key": "pos_site", "segment_group": "pos_segment",
        })
        result = result.merge(pos, on="msisdn", how="left")

    commercial_map = bundle.tables.get("hvc_commercial_mapping", pd.DataFrame())
    if not commercial_map.empty and "hvc_msisdn" in commercial_map.columns:
        mapping_cols = [column for column in ("hvc_msisdn", "ccial_en_charge", "ccial_msisdn") if column in commercial_map.columns]
        commercial_map = commercial_map[mapping_cols].drop_duplicates("hvc_msisdn").rename(columns={
            "hvc_msisdn": "msisdn", "ccial_en_charge": "commercial_in_charge",
            "ccial_msisdn": "commercial_msisdn",
        })
        result = result.merge(commercial_map, on="msisdn", how="left")

    for output, candidates in {
        "Nom du POS": ("pos_name",),
        "Ccial en charge": ("commercial_in_charge",),
        "Locality": ("site_key", "pos_site"),
        "Cluster": ("cluster", "pos_cluster"),
        "Territory": ("territory", "pos_territory"),
        "Zone": ("zone", "pos_zone"),
        "Zone SA": ("zone_sa", "pos_zone_sa"),
        "Segment group": ("segment_group", "pos_segment"),
    }.items():
        source = next((column for column in candidates if column in result.columns), None)
        result[output] = result[source] if source else "N/A"

    result["Numero du POS"] = result["msisdn"]
    result["Day_Target"] = result["day_target"]
    result["OOS"] = result["oos_pct"]
    result["Float"] = result["float_amount"]
    result["Date dernière balance"] = pd.to_datetime(result["last_trx_time"], errors="coerce", dayfirst=True).dt.strftime("%d/%m/%Y %H:%M").fillna("N/A")
    result["Statut"] = "En OOS"
    return result


def _render_oos_filters_and_table(frame: pd.DataFrame, selected_snapshot: str, listing_only: bool) -> None:
    filters = st.columns(4)
    zone_values = sorted(frame["Zone"].dropna().astype(str).unique()) if "Zone" in frame.columns else []
    territory_values = sorted(frame["Territory"].dropna().astype(str).unique()) if "Territory" in frame.columns else []
    cluster_values = sorted(frame["Cluster"].dropna().astype(str).unique()) if "Cluster" in frame.columns else []
    selected_zone = filters[0].selectbox("Zone", ["Toutes"] + zone_values, key=f"offline_oos_zone_{listing_only}")
    selected_territory = filters[1].selectbox("Territoire", ["Toutes"] + territory_values, key=f"offline_oos_territory_{listing_only}")
    selected_cluster = filters[2].selectbox("Cluster", ["Tous"] + cluster_values, key=f"offline_oos_cluster_{listing_only}")
    commercial_values = sorted(frame["Ccial en charge"].dropna().astype(str).unique())
    selected_commercial = filters[3].selectbox("Commercial", ["Tous"] + commercial_values, key=f"offline_oos_commercial_{listing_only}")

    shown = frame.copy()
    for column, selected, all_values in (
        ("Zone", selected_zone, {"Toutes", "Tous"}),
        ("Territory", selected_territory, {"Toutes", "Tous"}),
        ("Cluster", selected_cluster, {"Toutes", "Tous"}),
        ("Ccial en charge", selected_commercial, {"Toutes", "Tous"}),
    ):
        if selected not in all_values and column in shown.columns:
            shown = shown[shown[column].astype(str) == selected]

    columns = [
        "Numero du POS", "Nom du POS", "Ccial en charge", "Locality", "Cluster",
        "Territory", "Zone", "Zone SA", "Segment group", "Day_Target", "OOS",
        "Float", "Date dernière balance",
    ]
    shown = shown[[column for column in columns if column in shown.columns]].reset_index(drop=True)
    st.caption(f"{len(shown):,} POS | Snapshot {selected_snapshot}".replace(",", " "))
    def color_columns(_row: pd.Series) -> list[str]:
        return [
            "background-color: #C8E6C9; color: #2E7D32" if column == "Day_Target"
            else "background-color: #FFF9C4; color: #F57F17" if column == "OOS"
            else "background-color: #FFCDD2; color: #C62828" if column == "Float"
            else ""
            for column in shown.columns
        ]

    st.dataframe(shown.style.apply(color_columns, axis=1), use_container_width=True, hide_index=True, height=600)

    from pages.listing_pos_oos import _export_images_by_cluster_zip, _export_images_by_commercial_zip
    from utils.helpers import to_excel

    export_columns = [
        "Numero du POS", "Nom du POS", "Ccial en charge", "Locality", "Cluster",
        "Territory", "Zone", "Segment group", "Day_Target", "OOS", "Float",
        "Date dernière balance",
    ]
    export_df = shown[[column for column in export_columns if column in shown.columns]].copy()
    exports = st.columns(4)
    cluster_zip = _export_images_by_cluster_zip(export_df, cluster_col="Cluster")
    if cluster_zip:
        exports[0].download_button(
            "Images PNG par Cluster (ZIP)", cluster_zip, "POS_OOS_par_cluster.zip", "application/zip",
            key=f"offline_oos_cluster_zip_{listing_only}",
        )
    else:
        exports[0].caption("Aucune image par cluster")

    etoudi = export_df[export_df.get("Territory", pd.Series(index=export_df.index, dtype="object")).astype(str).str.upper() == "YAOUNDE ETOUDI"]
    etoudi_zip = _export_images_by_commercial_zip(etoudi) if not etoudi.empty else None
    if etoudi_zip:
        exports[1].download_button(
            "ETOUDI par commercial (ZIP)", etoudi_zip, "POS_OOS_ETOUDI_par_ccial.zip", "application/zip",
            key=f"offline_oos_etoudi_zip_{listing_only}",
        )
    else:
        exports[1].caption("Pas de données Etoudi")

    exports[2].download_button(
        "Télécharger Excel", to_excel(export_df), f"POS_OOS_{selected_snapshot[:10]}.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"offline_oos_excel_{listing_only}",
    )
    exports[3].download_button(
        "Télécharger CSV", export_df.to_csv(index=False).encode("utf-8-sig"),
        f"POS_OOS_{selected_snapshot[:10]}.csv", "text/csv",
        key=f"offline_oos_csv_{listing_only}",
    )
