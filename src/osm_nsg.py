import streamlit as st
import requests
import pandas as pd
import geopandas as gpd
from shapely.geometry import Point, Polygon, MultiPolygon
from shapely.ops import unary_union
import folium
from streamlit_folium import st_folium

# --- SEITENKONFIGURATION ---
st.set_page_config(page_title="NSG Explorer", layout="wide")
st.title("🌲 Naturschutzgebiet-Explorer (Region Leipzig)")
st.markdown("Extrahiert Naturschutzgebiete aus OpenStreetMap, berechnet Waldanteile und filtert nach Schutzklassen.")

# --- KONSTANTEN & EINSTELLUNGEN ---
LEIPZIG_LAT = 51.3396
LEIPZIG_LON = 12.3731

# EPSG:32632 (WGS 84 / UTM zone 32N) für präzise metrische Flächenberechnungen in DE
TARGET_CRS = "EPSG:32632" 

@st.cache_data(show_spinner="Lade Daten aus OpenStreetMap (Overpass API)...")
def load_osm_data(lat, lon, radius_km):
    radius_meters = radius_km * 1000
    
    # Overpass Query für Schutzgebiete UND Wälder im selben Radius
    # um die Serveranfragen zu minimieren
    query = f"""
    [out:json][timeout:180];
    (
      nwr(around:{radius_meters},{lat},{lon})["boundary"="protected_area"];
      nwr(around:{radius_meters},{lat},{lon})["landuse"="forest"];
      nwr(around:{radius_meters},{lat},{lon})["natural"="wood"];
    );
    out body;
    >;
    out skel qt;
    """
    
    url = "https://overpass-api.de/api/interpreter"
    response = requests.post(url, data={"data": query})
    if response.status_status != 200:
        st.error("Fehler bei der Kommunikation mit der Overpass API. Bitte später versuchen.")
        return None, None
    
    data = response.json()
    
    # Parsen der Elemente
    nodes = {n["id"]: (n["lon"], n["lat"]) for n in data["elements"] if n["type"] == "node"}
    ways = {}
    
    for e in data["elements"]:
        if e["type"] == "way":
            ways[e["id"]] = [nodes[node_id] for node_id in e["nodes"] if node_id in nodes]
            
    nsg_list = []
    forest_geoms = []
    
    for e in data["elements"]:
        if e["type"] == "relation" and "tags" in e:
            tags = e["tags"]
            
            # Geometrie aus Members zusammenbauen
            outer_coords = []
            for m in e["members"]:
                if m["type"] == "way" and m["ref"] in ways:
                    outer_coords.extend(ways[m["ref"]])
            
            if len(outer_coords) < 3:
                continue
                
            try:
                poly = Polygon(outer_coords)
                if not poly.is_valid:
                    poly = poly.buffer(0) # Repariere leichte Geometriefehler
            except Exception:
                continue
            
            # Unterscheidung: Schutzgebiet oder Wald?
            if "boundary" in tags and tags["boundary"] == "protected_area":
                nsg_list.append({
                    "name": tags.get("name", "Unbekanntes Schutzgebiet"),
                    "protect_class": tags.get("protect_class", "Nicht definiert"),
                    "geometry": poly
                })
            elif tags.get("landuse") == "forest" or tags.get("natural") == "wood":
                forest_geoms.append(poly)
                
    if not nsg_list:
        return gpd.GeoDataFrame(), gpd.GeoDataFrame()
        
    # Erstelle GeoDataFrames
    gdf_nsg = gpd.GeoDataFrame(nsg_list, crs="EPSG:4326")
    gdf_forest = gpd.GeoDataFrame(geometry=forest_geoms, crs="EPSG:4326")
    
    return gdf_nsg, gdf_forest

# --- DATEN DESKTOP / CACHE ---
radius = st.sidebar.slider("Suchradius um Leipzig (km)", min_value=10, max_value=150, value=100, step=10)
gdf_nsg_raw, gdf_forest_raw = load_osm_data(LEIPZIG_LAT, LEIPZIG_LON, radius)

if gdf_nsg_raw.empty:
    st.warning("Keine Daten im gewählten Radius gefunden.")
