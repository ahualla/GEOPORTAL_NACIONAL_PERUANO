"""Análisis multicriterio ponderado para el Laboratorio Premium de GEOVISOR PERÚ.

Las capas se procesan en Google Earth Engine. Los pesos se normalizan y los
píxeles sin observaciones permanecen enmascarados; no se imputan como cero.
"""
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pdf_engine import make_page_chrome, pdf_response
from pydantic import BaseModel, Field
from typing import Dict, Any, List
import ee
import io
import json
import math
import re
import requests
from concurrent.futures import ThreadPoolExecutor
try:
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as ReportImage
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.graphics.shapes import Drawing, String, Rect
    import html
    PDF_AVAILABLE = True
except ImportError:
    PDF_AVAILABLE = False

router = APIRouter()
MAPBIOMAS_C4 = "projects/mapbiomas-public/assets/peru/collection4/mapbiomas_peru_collection4_coverage_v1"
PALETTE = ["#8b1e3f", "#d97736", "#f3d36b", "#8bcf8a", "#087f5b"]
DEFAULT_WEIGHTS = {"clc": 25, "protected": 15, "urban": 10, "water": 10, "deforestation": 15, "slope": 10, "primary": 15}
SOURCES = {
    "clc": "MapBiomas Perú Colección 4 (1985–2025), 30 m",
    "protected": "SERNANP · servicio ArcGIS oficial de ANP (administración nacional definitiva/transitoria, regional y privada)",
    "urban": "GHSL Degree of Urbanisation P2023A (1 km)",
    "water": "JRC Global Surface Water v1.4 (30 m)",
    "deforestation": "MapBiomas Perú Colección 4 · pérdida de vegetación natural derivada de trayectorias CLC (1990–año seleccionado), 30 m",
    "slope": "NASA SRTM 1 arc-second (aprox. 30 m)",
    "primary": "Variable del análisis primario del geovisor · composiciones anuales muestreadas · normalización P5–P95 dentro del AOI"
}

class AMCRequest(BaseModel):
    geometria: Dict[str, Any]
    objetivo: str = "conservacion"
    anio: int = Field(default=2025, ge=1985, le=2025)
    pesos: Dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    capas: List[str] = Field(default_factory=lambda: [key for key in DEFAULT_WEIGHTS if key != "primary"])
    escala: int = Field(default=30, ge=30, le=1000)
    analisis_base: Dict[str, Any] = Field(default_factory=dict)

def _normalise_weights(weights, layers):
    """Valida criterios y pesos sin ocultar entradas inválidas; devuelve pesos que suman 1."""
    if not isinstance(layers, list) or len(layers) != len(set(layers)):
        raise ValueError("La selección de criterios contiene duplicados o no es válida.")
    unknown = [key for key in layers if key not in DEFAULT_WEIGHTS]
    if unknown:
        raise ValueError("Criterios AMC no reconocidos: " + ", ".join(map(str, unknown)))
    selected = list(layers)
    if len(selected) < 2:
        raise ValueError("Selecciona al menos dos criterios para el análisis multicriterio.")
    vals = {}
    for key in selected:
        raw = weights.get(key, DEFAULT_WEIGHTS[key])
        if isinstance(raw, bool):
            raise ValueError("El peso de " + key + " debe ser numérico.")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError("El peso de " + key + " debe ser numérico.")
        if not math.isfinite(value) or value < 0 or value > 100:
            raise ValueError("El peso de " + key + " debe estar entre 0 y 100.")
        vals[key] = value
    if sum(1 for value in vals.values() if value > 0) < 2:
        raise ValueError("Al menos dos criterios deben tener un peso mayor que cero.")
    total = sum(vals.values())
    if total <= 0:
        raise ValueError("La suma de los pesos debe ser mayor que cero.")
    return {key: value / total for key, value in vals.items()}

def _safe_layer(image, name):
    return image.rename(name).toFloat()

def _sernanp_anp_collection(region):
    """Consulta en paralelo y pagina las cuatro capas oficiales SERNANP del AOI."""
    bounds = region.bounds().coordinates().getInfo()[0]
    xs = [point[0] for point in bounds]
    ys = [point[1] for point in bounds]
    envelope = {"xmin": min(xs), "ymin": min(ys), "xmax": max(xs), "ymax": max(ys),
                "spatialReference": {"wkid": 4326}}
    base = "https://geoservicios.sernanp.gob.pe/arcgis/rest/services/base_fisica/peru_sernanp_0102/MapServer"
    page_size = 1000
    max_features_per_layer = 10000

    def fetch_layer(layer_id):
        found = []
        offset = 0
        while True:
            params = {"where": "1=1", "geometry": json.dumps(envelope),
                      "geometryType": "esriGeometryEnvelope", "spatialRel": "esriSpatialRelIntersects",
                      "outFields": "*", "returnGeometry": "true", "outSR": "4326",
                      "resultRecordCount": page_size, "resultOffset": offset,
                      "orderByFields": "OBJECTID ASC", "f": "geojson"}
            try:
                response = requests.get(base + "/" + str(layer_id) + "/query", params=params, timeout=45)
                response.raise_for_status()
                payload = response.json()
            except requests.RequestException as exc:
                raise RuntimeError("No se pudo consultar el servicio oficial SERNANP (capa " + str(layer_id) + "): " + str(exc)) from exc
            if payload.get("error"):
                raise RuntimeError("SERNANP devolvió un error en la capa " + str(layer_id) + ": " + str(payload["error"]))
            layer_features = payload.get("features") or []
            for feature_number, feature in enumerate(layer_features, start=offset):
                geometry = feature.get("geometry")
                if not geometry:
                    continue
                properties = dict(feature.get("properties") or {})
                # Los identificadores del sistema son metadatos reservados de EE.
                # Nunca importar ni asignar system:index desde servicios externos.
                properties = {key: value for key, value in properties.items()
                              if str(key).strip().lower() != "system:index"
                              and not str(key).strip().lower().startswith("system:")}
                ee_feature = ee.Feature(ee.Geometry(geometry), properties)
                # Normalizar identificadores externos: system:index debe ser texto.
                found.append(ee_feature.set("system:index", str(feature_number)))
            offset += len(layer_features)
            if not payload.get("exceededTransferLimit") and len(layer_features) < page_size:
                break
            if offset >= max_features_per_layer:
                raise RuntimeError("El AOI supera 10,000 polígonos en una capa SERNANP. Divide el área para evitar truncar las ANP.")
            if not layer_features:
                break
        return found

    # Las capas son independientes; consultarlas en paralelo reduce la espera
    # y evita agotar el tiempo de la petición web en áreas grandes.
    with ThreadPoolExecutor(max_workers=4) as executor:
        layer_results = list(executor.map(fetch_layer, (0, 1, 2, 3)))
    features = [feature for layer_features in layer_results for feature in layer_features]
    if not features:
        return ee.FeatureCollection([])
    return ee.FeatureCollection(features)


