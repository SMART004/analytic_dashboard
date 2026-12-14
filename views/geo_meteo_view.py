"""views/geo_meteo_view.py

Module de rendu pour la Page 13 : Module Cartographique Météo & Détection des POS de Nuit.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

import folium
import numpy as np
import pandas as pd
import streamlit as st
from streamlit_folium import st_folium

from models.night_pos_model import (
    CLUSTER_COORDINATES,
    YAOUNDE_CENTER,
    get_cluster_night_geo_summary,
    get_night_pos_analytics,
    get_standard_oos_geo_summary,
    get_yaounde_live_weather,
)
from models.oos_model import get_oos_snapshot_options
from services.export_service import to_csv, to_excel


def _render_weather_banner(weather: Dict[str, Any]) -> None:
    """Affiche le bandeau supérieur de météo en temps réel pour Yaoundé avec alertes."""
    temp = weather.get("temperature", 26.0)
    hum = weather.get("humidity", 75)
    rain = weather.get("rain_mm", 0.0)
    wind = weather.get("wind_speed", 8.0)
    desc = weather.get("weather_desc", "Nuageux")
    alert = weather.get("alert", "")
    risk_level = weather.get("risk_level", "Normal")
    status_color = weather.get("status_color", "#28a745")
    is_live = weather.get("is_live", False)
    badge_src = "📡 Flux Live Open-Meteo" if is_live else "🌤️ Climat Standard Yaoundé"

    st.markdown(
        f"""
        <div style="background: linear-gradient(135deg, #1e293b 0%, #0f172a 100%);
                    border-left: 6px solid {status_color};
                    border-radius: 12px; padding: 14px 20px; margin-bottom: 20px;
                    color: #ffffff; box-shadow: 0 4px 14px rgba(0,0,0,0.25);">
            <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;">
                <div>
                    <span style="font-size: 1.15rem; font-weight: 700; color: #f8fafc;">
                        🌤️ Météo & Risque Opérationnel — Yaoundé ({temp:.1f}°C, {desc})
                    </span>
                    <span style="background: rgba(255,255,255,0.15); font-size: 0.75rem; padding: 2px 8px; border-radius: 9999px; margin-left: 10px;">
                        {badge_src}
                    </span>
                </div>
                <div style="font-size: 0.9rem; font-weight: 600; color: {status_color}; background: rgba(0,0,0,0.3); padding: 4px 12px; border-radius: 8px;">
                    Niveau de Risque : {risk_level}
                </div>
            </div>
            <div style="margin-top: 8px; font-size: 0.92rem; color: #e2e8f0;">
                {alert}
            </div>
            <div style="display: flex; gap: 24px; margin-top: 10px; font-size: 0.85rem; color: #94a3b8; flex-wrap: wrap;">
                <span>💧 Précipitations : <b>{rain:.1f} mm/h</b></span>
                <span>💦 Humidité relative : <b>{hum}%</b></span>
                <span>💨 Vent : <b>{wind:.1f} km/h</b></span>
                <span>⏰ Relevé : <b>{weather.get('timestamp', '--:--')}</b></span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _build_folium_map(
    summary_df: pd.DataFrame,
    mode_spatial: str,
    selected_segment: str,
    tile_provider: str,
    weather: Dict[str, Any],
) -> folium.Map:
    """Construit la carte Folium interactive avec tuiles et marqueurs spécifiques."""
    # Mapping du fond de carte (OpenStreetMap par défaut avec vue claire sur le Cameroun)
    tile_mapping = {
        "OpenStreetMap (Standard)": "OpenStreetMap",
        "CartoDB Positron (Clair)": "CartoDB positron",
        "CartoDB Dark Matter (Nuit)": "CartoDB dark_matter",
    }
    tiles = tile_mapping.get(tile_provider, "OpenStreetMap")

    # Vue panoramique sur le Cameroun (Région Centre & pôles clés)
    cameroon_center = [4.60, 11.85]
    m = folium.Map(
        location=cameroon_center,
        zoom_start=8,
        tiles=tiles,
        control_scale=True,
    )

    is_night_mode = "Nocturne" in mode_spatial

    weather_desc = f"{weather.get('weather_desc', 'Clément')} ({weather.get('temperature', 26):.1f}°C, pluie {weather.get('rain_mm', 0):.1f} mm/h)"

    records = summary_df.to_dict(orient="records")
    for row in records:
        lat = float(row.get("Latitude", 0.0))
        lon = float(row.get("Longitude", 0.0))
        cluster_name = str(row.get("Cluster", ""))
        territory = str(row.get("Territoire", ""))
        tot_pos = int(row.get("Total POS", 0))
        pos_nuit = int(row.get("POS de Nuit", 0))
        taux_nuit = float(row.get("Taux POS Nuit (%)", 0.0))
        pos_oos = int(row.get("POS en Rupture", row.get("POS Nuit en Rupture", 0)))
        taux_oos = float(row.get("Taux OOS (%)", row.get("Taux OOS Nuit (%)", 0.0)))
        pos_nuit_oos = int(row.get("POS Nuit en Rupture", pos_oos))
        taux_oos_nuit = float(row.get("Taux OOS Nuit (%)", taux_oos))
        snapshot = str(row.get("Snapshot", ""))
        is_hyper = bool(row.get("Zone Hyper-Activité", False))

        if is_night_mode:
            # Mode Spécial : Pression Nocturne (haute visibilité sur fond clair)
            if taux_nuit >= 25.0 or is_hyper:
                color = "#ffffff"
                fill_color = "#4f46e5"  # Indigo nuit puissant
                radius = 18
            elif taux_nuit >= 15.0:
                color = "#ffffff"
                fill_color = "#0284c7"  # Bleu azur vif
                radius = 14
            else:
                color = "#ffffff"
                fill_color = "#64748b"  # Ardoise neutre visible
                radius = 10

            tooltip_text = f"🌙 {cluster_name} — {pos_nuit} POS Nuit ({taux_nuit:.1f}%)"
            popup_html = f"""
            <div style="font-family: sans-serif; width: 230px; line-height: 1.4;">
                <div style="font-size: 1rem; font-weight: bold; color: #1e293b; border-bottom: 2px solid #4f46e5; padding-bottom: 4px;">
                    🌙 Cluster : {cluster_name}
                </div>
                <div style="margin-top: 6px; font-size: 0.85rem; color: #475569;">
                    📍 Territoire : <b>{territory}</b><br>
                    🏷️ Segment : <b>{selected_segment}</b><br>
                    👥 Parc Total : <b>{tot_pos} POS</b><br>
                    ⚡ POS Actifs Nuit : <b style="color: #4f46e5;">{pos_nuit} ({taux_nuit:.1f}%)</b><br>
                    🚨 En Rupture Nuit : <b style="color: #dc2626;">{pos_nuit_oos} ({taux_oos_nuit:.1f}%)</b><br>
                    🌤️ Météo : <i>{weather_desc}</i>
                </div>
            </div>
            """
        else:
            # Mode Standard : Taux OOS & Pression Réseau (contraste renforcé)
            snapshot_html = f"📸 Snapshot : <b>{snapshot}</b><br>" if snapshot else ""
            if taux_oos >= 40.0:
                color = "#ffffff"
                fill_color = "#dc2626"  # Rouge écarlate
                radius = 16
            elif taux_oos >= 20.0:
                color = "#ffffff"
                fill_color = "#f59e0b"  # Ambre / Orange vif
                radius = 13
            else:
                color = "#ffffff"
                fill_color = "#16a34a"  # Vert prairie vif
                radius = 10

            tooltip_text = f"📍 {cluster_name} — OOS : {taux_oos:.1f}% ({pos_oos} POS)"
            popup_html = f"""
            <div style="font-family: sans-serif; width: 230px; line-height: 1.4;">
                <div style="font-size: 1rem; font-weight: bold; color: #1e293b; border-bottom: 2px solid #dc2626; padding-bottom: 4px;">
                    📍 Cluster : {cluster_name}
                </div>
                <div style="margin-top: 6px; font-size: 0.85rem; color: #475569;">
                    📍 Territoire : <b>{territory}</b><br>
                    🏷️ Segment : <b>{selected_segment}</b><br>
                    👥 Total POS : <b>{tot_pos}</b><br>
                    🚨 Taux OOS : <b style="color: #dc2626;">{taux_oos:.1f}%</b> ({pos_oos} POS)<br>
                    {snapshot_html}
                    🌤️ Météo : <i>{weather_desc}</i>
                </div>
            </div>
            """

        folium.CircleMarker(
            location=[lat, lon],
            radius=radius,
            color=color,
            weight=2.5,
            fill=True,
            fill_color=fill_color,
            fill_opacity=0.88,
            tooltip=tooltip_text,
            popup=folium.Popup(popup_html, max_width=280),
        ).add_to(m)

        # Surbrillance des zones d'hyper-activité nocturne avec une pastille lune visible
        if is_night_mode and is_hyper:
            folium.map.Marker(
                [lat, lon],
                icon=folium.DivIcon(
                    html=f"""
                    <div style="background-color: #4f46e5; color: white; border-radius: 50%; width: 24px; height: 24px; display: flex; align-items: center; justify-content: center; font-size: 13px; border: 2px solid white; box-shadow: 0 2px 6px rgba(0,0,0,0.35); transform: translate(-12px, -26px);">
                        🌙
                    </div>
                    """
                ),
            ).add_to(m)

    # Cadrage dynamique automatique sur les clusters filtrés
    valid_coords = [
        [float(r["Latitude"]), float(r["Longitude"])]
        for r in records
        if pd.notna(r.get("Latitude")) and pd.notna(r.get("Longitude")) and float(r.get("Latitude", 0)) != 0
    ]
    if valid_coords:
        m.fit_bounds(valid_coords, padding=(35, 35))

    return m


