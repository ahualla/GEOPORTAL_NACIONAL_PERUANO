from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from typing import Dict, Any, Union
import ee
import os
import json
import io
import base64
import html
import requests

# --- VERIFICACIÓN Y CARGA DE REPORTLAB ---
try:
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether, Image as ReportImage
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    REPORTLAB_DISPONIBLE = True
except ImportError:
    REPORTLAB_DISPONIBLE = False

GEE_CONECTADO = False
GEE_ERROR = None

app = FastAPI(
    title="Geoportal Nacional Peruano API",
    description="Backend de alto rendimiento para análisis geoespacial con Google Earth Engine",
    version="3.0.0"
)

# --- CONFIGURACIÓN DE CORS ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- INICIALIZACIÓN DE GOOGLE EARTH ENGINE ---
try:
    gee_json_env = os.environ.get("GEE_JSON")
    if gee_json_env:
        info_credenciales = json.loads(gee_json_env)
        credentials = ee.ServiceAccountCredentials(
            info_credenciales['client_email'], 
            key_data=json.dumps(info_credenciales)
        )
        ee.Initialize(credentials, project='ee-tesistambopata1')
        GEE_CONECTADO = True
        print("✔ GEE conectado en producción.")
    else:
        ruta_json_local = "ee-tesistambopata1-ecf622e54bef.json" 
        if os.path.exists(ruta_json_local):
            credentials = ee.ServiceAccountCredentials.from_json_keyfile(ruta_json_local)
            ee.Initialize(credentials, project='ee-tesistambopata1')
            GEE_CONECTADO = True
            print(f"✔ GEE conectado localmente usando: {ruta_json_local}")
        else:
            ee.Initialize(project='ee-tesistambopata1')
            GEE_CONECTADO = True
            print("✔ GEE conectado.")
except Exception as e:
    GEE_ERROR = str(e)
    GEE_CONECTADO = False
    print("❌ Error de conexión con Earth Engine:", str(e))


# --- MODELOS DE DATOS (Mapeo estricto y flexible frontend/backend) ---
INDICES_SOPORTADOS = ["NDVI", "EVI", "SAVI", "GCI", "MSAVI", "ARVI", "NDRE", "NDWI", "MNDWI", "NDMI", "LSWI", "NDSI", "BAI", "BSI", "NBR", "CRI"]

class ConsultaMapa(BaseModel):
    indice: str
    anio: Any = Field(..., alias="año")  # Mapea dinámicamente "año" desde JS a la variable local "anio"
    geometria: Dict[str, Any]

    @field_validator('anio', mode='before')
    @classmethod
    def limpiar_anio(cls, v):
        try:
            if isinstance(v, dict): 
                return int(list(v.values())[0])
            return int(v)
        except (ValueError, TypeError):
            raise ValueError("El año debe ser un número entero válido.")

    @field_validator('indice')
    @classmethod
    def validar_indice(cls, v):
        if v.upper() not in INDICES_SOPORTADOS:
            raise ValueError(f"Índice '{v}' no soportado.")
        return v.upper()

class DatosReportePDF(BaseModel):
    indice: str
    anio: Any = Field(..., alias="año")
    geometria: Dict[str, Any]
    departamento: str = "No especificado"
    provincia: str = "No especificada"
    distrito: str = "No especificado"
    satelite: str = "Según año de adquisición"
    anio_final: int | None = None
    resultados: Dict[str, Any] = Field(default_factory=dict)
    serie_temporal: list[Dict[str, Any]] = Field(default_factory=list)
    clasificacion: Dict[str, Any] = Field(default_factory=dict)
    graficos: Dict[str, str] = Field(default_factory=dict)