def _primary_index_layer(region, base, scale):
    """Construye el criterio primario y normaliza robustamente AOI pequeños y extensos."""
    if not isinstance(base, dict):
        raise ValueError("El criterio primario requiere el contexto del análisis principal.")
    sensor = str(base.get("sensor") or "").strip()
    index = str(base.get("indice") or "").strip().upper()
    try:
        start, end = int(base.get("anio_inicio")), int(base.get("anio_final"))
    except (TypeError, ValueError):
        raise ValueError("El periodo del análisis primario no es válido.")
    supported = ("Landsat", "Landsat 5", "Landsat 7", "Landsat 8", "Landsat 9",
                 "Sentinel", "Sentinel 1", "Sentinel 2", "Sentinel 3")
    if sensor not in supported:
        raise ValueError("El sensor primario no es compatible con el AMC.")
    if start > end:
        raise ValueError("El año inicial del análisis primario no puede superar al final.")
    direction = str(base.get("orientacion_primaria") or "auto").lower()
    if direction == "auto":
        direction = "bajo" if index in {"BSI", "BAI", "NDBI", "LST"} else "alto"
    if direction not in ("alto", "bajo"):
        raise ValueError("La orientación del criterio primario debe ser alto o bajo.")
    cloud = base.get("nubosidad_max")
    cloud = 80 if cloud is None else int(cloud)
    if not 0 <= cloud <= 100:
        raise ValueError("La nubosidad máxima debe estar entre 0 y 100.")
    if start == end:
        years = [start]
    else:
        step = max(1, math.ceil((end - start) / 4))
        years = list(range(start, end + 1, step))
        if years[-1] != end:
            years.append(end)

    from main import obtener_imagen_por_año, calcular_todos_los_indices
    annual_images = []
    query_region = region.simplify(maxError=120)
    for sample_year in years:
        source = obtener_imagen_por_año(sample_year, query_region, sensor, cloud)
        index_image = calcular_todos_los_indices(source, index, sample_year, sensor)
        annual_images.append(index_image.rename("primary_index").toFloat())

    composite = ee.ImageCollection.fromImages(annual_images).median().rename("primary_index").clip(region)
    # Escala estadística coherente con la resolución nominal del sensor.
    native_scale = {
        "Landsat": 30, "Landsat 5": 30, "Landsat 7": 30, "Landsat 8": 30, "Landsat 9": 30,
        "Sentinel": 20, "Sentinel 1": 10, "Sentinel 2": 20, "Sentinel 3": 300
    }.get(sensor, 30)
    stats_scale = max(native_scale, min(max(int(scale or native_scale), 90), 1000))
    stats_region = region.simplify(maxError=120)
    stats = composite.reduceRegion(
        reducer=ee.Reducer.percentile([5, 95]).combine(
            reducer2=ee.Reducer.minMax(), sharedInputs=True
        ).combine(reducer2=ee.Reducer.count(), sharedInputs=True),
        geometry=stats_region, scale=stats_scale, maxPixels=1e13,
        bestEffort=True, tileScale=8
    ).getInfo() or {}

    low = stats.get("primary_index_p5")
    high = stats.get("primary_index_p95")
    min_value = stats.get("primary_index_min")
    max_value = stats.get("primary_index_max")
    valid_count = int(stats.get("primary_index_count") or 0)
    if valid_count <= 0 or min_value is None or max_value is None:
        raise ValueError(
            "No hay píxeles válidos del índice " + index + " en el área seleccionada. "
            "Comprueba cobertura del sensor, fechas y geometría."
        )
    min_value, max_value = float(min_value), float(max_value)
    if not all(math.isfinite(v) for v in (min_value, max_value)):
        raise ValueError("Las estadísticas del índice contienen valores no finitos; revisa sensor y periodo.")

    method = "P5–P95"
    # Si los percentiles se degeneran por tamaño/heterogeneidad/muestreo,
    # recurrir al rango observado real, nunca a valores inventados.
    if low is None or high is None or not math.isfinite(float(low)) or not math.isfinite(float(high)) or float(high) <= float(low):
        if max_value > min_value:
            low, high = min_value, max_value
            method = "mínimo–máximo observado (respaldo por percentiles degenerados)"
        else:
            # Una capa constante sí contiene datos, pero no tiene contraste espacial.
            # Se representa neutralmente y se advierte; no se fabrica variabilidad.
            neutral = ee.Image.constant(0.5).rename("criterio_primario").clip(region)
            if direction == "bajo":
                neutral = ee.Image.constant(1).subtract(neutral)
            metadata = {
                "sensor": sensor, "indice": index, "anio_inicio": start, "anio_final": end,
                "anios_muestreados": years, "orientacion": direction,
                "percentil_5": float(min_value), "percentil_95": float(max_value),
                "metodo": "Capa constante: normalización neutral 0.5; sin variabilidad espacial.",
                "pixeles_validos": valid_count, "escala_estadistica_m": stats_scale,
                "advertencia": "El índice tiene datos válidos, pero no presenta variación espacial dentro del AOI."
            }
            return _safe_layer(neutral, "criterio_primario"), metadata
    else:
        low, high = float(low), float(high)
        if not math.isfinite(low) or not math.isfinite(high) or high <= low:
            low, high = min_value, max_value
            method = "mínimo–máximo observado (respaldo)"
    normalized = composite.subtract(low).divide(high - low).clamp(0, 1)
    if direction == "bajo":
        normalized = ee.Image.constant(1).subtract(normalized)
    metadata = {
        "sensor": sensor, "indice": index, "anio_inicio": start, "anio_final": end,
        "anios_muestreados": years, "orientacion": direction,
        "percentil_5": low, "percentil_95": high,
        "metodo": method + "; composición anual mediana normalizada dentro del AOI.",
        "pixeles_validos": valid_count, "escala_estadistica_m": stats_scale,
        "advertencia": None if method == "P5–P95" else "Se utilizó un rango alternativo porque P5–P95 no ofreció contraste suficiente."
    }
    return _safe_layer(normalized, "criterio_primario"), metadata


