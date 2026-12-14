"""pages/13_🗺️_Geo_Meteo_Distribution.py

Page Streamlit pour le module Cartographique Météo & Détection des POS de Nuit.
"""

from views.geo_meteo_view import render_geo_meteo_page


def show_geo_meteo():
    render_geo_meteo_page()


if __name__ == "__main__":
    show_geo_meteo()