# --- PROCESADORES SATELITALES ---
def obtener_imagen_por_año(año, region_ee):
    """Compone una imagen anual con reflectancia escalada y máscara de nubes."""
    if not GEE_CONECTADO:
        raise RuntimeError("Google Earth Engine no está autenticado en el backend. Revisa GEE_JSON y los permisos del proyecto ee-tesistambopata1.")

    start_date = f"{año}-01-01"
    end_date = f"{año + 1}-01-01"

    def mask_landsat(image):
        qa = image.select("QA_PIXEL")
        mask = (qa.bitwiseAnd(1 << 0).eq(0)
                .And(qa.bitwiseAnd(1 << 1).eq(0))
                .And(qa.bitwiseAnd(1 << 2).eq(0))
                .And(qa.bitwiseAnd(1 << 3).eq(0))
                .And(qa.bitwiseAnd(1 << 4).eq(0))
                .And(qa.bitwiseAnd(1 << 5).eq(0)))
        return image.updateMask(mask)

    if año >= 2015:
        coleccion = (ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
                     .filterDate(start_date, end_date)
                     .filterBounds(region_ee)
                     .filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE", 60)))
        cantidad = coleccion.size().getInfo()
        if cantidad == 0:
            raise RuntimeError(f"No hay escenas Sentinel-2 SR disponibles para {año} en el área seleccionada.")
        def preparar_sentinel(image):
            scl = image.select("SCL")
            mask = (scl.neq(3).And(scl.neq(8)).And(scl.neq(9))
                    .And(scl.neq(10)).And(scl.neq(11)).And(scl.neq(0)).And(scl.neq(1)))
            return image.updateMask(mask)
        comp = coleccion.map(preparar_sentinel).median()
        return (comp.select(["B2", "B3", "B4", "B5", "B8", "B11"],
                            ["BLUE", "GREEN", "RED", "RED_EDGE", "NIR", "SWIR"])
                .multiply(0.0001).set("scene_count", cantidad))

    if año >= 2013:
        coleccion = (ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
                     .filterDate(start_date, end_date)
                     .filterBounds(region_ee)
                     .filter(ee.Filter.lt("CLOUD_COVER", 60)))
        cantidad = coleccion.size().getInfo()
        if cantidad == 0:
            raise RuntimeError(f"No hay escenas Landsat 8 disponibles para {año} en el área seleccionada.")
        comp = coleccion.map(mask_landsat).median()
        reflectancia = (comp.select(["SR_B2", "SR_B3", "SR_B4", "SR_B5", "SR_B6"],
                                     ["BLUE", "GREEN", "RED", "NIR", "SWIR"])
                        .multiply(0.0000275).add(-0.2))
        return reflectancia.addBands(ee.Image.constant(0).rename("RED_EDGE")).set("scene_count", cantidad)

    coleccion = (ee.ImageCollection("LANDSAT/LT05/C02/T1_L2")
                 .filterDate(start_date, end_date)
                 .filterBounds(region_ee)
                 .filter(ee.Filter.lt("CLOUD_COVER", 60)))
    cantidad = coleccion.size().getInfo()
    if cantidad == 0:
        raise RuntimeError(f"No hay escenas Landsat 5 disponibles para {año} en el área seleccionada.")
    comp = coleccion.map(mask_landsat).median()
    reflectancia = (comp.select(["SR_B1", "SR_B2", "SR_B3", "SR_B4", "SR_B5"],
                                 ["BLUE", "GREEN", "RED", "NIR", "SWIR"])
                    .multiply(0.0000275).add(-0.2))
    return reflectancia.addBands(ee.Image.constant(0).rename("RED_EDGE")).set("scene_count", cantidad)


def calcular_todos_los_indices(image, indice_nombre, año):
    blue = image.select('BLUE')
    green = image.select('GREEN')
    red = image.select('RED')
    red_edge = image.select('RED_EDGE')
    nir = image.select('NIR')
    swir = image.select('SWIR')
    ind = indice_nombre.upper()

    if ind == "NDRE" and año < 2015:
        red_edge_approx = red.add(nir).multiply(0.5)
        return nir.subtract(red_edge_approx).divide(nir.add(red_edge_approx)).rename('NDRE')

    if ind == "NDVI": return image.normalizedDifference(['NIR', 'RED']).rename('NDVI')
    elif ind == "EVI": return image.expression('2.5 * ((NIR - RED) / (NIR + 6 * RED - 7.5 * BLUE + 1))', {'NIR': nir, 'RED': red, 'BLUE': blue}).rename('EVI')
    elif ind == "SAVI": return image.expression('((NIR - RED) / (NIR + RED + 0.5)) * 1.5', {'NIR': nir, 'RED': red}).rename('SAVI')
    elif ind == "GCI": return image.expression('(NIR / GREEN) - 1', {'NIR': nir, 'GREEN': green}).rename('GCI')
    elif ind == "MSAVI": return image.expression('(2 * NIR + 1 - ((2 * NIR + 1)**2 - 8 * (NIR - RED))**0.5) / 2', {'NIR': nir, 'RED': red}).rename('MSAVI')
    elif ind == "ARVI": return image.expression('(NIR - (RED - (BLUE - RED))) / (NIR + (RED - (BLUE - RED)))', {'NIR': nir, 'RED': red, 'BLUE': blue}).rename('ARVI')
    elif ind == "NDRE": return image.normalizedDifference(['NIR', 'RED_EDGE']).rename('NDRE')
    elif ind == "NDWI": return image.normalizedDifference(['GREEN', 'NIR']).rename('NDWI')
    elif ind == "MNDWI": return image.normalizedDifference(['GREEN', 'SWIR']).rename('MNDWI')
    elif ind in ["NDMI", "LSWI"]: return image.normalizedDifference(['NIR', 'SWIR']).rename(ind)
    elif ind == "NDSI": return image.normalizedDifference(['GREEN', 'SWIR']).rename('NDSI')
    elif ind == "BAI":
        distancia = red.subtract(0.1).pow(2).add(nir.subtract(0.06).pow(2))
        return ee.Image.constant(1).divide(distancia).rename("BAI")
    elif ind == "BSI": return image.expression('((SWIR + RED) - (NIR + BLUE)) / ((SWIR + RED) + (NIR + BLUE))', {'SWIR': swir, 'RED': red, 'NIR': nir, 'BLUE': blue}).rename('BSI')
    elif ind == "NBR": return image.normalizedDifference(['NIR', 'SWIR']).rename('NBR')
    elif ind == "CRI": return image.expression('(SWIR / GREEN) - 1', {'SWIR': swir, 'GREEN': green}).rename('CRI')
    
    return image.normalizedDifference(['NIR', 'RED']).rename('NDVI')


def obtener_paleta_y_rangos(indice_nombre):
    ind = indice_nombre.upper()
    if ind in ["NDVI", "EVI", "SAVI", "GCI", "MSAVI", "ARVI", "NDRE"]:
        return ['#4a3319', '#8c6239', '#c69c6d', '#e6d594', '#b3e09b', '#78c679', "#25b904", '#238443', "#008A2A"], -0.05, 0.85
    elif ind in ["NDWI", "MNDWI", "NDMI", "LSWI"]:
        return ['#fcfaf2', '#d0f4de', '#a8ded9', '#43a2ca', '#0868ac', '#012a4a'], -0.15, 0.70
    elif ind == "NDSI":
        return ['#ffffff', '#e0f7fa', '#80deea', '#00b4d8', '#003049'], 0.15, 0.90
    elif ind == "BAI":
        return ['#ffffcc', '#fed976', '#fd8d3c', '#e31a1c', '#800026'], 0, 1000
    elif ind == "BSI":
        return ['#005f73', '#94d2bd', '#e9d8a6', '#ee9b00', '#ca6702', '#9b2226'], -0.20, 0.50
    else:
        return ['#2b9348', '#e5e5e5', '#f4a261', '#e76f51', '#b7094c', '#510a32'], -0.25, 0.65


@app.get("/health")
def health():
    return {"service": "geoportal-nacional-peruano", "status": "ok", "gee_connected": GEE_CONECTADO, "gee_error": GEE_ERROR if not GEE_CONECTADO else None}


# --- ENDPOINTS ---

@app.post("/calcular-indice-zona")
def procesar_mapa_zona(datos: ConsultaMapa):
    try:
        region_ee = ee.Geometry(datos.geometria)
        imagen_base = obtener_imagen_por_año(datos.anio, region_ee)
        resultado_indice = calcular_todos_los_indices(imagen_base, datos.indice, datos.anio)
        resultado_recortado = resultado_indice.clip(region_ee)
        
        # --- CÁLCULO DE ESTADÍSTICAS ---
        area_calculada = region_ee.area().divide(1000000).getInfo()
        
        stats = resultado_recortado.reduceRegion(
            reducer=(ee.Reducer.mean()
                .combine(ee.Reducer.minMax(), sharedInputs=True)
                .combine(ee.Reducer.stdDev(), sharedInputs=True)
                .combine(ee.Reducer.percentile([25, 50, 75]), sharedInputs=True)
                .combine(ee.Reducer.count(), sharedInputs=True)),
            geometry=region_ee,
            scale=20 if datos.anio >= 2015 else 30,
            maxPixels=1e9,
            bestEffort=True
        ).getInfo()
        
        if not stats:
            stats = {}
            
        nombre_banda = datos.indice.upper()
        valor_promedio = stats.get(f"{nombre_banda}_mean", 0.0)
        valor_maximo = stats.get(f"{nombre_banda}_max", 0.0)
        valor_minimo = stats.get(f"{nombre_banda}_min", 0.0)
        valor_mediana = stats.get(f"{nombre_banda}_p50")
        valor_p25 = stats.get(f"{nombre_banda}_p25")
        valor_p75 = stats.get(f"{nombre_banda}_p75")
        valor_std = stats.get(f"{nombre_banda}_stdDev")
        pixeles = stats.get(f"{nombre_banda}_count", 0)
        escenas = imagen_base.get("scene_count").getInfo()
        
        # Ajuste preventivo frente a nulos
        valor_promedio = 0.0 if valor_promedio is None else valor_promedio
        valor_maximo = 0.0 if valor_maximo is None else valor_maximo
        valor_minimo = 0.0 if valor_minimo is None else valor_minimo

        paleta, min_val, max_val = obtener_paleta_y_rangos(datos.indice)
        map_id_dict = resultado_recortado.getMapId({'min': min_val, 'max': max_val, 'palette': paleta})
        
        # Diccionario estructurado idénticamente a las llaves asociadas de app.js
        return {
            "status": "success",
            "indice": datos.indice.upper(),
            "año": datos.anio,
            "tile_url": map_id_dict['tile_fetcher'].url_format,
            "area_km2": round(area_calculada, 2),
            "val_prom": round(valor_promedio, 3),
            "val_max": round(valor_maximo, 3),
            "val_min": round(valor_minimo, 3),
            "val_median": round(valor_mediana, 3) if valor_mediana is not None else None,
            "val_p25": round(valor_p25, 3) if valor_p25 is not None else None,
            "val_p75": round(valor_p75, 3) if valor_p75 is not None else None,
            "val_std": round(valor_std, 3) if valor_std is not None else None,
            "pixel_count": int(pixeles or 0),
            "scene_count": int(escenas or 0)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/descargar-tiff")
def descargar_tiff_zona(datos: ConsultaMapa):
    try:
        region_ee = ee.Geometry(datos.geometria)
        imagen_base = obtener_imagen_por_año(datos.anio, region_ee)
        resultado_indice = calcular_todos_los_indices(imagen_base, datos.indice, datos.anio)
        resultado_recortado = resultado_indice.clip(region_ee)
        
        scale = 20 if datos.anio >= 2015 else 30
        url_descarga = resultado_recortado.getDownloadURL({
            'scale': scale,
            'crs': 'EPSG:4326',
            'region': region_ee,
            'format': 'GEO_TIFF'
        })
        return {"status": "success", "download_url": url_descarga}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/comparar-indice-zona")
def comparar_indice_zona(datos: ConsultaMapa):
    """Genera un mapa de cambio entre dos años y su clasificación temática."""
    try:
        anio_inicial = int(datos.anio)
        anio_final = int(datos.geometria.get("_anio_final", anio_inicial))
        geo = dict(datos.geometria)
        geo.pop("_anio_final", None)
        region = ee.Geometry(geo)
        img_ini = calcular_todos_los_indices(obtener_imagen_por_año(anio_inicial, region), datos.indice, anio_inicial)
        img_fin = calcular_todos_los_indices(obtener_imagen_por_año(anio_final, region), datos.indice, anio_final)
        cambio = img_fin.subtract(img_ini).rename("cambio").clip(region)
        if datos.indice in ["NDVI", "EVI", "SAVI", "MSAVI", "ARVI", "NDRE", "GCI"]:
            t1, t2, t3, t4 = -0.20, -0.05, 0.05, 0.20
        else:
            q = cambio.reduceRegion(
                reducer=ee.Reducer.percentile([10, 25, 75, 90]),
                geometry=region, scale=20 if anio_final >= 2015 else 30,
                maxPixels=1e9, bestEffort=True
            ).getInfo() or {}
            vals = [q.get("cambio_p10"), q.get("cambio_p25"), q.get("cambio_p75"), q.get("cambio_p90")]
            vals = [float(v) if v is not None else 0.0 for v in vals]
            t1, t2, t3, t4 = vals
        clases = (ee.Image.constant(3).rename("clase").updateMask(cambio.mask())
            .where(cambio.lt(t1), 1)
            .where(cambio.gte(t1).And(cambio.lt(t2)), 2)
            .where(cambio.gte(t3).And(cambio.lt(t4)), 4)
            .where(cambio.gte(t4), 5).clip(region))
        paleta = ["#b91c1c", "#f97316", "#fde68a", "#84cc16", "#15803d"]
        vis = {"min": 1, "max": 5, "palette": paleta}
        tile = clases.getMapId(vis)["tile_fetcher"].url_format
        area_clase = ee.Image.pixelArea().rename("area").addBands(clases)
        hist = area_clase.reduceRegion(
            reducer=ee.Reducer.sum().group(groupField=1, groupName="clase"), geometry=region,
            scale=20 if anio_final >= 2015 else 30, maxPixels=1e9, bestEffort=True
        ).getInfo() or {}
        grupos = hist.get("groups", [])
        areas = {str(int(item["clase"])): float(item["sum"]) for item in grupos}
        total = sum(areas.values()) or 1
        porcentajes = {k: round(v * 100 / total, 2) for k, v in areas.items()}
        areas_km2 = {k: round(v / 1e6, 3) for k, v in areas.items()}
        return {
            "status": "success", "anio_inicial": anio_inicial, "anio_final": anio_final,
            "change_tile_url": cambio.getMapId({"min": -0.3, "max": 0.3, "palette": ["#b91c1c", "#f8fafc", "#15803d"]})["tile_fetcher"].url_format,
            "classification_tile_url": tile, "class_percentages": porcentajes, "class_area_km2": areas_km2,
            "thresholds": [t1, t2, t3, t4],
            "class_labels": ["Disminución fuerte", "Disminución moderada", "Sin cambio", "Aumento moderado", "Aumento fuerte"]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/serie-temporal-zona")
def serie_temporal_zona(datos: ConsultaMapa):
    """Calcula una serie anual real; limita a 20 fechas equiespaciadas para evitar sobrecarga."""
    try:
        anio_ini = int(datos.anio)
        anio_fin = int(datos.geometria.get("_anio_final", anio_ini))
        geo = dict(datos.geometria)
        geo.pop("_anio_final", None)
        region = ee.Geometry(geo)
        paso = max(1, int((anio_fin - anio_ini + 18) / 19))
        years = list(range(anio_ini, anio_fin + 1, paso))
        if not years or years[-1] != anio_fin:
            years.append(anio_fin)
        serie = []
        for year in years:
            base = obtener_imagen_por_año(year, region)
            idx = calcular_todos_los_indices(base, datos.indice, year).rename("indice").clip(region)
            st = idx.reduceRegion(
                reducer=ee.Reducer.mean(), geometry=region,
                scale=20 if year >= 2015 else 30, maxPixels=1e9, bestEffort=True
            ).getInfo() or {}
            value = st.get("indice")
            if value is not None:
                serie.append({"anio": year, "media": round(float(value), 5)})
        if not serie:
            raise RuntimeError("No se obtuvieron valores válidos para la serie temporal.")
        return {"status": "success", "serie": serie, "intervalo_muestreo": paso}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/descargar-png")
def descargar_mapa_png(datos: ConsultaMapa):
    """Entrega un mapa PNG renderizado por Earth Engine; no depende de capturas del navegador."""
    try:
        region = ee.Geometry(datos.geometria)
        base = obtener_imagen_por_año(datos.anio, region)
        indice = calcular_todos_los_indices(base, datos.indice, datos.anio).clip(region)
        paleta, vmin, vmax = obtener_paleta_y_rangos(datos.indice)
        url = indice.getThumbURL({
            "region": region, "dimensions": 1800, "format": "png",
            "min": vmin, "max": vmax, "palette": paleta
        })
        response = requests.get(url, timeout=90)
        response.raise_for_status()
        return StreamingResponse(io.BytesIO(response.content), media_type="image/png",
            headers={"Content-Disposition": f"attachment; filename=MAPA_{datos.indice}_{datos.anio}.png"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/descargar-pdf")
def descargar_pdf_reporte(datos: DatosReportePDF):
    if not REPORTLAB_DISPONIBLE:
        raise HTTPException(status_code=500, detail="ReportLab no disponible.")
    try:
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=34, leftMargin=34, topMargin=34, bottomMargin=34)
        story = []
        styles = getSampleStyleSheet()
        title = ParagraphStyle("GeoTitle", parent=styles["Title"], fontSize=17, textColor=colors.HexColor("#14532d"), spaceAfter=10)
        sub = ParagraphStyle("GeoSub", parent=styles["Heading2"], fontSize=12, textColor=colors.HexColor("#1e3a8a"), spaceBefore=10, spaceAfter=6)
        normal = ParagraphStyle("GeoNormal", parent=styles["BodyText"], fontSize=8, leading=11)
        cell = ParagraphStyle("GeoCell", parent=normal, fontSize=7)
        story.append(Paragraph("GEOVISOR PERÚ — INFORME TÉCNICO DE ANÁLISIS ESPACIAL", title))
        safe = lambda value: html.escape(str(value if value is not None else "—"))
        story.append(Paragraph(f"<b>Área:</b> {safe(datos.departamento)} / {safe(datos.provincia)} / {safe(datos.distrito)}", normal))
        story.append(Paragraph(f"<b>Índice:</b> {safe(datos.indice.upper())} &nbsp;&nbsp; <b>Periodo:</b> {datos.anio}–{datos.anio_final or datos.anio} &nbsp;&nbsp; <b>Sensor:</b> {safe(datos.satelite)}", normal))
        story.append(Paragraph("1. Resultados estadísticos", sub))
        all_results = datos.resultados or {}
        r = all_results.get("final", all_results)
        r0 = all_results.get("inicio", {})
        rows = [[Paragraph("<b>Indicador</b>", cell), Paragraph("<b>Resultado</b>", cell)]]
        labels = [("Área analizada (km²)", "area_km2"), ("Media", "val_prom"), ("Mediana", "val_median"),
                  ("Desviación estándar", "val_std"), ("Mínimo", "val_min"), ("Máximo", "val_max"),
                  ("Percentil 25", "val_p25"), ("Percentil 75", "val_p75"), ("Píxeles válidos", "pixel_count"),
                  ("Escenas utilizadas", "scene_count")]
        if r0:
            rows.append([Paragraph("Media del año inicial", cell), Paragraph(safe(r0.get("val_prom", "No disponible")), cell)])
            rows.append([Paragraph("Media del año final", cell), Paragraph(safe(r.get("val_prom", "No disponible")), cell)])
            try:
                delta_mean = float(r.get("val_prom")) - float(r0.get("val_prom"))
                rows.append([Paragraph("Cambio absoluto de la media", cell), Paragraph(safe(round(delta_mean, 5)), cell)])
            except (TypeError, ValueError):
                pass
        for label, key in labels:
            rows.append([Paragraph(label, cell), Paragraph(safe(r.get(key, "No disponible")), cell)])
        table = Table(rows, colWidths=[260, 240], repeatRows=1)
        table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),
            ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),
            ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("PADDING",(0,0),(-1,-1),5)]))
        story.append(table)
        story.append(Paragraph("2. Evolución temporal", sub))
        serie = datos.serie_temporal or []
        if serie:
            sr = [[Paragraph("<b>Año</b>",cell),Paragraph("<b>Media del índice</b>",cell)]]
            sr += [[Paragraph(safe(x.get("anio")),cell),Paragraph(safe(x.get("media")),cell)] for x in serie]
            st = Table(sr, colWidths=[120, 180], repeatRows=1)
            st.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
            story.append(st)
        else:
            story.append(Paragraph("No se adjuntó una serie temporal válida.", normal))
        story.append(Paragraph("3. Clasificación del cambio", sub))
        cls = datos.clasificacion or {}
        class_names = ["Disminución fuerte","Disminución moderada","Sin cambio","Aumento moderado","Aumento fuerte"]
        cp = cls.get("class_percentages", {})
        cr = [[Paragraph("<b>Clase</b>",cell),Paragraph("<b>Superficie relativa (%)</b>",cell)]]
        for idx, name in enumerate(class_names, 1):
            cr.append([Paragraph(name,cell),Paragraph(safe(cp.get(str(idx), 0)),cell)])
        ct = Table(cr, colWidths=[260,240], repeatRows=1)
        ct.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#92400e")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
        story.append(ct)
        story.append(Paragraph("4. Mapas del análisis", sub))
        try:
            region = ee.Geometry(datos.geometria)
            paleta, vmin, vmax = obtener_paleta_y_rangos(datos.indice)
            years_for_maps = [int(datos.anio)]
            if datos.anio_final and int(datos.anio_final) != int(datos.anio):
                years_for_maps.append(int(datos.anio_final))
            for year in years_for_maps:
                base_map = obtener_imagen_por_año(year, region)
                index_map = calcular_todos_los_indices(base_map, datos.indice, year).clip(region)
                thumb_url = index_map.getThumbURL({"region": region, "dimensions": 1400, "format": "png", "min": vmin, "max": vmax, "palette": paleta})
                thumb_response = requests.get(thumb_url, timeout=90)
                thumb_response.raise_for_status()
                story.append(Paragraph(f"Mapa del índice {safe(datos.indice)} — {year}", normal))
                story.append(ReportImage(io.BytesIO(thumb_response.content), width=500, height=230, kind="proportional"))
                story.append(Spacer(1, 8))
            if len(years_for_maps) == 2:
                ini, fin = years_for_maps
                idx_ini = calcular_todos_los_indices(obtener_imagen_por_año(ini, region), datos.indice, ini)
                idx_fin = calcular_todos_los_indices(obtener_imagen_por_año(fin, region), datos.indice, fin)
                delta = idx_fin.subtract(idx_ini).rename("cambio").clip(region)
                change_url = delta.getThumbURL({"region": region, "dimensions": 1400, "format": "png", "min": -0.3, "max": 0.3, "palette": ["#b91c1c", "#f8fafc", "#15803d"]})
                change_response = requests.get(change_url, timeout=90)
                change_response.raise_for_status()
                story.append(Paragraph(f"Mapa de diferencia {fin} menos {ini}", normal))
                story.append(ReportImage(io.BytesIO(change_response.content), width=500, height=230, kind="proportional"))
        except Exception as map_error:
            story.append(Paragraph("No fue posible adjuntar las vistas cartográficas: " + safe(map_error), normal))
        story.append(Paragraph("5. Gráficos del análisis", sub))
        for key, caption in [("linea","Serie temporal"),("histograma","Resumen estadístico"),("cobertura","Clasificación"),("distribucion","Distribución")]:
            raw = (datos.graficos or {}).get(key)
            if raw and "," in raw:
                try:
                    image_data = base64.b64decode(raw.split(",",1)[1])
                    pic = ReportImage(io.BytesIO(image_data), width=500, height=180, kind="proportional")
                    story.append(Paragraph(caption, normal))
                    story.append(pic)
                    story.append(Spacer(1, 6))
                except Exception:
                    story.append(Paragraph(f"{caption}: imagen no disponible.", normal))
        story.append(Paragraph("6. Metodología y limitaciones", sub))
        story.append(Paragraph("Los resultados corresponden a composiciones anuales de imágenes Landsat o Sentinel-2 según disponibilidad temporal, con máscaras de calidad y cálculo del índice espectral seleccionado. La comparación de cambio se calcula como valor del año final menos valor del año inicial. Las clases representan disminución, estabilidad y aumento del índice; no equivalen automáticamente a pérdida o ganancia de cobertura forestal para todos los índices.", normal))
        doc.build(story)
        buffer.seek(0)
        return StreamingResponse(buffer, media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=INFORME_{datos.indice.upper()}_{datos.anio}_{datos.anio_final or datos.anio}.pdf"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/descargar-shp")