def _criteria(region, year, objective, selected, analisis_base=None, scale=30):
    out = {}
    primary_metadata = None
    if "primary" in selected:
        primary_layer, primary_metadata = _primary_index_layer(region, analisis_base or {}, scale)
        out["primary"] = primary_layer
    # MapBiomas: códigos oficiales de la leyenda C4; 27 = no observado.
    if "clc" in selected:
        clc = ee.Image(MAPBIOMAS_C4).select("classification_" + str(year)).clip(region)
        natural = clc.remap([3,4,5,6,11,12,51,82,66,70,23,92,52,61,68,33,34],
                            [1,1,1,1,1,1,1,1,1,1,0.65,0.65,0.65,0.65,0.6,0.7,0.7], 0)
        agro = clc.remap([9,15,21,35,40], [0.55,0.45,0.4,0.35,0.35], 0)
        anthropic = clc.remap([24,30,25,31], [0.05,0.02,0.1,0.15], 0)
        base = natural.max(agro).max(anthropic).updateMask(clc.neq(0).And(clc.neq(27)))
        if objective == "restauracion":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25],
                             [0.45,0.5,0.45,0.55,0.8,0.9,0.85,0.85,0.9,0.9,0.7,0.8,0.8,0.8,0.8,0.05,0.05,0.15], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "expansion_urbana":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25,33,34],
                             [0.05,0.08,0.02,0.04,0.08,0.25,0.08,0.08,0.3,0.35,0.45,0.55,0.65,0.45,0.6,1,0.25,0.7,0.02,0.02], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "riesgo_deforestacion":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25],
                             [1,0.9,0.8,0.9,0.75,0.7,0.75,0.75,0.8,0.6,0.65,0.55,0.65,0.8,0.6,0.3,0.9,0.6], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "conectividad_ecologica":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25],
                             [1,0.95,0.9,0.95,0.9,0.85,0.9,0.9,0.95,0.85,0.45,0.4,0.35,0.4,0.35,0.05,0.05,0.1], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "aptitud_agroforestal":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25],
                             [0.55,0.6,0.5,0.55,0.65,0.7,0.65,0.65,0.65,0.6,0.8,0.9,0.85,0.8,0.85,0.05,0.05,0.1], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "priorizacion_hidrica":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25,33,34],
                             [0.75,0.8,0.75,0.8,1,1,0.9,0.9,0.9,0.9,0.35,0.3,0.25,0.3,0.25,0.05,0.05,0.1,1,1], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "degradacion_vegetal":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25],
                             [0.15,0.15,0.2,0.15,0.1,0.1,0.15,0.15,0.1,0.2,0.7,0.8,0.8,0.7,0.8,0.95,0.95,0.9], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        elif objective == "presion_antropica":
            base = clc.remap([3,4,5,6,11,12,51,82,66,70,9,15,21,35,40,24,30,25],
                             [0.05,0.05,0.1,0.05,0.1,0.1,0.05,0.05,0.05,0.1,0.55,0.65,0.6,0.7,0.65,1,0.85,0.95], 0).updateMask(clc.neq(0).And(clc.neq(27)))
        out["clc"] = _safe_layer(base, "aptitud_clc")
    if "protected" in selected:
        pa = _sernanp_anp_collection(region).filterBounds(region)
        pa_img = ee.Image.constant(0).byte().paint(pa, 1).clip(region)
        value = pa_img if objective in ("conservacion", "riesgo_deforestacion", "conectividad_ecologica", "priorizacion_hidrica") else ee.Image.constant(1).subtract(pa_img)
        out["protected"] = _safe_layer(value, "areas_protegidas")
    if "urban" in selected:
        urban = (ee.ImageCollection("JRC/GHSL/P2023A/GHS_SMOD_V2-0")
                 .filterDate("2020-01-01", "2021-01-01").select("smod_code").mosaic())
        built = urban.gte(21).unmask(0)
        if objective == "expansion_urbana":
            # Favorece zonas próximas al tejido urbano, pero no los píxeles ya urbanizados.
            distance_m = built.fastDistanceTransform(100).sqrt().multiply(1000)
            value = distance_m.divide(10000).multiply(-1).exp().multiply(ee.Image.constant(1).subtract(built))
        elif objective in ("riesgo_deforestacion", "presion_antropica", "degradacion_vegetal"):
            distance_m = built.fastDistanceTransform(100).sqrt().multiply(1000)
            value = built.multiply(0.8).add(distance_m.divide(20000).multiply(-1).exp().multiply(0.2))
        else:
            value = ee.Image.constant(1).subtract(built)
        out["urban"] = _safe_layer(value.clip(region), "presion_urbana")
    if "water" in selected:
        water = ee.Image("JRC/GSW1_4/GlobalSurfaceWater").select("occurrence").gte(50).unmask(0).clip(region)
        if objective in ("expansion_urbana", "aptitud_agroforestal", "presion_antropica", "degradacion_vegetal"):
            value = ee.Image.constant(1).subtract(water)
        elif objective in ("restauracion", "priorizacion_hidrica", "conectividad_ecologica"):
            value = water.multiply(0.8).add(0.2)
        else:
            value = water.multiply(0.65).add(0.35)
        out["water"] = _safe_layer(value, "agua_superficial")
    if "deforestation" in selected:
        # Deriva pérdida de vegetación natural desde la trayectoria anual CLC
        # de MapBiomas Perú C4; no se presenta como una capa independiente.
        baseline_year = 1990 if year > 1990 else 1985
        mb = ee.Image(MAPBIOMAS_C4)
        natural_ids = [3, 4, 5, 6, 11, 12, 51, 82, 66, 70]
        if year > baseline_year:
            base = mb.select("classification_" + str(baseline_year)).clip(region)
            current = mb.select("classification_" + str(year)).clip(region)
            valid = base.neq(27).And(base.neq(0)).And(current.neq(27)).And(current.neq(0))
            natural_start = base.remap(natural_ids, [1] * len(natural_ids), 0).eq(1)
            natural_end = current.remap(natural_ids, [1] * len(natural_ids), 0).eq(1)
            loss = natural_start.And(natural_end.Not()).updateMask(valid)
        else:
            current = mb.select("classification_" + str(year)).clip(region)
            valid = current.neq(27).And(current.neq(0))
            natural_end = current.remap(natural_ids, [1] * len(natural_ids), 0).eq(1)
            loss = ee.Image.constant(0).updateMask(valid)
        if objective in ("riesgo_deforestacion", "degradacion_vegetal", "presion_antropica"):
            value = loss.toFloat().multiply(0.8).add(natural_end.Not().toFloat().multiply(0.2))
        elif objective == "restauracion":
            value = loss.toFloat().multiply(0.9).add(ee.Image.constant(1).subtract(natural_end).toFloat().multiply(0.1))
        else:
            value = loss.Not().toFloat().multiply(0.8).add(natural_end.toFloat().multiply(0.2))
        out["deforestation"] = _safe_layer(value.updateMask(valid), "perdida_vegetacion_mapbiomas")
    if "slope" in selected:
        slope = ee.Terrain.slope(ee.Image("USGS/SRTMGL1_003").select("elevation")).clip(region)
        scaled = slope.divide(45).clamp(0, 1)
        if objective == "expansion_urbana":
            scaled = ee.Image.constant(1).subtract(scaled)
        elif objective == "restauracion":
            scaled = ee.Image.constant(1).subtract(scaled.subtract(0.35).abs().divide(0.65)).clamp(0, 1)
        out["slope"] = _safe_layer(scaled, "pendiente")
    return out, primary_metadata