def render_geo_meteo_page() -> None:
    """Point d'entrée de la page Cartographique Météo & Détection des POS de Nuit."""
    st.title("🗺️ Module Cartographique Météo & Activité Nocturne")
    st.caption(
        "Superposition spatiale des conditions météorologiques en temps réel (Yaoundé), "
        "de la pression nocturne des points de vente (20h00 - 06h00) et des ruptures de liquidité."
    )

    # 1. Bandeau Météo Live Open-Meteo
    weather = get_yaounde_live_weather()
    _render_weather_banner(weather)

    # 2. Barre latérale des filtres
    st.sidebar.markdown("### ⚙️ Paramètres & Filtres")

    # A. Filtre obligatoire par Segment de valeur
    st.sidebar.markdown("#### 🏷️ Segment de Valeur")
    segment_option = st.sidebar.radio(
        "Segment de POS",
        ["Tous", "HVC", "MVC", "LVC"],
        index=0,
        help="HVC = High Value Customers, MVC = Medium Value Customers, LVC = Low Value Customers.",
        key="geo_segment_selector",
    )

    # B. Filtres géographiques en cascade
    st.sidebar.markdown("#### 🗺️ Géographie")
    zone_options = ["Toutes", "Centre II", "Centre III"]
    selected_zone = st.sidebar.selectbox("Zone", zone_options, index=0, key="geo_zone_selector")

    territory_options = [
        "Toutes",
        "YAOUNDE BASTOS",
        "YAOUNDE ETOUDI",
        "YAOUNDE MIMBOMAN",
        "YAOUNDE NGOUSSO",
        "YAOUNDE NKOABANG",
    ]
    selected_territory = st.sidebar.selectbox(
        "Territoire", territory_options, index=0, key="geo_terr_selector"
    )

    cluster_options = ["Tous"] + sorted(list(CLUSTER_COORDINATES.keys()))
    selected_cluster = st.sidebar.selectbox(
        "Cluster", cluster_options, index=0, key="geo_cluster_selector"
    )

    # C. Paramètres d'affichage cartographique
    st.sidebar.markdown("#### 🎨 Affichage & Tuiles")
    tile_provider = st.sidebar.selectbox(
        "Fond de carte",
        ["OpenStreetMap (Standard)", "CartoDB Positron (Clair)", "CartoDB Dark Matter (Nuit)"],
        index=0,
        key="geo_tiles_selector",
    )

    # 3. Basculeur de Mode Spatial
    st.markdown("---")
    c_mode, c_legend = st.columns([1.5, 2])
    with c_mode:
        mode_spatial = st.radio(
            "Mode de visualisation spatiale :",
            [
                "Vue Spéciale : Pression Nocturne (POS Travailleurs de Nuit)",
                "Vue Standard (Taux OOS & Pression Réseau)",
            ],
            index=0,
            horizontal=True,
            key="geo_spatial_mode",
        )

    with c_legend:
        if "Nocturne" in mode_spatial:
            st.info(
                "🟣 **Violet (≥ 25%)** : Pôle d'hyper-activité nocturne | "
                "🔵 **Bleu (15-25%)** : Activité nocturne soutenue | "
                "⚪ **Gris (< 15%)** : Faible activité nocturne"
            )
        else:
            st.info(
                "🔴 **Rouge (≥ 40%)** : Pression OOS critique | "
                "🟡 **Jaune (20-40%)** : Sous tension | "
                "🟢 **Vert (< 20%)** : Réseau stable"
            )

    selected_snapshot = None
    if "Nocturne" not in mode_spatial:
        snapshots = get_oos_snapshot_options()
        if not snapshots:
            st.warning("Aucun snapshot OOS disponible pour construire la vue standard.")
            return

        snapshots_by_date: dict[str, list[dict]] = {}
        for item in snapshots:
            snapshot_value = str(item["snapshot_date"])
            snapshots_by_date.setdefault(snapshot_value[:10], []).append(item)

        available_dates = sorted(snapshots_by_date, reverse=True)
        selected_date = st.selectbox(
            "Date du snapshot OOS",
            available_dates,
            key="geo_oos_snapshot_date",
        )
        day_snapshots = snapshots_by_date[selected_date]

        def _snapshot_label(item: dict) -> str:
            value = str(item["snapshot_date"])
            timestamp = pd.to_datetime(value, errors="coerce")
            if pd.isna(timestamp):
                time_label = value
            else:
                target_labels = {10: "Capture 9h50", 14: "Capture 13h50", 18: "Capture 17h50"}
                target = target_labels.get(timestamp.hour)
                time_label = (
                    f"{target} — snapshot {timestamp:%Hh%M}"
                    if target
                    else f"Snapshot {timestamp:%Hh%M}"
                )
            count = int(item.get("row_count", 0))
            return f"{time_label} ({count:,} POS en rupture)".replace(",", " ")

        selected_snapshot = st.selectbox(
            "Heure de la capture OOS",
            [str(item["snapshot_date"]) for item in day_snapshots],
            format_func=lambda value: _snapshot_label(
                next(item for item in day_snapshots if str(item["snapshot_date"]) == value)
            ),
            key="geo_oos_snapshot_time",
        )
        st.caption(
            "Les snapshots de 10h, 14h et 18h correspondent respectivement aux captures de 9h50, 13h50 et 17h50. "
            "Le listing ne contenant que les POS en rupture, il ne permet pas de marquer individuellement un POS absent."
        )

    # 4. Chargement des données
    with st.spinner("Analyse des flux nocturnes et géolocalisation..."):
        if "Nocturne" in mode_spatial:
            night_pos_df = get_night_pos_analytics(
                segment=segment_option,
                zone=selected_zone,
                territory=selected_territory,
                cluster=selected_cluster,
            )
            geo_summary_df = get_cluster_night_geo_summary(
                df_night_pos=night_pos_df,
                segment=segment_option,
                zone=selected_zone,
                territory=selected_territory,
                cluster=selected_cluster,
            )
        else:
            geo_summary_df = get_standard_oos_geo_summary(
                snapshot_date=selected_snapshot,
                segment=segment_option,
                zone=selected_zone,
                territory=selected_territory,
                cluster=selected_cluster,
            )

    if geo_summary_df.empty:
        st.warning("Aucune donnée géographique disponible pour cette sélection.")
        return

    # Indicateurs clés au-dessus de la carte
    total_pos = int(geo_summary_df["Total POS"].sum())
    k1, k2, k3, k4 = st.columns(4)
    if "Nocturne" in mode_spatial:
        total_night_pos = int(geo_summary_df["POS de Nuit"].sum())
        night_rate = (total_night_pos / total_pos * 100.0) if total_pos > 0 else 0.0
        total_oos = int(geo_summary_df["POS Nuit en Rupture"].sum())
        night_oos_rate = (total_oos / total_night_pos * 100.0) if total_night_pos > 0 else 0.0
        k1.metric("Total POS Filtrés", f"{total_pos:,}".replace(",", " "))
        k2.metric("POS Actifs la Nuit", f"{total_night_pos:,}".replace(",", " "), f"{night_rate:.1f}% du parc")
        k3.metric("POS Nuit en Rupture", f"{total_oos:,}".replace(",", " "), f"{night_oos_rate:.1f}% OOS nuit", delta_color="inverse")
    else:
        total_oos = int(geo_summary_df["POS en Rupture"].sum())
        oos_rate = (total_oos / total_pos * 100.0) if total_pos > 0 else 0.0
        k1.metric("POS référencés", f"{total_pos:,}".replace(",", " "))
        k2.metric("POS en rupture", f"{total_oos:,}".replace(",", " "), f"{oos_rate:.1f}% du parc", delta_color="inverse")
        k3.metric("Taux OOS du snapshot", f"{oos_rate:.1f}%", str(selected_snapshot))
    k4.metric("Clusters Actifs", f"{len(geo_summary_df)}")

    # 5. Rendu de la carte Folium
    folium_map = _build_folium_map(
        summary_df=geo_summary_df,
        mode_spatial=mode_spatial,
        selected_segment=segment_option,
        tile_provider=tile_provider,
        weather=weather,
    )
    st_folium(folium_map, width="100%", height=540, returned_objects=[])

    # 6. Tableau Récapitulatif par Cluster & Export
    st.markdown("---")
    st.markdown("### 📊 Synthèse par Cluster / Quartier")

    if "Nocturne" in mode_spatial:
        display_table = geo_summary_df[[
            "Cluster", "Territoire", "Total POS", "POS de Nuit", "Taux POS Nuit (%)",
            "POS Nuit en Rupture", "Taux OOS Nuit (%)", "Volume Nocturne (FCFA)", "Zone Hyper-Activité"
        ]].copy()
        display_table["Volume Nocturne (FCFA)"] = display_table["Volume Nocturne (FCFA)"].apply(
            lambda v: f"{int(v):,} FCFA".replace(",", " ") if pd.notna(v) else "0 FCFA"
        )
        display_table["Zone Hyper-Activité"] = display_table["Zone Hyper-Activité"].apply(
            lambda b: "⚡ Oui (Pôle Clé)" if b else "Non"
        )
    else:
        display_table = geo_summary_df[[
            "Cluster", "Territoire", "Total POS", "POS en Rupture", "Taux OOS (%)", "Snapshot"
        ]].copy()

    def _style_geo(row):
        styles = [""] * len(row)
        for i, col in enumerate(row.index):
            if col == "Taux POS Nuit (%)":
                v = float(row[col])
                if v >= 25.0:
                    styles[i] = "background-color: #ede9fe; color: #4338ca; font-weight: bold;"
                elif v >= 15.0:
                    styles[i] = "background-color: #e0f2fe; color: #0369a1; font-weight: bold;"
            elif col in ("Taux OOS Nuit (%)", "Taux OOS (%)"):
                v = float(row[col])
                if v >= 40.0:
                    styles[i] = "background-color: #ffd6d6; color: #9c0006; font-weight: bold;"
                elif v >= 20.0:
                    styles[i] = "background-color: #fff3bf; color: #7d6608; font-weight: bold;"
        return styles

    styled = display_table.style.apply(_style_geo, axis=1)
    st.dataframe(styled, use_container_width=True, hide_index=True, height=380)

    # Exports
    c1, c2 = st.columns(2)
    with c1:
        st.download_button(
            "📄 Exporter Synthèse Clusters (CSV)",
            to_csv(display_table),
            "synthese_clusters_geo_nuit.csv" if "Nocturne" in mode_spatial else "synthese_clusters_geo_oos.csv",
            "text/csv",
            key="btn_exp_geo_csv",
        )
    with c2:
        st.download_button(
            "📊 Exporter Synthèse Clusters (Excel)",
            to_excel(display_table, sheet_name="Clusters Nuit & Météo" if "Nocturne" in mode_spatial else "Clusters OOS"),
            "synthese_clusters_geo_nuit.xlsx" if "Nocturne" in mode_spatial else "synthese_clusters_geo_oos.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="btn_exp_geo_xlsx",
        )