def descargar_shp_data(datos: DatosReportePDF):
    try:
        region_ee = ee.Geometry(datos.geometria)
        feature = ee.Feature(region_ee, {
            'DEPARTAMEN': datos.departamento, 
            'PROVINCIA': datos.provincia,
            'DISTRITO': datos.distrito,
            'INDICE': datos.indice.upper(),
            'ANIO': datos.anio
        })
        
        fc = ee.FeatureCollection([feature])
        url_shp_gee = fc.getDownloadURL(
            filetype='SHP', 
            selectors=['DEPARTAMEN', 'PROVINCIA', 'DISTRITO', 'INDICE', 'ANIO'], 
            filename='Geoportal_Export'
        )
        
        respuesta_gee = requests.get(url_shp_gee, timeout=30)
        buffer_zip = io.BytesIO(respuesta_gee.content)
        buffer_zip.seek(0)
        
        return StreamingResponse(
            buffer_zip, 
            media_type="application/zip", 
            headers={"Content-Disposition": "attachment; filename=export_shp.zip"}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- ENRUTAMIENTO ESTÁTICO DE SEGURIDAD ---
@app.get("/", response_class=HTMLResponse)
def read_root():
    if os.path.exists("index.html"):
        return FileResponse("index.html")
    return "<h1>✔ Servidor Backend Activo</h1>"

if os.path.exists("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")