def _geojson_to_ee_geometry(geojson):
    """Convierte Geometry, Feature o FeatureCollection GeoJSON a una geometría EE."""
    if not isinstance(geojson, dict):
        raise ValueError("La geometría AMC debe ser un objeto GeoJSON.")
    kind = geojson.get("type")
    if kind == "Feature":
        geometry = geojson.get("geometry")
        if not isinstance(geometry, dict):
            raise ValueError("La Feature GeoJSON no contiene geometría.")
        return _geojson_to_ee_geometry(geometry)
    if kind == "FeatureCollection":
        raw_features = geojson.get("features") or []
        if not raw_features:
            raise ValueError("La FeatureCollection del área de estudio está vacía.")
        ee_features = []
        for position, feature in enumerate(raw_features):
            geometry = (feature or {}).get("geometry")
            if not geometry:
                continue
            properties = dict((feature or {}).get("properties") or {})
            # No propagar metadatos reservados ni índices numéricos del GeoJSON.
            properties = {key: value for key, value in properties.items()
                          if str(key).strip().lower() != "system:index"
                          and not str(key).strip().lower().startswith("system:")}
            ee_feature = ee.Feature(ee.Geometry(geometry), properties)
            # GeoJSON puede traer IDs numéricos; Earth Engine exige system:index string.
            ee_features.append(ee_feature.set("system:index", str(position)))
        if not ee_features:
            raise ValueError("La FeatureCollection no contiene geometrías válidas.")
        return ee.FeatureCollection(ee_features).geometry()
    if kind not in ("Polygon", "MultiPolygon", "GeometryCollection", "MultiLineString", "LineString", "Point", "MultiPoint"):
        raise ValueError("Tipo GeoJSON no compatible con AMC: " + str(kind))
    return ee.Geometry(geojson)


AMC_OBJECTIVE_ALIASES = {
    "conservacion": "conservacion", "conservacion de ecosistemas": "conservacion",
    "restauracion": "restauracion", "restauracion ecologica": "restauracion",
    "expansion_urbana": "expansion_urbana", "aptitud_urbana": "expansion_urbana", "aptitud urbana": "expansion_urbana",
    "aptitud para expansion urbana": "expansion_urbana", "aptitud para expansion urbana exploratoria": "expansion_urbana",
    "riesgo_deforestacion": "riesgo_deforestacion", "riesgo presion de deforestacion": "riesgo_deforestacion",
    "riesgo de deforestacion": "riesgo_deforestacion", "presion de deforestacion": "riesgo_deforestacion",
    "conectividad_ecologica": "conectividad_ecologica", "conectividad ecologica": "conectividad_ecologica",
    "aptitud_agroforestal": "aptitud_agroforestal", "aptitud agroforestal": "aptitud_agroforestal",
    "aptitud agroforestal exploratoria": "aptitud_agroforestal",
    "priorizacion_hidrica": "priorizacion_hidrica", "priorizacion para conservacion hidrica": "priorizacion_hidrica",
    "conservacion hidrica": "priorizacion_hidrica",
    "degradacion_vegetal": "degradacion_vegetal", "degradacion de cobertura vegetal": "degradacion_vegetal",
    "degradacion vegetal": "degradacion_vegetal",
    "presion_antropica": "presion_antropica", "presion antropica": "presion_antropica",
    "presion antropica territorial": "presion_antropica"
}

def _normalise_objective(value):
    """Normaliza claves, etiquetas con tildes y variantes de puntuación del selector."""
    import unicodedata
    raw = str(value or "").strip().lower()
    normalized = unicodedata.normalize("NFKD", raw)
    normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    # Trata guiones bajos, barras, guiones y puntuación como separadores equivalentes.
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    normalized = " ".join(normalized.split())
    aliases = {
        "conservacion": "conservacion",
        "conservacion de ecosistemas": "conservacion",
        "restauracion": "restauracion",
        "restauracion ecologica": "restauracion",
        "expansion urbana": "expansion_urbana",
        "aptitud urbana": "expansion_urbana",
        "aptitud para expansion urbana": "expansion_urbana",
        "aptitud para expansion urbana exploratoria": "expansion_urbana",
        "riesgo deforestacion": "riesgo_deforestacion",
        "riesgo de deforestacion": "riesgo_deforestacion",
        "riesgo presion de deforestacion": "riesgo_deforestacion",
        "presion de deforestacion": "riesgo_deforestacion",
        "conectividad ecologica": "conectividad_ecologica",
        "aptitud agroforestal": "aptitud_agroforestal",
        "aptitud agroforestal exploratoria": "aptitud_agroforestal",
        "priorizacion hidrica": "priorizacion_hidrica",
        "priorizacion para conservacion hidrica": "priorizacion_hidrica",
        "conservacion hidrica": "priorizacion_hidrica",
        "degradacion vegetal": "degradacion_vegetal",
        "degradacion de cobertura vegetal": "degradacion_vegetal",
        "presion antropica": "presion_antropica",
        "presion antropica territorial": "presion_antropica"
    }
    canonical = aliases.get(normalized)
    if not canonical:
        raise ValueError("Objetivo AMC no reconocido: " + (raw or "(vacío)") +
                         ". Selecciona uno de los nueve objetivos disponibles.")
    return canonical


