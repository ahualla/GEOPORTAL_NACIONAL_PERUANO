"""Análisis multicriterio ponderado para el Laboratorio Premium de GEOVISOR PERÚ.

Las capas se procesan en Google Earth Engine. Los pesos se normalizan y los
píxeles sin observaciones permanecen enmascarados; no se imputan como cero.
"""
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Dict, Any, List
import ee
import io
import json
import math
import requests
try:
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as ReportImage
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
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
    """Consulta las cuatro capas oficiales publicadas por SERNANP para el AOI."""
    bounds = region.bounds().coordinates().getInfo()[0]
    xs = [point[0] for point in bounds]
    ys = [point[1] for point in bounds]
    envelope = {"xmin": min(xs), "ymin": min(ys), "xmax": max(xs), "ymax": max(ys),
                "spatialReference": {"wkid": 4326}}
    base = "https://geoservicios.sernanp.gob.pe/arcgis/rest/services/base_fisica/peru_sernanp_0102/MapServer"
    features = []
    for layer_id in (0, 1, 2, 3):
        params = {"where": "1=1", "geometry": json.dumps(envelope),
                  "geometryType": "esriGeometryEnvelope", "spatialRel": "esriSpatialRelIntersects",
                  "outFields": "*", "returnGeometry": "true", "outSR": "4326",
                  "resultRecordCount": 2000, "f": "geojson"}
        response = requests.get(base + "/" + str(layer_id) + "/query", params=params, timeout=90)
        response.raise_for_status()
        payload = response.json()
        if payload.get("error"):
            raise RuntimeError("SERNANP devolvió un error al consultar sus polígonos oficiales.")
        layer_features = payload.get("features") or []
        for feature_number, feature in enumerate(layer_features):
            geometry = feature.get("geometry")
            if not geometry:
                continue
            # Earth Engine exige que system:index sea texto. Algunos servicios
            # ArcGIS publican el id como número o lo omiten; reconstruimos cada
            # entidad y asignamos un identificador estable y único por capa.
            properties = dict(feature.get("properties") or {})
            properties.pop("system:index", None)
            stable_id = "sernanp_" + str(layer_id) + "_" + str(feature_number)
            ee_feature = ee.Feature(ee.Geometry(geometry), properties).set("system:index", stable_id)
            features.append(ee_feature)
        if payload.get("exceededTransferLimit"):
            raise RuntimeError("El AOI intersecta más de 2,000 polígonos ANP. Reduce el área o divide el análisis.")
    if not features:
        return ee.FeatureCollection([])
    return ee.FeatureCollection(features)