else:
    # --- GEOPROCESSING (FLÄCHENBERECHNUNG) ---
    @st.cache_data
    def process_geometries(_nsg, _forest):
        # In metrisches System projizieren
        nsg_m = _nsg.to_crs(TARGET_CRS)
        forest_m = _forest.to_crs(TARGET_CRS)
        
        # Alle Wälder zu einer einzigen Geometrie verschmelzen (Performance-Boost für Intersection)
        forest_union = unary_union(forest_m.geometry)
        
        # Referenzpunkt Leipzig
        ref_point = gpd.GeoSeries([Point(LEIPZIG_LON, LEIPZIG_LAT)], crs="EPSG:4326").to_crs(TARGET_CRS).iloc[0]
        
        # Berechnungen pro NSG
        nsg_m["Fläche (ha)"] = nsg_m.geometry.area / 10000
        nsg_m["Entfernung (km)"] = nsg_m.geometry.distance(ref_point) / 1000
        
        # Waldanteil berechnen
        wald_flächen = []
        for geom in nsg_m.geometry:
            if geom.intersects(forest_union):
                intersection = geom.intersection(forest_union)
                wald_flächen.append(intersection.area / 10000)
            else:
                wald_flächen.append(0.0)
                
        nsg_m["Waldfläche (ha)"] = wald_flächen
        nsg_m["Waldanteil (%)"] = (nsg_m["Waldfläche (ha)"] / nsg_m["Fläche (ha)"]) * 100
        
        # Zurück nach WGS84 für die Karte transformieren
        return nsg_m.to_crs("EPSG:4326")

    gdf_processed = process_geometries(gdf_nsg_raw, gdf_forest_raw)

    # --- FILTER IN DER SIDEBAR ---
    st.sidebar.header("🔍 Filteroptionen")
    
    # Filter nach Name
    search_name = st.sidebar.text_input("Name des NSG enthält:", "")
    
    # Filter nach Protect Class
    available_classes = sorted(gdf_processed["protect_class"].unique().astype(str))
    selected_classes = st.sidebar.multiselect("Protect Class auswählen:", available_classes, default=available_classes)
    
    # Filter anwenden
    df_filtered = gdf_processed[gdf_processed["protect_class"].astype(str).isin(selected_classes)]
    if search_name:
        df_filtered = df_filtered[df_filtered["name"].str.contains(search_name, case=False)]

    # --- LAYOUT: ZWEI SPALTEN ---
    col1, col2 = st.columns([1, 1])

    with col1:
        st.subheader(f"Gefundene Gebiete ({len(df_filtered)})")
        
        # Spalten für die Anzeige hübsch machen
        df_display = pd.DataFrame(df_filtered.drop(columns="geometry"))
        df_display = df_display[["name", "protect_class", "Fläche (ha)", "Waldfläche (ha)", "Waldanteil (%)", "Entfernung (km)"]]
        
        st.dataframe(
            df_display.style.format({
                "Fläche (ha)": "{:,.1f}",
                "Waldfläche (ha)": "{:,.1f}",
                "Waldanteil (%)": "{:,.1f}%",
                "Entfernung (km)": "{:,.1f}"
            }),
            height=500
        )

    with col2:
        st.subheader("📍 Kartenansicht")
        
        # Karte initialisieren
        m = folium.Map(location=[LEIPZIG_LAT, LEIPZIG_LON], zoom_start=9, tiles="OpenStreetMap")
        
        # Referenzpunkt (Leipzig) markieren
        folium.Marker(
            [LEIPZIG_LAT, LEIPZIG_LON], 
            tooltip="Referenzpunkt (Leipzig)", 
            icon=folium.Icon(color="red", icon="info-sign")
        ).add_to(m)
        
        # Gefundene NSGs auf Karte zeichnen
        for _, row in df_filtered.iterrows():
            sim_geo = row["geometry"]
            # Vereinfachen für schnellere Ladezeit auf der Karte
            if sim_geo.geom_type == 'Polygon':
                sim_geo = sim_geo.simplify(0.001, preserve_topology=True)
                
            popup_text = f"""
            <b>{row['name']}</b><br>
            Klasse: {row['protect_class']}<br>
            Fläche: {row['Fläche (ha)']:.1f} ha<br>
            Waldanteil: {row['Waldanteil (%)']:.1f}%<br>
            Distanz: {row['Entfernung (km)']:.1f} km
            """
            
            folium.GeoJson(
                sim_geo,
                style_function=lambda x: {
                    'fillColor': '#228B22',
                    'color': '#006400',
                    'weight': 2,
                    'fillOpacity': 0.4
                },
                tooltip=row['name'],
                popup=folium.Popup(popup_text, max_width=300)
            ).add_to(m)
            
        st_folium(m, width="100%", height=500, returned_objects=[])