def _build_result(req):
    req.objetivo = _normalise_objective(req.objetivo)
    if req.objetivo not in ("conservacion", "restauracion", "expansion_urbana", "riesgo_deforestacion", "conectividad_ecologica", "aptitud_agroforestal", "priorizacion_hidrica", "degradacion_vegetal", "presion_antropica"):
        raise ValueError("Objetivo AMC no reconocido.")
    if req.escala not in (30, 100, 250, 500, 1000):
        raise ValueError("La escala AMC debe ser 30, 100, 250, 500 o 1000 metros.")
    region = _geojson_to_ee_geometry(req.geometria)
    selected = list(req.capas)
    weights = _normalise_weights(req.pesos, selected)
    # Ajuste automático de escala para AOI extensos (provincias/departamentos).
    # Evita agotar maxPixels/tiempo sin fingir una resolución mayor a la real.
    area_m2 = float(region.area(maxError=1000).getInfo() or 0)
    if not math.isfinite(area_m2) or area_m2 <= 0:
        raise ValueError("La geometría seleccionada no tiene superficie válida. Revisa el límite territorial.")
    requested_scale = int(req.escala)
    target_pixels = 300000
    estimated_scale = math.sqrt(area_m2 / target_pixels)
    candidates = (30, 100, 250, 500, 1000)
    scale = requested_scale
    if estimated_scale > requested_scale:
        scale = next((candidate for candidate in candidates if candidate >= estimated_scale), 1000)
        scale = max(requested_scale, scale)
    layers, primary_metadata = _criteria(region, req.anio, req.objetivo, selected, req.analisis_base, scale)
    if set(layers) != set(selected):
        missing = sorted(set(selected) - set(layers))
        raise RuntimeError("No se pudieron construir todos los criterios: " + ", ".join(missing))
    # Una suma ponderada normalizada; el enmascaramiento de datos se conserva.
    weighted = None
    for key, image in layers.items():
        part = image.multiply(weights[key])
        weighted = part if weighted is None else weighted.add(part)
    score = weighted.rename("indice_multicriterio").clamp(0, 1).clip(region)
    classes = score.multiply(5).ceil().clamp(1, 5).rename("clase_aptitud").toByte()
    stack = score.addBands(classes)
    for key, image in layers.items():
        stack = stack.addBands(image.rename("criterio_" + key))
    vis = score.getMapId({"min": 0, "max": 1, "palette": ["#8b1e3f", "#d97736", "#f3d36b", "#8bcf8a", "#087f5b"]})["tile_fetcher"].url_format
    class_vis = classes.getMapId({"min": 1, "max": 5, "palette": ["#8b1e3f", "#d97736", "#f3d36b", "#8bcf8a", "#087f5b"]})["tile_fetcher"].url_format
    tiles = {}
    for key, image in layers.items():
        tiles[key] = image.getMapId({"min": 0, "max": 1, "palette": ["#b91c1c", "#facc15", "#15803d"]})["tile_fetcher"].url_format
    # Consolidar estadísticas y cobertura en una sola consulta EE reduceRegion.
    # Antes se ejecutaban varias consultas independientes sobre el mismo AOI,
    # aumentando latencia y probabilidad de timeout en áreas extensas.
    criterion_stack = ee.Image.cat([image.rename(key) for key, image in layers.items()])
    valid_area = ee.Image.pixelArea().divide(1e6).rename("valid_area_km2").updateMask(score.mask())
    aoi_mask = ee.Image.constant(1).rename("aoi_pixel").clip(region)
    quality_stack = ee.Image.cat([score, criterion_stack, valid_area, aoi_mask])
    quality_reducer = (ee.Reducer.mean()
        .combine(ee.Reducer.stdDev(), "", True)
        .combine(ee.Reducer.minMax(), "", True)
        .combine(ee.Reducer.count(), "", True)
        .combine(ee.Reducer.sum(), "", True))
    quality_result = quality_stack.reduceRegion(
        reducer=quality_reducer, geometry=region, scale=scale,
        maxPixels=1e13, bestEffort=True, tileScale=8
    ).getInfo() or {}
    stats = quality_result
    valid_km2 = float(quality_result.get("valid_area_km2_sum") or 0)
    criterion_result = quality_result
    criterion_coverage = {}
    criterion_diagnostics = {}
    for key in layers:
        count = int(criterion_result.get(key + "_count") or 0)
        mean_value = criterion_result.get(key + "_mean")
        criterion_coverage[key] = count
        criterion_diagnostics[key] = {
            "media": float(mean_value) if mean_value is not None else None,
            "desviacion": float(criterion_result[key + "_stdDev"]) if criterion_result.get(key + "_stdDev") is not None else None,
            "minimo": float(criterion_result[key + "_min"]) if criterion_result.get(key + "_min") is not None else None,
            "maximo": float(criterion_result[key + "_max"]) if criterion_result.get(key + "_max") is not None else None,
            "pixeles_validos": count,
            "peso_normalizado": weights[key],
            "contribucion_media_ponderada": float(mean_value) * weights[key] if mean_value is not None else None
        }
    score_count = int(quality_result.get("indice_multicriterio_count") or 0)
    aoi_pixel_count = int(quality_result.get("aoi_pixel_count") or 0)
    grouped = ee.Image.pixelArea().divide(1e6).rename("area_km2").addBands(classes.rename("class_id")).reduceRegion(
        reducer=ee.Reducer.sum().group(groupField=1, groupName="class_id"),
        geometry=region, scale=scale, maxPixels=1e13, bestEffort=True).getInfo() or {}
    class_areas = grouped.get("groups", [])
    return {"region": region, "score": score, "stack": stack, "tiles": tiles, "map_url": vis,
            "class_url": class_vis, "stats": stats, "valid_km2": valid_km2, "weights": weights,
            "class_areas": class_areas, "layers": layers,
            "criterion_coverage": criterion_coverage, "criterion_diagnostics": criterion_diagnostics, "score_count": score_count, "aoi_pixel_count": aoi_pixel_count,
            "primary_metadata": primary_metadata, "effective_scale": scale, "requested_scale": requested_scale, "area_km2_total": area_m2 / 1e6}