def _primary_index_layer(region, base, scale):
    """Construye el criterio primario con el mismo motor espectral/radar del geovisor."""
    if not isinstance(base, dict):
        raise ValueError("El criterio primario requiere el contexto del análisis principal.")
    sensor = str(base.get("sensor") or "").strip()
    index = str(base.get("indice") or "").strip().upper()
    try:
        start, end = int(base.get("anio_inicio")), int(base.get("anio_final"))
    except (TypeError, ValueError):
        raise ValueError("El periodo del análisis primario no es válido.")
    if sensor not in ("Landsat", "Landsat 5", "Landsat 7", "Landsat 8", "Landsat 9", "Sentinel", "Sentinel 1"):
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
    # Hasta cinco años equidistantes para representar el periodo sin lanzar decenas de consultas.
    if start == end:
        years = [start]
    else:
        step = max(1, math.ceil((end - start) / 4))
        years = list(range(start, end + 1, step))
        if years[-1] != end:
            years.append(end)
    # Importación en tiempo de ejecución: main.py ya terminó de registrar el router.
    from main import obtener_imagen_por_año, calcular_todos_los_indices
    annual_images = []
    for sample_year in years:
        source = obtener_imagen_por_año(sample_year, region, sensor, cloud)
        index_image = calcular_todos_los_indices(source, index, sample_year, sensor)
        annual_images.append(index_image.rename("primary_index").toFloat())
    composite = ee.ImageCollection.fromImages(annual_images).median().clip(region)
    pcts = composite.reduceRegion(
        reducer=ee.Reducer.percentile([5, 95]), geometry=region, scale=scale,
        maxPixels=1e9, bestEffort=True, tileScale=4
    ).getInfo() or {}
    low, high = pcts.get("primary_index_p5"), pcts.get("primary_index_p95")
    if low is None or high is None:
        raise ValueError("El índice primario no tiene píxeles válidos en el área seleccionada.")
    low, high = float(low), float(high)
    if not math.isfinite(low) or not math.isfinite(high) or high <= low:
        raise ValueError("El índice primario no presenta un rango válido para normalizar P5–P95.")
    normalized = composite.subtract(low).divide(high - low).clamp(0, 1)
    if direction == "bajo":
        normalized = ee.Image.constant(1).subtract(normalized)
    metadata = {
        "sensor": sensor, "indice": index, "anio_inicio": start, "anio_final": end,
        "anios_muestreados": years, "orientacion": direction,
        "percentil_5": low, "percentil_95": high,
        "metodo": "Mediana de composiciones anuales muestreadas; normalización P5–P95 dentro del AOI."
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

def _build_result(req):
    if req.objetivo not in ("conservacion", "restauracion", "expansion_urbana", "riesgo_deforestacion", "conectividad_ecologica", "aptitud_agroforestal", "priorizacion_hidrica", "degradacion_vegetal", "presion_antropica"):
        raise ValueError("Objetivo AMC no reconocido.")
    if not isinstance(req.geometria, dict) or req.geometria.get("type") not in ("Polygon", "MultiPolygon", "GeometryCollection"):
        raise ValueError("La geometría AMC debe ser Polygon o MultiPolygon GeoJSON consultado en el geovisor.")
    if req.escala not in (30, 100, 250, 500, 1000):
        raise ValueError("La escala AMC debe ser 30, 100, 250, 500 o 1000 metros.")
    region = ee.Geometry(req.geometria)
    selected = list(req.capas)
    weights = _normalise_weights(req.pesos, selected)
    layers, primary_metadata = _criteria(region, req.anio, req.objetivo, selected, req.analisis_base, req.escala)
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
    stats = score.reduceRegion(reducer=ee.Reducer.mean().combine(ee.Reducer.stdDev(), "", True).combine(ee.Reducer.minMax(), "", True),
                               geometry=region, scale=req.escala, maxPixels=1e9, bestEffort=True).getInfo() or {}
    area = ee.Image.pixelArea().divide(1e6).rename("km2").updateMask(score.mask()).reduceRegion(
        reducer=ee.Reducer.sum(), geometry=region, scale=req.escala, maxPixels=1e9, bestEffort=True).getInfo() or {}
    valid_km2 = float(area.get("km2") or 0)
    criterion_coverage = {}
    for key, image in layers.items():
        count_result = image.reduceRegion(
            reducer=ee.Reducer.count(), geometry=region, scale=req.escala,
            maxPixels=1e9, bestEffort=True, tileScale=4
        ).getInfo() or {}
        criterion_coverage[key] = int(count_result.get(image.bandNames().get(0).getInfo()) or 0)
    score_count_result = score.reduceRegion(
        reducer=ee.Reducer.count(), geometry=region, scale=req.escala,
        maxPixels=1e9, bestEffort=True, tileScale=4
    ).getInfo() or {}
    score_count = int(score_count_result.get("indice_multicriterio") or 0)
    grouped = ee.Image.pixelArea().divide(1e6).rename("area_km2").addBands(classes.rename("class_id")).reduceRegion(
        reducer=ee.Reducer.sum().group(groupField=1, groupName="class_id"),
        geometry=region, scale=req.escala, maxPixels=1e9, bestEffort=True).getInfo() or {}
    class_areas = grouped.get("groups", [])
    return {"region": region, "score": score, "stack": stack, "tiles": tiles, "map_url": vis,
            "class_url": class_vis, "stats": stats, "valid_km2": valid_km2, "weights": weights,
            "class_areas": class_areas, "layers": layers,
            "criterion_coverage": criterion_coverage, "score_count": score_count,
            "primary_metadata": primary_metadata}

@router.post("/amc/analizar")
def analizar_amc(req: AMCRequest):
    try:
        result = _build_result(req)
        stats = result["stats"]
        return {"status": "success", "objetivo": req.objetivo, "anio": req.anio,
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
                    "pixeles_validos_indice": result["score_count"],
                    "pixeles_validos_por_criterio": result["criterion_coverage"],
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
            "scale": req.escala, "region": region, "format": "GEO_TIFF", "filePerBand": False})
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
    if not PDF_AVAILABLE:
        raise HTTPException(status_code=500, detail="El servicio PDF no está disponible en el backend.")
    try:
        result = _build_result(req)
        stats = result["stats"]
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=38, leftMargin=38, topMargin=42, bottomMargin=42)
        styles = getSampleStyleSheet()
        title = ParagraphStyle("AMCTitle", parent=styles["Title"], fontSize=18, leading=22, textColor=colors.HexColor("#163b35"), spaceAfter=10)
        body = ParagraphStyle("AMCBody", parent=styles["BodyText"], fontSize=8.5, leading=12, textColor=colors.HexColor("#334155"))
        base = req.analisis_base or {}
        base_summary = ("<b>Análisis primario:</b> " + str(base.get("sensor", "N/D")) +
            " · " + str(base.get("indice", "N/D")) + " · " +
            str(base.get("anio_inicio", "N/D")) + "–" + str(base.get("anio_final", "N/D")) +
            " · Nubosidad: " + (str(base.get("nubosidad_max")) + "%" if base.get("nubosidad_max") is not None else "No aplica (radar o sin filtro)"))
        story = [Paragraph("GEOVISOR PERÚ · INFORME DE ANÁLISIS MULTICRITERIO", title),
                 Paragraph("<b>Objetivo:</b> " + req.objetivo.replace("_", " ") + " &nbsp;&nbsp; <b>Año CLC:</b> " + str(req.anio), body),
                 Paragraph(base_summary, body),
                 Paragraph("<b>Método:</b> Combinación lineal ponderada (WLC). Los pesos activos se normalizan para sumar 1.", body),
                 Spacer(1, 10), Paragraph("1. Estadísticas del índice compuesto", styles["Heading2"])] 
        primary_meta = result.get("primary_metadata")
        if primary_meta:
            story.append(Paragraph(
                "<b>Criterio primario:</b> " + str(primary_meta["sensor"]) + " · " + str(primary_meta["indice"]) +
                " · años muestreados: " + ", ".join(map(str, primary_meta["anios_muestreados"])) +
                " · orientación: " + str(primary_meta["orientacion"]) +
                " · P5: " + str(round(primary_meta["percentil_5"], 5)) +
                " · P95: " + str(round(primary_meta["percentil_95"], 5)), body))
        stat_rows = [["Indicador", "Valor"],
                     ["Media", str(stats.get("indice_multicriterio_mean", "N/D"))],
                     ["Desviación estándar", str(stats.get("indice_multicriterio_stdDev", "N/D"))],
                     ["Mínimo", str(stats.get("indice_multicriterio_min", "N/D"))],
                     ["Máximo", str(stats.get("indice_multicriterio_max", "N/D"))],
                     ["Área válida (km²)", str(round(result["valid_km2"], 4))]]
        stat_table = Table(stat_rows, colWidths=[230, 230], repeatRows=1)
        stat_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),
            ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),("PADDING",(0,0),(-1,-1),6)]))
        story.append(stat_table)
        story.extend([Spacer(1, 10), Paragraph("2. Cobertura válida por criterio", styles["Heading2"])])
        coverage_rows = [["Criterio", "Píxeles válidos"]]
        for key, count in result["criterion_coverage"].items():
            coverage_rows.append([key, str(count)])
        coverage_table = Table(coverage_rows, colWidths=[230, 230], repeatRows=1)
        coverage_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),
            ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),("PADDING",(0,0),(-1,-1),6)]))
        story.append(coverage_table)
        story.extend([Spacer(1, 10), Paragraph("3. Distribución de clases de prioridad", styles["Heading2"])])
        class_names = {1: "Muy baja", 2: "Baja", 3: "Media", 4: "Alta", 5: "Muy alta"}
        class_rows = [["Clase", "Superficie (km²)"]]
        for item in result["class_areas"]:
            class_id = int(item.get("class_id", 0))
            class_rows.append([str(class_id) + " · " + class_names.get(class_id, "Sin clase"), str(round(float(item.get("sum", 0)), 4))])
        class_table = Table(class_rows, colWidths=[230, 230], repeatRows=1)
        class_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),
            ("PADDING",(0,0),(-1,-1),6)]))
        story.append(class_table)
        story.extend([Spacer(1, 10), Paragraph("3. Pesos aplicados", styles["Heading2"])])
        weight_rows = [["Criterio", "Peso normalizado (%)"]]
        for key, weight in result["weights"].items():
            weight_rows.append([key, str(round(weight * 100, 2))])
        weight_table = Table(weight_rows, colWidths=[230, 230], repeatRows=1)
        weight_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),
            ("PADDING",(0,0),(-1,-1),6)]))
        story.append(weight_table)
        story.extend([Spacer(1, 10), Paragraph("4. Mapa del índice multicriterio", styles["Heading2"])])
        thumb = result["score"].getThumbURL({"region": result["region"], "dimensions": 1400,
            "format": "png", "min": 0, "max": 1, "palette": ["#8b1e3f", "#d97736", "#f3d36b", "#8bcf8a", "#087f5b"]})
        image_response = requests.get(thumb, timeout=90)
        image_response.raise_for_status()
        story.append(ReportImage(io.BytesIO(image_response.content), width=500, height=270, kind="proportional"))
        story.extend([Spacer(1, 10), Paragraph("5. Fuentes y limitaciones", styles["Heading2"])])
        for key in result["layers"]:
            story.append(Paragraph("<b>" + key + ":</b> " + SOURCES[key], body))
        story.append(Spacer(1, 6))
        story.append(Paragraph("El índice es un resultado exploratorio de apoyo a decisiones. No constituye zonificación oficial ni reemplaza verificación de campo, análisis de incertidumbre o validación por especialistas. Las capas tienen resoluciones, periodos y metodologías diferentes; la escala de cálculo no aumenta la resolución nativa de los insumos. Los píxeles sin datos permanecen enmascarados.", body))
        doc.build(story)
        buffer.seek(0)
        return StreamingResponse(buffer, media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=GEOVISOR_PERU_AMC_" + req.objetivo + "_" + str(req.anio) + ".pdf"})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