@router.post("/amc/analizar")
def analizar_amc(req: AMCRequest):
    try:
        result = _build_result(req)
        stats = result["stats"]
        return {"status": "success", "objetivo": req.objetivo, "anio": req.anio,
                "escala_solicitada_m": result["requested_scale"],
                "escala_efectiva_m": result["effective_scale"],
                "area_total_aoi_km2": result["area_km2_total"],
                "indice_tile_url": result["map_url"], "clases_tile_url": result["class_url"],
                "criterios_tile_urls": result["tiles"], "pesos_normalizados": result["weights"],
                "estadisticas": {"media": stats.get("indice_multicriterio_mean"),
                    "desviacion": stats.get("indice_multicriterio_stdDev"),
                    "minimo": stats.get("indice_multicriterio_min"),
                    "maximo": stats.get("indice_multicriterio_max"),
                    "area_valida_km2": result["valid_km2"]},
                "fuentes": {k: SOURCES[k] for k in result["layers"]},
                "contexto_analisis_primario": req.analisis_base,
                "criterio_primario": result.get("primary_metadata"),
                "areas_por_clase": result["class_areas"],
                "calidad_datos": {
                    "pixeles_totales_aoi": result["aoi_pixel_count"],
                    "pixeles_validos_indice": result["score_count"],
                    "cobertura_valida_indice_pct": round(result["score_count"] / result["aoi_pixel_count"] * 100, 2) if result["aoi_pixel_count"] else None,
                    "pixeles_validos_por_criterio": result["criterion_coverage"],
                    "cobertura_por_criterio_pct": {key: round(count / result["aoi_pixel_count"] * 100, 2) if result["aoi_pixel_count"] else None for key, count in result["criterion_coverage"].items()},
                    "diagnostico_criterios": result["criterion_diagnostics"],
                    "criterios_seleccionados": list(result["layers"].keys()),
                    "regla_nodata": "El índice compuesto conserva únicamente píxeles con datos válidos en todos los criterios activos; no se imputan ausencias como cero."
                },
                "metodo": "Combinación lineal ponderada (WLC); los pesos se normalizan a suma 1.",
                "nota": "Índice exploratorio de aptitud/prioridad, no equivale a una zonificación oficial ni sustituye evaluaciones de campo. El criterio primario se calcula con el índice, sensor y periodo heredados del geovisor, muestreando hasta cinco años y normalizando P5–P95 dentro del AOI; revisa la orientación alto/bajo antes de interpretar. Las áreas protegidas se consultan desde el servicio oficial ArcGIS del SERNANP. La resolución efectiva varía por criterio."}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

@router.post("/amc/descargar-geotiff")
def descargar_amc_geotiff(req: AMCRequest):
    try:
        result = _build_result(req)
        region = result["region"]
        url = result["stack"].getDownloadURL({"name": "GEOVISOR_PERU_AMC_" + req.objetivo,
            "scale": result["effective_scale"], "region": region, "format": "GEO_TIFF", "filePerBand": False})
        response = requests.get(url, timeout=180)
        response.raise_for_status()
        if response.content[:2] not in (b"II", b"MM"):
            raise RuntimeError("Earth Engine no devolvió un GeoTIFF válido; reduce el área de estudio.")
        return StreamingResponse(io.BytesIO(response.content), media_type="image/tiff",
            headers={"Content-Disposition": "attachment; filename=GEOVISOR_PERU_AMC_" + req.objetivo + ".tif"})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

@router.post("/amc/descargar-pdf")
def descargar_amc_pdf(req: AMCRequest):
    """Informe técnico reproducible del AMC con mapas, pesos, cobertura y limitaciones."""
    if not PDF_AVAILABLE:
        raise HTTPException(status_code=500, detail="El servicio PDF no está disponible en el backend.")
    try:
        result = _build_result(req)
        stats = result["stats"]
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=38, leftMargin=38, topMargin=48, bottomMargin=44)
        styles = getSampleStyleSheet()
        safe = lambda value: html.escape(str(value if value is not None else "—"))
        title = ParagraphStyle("AMCTitlePremium", parent=styles["Title"], fontSize=20, leading=24, alignment=1, textColor=colors.HexColor("#123B35"), spaceAfter=9)
        body = ParagraphStyle("AMCBodyPremium", parent=styles["BodyText"], fontSize=8.2, leading=11.5, textColor=colors.HexColor("#334155"))
        small = ParagraphStyle("AMCSmallPremium", parent=body, fontSize=7.2, leading=9)
        heading = ParagraphStyle("AMCHeadingPremium", parent=styles["Heading2"], fontSize=12, leading=15, textColor=colors.HexColor("#176B5B"), spaceBefore=12, spaceAfter=6)
        page_chrome = make_page_chrome("INFORME TÉCNICO · ANÁLISIS MULTICRITERIO ESPACIAL", "Laboratorio de análisis multicriterio")
        base = req.analisis_base or {}
        primary_meta = result.get("primary_metadata")
        objective_labels = {
            "conservacion":"Conservación de ecosistemas", "restauracion":"Restauración ecológica",
            "expansion_urbana":"Aptitud urbana exploratoria", "riesgo_deforestacion":"Presión/riesgo histórico de deforestación",
            "conectividad_ecologica":"Continuidad ecológica (proxy)", "aptitud_agroforestal":"Aptitud agroforestal exploratoria",
            "priorizacion_hidrica":"Priorización para conservación hídrica", "degradacion_vegetal":"Degradación de cobertura vegetal",
            "presion_antropica":"Presión antrópica territorial"
        }
        story = [
            Paragraph("GEOVISOR PERÚ", title),
            Paragraph("INFORME TÉCNICO · ANÁLISIS MULTICRITERIO ESPACIAL", heading),
            Paragraph("<b>Objetivo:</b> " + safe(objective_labels.get(req.objetivo, req.objetivo)) +
                      " &nbsp;&nbsp; <b>Año MapBiomas:</b> " + str(req.anio) +
                      " &nbsp;&nbsp; <b>Escala de cálculo:</b> " + str(req.escala) + " m", body),
            Paragraph("<b>Contexto primario:</b> " + safe(base.get("sensor", "No heredado")) + " · " +
                      safe(base.get("indice", "No aplica")) + " · " + safe(base.get("anio_inicio", "—")) + "–" +
                      safe(base.get("anio_final", "—")) + " · nubosidad máxima: " +
                      (safe(base.get("nubosidad_max")) + "%" if base.get("nubosidad_max") is not None else "No aplica/no informado"), body),
            Spacer(1, 8),
            Paragraph("RESUMEN EJECUTIVO", heading),
            Paragraph("El modelo integra " + str(len(result["layers"])) + " criterios mediante combinación lineal ponderada (WLC). " +
                      "La puntuación expresa prioridad relativa dentro del área evaluada y depende de los criterios, ponderaciones, " +
                      "fuentes y máscaras seleccionadas. No es una probabilidad ni una categoría normativa.", body),
            Paragraph("1. Resultados globales", heading)
        ]
        stat_rows = [["Indicador", "Resultado"],
                     ["Media del índice (0–1)", safe(stats.get("indice_multicriterio_mean"))],
                     ["Desviación estándar", safe(stats.get("indice_multicriterio_stdDev"))],
                     ["Mínimo / máximo", safe(stats.get("indice_multicriterio_min")) + " / " + safe(stats.get("indice_multicriterio_max"))],
                     ["Superficie válida (km²)", f'{result["valid_km2"]:,.4f}'],
                     ["Píxeles válidos del compuesto", str(result["score_count"])],
                     ["Cobertura válida del AOI (%)", f'{(result["score_count"] / result["aoi_pixel_count"] * 100):.2f}' if result["aoi_pixel_count"] else "N/D"]]
        stat_table = Table(stat_rows, colWidths=[250, 210], repeatRows=1)
        stat_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),
            ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("PADDING",(0,0),(-1,-1),5)]))
        story.append(stat_table)
        if primary_meta:
            story.extend([Spacer(1, 5), Paragraph("<b>Variable primaria:</b> " + safe(primary_meta.get("sensor")) +
                " · " + safe(primary_meta.get("indice")) + " · años muestreados: " +
                safe(", ".join(map(str, primary_meta.get("anios_muestreados", [])))) +
                " · orientación: " + safe(primary_meta.get("orientacion")) +
                " · rango P5–P95: " + safe(round(primary_meta.get("percentil_5", 0), 5)) +
                "–" + safe(round(primary_meta.get("percentil_95", 0), 5)), small)])
        story.append(Paragraph("2. Ponderaciones y contribución relativa", heading))
        weight_rows = [["Criterio", "Peso (%)"]]
        for key, weight in result["weights"].items():
            weight_rows.append([safe(key), f"{weight * 100:.2f}"])
        wt = Table(weight_rows, colWidths=[250, 210], repeatRows=1)
        wt.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
        story.append(wt)
        weight_chart = Drawing(460, max(60, 22 * len(result["weights"]) + 12))
        for i, (key, weight) in enumerate(result["weights"].items()):
            y = weight_chart.height - 18 - i * 22
            weight_chart.add(String(0, y + 3, str(key)[:24], fontSize=7, fillColor=colors.HexColor("#334155")))
            weight_chart.add(Rect(145, y, 260 * weight, 10, fillColor=colors.HexColor("#0f766e"), strokeColor=None))
            weight_chart.add(String(412, y + 2, f"{weight*100:.1f}%", fontSize=7, fillColor=colors.HexColor("#334155")))
        story.append(weight_chart)
        story.append(Paragraph("3. Calidad y cobertura de datos", heading))
        coverage_rows = [["Criterio", "Píxeles válidos", "Cobertura relativa*"]]
        for key, count in result["criterion_coverage"].items():
            pct = (count / result["aoi_pixel_count"] * 100) if result["aoi_pixel_count"] else None
            coverage_rows.append([safe(key), f"{count:,}", (f"{pct:.1f}%" if pct is not None else "N/D")])
        coverage_table = Table(coverage_rows, colWidths=[160, 140, 160], repeatRows=1)
        coverage_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#176B5B")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),
            ("PADDING",(0,0),(-1,-1),4)]))
        story.append(coverage_table)
        story.append(Paragraph("*La cobertura es el porcentaje de píxeles válidos del criterio respecto al total de píxeles muestreados del AOI a la escala de cálculo. No representa precisión temática ni resolución nativa.", small))
        story.append(Paragraph("Diagnóstico estadístico por criterio", body))
        diagnostic_rows = [["Criterio", "Media", "Desv. est.", "Peso (%)", "Contribución"]]
        for key, item in result["criterion_diagnostics"].items():
            diagnostic_rows.append([safe(key), safe(round(item["media"],4) if item["media"] is not None else "N/D"),
                safe(round(item["desviacion"],4) if item["desviacion"] is not None else "N/D"),
                f'{item["peso_normalizado"]*100:.1f}',
                safe(round(item["contribucion_media_ponderada"],4) if item["contribucion_media_ponderada"] is not None else "N/D")])
        diagnostic_table = Table(diagnostic_rows, colWidths=[125,75,85,75,100], repeatRows=1)
        diagnostic_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("GRID",(0,0),(-1,-1),0.3,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),3)]))
        story.append(diagnostic_table)
        story.append(Paragraph("La contribución media ponderada es el producto entre la media espacial del criterio y su peso normalizado. Es un resumen descriptivo; no equivale a importancia causal ni a una medida de sensibilidad del modelo.", small))
        story.append(Paragraph("4. Distribución espacial por clases", heading))
        class_names = {1:"Muy baja",2:"Baja",3:"Media",4:"Alta",5:"Muy alta"}
        total_class_area = sum(float(item.get("sum", 0) or 0) for item in result["class_areas"])
        class_rows = [["Clase de prioridad", "Área (km²)", "Área válida (%)"]]
        for item in sorted(result["class_areas"], key=lambda x: int(x.get("class_id", 0))):
            cid = int(item.get("class_id", 0))
            area = float(item.get("sum", 0) or 0)
            class_rows.append([f"{cid} · {class_names.get(cid, 'Sin clase')}", f"{area:,.4f}",
                               f"{area/total_class_area*100:.2f}%" if total_class_area else "N/D"])
        ct = Table(class_rows, colWidths=[190, 130, 140], repeatRows=1)
        ct.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
        story.append(ct)
        class_chart = Drawing(460, 90)
        colors_by_class = ["#8b1e3f","#d97736","#f3d36b","#8bcf8a","#087f5b"]
        for cid in range(1,6):
            item = next((x for x in result["class_areas"] if int(x.get("class_id",0)) == cid), {})
            area = float(item.get("sum",0) or 0)
            pct = area / total_class_area if total_class_area else 0
            y = 65 - (cid-1)*13
            class_chart.add(String(0,y+2,class_names[cid],fontSize=7,fillColor=colors.HexColor("#334155")))
            class_chart.add(Rect(95,y,300*pct,8,fillColor=colors.HexColor(colors_by_class[cid-1]),strokeColor=None))
            class_chart.add(String(405,y+1,f"{pct*100:.1f}%",fontSize=7,fillColor=colors.HexColor("#334155")))
        story.append(class_chart)
        story.append(Paragraph("5. Mapas del análisis multicriterio", heading))
        # Las láminas usan el mismo membrete cartográfico del resto de informes.
        from main import PremiumMapPlate
        bounds_coords = result["region"].bounds().coordinates().getInfo()[0]
        min_lon = min(point[0] for point in bounds_coords)
        max_lon = max(point[0] for point in bounds_coords)
        min_lat = min(point[1] for point in bounds_coords)
        max_lat = max(point[1] for point in bounds_coords)
        mid_lat = (min_lat + max_lat) / 2
        width_km = max(0.01, (max_lon - min_lon) * 111.32 * math.cos(math.radians(mid_lat)))
        scale_km = max(0.01, width_km * 0.20)
        base_sensor = str(base.get("sensor") or "Fuentes multicriterio")
        resolution_label = f"{req.escala} m de cálculo · fuentes de resolución mixta"

        def append_amc_map(image, title_text, subtitle_text, palette, minimum=0, maximum=1, dimensions=1400):
            try:
                thumb_url = image.getThumbURL({
                    "region": result["region"], "dimensions": dimensions, "format": "png",
                    "min": minimum, "max": maximum, "palette": palette
                })
                image_response = requests.get(thumb_url, timeout=(10, 60))
                image_response.raise_for_status()
                if not image_response.content.startswith(b"\\x89PNG\\r\\n\\x1a\\n"):
                    raise RuntimeError("Earth Engine no devolvió una imagen PNG válida.")
                story.append(PremiumMapPlate(
                    image_response.content, title_text, req.anio, base_sensor,
                    resolution_label, scale_km,
                    "Fuente: " + " · ".join(SOURCES.get(key, key) for key in result["layers"]),
                    subtitle=subtitle_text, palette=palette,
                    value_range=f"{minimum} a {maximum}"
                ))
            except Exception as map_error:
                story.append(Paragraph(
                    "<b>" + safe(title_text) + "</b> · Mapa no disponible; se conservan las estadísticas del informe. Detalle: " + safe(map_error),
                    small
                ))

        story.append(Paragraph("Mapa principal del índice multicriterio", body))
        append_amc_map(
            result["score"], "MAPA PRINCIPAL · PRIORIDAD MULTICRITERIO",
            "Combinación lineal ponderada (WLC) · puntuación relativa 0–1",
            PALETTE, 0, 1
        )
        class_image = result["score"].multiply(5).ceil().clamp(1, 5).rename("clase")
        story.append(Paragraph("Mapa de clases de prioridad (cinco intervalos)", body))
        append_amc_map(
            class_image, "CLASIFICACIÓN DE PRIORIDAD · CINCO NIVELES",
            "Intervalos iguales de puntuación · no son cuantiles ni categorías normativas",
            PALETTE, 1, 5
        )
        story.append(Paragraph("Mapas individuales de criterios", body))
        for key, layer in result["layers"].items():
            append_amc_map(
                layer, "CRITERIO · " + str(key).upper(),
                SOURCES.get(key, "Fuente no especificada"),
                ["#b91c1c", "#facc15", "#15803d"], 0, 1, 1100
            )
        story.append(Paragraph("7. Método, fuentes y limitaciones", heading))
        story.append(Paragraph("Método: combinación lineal ponderada (WLC). Los pesos activos se normalizan a suma 1. La puntuación se clasifica en cinco intervalos iguales de 0 a 1; estas clases son rangos de puntuación, no cuantiles ni categorías oficiales. El compuesto conserva la máscara de los criterios activos: no se rellenan píxeles ausentes con cero.", body))
        for key in result["layers"]:
            story.append(Paragraph("<b>" + safe(key) + ":</b> " + safe(SOURCES.get(key, "Fuente no especificada")), small))
        story.append(Paragraph("Las fuentes tienen resoluciones, periodos y métodos diferentes. La escala de cálculo no incrementa la resolución nativa de los insumos. Los resultados son prioridades relativas exploratorias, no probabilidades, causalidad, zonificación oficial ni sustituto de trabajo de campo. Los proxies de conectividad, aptitud agroforestal, presión y conservación hídrica no representan modelos funcionales/hidrológicos completos. Deben validarse con datos independientes y criterio experto.", body))
        from datetime import datetime, timezone
        story.append(Paragraph("Fecha de generación UTC: " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), small))
        doc.build(story, onFirstPage=page_chrome, onLaterPages=page_chrome)
        return pdf_response(buffer, "GEOVISOR_PERU_AMC_" + req.objetivo + "_" + str(req.anio) + ".pdf")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
