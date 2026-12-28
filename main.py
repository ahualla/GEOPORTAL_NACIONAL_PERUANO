from fastapi import FastAPI, HTTPException, Request, Header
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
import hashlib
import hmac
import time
import math
import logging
from datetime import datetime, timezone
from pdf_engine import make_page_chrome, pdf_response

# --- VERIFICACIÓN Y CARGA DE REPORTLAB ---
try:
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether, Image as ReportImage, Flowable
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.lib.utils import ImageReader
    from reportlab.graphics.shapes import Drawing, Line, String, Rect
    REPORTLAB_DISPONIBLE = True
except ImportError:
    REPORTLAB_DISPONIBLE = False


class PremiumMapPlate(Flowable if REPORTLAB_DISPONIBLE else object):
    """Lámina cartográfica con marco, norte, escala y metadatos."""
    def __init__(self, image_bytes, title, year, sensor, resolution, scale_km, source, subtitle="", palette=None, value_range=None, width=500):
        super().__init__()
        self.image_bytes=image_bytes; self.title=str(title); self.year=str(year)
        self.sensor=str(sensor or "No informado"); self.resolution=str(resolution or "No informada")
        self.scale_km=max(0.01,float(scale_km or 1)); self.source=str(source or "Fuente no informada")
        self.subtitle=str(subtitle or ""); self.palette=palette or ["#b91c1c","#f8fafc","#15803d"]
        self.value_range=value_range; self.width=width; self.height=300
    def wrap(self, availWidth, availHeight):
        self.width=min(self.width,availWidth); return self.width,self.height
    def draw(self):
        c=self.canv; w,h=self.width,self.height; c.saveState()
        c.setFillColor(colors.white); c.setStrokeColor(colors.HexColor("#cbd5e1")); c.roundRect(0,0,w,h,8,fill=1,stroke=1)
        c.setFillColor(colors.HexColor("#123B35")); c.roundRect(0,h-39,w,39,8,fill=1,stroke=0); c.rect(0,h-39,w,8,fill=1,stroke=0)
        c.setFillColor(colors.white); c.setFont("Helvetica-Bold",10); c.drawString(12,h-16,self.title[:88])
        c.setFont("Helvetica",7); c.drawString(12,h-29,self.subtitle[:125])
        image_y,image_h=48,h-96
        try:
            reader=ImageReader(io.BytesIO(self.image_bytes)); iw,ih=reader.getSize()
            scale=min((w-24)/float(iw),image_h/float(ih)); dw,dh=iw*scale,ih*scale
            dx,dy=(w-dw)/2,image_y+(image_h-dh)/2
            c.setFillColor(colors.HexColor("#f1f5f9")); c.rect(8,image_y-2,w-16,image_h+4,fill=1,stroke=0)
            c.drawImage(reader,dx,dy,width=dw,height=dh,preserveAspectRatio=True,mask="auto")
        except Exception:
            c.setFillColor(colors.HexColor("#fee2e2")); c.drawString(16,image_y+image_h/2,"No se pudo incorporar la imagen cartográfica.")
        c.setStrokeColor(colors.HexColor("#334155")); c.setLineWidth(0.7); c.rect(8,image_y-2,w-16,image_h+4,fill=0,stroke=1)
        nx,ny=w-27,image_y+image_h-23
        c.setFillColor(colors.white); c.roundRect(nx-13,ny-13,26,31,4,fill=1,stroke=1)
        c.setFillColor(colors.HexColor("#0f172a")); c.setFont("Helvetica-Bold",8); c.drawCentredString(nx,ny+10,"N")
        c.setLineWidth(1.5); c.line(nx,ny-7,nx,ny+5)
        p=c.beginPath(); p.moveTo(nx,ny+7); p.lineTo(nx-4,ny+1); p.lineTo(nx+4,ny+1); p.close(); c.drawPath(p,fill=1,stroke=0)
        bx,by,bw=16,29,(w-32)*0.20
        c.setFillColor(colors.HexColor("#0f172a")); c.rect(bx,by,bw/2,4,fill=1,stroke=0)
        c.setFillColor(colors.white); c.rect(bx+bw/2,by,bw/2,4,fill=1,stroke=0)
        c.setStrokeColor(colors.HexColor("#0f172a")); c.rect(bx,by,bw,4,fill=0,stroke=1)
        c.setFillColor(colors.HexColor("#334155")); c.setFont("Helvetica",6.5)
        c.drawString(bx,by-8,"0"); c.drawRightString(bx+bw,by-8,f"{self.scale_km:.2f} km")
        c.drawString(bx+bw+12,by-1,"Escala gráfica aproximada")
        c.setFont("Helvetica-Bold",6.5); c.drawRightString(w-12,by+7,f"AÑO {self.year}  |  {self.sensor}  |  {self.resolution}")
        if self.value_range:
            c.setFont("Helvetica",6); c.drawRightString(w-12,by-8,f"Rango visual: {self.value_range}")
        lx,ly=w-12-(len(self.palette[:8])*13),13
        for color in self.palette[:8]:
            try: c.setFillColor(colors.HexColor(color if str(color).startswith("#") else "#"+str(color)))
            except Exception: c.setFillColor(colors.HexColor("#94a3b8"))
            c.rect(lx,ly,10,5,fill=1,stroke=0); lx+=13
        c.setFillColor(colors.HexColor("#64748b")); c.setFont("Helvetica",5.8); c.drawString(12,8,self.source[:105])
        c.restoreState()

def _technical_index_note(index):
    notes={
      "NDVI":"Describe verdor y actividad fotosintética relativa; depende de cobertura, estación, suelo expuesto y condiciones atmosféricas.",
      "EVI":"Realza la señal de vegetación y reduce parcialmente influencias del suelo y la atmósfera; no equivale directamente a biomasa.",
      "SAVI":"Ajusta el contraste de vegetación considerando la influencia del suelo, especialmente en coberturas abiertas.",
      "MSAVI":"Reduce la influencia del suelo en vegetación dispersa mediante un ajuste basado en bandas roja e infrarroja cercana.",
      "NDMI":"Representa variaciones relativas asociadas al contenido de humedad de la vegetación y la estructura del dosel.",
      "NDWI":"Resalta contrastes espectrales asociados al agua; la interpretación depende de la formulación y del sensor.",
      "MNDWI":"Favorece la identificación de agua abierta frente a algunas superficies construidas, según contexto y umbrales.",
      "NDSI":"Resalta nieve y hielo mediante contraste verde-SWIR; debe revisarse junto con sombras, nubes y superficies brillantes.",
      "BSI":"Resalta suelo desnudo y superficies expuestas; valores altos no identifican por sí solos minería ni degradación.",
      "NBR":"Evalúa contrastes espectrales asociados a áreas quemadas y cambios en vegetación; requiere contexto temporal.",
      "NDBI":"Resalta patrones espectrales asociados a superficies construidas; no es por sí solo un mapa validado de urbanización.",
      "LST":"Expresa temperatura superficial estimada; no debe confundirse con temperatura del aire.",
      "VV":"Retrodispersión radar VV; responde a rugosidad, humedad, geometría y estructura de la superficie.",
      "VH":"Retrodispersión radar VH; aporta información sobre dispersión volumétrica y estructura de la cobertura."
    }
    return notes.get(str(index).upper(),"Índice espectral o radar de respuesta relativa. Interprétese considerando sensor, resolución, máscara de calidad, estación y condiciones de observación.")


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
INDICES_SOPORTADOS = ["NDVI", "EVI", "SAVI", "GCI", "MSAVI", "ARVI", "NDRE", "NDWI", "MNDWI", "NDMI", "LSWI", "NDSI", "BAI", "BSI", "NBR", "NDBI", "LST", "VV", "VH", "VV_VH_RATIO", "RVI"]

class ConsultaMapa(BaseModel):
    indice: str
    anio: Any = Field(..., alias="año")  # Mapea dinámicamente "año" desde JS a la variable local "anio"
    geometria: Dict[str, Any]
    satelite: str = "auto"
    nubosidad_max: int = Field(default=80, ge=0, le=100)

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
    nubosidad_max: int = Field(default=80, ge=0, le=100)
    resultados: Dict[str, Any] = Field(default_factory=dict)
    serie_temporal: list[Dict[str, Any]] = Field(default_factory=list)
    clasificacion: Dict[str, Any] = Field(default_factory=dict)
    graficos: Dict[str, str] = Field(default_factory=dict)
    indicadores: Dict[str, Any] = Field(default_factory=dict)
    indices: Dict[str, Any] = Field(default_factory=dict)


# --- PROCESADORES SATELITALES ---

def obtener_imagen_por_año(año, region_ee, satelite="auto", cloud_max=80):
    """Composición anual por misión; valida la ventana temporal antes de consultar GEE."""
    if not GEE_CONECTADO:
        raise RuntimeError("Google Earth Engine no está autenticado.")
    año = int(año)
    sensor = (satelite or "auto").strip().lower()
    # Series continuas: se resuelve la misión concreta en función del año solicitado.
    if sensor in ("auto", "landsat", "landsat serie", "landsat (serie completa)"):
        if año < 1985 or año > 2026:
            raise ValueError(f"La serie Landsat está disponible en este laboratorio entre 1985 y 2026; año solicitado: {año}.")
        sensor = "landsat 5" if año <= 2011 else ("landsat 7" if año == 2012 else ("landsat 8" if año <= 2020 else "landsat 9"))
    elif sensor in ("sentinel", "sentinel serie", "sentinel (serie óptica)"):
        if año < 2015 or año > 2026:
            raise ValueError(f"La serie Sentinel-2 está disponible desde 2015; año solicitado: {año}.")
        sensor = "sentinel 2"
    ventanas = {
        "landsat 5": (1984, 2011), "landsat 7": (1999, 2024),
        "landsat 8": (2013, 2026), "landsat 9": (2021, 2026),
        "sentinel 1": (2014, 2026), "sentinel 2": (2015, 2026),
        "sentinel 3": (2016, 2026)
    }
    if sensor not in ventanas:
        raise ValueError(f"Sensor no reconocido: {satelite}")
    minimo, maximo = ventanas[sensor]
    if año < minimo or año > maximo:
        raise ValueError(f"{satelite} no tiene cobertura operativa para {año}. Rango admitido: {minimo}–{maximo}.")
    start,end=f"{año}-01-01",f"{año+1}-01-01"
    def mask_landsat(img):
        qa=img.select("QA_PIXEL")
        mask=qa.bitwiseAnd(1<<0).eq(0).And(qa.bitwiseAnd(1<<1).eq(0)).And(qa.bitwiseAnd(1<<2).eq(0)).And(qa.bitwiseAnd(1<<3).eq(0)).And(qa.bitwiseAnd(1<<4).eq(0)).And(qa.bitwiseAnd(1<<5).eq(0))
        return img.updateMask(mask)
    if sensor in ["landsat 5","landsat 7","landsat 8","landsat 9"]:
        cfg={
            "landsat 5":("LANDSAT/LT05/C02/T1_L2",["SR_B1","SR_B2","SR_B3","SR_B4","SR_B5","ST_B6"],["BLUE","GREEN","RED","NIR","SWIR","THERMAL"]),
            "landsat 7":("LANDSAT/LE07/C02/T1_L2",["SR_B1","SR_B2","SR_B3","SR_B4","SR_B5","ST_B6"],["BLUE","GREEN","RED","NIR","SWIR","THERMAL"]),
            "landsat 8":("LANDSAT/LC08/C02/T1_L2",["SR_B2","SR_B3","SR_B4","SR_B5","SR_B6","ST_B10"],["BLUE","GREEN","RED","NIR","SWIR","THERMAL"]),
            "landsat 9":("LANDSAT/LC09/C02/T1_L2",["SR_B2","SR_B3","SR_B4","SR_B5","SR_B6","ST_B10"],["BLUE","GREEN","RED","NIR","SWIR","THERMAL"])
        }
        dataset,bands,names=cfg[sensor]
        col_base=ee.ImageCollection(dataset).filterDate(start,end).filterBounds(region_ee)
        col=col_base.filter(ee.Filter.lt("CLOUD_COVER",int(cloud_max)))
        # Desde el lanzamiento de Landsat 9 se integran ambas colecciones OLI.
        if sensor=="landsat 9":
            col_l8=ee.ImageCollection(cfg["landsat 8"][0]).filterDate(start,end).filterBounds(region_ee)
            col=col.merge(col_l8.filter(ee.Filter.lt("CLOUD_COVER",int(cloud_max))))
            col_base=col_base.merge(col_l8)
        count=col.size().getInfo()
        cloud_fallback=False
        # Si el filtro de nubosidad por escena elimina todo, se recuperan escenas
        # y se mantiene la máscara QA_PIXEL a nivel de píxel.
        if not count:
            col=col_base
            count=col.size().getInfo()
            cloud_fallback=bool(count)
        if not count: raise RuntimeError(f"Sin escenas Landsat para {año} en el área de estudio.")
        comp=col.map(mask_landsat).median()
        sr=comp.select(bands[:5],names[:5]).multiply(0.0000275).add(-0.2)
        thermal=comp.select(bands[5]).multiply(0.00341802).add(149.0).subtract(273.15).rename("THERMAL")
        cloud=-1  # Se evita una agregación remota costosa; la nubosidad se controla con QA_PIXEL.
        return sr.addBands(thermal).addBands(ee.Image.constant(0).rename("RED_EDGE")).set({"scene_count":count,"sensor":satelite,"scale_m":30,"cloud_mean":cloud,"cloud_filter_fallback":cloud_fallback})
    if sensor=="sentinel 2":
        col_base=ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED").filterDate(start,end).filterBounds(region_ee)
        col=col_base.filter(ee.Filter.lt("CLOUDY_PIXEL_PERCENTAGE",int(cloud_max)))
        count=col.size().getInfo()
        cloud_fallback=False
        # Se conserva la máscara SCL por píxel si el umbral de escena es demasiado restrictivo.
        if not count:
            col=col_base
            count=col.size().getInfo()
            cloud_fallback=bool(count)
        if not count: raise RuntimeError(f"Sin escenas Sentinel-2 para {año} en el área de estudio.")
        def prep(img):
            scl=img.select("SCL")
            mask=scl.neq(3).And(scl.neq(8)).And(scl.neq(9)).And(scl.neq(10)).And(scl.neq(11)).And(scl.neq(0)).And(scl.neq(1))
            return img.updateMask(mask)
        comp=col.map(prep).median()
        cloud=-1  # Se evita una agregación remota adicional; la máscara SCL controla nubes por píxel.
        return comp.select(["B2","B3","B4","B5","B8","B11"],["BLUE","GREEN","RED","RED_EDGE","NIR","SWIR"]).multiply(0.0001).addBands(ee.Image.constant(0).rename("THERMAL")).set({"scene_count":count,"sensor":satelite,"scale_m":20,"cloud_mean":cloud,"cloud_filter_fallback":cloud_fallback})
    if sensor=="sentinel 1":
        col=ee.ImageCollection("COPERNICUS/S1_GRD").filterDate(start,end).filterBounds(region_ee).filter(ee.Filter.eq("instrumentMode","IW")).filter(ee.Filter.listContains("transmitterReceiverPolarisation","VV")).filter(ee.Filter.listContains("transmitterReceiverPolarisation","VH"))
        count=col.size().getInfo()
        if not count: raise RuntimeError(f"Sin escenas Sentinel-1 VV/VH para {año}; disponibilidad desde octubre de 2014.")
        comp=col.select(["VV","VH"]).median()
        vv=ee.Image.constant(10).pow(comp.select("VV").divide(10)).rename("VV")
        vh=ee.Image.constant(10).pow(comp.select("VH").divide(10)).rename("VH")
        return vv.addBands(vh).set({"scene_count":count,"sensor":satelite,"scale_m":10,"cloud_mean":-1})
    if sensor=="sentinel 3":
        col=ee.ImageCollection("COPERNICUS/S3/OLCI").filterDate(start,end).filterBounds(region_ee)
        count=col.size().getInfo()
        if not count: raise RuntimeError(f"Sin escenas Sentinel-3 OLCI para {año}.")
        comp=col.median()
        bands=["Oa04_radiance","Oa06_radiance","Oa08_radiance","Oa11_radiance","Oa17_radiance"]
        factors=ee.Image([0.0115198,0.0123538,0.00876539,0.0088974,0.00876539])
        scaled=comp.select(bands).multiply(factors)
        return scaled.rename(["BLUE","GREEN","RED","RED_EDGE","NIR"]).addBands(ee.Image.constant(0).rename("SWIR")).addBands(ee.Image.constant(0).rename("THERMAL")).set({"scene_count":count,"sensor":satelite,"scale_m":300,"radiance_product":True,"cloud_mean":-1})
    raise RuntimeError(f"Sensor no reconocido: {satelite}")


def calcular_todos_los_indices(image, indice_nombre, año, sensor_override=None):
    ind=indice_nombre.upper()
    sensor=str(sensor_override or "").strip().lower() or str(image.get("sensor").getInfo() or "").lower()
    if sensor=="sentinel 1":
        vv=image.select("VV"); vh=image.select("VH")
        if ind=="VV": return vv.log10().multiply(10).rename("VV")
        if ind=="VH": return vh.log10().multiply(10).rename("VH")
        if ind=="VV_VH_RATIO": return vv.divide(vh.max(1e-6)).rename(ind)
        if ind=="RVI": return vh.multiply(4).divide(vv.add(vh).max(1e-6)).rename(ind)
        raise ValueError("Sentinel-1 es radar: usa VV, VH, VV_VH_RATIO o RVI; NDVI no es aplicable.")
    blue=image.select("BLUE"); green=image.select("GREEN"); red=image.select("RED")
    nir=image.select("NIR"); swir=image.select("SWIR"); red_edge=image.select("RED_EDGE")
    if ind in ["VV","VH","VV_VH_RATIO","RVI"]: raise ValueError("Índice radar no compatible con sensor óptico.")
    if ind=="LST":
        if not sensor.startswith("landsat"): raise ValueError("LST requiere las bandas térmicas Landsat Collection 2 Level 2.")
        return image.select("THERMAL").rename("LST")
    if ind=="NDBI":
        if sensor=="sentinel 3": raise ValueError("NDBI no está disponible para Sentinel-3 OLCI en esta configuración.")
        return swir.subtract(nir).divide(swir.add(nir).max(1e-6)).rename("NDBI")
    if ind=="NDRE":
        if sensor in ["landsat 5","landsat 7","landsat 8","landsat 9"]: raise ValueError("NDRE requiere banda red-edge; selecciona Sentinel-2 o Sentinel-3.")
        return nir.subtract(red_edge).divide(nir.add(red_edge).max(1e-6)).rename(ind)
    if ind=="NDVI": return nir.subtract(red).divide(nir.add(red).max(1e-6)).rename(ind)
    if ind=="EVI": return image.expression("2.5*((NIR-RED)/(NIR+6*RED-7.5*BLUE+1))",{"NIR":nir,"RED":red,"BLUE":blue}).rename(ind)
    if ind=="SAVI": return nir.subtract(red).multiply(1.5).divide(nir.add(red).add(0.5).max(1e-6)).rename(ind)
    if ind=="GCI": return nir.divide(green.max(1e-6)).subtract(1).rename(ind)
    if ind=="MSAVI": return image.expression("(2*NIR+1-sqrt((2*NIR+1)**2-8*(NIR-RED)))/2",{"NIR":nir,"RED":red}).rename(ind)
    if ind=="ARVI": return image.expression("(NIR-(2*RED-BLUE))/(NIR+(2*RED-BLUE))",{"NIR":nir,"RED":red,"BLUE":blue}).rename(ind)
    if ind=="NDWI": return green.subtract(nir).divide(green.add(nir).max(1e-6)).rename(ind)
    if ind in ["MNDWI","NDSI"]: return green.subtract(swir).divide(green.add(swir).max(1e-6)).rename(ind)
    if ind in ["NDMI","LSWI","NBR"]: return nir.subtract(swir).divide(nir.add(swir).max(1e-6)).rename(ind)
    if ind=="BSI": return swir.add(red).subtract(nir.add(blue)).divide(swir.add(red).add(nir).add(blue).max(1e-6)).rename(ind)
    if ind=="BAI":
        d=red.subtract(0.1).pow(2).add(nir.subtract(0.06).pow(2))
        return ee.Image.constant(1).divide(d.max(1e-6)).rename(ind)
    raise ValueError(f"Índice no implementado: {ind}")

def obtener_paleta_y_rangos(indice_nombre):
    ind = indice_nombre.upper()
    if ind in ["NDVI", "EVI", "SAVI", "MSAVI", "ARVI", "NDRE"]:
        return ['#4a3319', '#8c6239', '#c69c6d', '#e6d594', '#b3e09b', '#78c679', "#25b904", '#238443', "#008A2A"], -0.05, 0.85
    elif ind in ["NDWI", "MNDWI", "NDMI", "LSWI"]:
        return ['#fcfaf2', '#d0f4de', '#a8ded9', '#43a2ca', '#0868ac', '#012a4a'], -0.15, 0.70
    elif ind == "LST":
        return ["#313695","#4575b4","#74add1","#abd9e9","#ffffbf","#fdae61","#f46d43","#a50026"], -10, 50
    elif ind == "NDBI":
        return ["#2166ac","#67a9cf","#f7f7f7","#f4a582","#b2182b"], -0.5, 0.5
    elif ind == "GCI":
        return ["#440154","#3b528b","#21918c","#5ec962","#fde725"], 0, 5
    elif ind in ["VV","VH"]:
        return ["#0b1d51","#1d4ed8","#38bdf8","#f8fafc","#f97316"], -30, 0
    elif ind == "VV_VH_RATIO":
        return ["#440154","#3b528b","#21918c","#5ec962","#fde725"], 0, 20
    elif ind == "RVI":
        return ["#8c2d04","#fdae6b","#ffffcc","#a1d99b","#006837"], 0, 1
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



# --- AUTENTICACIÓN DEL ADMINISTRADOR PREMIUM ---
class PremiumAdminLogin(BaseModel):
    code: str = Field(..., min_length=1, max_length=160)

def _premium_admin_signature(expiry: str) -> str:
    secret = os.environ.get("PREMIUM_ADMIN_TOKEN_SECRET", "")
    return hmac.new(secret.encode("utf-8"), expiry.encode("utf-8"), hashlib.sha256).hexdigest()

def _premium_admin_token_valid(token: str) -> bool:
    try:
        expiry, signature = token.split(".", 1)
        if int(expiry) < int(time.time()):
            return False
        expected = _premium_admin_signature(expiry)
        return bool(expected) and hmac.compare_digest(signature, expected)
    except (ValueError, TypeError):
        return False

@app.post("/premium/admin-auth")
def premium_admin_auth(data: PremiumAdminLogin, request: Request):
    configured_code = os.environ.get("PREMIUM_ADMIN_CODE", "")
    token_secret = os.environ.get("PREMIUM_ADMIN_TOKEN_SECRET", "")
    if not configured_code or not token_secret:
        raise HTTPException(status_code=503, detail="La autenticación administrativa aún no está configurada.")
    if not hmac.compare_digest(data.code.strip(), configured_code):
        raise HTTPException(status_code=401, detail="Código no autorizado.")
    expiry = str(int(time.time()) + 1800)
    return {"status": "success", "role": "admin", "access_token": expiry + "." + _premium_admin_signature(expiry), "expires_in": 1800}

@app.get("/premium/admin-session")
def premium_admin_session(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sesión administrativa no válida.")
    token = authorization[7:].strip()
    if not _premium_admin_token_valid(token):
        raise HTTPException(status_code=401, detail="Sesión administrativa vencida o no válida.")
    return {"status": "success", "role": "admin"}


@app.post("/premium/lab-auth")
def premium_lab_auth(data: PremiumAdminLogin, request: Request):
    configured_code = os.environ.get("PREMIUM_ADMIN_CODE", "")
    token_secret = os.environ.get("PREMIUM_ADMIN_TOKEN_SECRET", "")
    if not configured_code or not token_secret:
        raise HTTPException(status_code=503, detail="La autenticación Premium aún no está configurada.")
    if not hmac.compare_digest(data.code.strip(), configured_code):
        raise HTTPException(status_code=401, detail="Código no autorizado.")
    expiry = str(int(time.time()) + 14400)
    return {"status": "success", "role": "premium", "tier": "anual", "access_token": expiry + "." + _premium_admin_signature(expiry), "expires_in": 14400}

@app.get("/premium/lab-session")
def premium_lab_session(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sesión Premium no válida.")
    token = authorization[7:].strip()
    if not _premium_admin_token_valid(token):
        raise HTTPException(status_code=401, detail="Sesión Premium vencida o no válida.")
    return {"status": "success", "role": "premium", "tier": "anual"}

# --- ENDPOINTS ---

@app.post("/calcular-indice-zona")
def procesar_mapa_zona(datos: ConsultaMapa):
    try:
        region_ee = ee.Geometry(datos.geometria)
        imagen_base = obtener_imagen_por_año(datos.anio, region_ee, datos.satelite, datos.nubosidad_max)
        resultado_indice = calcular_todos_los_indices(imagen_base, datos.indice, datos.anio, datos.satelite)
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
            scale=int(imagen_base.get('scale_m').getInfo() or 30),
            maxPixels=1e9,
            bestEffort=True,
            tileScale=4
        ).getInfo()
        
        if not stats:
            stats = {}
            
        nombre_banda = datos.indice.upper()
        valor_promedio = stats.get(f"{nombre_banda}_mean")
        valor_maximo = stats.get(f"{nombre_banda}_max")
        valor_minimo = stats.get(f"{nombre_banda}_min")
        valor_mediana = stats.get(f"{nombre_banda}_p50")
        valor_p25 = stats.get(f"{nombre_banda}_p25")
        valor_p75 = stats.get(f"{nombre_banda}_p75")
        valor_std = stats.get(f"{nombre_banda}_stdDev")
        pixeles = stats.get(f"{nombre_banda}_count", 0)
        escenas = imagen_base.get("scene_count").getInfo()
        cloud_raw = imagen_base.get("cloud_mean").getInfo()
        cloud_pct = round(float(cloud_raw), 1) if cloud_raw is not None and float(cloud_raw) >= 0 else None
        
        # Ajuste preventivo frente a nulos
        valor_promedio = float(valor_promedio) if valor_promedio is not None else None
        valor_maximo = float(valor_maximo) if valor_maximo is not None else None
        valor_minimo = float(valor_minimo) if valor_minimo is not None else None

        paleta, min_val, max_val = obtener_paleta_y_rangos(datos.indice)
        map_id_dict = resultado_recortado.getMapId({'min': min_val, 'max': max_val, 'palette': paleta})
        
        # Diccionario estructurado idénticamente a las llaves asociadas de app.js
        return {
            "status": "success",
            "indice": datos.indice.upper(),
            "año": datos.anio,
            "tile_url": map_id_dict['tile_fetcher'].url_format,
            "area_km2": round(area_calculada, 2),
            "val_prom": round(valor_promedio, 3) if valor_promedio is not None else None,
            "val_max": round(valor_maximo, 3) if valor_maximo is not None else None,
            "val_min": round(valor_minimo, 3) if valor_minimo is not None else None,
            "val_median": round(valor_mediana, 3) if valor_mediana is not None else None,
            "val_p25": round(valor_p25, 3) if valor_p25 is not None else None,
            "val_p75": round(valor_p75, 3) if valor_p75 is not None else None,
            "val_std": round(valor_std, 3) if valor_std is not None else None,
            "pixel_count": int(pixeles or 0),
            "scene_count": int(escenas or 0),
            "cloud_pct": cloud_pct
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/resumen-indices-zona")
def resumen_indices_zona(datos: ConsultaMapa):
    """Medias espaciales de los índices compatibles con el sensor elegido."""
    try:
        region=ee.Geometry(datos.geometria)
        image=obtener_imagen_por_año(datos.anio,region,datos.satelite,datos.nubosidad_max)
        sensor=str(image.get("sensor").getInfo() or datos.satelite).lower()
        candidates=["NDVI","EVI","SAVI","GCI","MSAVI","ARVI","NDWI","MNDWI","NDMI","LSWI","NDSI","BAI","BSI","NBR","NDBI"]
        if sensor in ["landsat 5","landsat 7","landsat 8","landsat 9"]: candidates.append("LST")
        if sensor=="sentinel 2" or sensor=="sentinel 3": candidates.append("NDRE")
        if sensor=="sentinel 3": candidates=["NDVI","EVI","SAVI","GCI","MSAVI","ARVI","NDRE","NDWI"]
        if sensor=="sentinel 1": candidates=["VV","VH","VV_VH_RATIO","RVI"]
        scale=int(image.get("scale_m").getInfo() or 30)
        output={name: None for name in candidates}
        band_images=[]
        for name in candidates:
            try:
                band_images.append(calcular_todos_los_indices(image,name,datos.anio,datos.satelite).rename(name))
            except Exception:
                continue
        if band_images:
            stack=ee.Image.cat(band_images)
            stats=stack.reduceRegion(
                reducer=ee.Reducer.mean(), geometry=region, scale=scale,
                maxPixels=1e9, bestEffort=True, tileScale=4
            ).getInfo() or {}
            for name in candidates:
                value=stats.get(name)
                output[name]=round(float(value),5) if value is not None else None
        valid_names = [name for name, value in output.items() if value is not None]
        missing_names = [name for name, value in output.items() if value is None]
        return {"status":"success","sensor":datos.satelite,"year":datos.anio,"indices":output,
                "valid_indices":len(valid_names),"indices_disponibles":valid_names,
                "indices_sin_dato":missing_names,"escala_espacial_m":scale,
                "control_calidad":{"indices_solicitados":len(candidates),
                                   "indices_validos":len(valid_names),
                                   "indices_sin_dato":len(missing_names),
                                   "estado":"completo" if not missing_names else ("parcial" if valid_names else "sin_datos")},
                "note":"Sentinel-3 OLCI usa radiancia TOA; sus índices son proxies espectrales y no son directamente comparables con reflectancia de superficie." if sensor=="sentinel 3" else ("Los índices sin valor se conservan como NoData; verifica cobertura de escenas y compatibilidad espectral." if missing_names else "Todos los índices solicitados para este sensor devolvieron valores espaciales válidos.")}
    except Exception as e:
        raise HTTPException(status_code=500,detail=str(e))



@app.post("/clasificar-nieve-ndsi")
def clasificar_nieve_ndsi(datos: ConsultaMapa, umbral: float = 0.60):
    """Clasifica nieve mediante NDSI >= umbral (por defecto 0.60)."""
    try:
        if not -1.0 <= float(umbral) <= 1.0:
            raise ValueError("El umbral NDSI debe estar entre -1 y 1.")
        region = ee.Geometry(datos.geometria)
        image = obtener_imagen_por_año(datos.anio, region, datos.satelite, datos.nubosidad_max)
        ndsi = calcular_todos_los_indices(image, "NDSI", datos.anio, datos.satelite).rename("NDSI")
        snow = ndsi.gte(float(umbral)).selfMask().rename("nieve_ndsi").toByte().clip(region)
        scale = int(image.get("scale_m").getInfo() or 30)
        stats = snow.reduceRegion(
            reducer=ee.Reducer.count(), geometry=region, scale=scale,
            maxPixels=1e9, bestEffort=True, tileScale=4
        ).getInfo() or {}
        pixel_count = int(stats.get("nieve_ndsi") or 0)
        area_stats = ee.Image.pixelArea().divide(1e6).rename("area_km2").updateMask(snow.mask()).reduceRegion(
            reducer=ee.Reducer.sum(), geometry=region, scale=scale,
            maxPixels=1e9, bestEffort=True, tileScale=4
        ).getInfo() or {}
        area_km2 = float(area_stats.get("area_km2") or 0)
        total_area = float(region.area().divide(1e6).getInfo() or 0)
        map_id = snow.getMapId({"min": 1, "max": 1, "palette": ["#e8fbff"]})
        return {
            "status": "success", "indice": "NDSI", "umbral": float(umbral),
            "regla": "NDSI >= umbral", "tile_url": map_id["tile_fetcher"].url_format,
            "pixeles_nieve": pixel_count, "area_nieve_km2": round(area_km2, 4),
            "porcentaje_area": round((area_km2 / total_area * 100), 3) if total_area > 0 else None,
            "escala_m": scale, "sensor": datos.satelite, "anio": datos.anio
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/indicadores-ambientales-zona")
def indicadores_ambientales_zona(datos: ConsultaMapa):
    """Indicadores auxiliares: temperatura MODIS, precipitación CHIRPS, NPP MODIS y estabilidad temporal."""
    try:
        region=ee.Geometry(datos.geometria)
        year=int(datos.anio)
        # Temperatura de superficie MODIS diurna (°C), producto compuesto 8 días.
        # ERA5-Land monthly aggregate: temperatura del aire a 2 m (K -> °C), disponible para series históricas.
        climate=ee.ImageCollection("ECMWF/ERA5_LAND/MONTHLY_AGGR").filterDate(f"{year}-01-01",f"{year+1}-01-01").filterBounds(region)
        temp=None
        if climate.size().getInfo():
            temp_img=climate.select("temperature_2m").mean().subtract(273.15)
            temp=temp_img.reduceRegion(ee.Reducer.mean(),region,11000,maxPixels=1e9,bestEffort=True).get("temperature_2m").getInfo()
        # Precipitación CHIRPS: suma anual en mm.
        rain=ee.ImageCollection("UCSB-CHG/CHIRPS/DAILY").filterDate(f"{year}-01-01",f"{year+1}-01-01").filterBounds(region).select("precipitation")
        rain_count=rain.size().getInfo()
        precip=None
        if rain_count:
            precip=rain.sum().reduceRegion(ee.Reducer.mean(),region,5500,maxPixels=1e9,bestEffort=True).get("precipitation").getInfo()
        # NPP MODIS: productividad primaria neta anual, no stock de carbono.
        npp_col=ee.ImageCollection("MODIS/061/MOD17A3HGF").filterDate(f"{year}-01-01",f"{year+1}-01-01").filterBounds(region).select("Npp")
        npp_count=npp_col.size().getInfo()
        npp=None
        if npp_count:
            # Npp scale factor 0.0001 kg C/m2; convert to kg C/ha/year.
            npp=npp_col.first().multiply(0.0001).multiply(10000).reduceRegion(ee.Reducer.mean(),region,500,maxPixels=1e9,bestEffort=True).get("Npp").getInfo()
        # Métricas de estabilidad y estrés como proxies de la serie del índice seleccionado.
        temporal=[]
        sensor_key=(datos.satelite or "auto").strip().lower()
        inicio_sensor={"landsat":1985,"landsat serie":1985,"landsat (serie completa)":1985,"sentinel":2015,"sentinel serie":2015,"sentinel (serie óptica)":2015,"landsat 5":1984,"landsat 7":1999,"landsat 8":2013,"landsat 9":2021,"sentinel 1":2014,"sentinel 2":2015,"sentinel 3":2016}
        inicio_serie=inicio_sensor.get(sensor_key,1985 if sensor_key in ("auto","") else 1985)
        for y in range(max(inicio_serie,year-4),year+1):
            try:
                im=obtener_imagen_por_año(y,region,datos.satelite,datos.nubosidad_max)
                ix=calcular_todos_los_indices(im,datos.indice,y,datos.satelite).rename("v")
                val=ix.reduceRegion(ee.Reducer.mean(),region,int(im.get("scale_m").getInfo() or 30),maxPixels=1e9,bestEffort=True).get("v").getInfo()
                if val is not None: temporal.append(float(val))
            except Exception:
                continue
        stability=None
        stress=None
        resilience=None
        if temporal:
            if len(temporal)>=3:
                mean=sum(temporal)/len(temporal)
                sd=(sum((x-mean)**2 for x in temporal)/len(temporal))**0.5
                stability=max(0.0,1.0-(sd/(abs(mean)+1e-6)))
                low=min(temporal)
                span=max(temporal)-low
                resilience=max(0.0,min(1.0,(temporal[-1]-low)/(span+1e-6))) if span > 1e-6 else 0.0
            stress=max(0.0,min(1.0,1.0-((temporal[-1]+1)/2))) if datos.indice.upper() in ["NDVI","EVI","SAVI","MSAVI","ARVI","NDRE"] else None
        return {"status":"success","year":year,
            "temperature_c":round(float(temp),2) if temp is not None else None,
            "temperature_source":"ERA5-Land temperatura del aire a 2 m (promedio anual)",
            "precipitation_mm":round(float(precip),1) if precip is not None else None,
            "npp_kg_c_ha_year":round(float(npp),1) if npp is not None else None,
            "stability_index":round(float(stability),3) if stability is not None else None,
            "resilience_proxy":round(float(resilience),3) if resilience is not None else None,
            "vegetation_stress_proxy":round(float(stress),3) if stress is not None else None,
            "temporal_samples":len(temporal),
            "definitions":{"stability":"1 - coeficiente de variación de al menos tres medias anuales válidas en una ventana máxima de cinco años, acotado inferiormente a 0; si hay menos de tres años se informa N/D.",
              "resilience":"posición relativa del último valor dentro del rango observado de la ventana de cinco años (0–1); proxy exploratorio, no resiliencia ecológica integral.",
              "stress":"proxy inverso del índice de vegetación normalizado; no sustituye mediciones fisiológicas.",
              "carbon":"NPP MODIS, productividad primaria neta anual convertida a kg C/ha/año; no es stock de carbono. Disponible desde 2001."}}
    except Exception as e:
        raise HTTPException(status_code=500,detail=str(e))


@app.post("/descargar-tiff")
def descargar_tiff_zona(datos: ConsultaMapa):
    try:
        region_ee = ee.Geometry(datos.geometria)
        imagen_base = obtener_imagen_por_año(datos.anio, region_ee, datos.satelite, datos.nubosidad_max)
        resultado_indice = calcular_todos_los_indices(imagen_base, datos.indice, datos.anio, datos.satelite)
        resultado_recortado = resultado_indice.clip(region_ee)
        
        scale = int(imagen_base.get('scale_m').getInfo() or 30)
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
        img_ini = calcular_todos_los_indices(obtener_imagen_por_año(anio_inicial, region, datos.satelite, datos.nubosidad_max), datos.indice, anio_inicial, datos.satelite)
        img_fin = calcular_todos_los_indices(obtener_imagen_por_año(anio_final, region, datos.satelite, datos.nubosidad_max), datos.indice, anio_final, datos.satelite)
        cambio = img_fin.subtract(img_ini).rename("cambio").clip(region)
        if datos.indice in ["NDVI", "EVI", "SAVI", "MSAVI", "ARVI", "NDRE", "GCI"]:
            t1, t2, t3, t4 = -0.20, -0.05, 0.05, 0.20
        else:
            q = cambio.reduceRegion(
                reducer=ee.Reducer.percentile([10, 25, 75, 90]),
                geometry=region, scale=int(img_fin.get('scale_m').getInfo() or 30),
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
        vis_stats = cambio.reduceRegion(
            reducer=ee.Reducer.percentile([2, 98]), geometry=region,
            scale=int(img_fin.get("scale_m").getInfo() or 30),
            maxPixels=1e9, bestEffort=True, tileScale=4
        ).getInfo() or {}
        vis_min = vis_stats.get("cambio_p2")
        vis_max = vis_stats.get("cambio_p98")
        vis_min = float(vis_min) if vis_min is not None else -0.3
        vis_max = float(vis_max) if vis_max is not None else 0.3
        if vis_max - vis_min < 1e-6:
            vis_min -= 0.01
            vis_max += 0.01
        change_tile = cambio.getMapId({"min": vis_min, "max": vis_max, "palette": ["#b91c1c", "#f8fafc", "#15803d"]})["tile_fetcher"].url_format
        return {
            "status": "success", "anio_inicial": anio_inicial, "anio_final": anio_final,
            "change_tile_url": change_tile, "change_min": vis_min, "change_max": vis_max,
            "classification_tile_url": tile, "class_percentages": porcentajes, "class_area_km2": areas_km2,
            "thresholds": [t1, t2, t3, t4],
            "class_labels": ["Disminución fuerte", "Disminución moderada", "Sin cambio", "Aumento moderado", "Aumento fuerte"],
            "class_colors": ["#b91c1c", "#f97316", "#fde68a", "#84cc16", "#15803d"]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/serie-temporal-zona")
def serie_temporal_zona(datos: ConsultaMapa):
    """Serie anual con escala estadística optimizada para AOI extensos; máximo 20 fechas."""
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
        anos_omitidos = []
        for year in years:
            try:
                base = obtener_imagen_por_año(year, region, datos.satelite, datos.nubosidad_max)
                idx = calcular_todos_los_indices(base, datos.indice, year, datos.satelite).rename("indice").clip(region)
                # Estadística temporal optimizada para AOI extensos: simplifica
                # el límite y usa escala representativa para evitar timeouts de GEE.
                nominal_scale = {"landsat 5": 30, "landsat 7": 30, "landsat 8": 30,
                                 "landsat 9": 30, "sentinel 1": 10, "sentinel 2": 20,
                                 "sentinel 3": 300}.get(str(datos.satelite or "").lower(), 30)
                stats_scale = max(nominal_scale, 90)
                stats_region = region.simplify(maxError=120)
                st = idx.reduceRegion(
                    reducer=ee.Reducer.mean(), geometry=stats_region,
                    scale=stats_scale, maxPixels=1e13, bestEffort=True, tileScale=8
                ).getInfo() or {}
                value = st.get("indice")
                if value is not None:
                    serie.append({"anio": year, "media": round(float(value), 5)})
                else:
                    anos_omitidos.append({"anio": year, "motivo": "Sin píxeles válidos después de las máscaras de calidad."})
            except Exception as year_error:
                anos_omitidos.append({"anio": year, "motivo": str(year_error)[:180]})
        if not serie:
            detalle = "; ".join(str(x["anio"]) + ": " + x["motivo"] for x in anos_omitidos[:5])
            raise RuntimeError("No se obtuvieron valores válidos para la serie temporal. " + detalle)
        # Indicadores de calidad derivados de la serie ya calculada (sin nuevas consultas GEE).
        valid_years = [int(item["anio"]) for item in serie]
        expected_count = len(years)
        valid_count = len(serie)
        coverage_pct = round((valid_count / expected_count * 100.0), 2) if expected_count else 0.0
        return {"status": "success", "serie": serie, "intervalo_muestreo": paso,
                "anos_omitidos": anos_omitidos, "observaciones_solicitadas": expected_count,
                "observaciones_validas": valid_count, "cobertura_temporal_pct": coverage_pct,
                "primer_anio_valido": valid_years[0] if valid_years else None,
                "ultimo_anio_valido": valid_years[-1] if valid_years else None,
                "anios_validos": valid_years,
                "metodo_muestreo": "anual" if paso == 1 else "intervalo_regular_con_extremos",
                "nota_calidad": ("Serie con muestreo anual; los años sin observaciones se informan y no se imputan."
                                 if paso == 1 else "Para reducir carga de cálculo se muestreó cada " + str(paso) +
                                 " años y se conservó el extremo final; no representa una observación anual completa.")}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




# --- CLC MULTITEMPORAL: MAPBIOMAS PERÚ COLECCIÓN 4 ---
MAPBIOMAS_PERU_C4 = "projects/mapbiomas-public/assets/peru/collection4/mapbiomas_peru_collection4_coverage_v1"
CLC_LEGEND_C4 = {
    1: ("Formación boscosa", "#1f8d49"),
    3: ("Bosque", "#1f8d49"),
    4: ("Bosque seco", "#7dc975"),
    5: ("Manglar", "#04381d"),
    6: ("Bosque inundable", "#007785"),
    9: ("Plantación forestal", "#7a6c00"),
    10: ("Formación natural no boscosa", "#d6bc74"),
    11: ("Formación herbácea inundable", "#519799"),
    12: ("Formación herbácea", "#d6bc74"),
    13: ("Formaciones arbustivas y otras", "#d89f5c"),
    14: ("Área agropecuaria", "#ffefc3"),
    15: ("Pasto", "#edde8e"),
    21: ("Mosaico agropecuario", "#ffefc3"),
    22: ("Área sin vegetación", "#d4271e"),
    23: ("Playa", "#ffa07a"),
    24: ("Infraestructura urbana", "#d4271e"),
    25: ("Otra área antrópica sin vegetación", "#db4d4f"),
    26: ("Cuerpo de agua", "#2532e4"),
    30: ("Minería", "#9c0027"),
    31: ("Acuicultura", "#091077"),
    33: ("Río, lago u océano", "#2532e4"),
    34: ("Glaciar", "#93dfe6"),
    35: ("Palma aceitera", "#9065d0"),
    40: ("Arroz", "#c71585"),
    51: ("Herbazal inundable de tierras bajas", "#5faf92"),
    52: ("Superficie salina costera", "#f0b4a8"),
    61: ("Superficie de salar", "#f5d5d5"),
    66: ("Matorral y otros arbustales", "#a89358"),
    68: ("Otra área natural sin vegetación", "#e97a7a"),
    70: ("Loma costera", "#be9e00"),
    82: ("Herbazal inundable altoandino", "#26abab"),
    92: ("Superficie rocosa", "#d98a45")
}

@app.post("/clc-multitemporal-zona")
def clc_multitemporal_zona(datos: ConsultaMapa):
    """Analiza cobertura MapBiomas Perú C4: mapas, cambios, estabilidad y transiciones."""
    try:
        if not GEE_CONECTADO:
            raise RuntimeError("Google Earth Engine no está autenticado.")
        anio_ini = int(datos.anio)
        anio_fin = int(datos.geometria.get("_anio_final", anio_ini))
        if anio_ini < 1985 or anio_fin > 2025 or anio_ini >= anio_fin:
            raise ValueError("MapBiomas Perú Colección 4 admite comparaciones entre 1985 y 2025; el año inicial debe ser menor al final.")
        geo = dict(datos.geometria)
        geo.pop("_anio_final", None)
        region = ee.Geometry(geo)
        mb = ee.Image(MAPBIOMAS_PERU_C4)
        years = list(range(anio_ini, anio_fin + 1))
        bands = ["classification_" + str(y) for y in years]
        stack = mb.select(bands).clip(region)
        # Excluye píxeles sin observación en cualquier año del intervalo.
        valid_all = stack.gt(0).And(stack.neq(27)).reduce(ee.Reducer.min()).eq(1)
        first = stack.select(bands[0]).rename("class_from").updateMask(valid_all)
        last = stack.select(bands[-1]).rename("class_to").updateMask(valid_all)
        # Conteo por píxel de transiciones entre años consecutivos.
        changes = []
        for i in range(len(bands) - 1):
            a = stack.select(bands[i])
            b = stack.select(bands[i + 1])
            changes.append(a.neq(b).rename("change").updateMask(valid_all))
        change_count = ee.ImageCollection.fromImages(changes).sum().rename("number_of_changes").clip(region)
        stable = change_count.eq(0).rename("stable_area")
        changed = change_count.gt(0).rename("changed_area")
        pixel_area = ee.Image.pixelArea()

        def grouped_area(class_image, field_name):
            result = pixel_area.rename("area").addBands(class_image.rename("class")).reduceRegion(
                reducer=ee.Reducer.sum().group(groupField=1, groupName="class"),
                geometry=region, scale=30, maxPixels=1e10, bestEffort=True, tileScale=4
            ).getInfo() or {}
            out = {}
            for item in result.get("groups", []):
                code = int(item["class"])
                area = float(item["sum"])
                out[str(code)] = {"area_km2": round(area / 1e6, 4),
                                  "label": CLC_LEGEND_C4.get(code, ("Clase " + str(code), "#808080"))[0],
                                  "color": CLC_LEGEND_C4.get(code, ("Clase " + str(code), "#808080"))[1]}
            return out

        area_from = grouped_area(first, "class_from")
        area_to = grouped_area(last, "class_to")
        transition_code = first.multiply(1000).add(last).rename("transition")
        transition_result = pixel_area.rename("area").addBands(transition_code).reduceRegion(
            reducer=ee.Reducer.sum().group(groupField=1, groupName="transition"),
            geometry=region, scale=30, maxPixels=1e10, bestEffort=True, tileScale=4
        ).getInfo() or {}
        transitions = []
        for item in transition_result.get("groups", []):
            code = int(item["transition"])
            origin, destination = code // 1000, code % 1000
            area = float(item["sum"]) / 1e6
            origin_name = CLC_LEGEND_C4.get(origin, ("Clase " + str(origin), ""))[0]
            dest_name = CLC_LEGEND_C4.get(destination, ("Clase " + str(destination), ""))[0]
            transitions.append({"from_code": origin, "to_code": destination,
                "from_class": origin_name, "to_class": dest_name,
                "area_km2": round(area, 4), "changed": origin != destination})
        transitions.sort(key=lambda x: x["area_km2"], reverse=True)

        stable_stats = pixel_area.rename("area").updateMask(stable).reduceRegion(
            reducer=ee.Reducer.sum(), geometry=region, scale=30,
            maxPixels=1e10, bestEffort=True, tileScale=4
        ).getInfo() or {}
        total_stats = pixel_area.updateMask(valid_all).reduceRegion(
            reducer=ee.Reducer.sum(), geometry=region, scale=30,
            maxPixels=1e10, bestEffort=True, tileScale=4
        ).getInfo() or {}
        region_stats = pixel_area.reduceRegion(
            reducer=ee.Reducer.sum(), geometry=region, scale=30,
            maxPixels=1e10, bestEffort=True, tileScale=4
        ).getInfo() or {}
        total_km2 = float(total_stats.get("area", 0) or 0) / 1e6
        region_km2 = float(region_stats.get("area", 0) or 0) / 1e6
        no_observed_km2 = max(0.0, region_km2 - total_km2)
        stable_km2 = float(stable_stats.get("area", 0) or 0) / 1e6
        changed_km2 = max(0.0, total_km2 - stable_km2)
        distinct_classes = stack.updateMask(valid_all).reduce(ee.Reducer.countDistinct()).rename("classes_count")
        diversity_stats = distinct_classes.reduceRegion(
            reducer=ee.Reducer.mean(), geometry=region, scale=30,
            maxPixels=1e10, bestEffort=True, tileScale=4
        ).getInfo() or {}
        mean_distinct_classes = float(diversity_stats.get("classes_count", 0) or 0)

        class_codes = list(CLC_LEGEND_C4.keys())
        class_colors = [CLC_LEGEND_C4[k][1] for k in class_codes]
        sequential = list(range(1, len(class_codes) + 1))
        from_vis = first.remap(class_codes, sequential, 0).getMapId({
            "min": 0, "max": len(class_codes), "palette": ["#000000"] + class_colors
        })["tile_fetcher"].url_format
        to_vis = last.remap(class_codes, sequential, 0).getMapId({
            "min": 0, "max": len(class_codes), "palette": ["#00000000"] + class_colors
        })["tile_fetcher"].url_format
        change_vis = change_count.getMapId({
            "min": 0, "max": max(1, len(years)-1),
            "palette": ["#1f8d49", "#f1c40f", "#d4271e"]
        })["tile_fetcher"].url_format
        stable_vis = stable.selfMask().getMapId({
            "min": 1, "max": 1, "palette": ["#1f8d49"]
        })["tile_fetcher"].url_format
        changed_vis = changed.selfMask().getMapId({
            "min": 1, "max": 1, "palette": ["#d7191c"]
        })["tile_fetcher"].url_format
        diversity_vis = distinct_classes.getMapId({
            "min": 1, "max": max(2, min(26, len(years))),
            "palette": ["#ffffcc","#a1dab4","#41b6c4","#2c7fb8","#253494"]
        })["tile_fetcher"].url_format
        return {
            "status": "success", "source": "MapBiomas Perú Colección 4",
            "asset_id": MAPBIOMAS_PERU_C4, "resolution_m": 30,
            "year_start": anio_ini, "year_end": anio_fin,
            "years_analyzed": len(years), "total_area_km2": round(total_km2, 4), "no_observed_km2": round(no_observed_km2, 4),
            "stable_area_km2": round(stable_km2, 4),
            "changed_area_km2": round(changed_km2, 4),
            "stable_percent": round((stable_km2 / total_km2 * 100) if total_km2 else 0, 2),
            "changed_percent": round((changed_km2 / total_km2 * 100) if total_km2 else 0, 2),
            "mean_distinct_classes": round(mean_distinct_classes, 3),
            "classes_start": area_from, "classes_end": area_to,
            "transitions": transitions,
            "class_codes": class_codes, "class_labels": [CLC_LEGEND_C4[k][0] for k in class_codes],
            "class_colors": class_colors,
            "quality_control": {
                "legend_classes_available": len(class_codes),
                "classes_observed_start": len(area_from),
                "classes_observed_end": len(area_to),
                "valid_area_km2": round(total_km2, 4),
                "no_observation_area_km2": round(no_observed_km2, 4),
                "valid_area_percent": round((total_km2 / region_km2 * 100) if region_km2 else 0, 2),
                "area_basis": "Píxeles con clasificación válida en todos los años del intervalo; excluye NoData y código 27."
            },
            "start_tile_url": from_vis, "end_tile_url": to_vis,
            "change_count_tile_url": change_vis,
            "stable_tile_url": stable_vis, "changed_tile_url": changed_vis,
            "class_diversity_tile_url": diversity_vis,
            "methodology": "MapBiomas Perú Colección 4: clasificaciones anuales Landsat a 30 m; comparación de clases, conteo de cambios por píxel, áreas estables y matriz de transición."
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



def _clc_export_layers(datos):
    """Construye las capas oficiales MapBiomas y métricas para exportación."""
    if not GEE_CONECTADO:
        raise RuntimeError("Google Earth Engine no está autenticado.")
    year_start = int(datos.anio)
    year_end = int(datos.geometria.get("_anio_final", year_start))
    if year_start < 1985 or year_end > 2025 or year_start >= year_end:
        raise ValueError("CLC MapBiomas Colección 4 requiere un intervalo válido entre 1985 y 2025.")
    geo = dict(datos.geometria)
    geo.pop("_anio_final", None)
    region = ee.Geometry(geo)
    years = list(range(year_start, year_end + 1))
    band_names = ["classification_" + str(y) for y in years]
    stack = ee.Image(MAPBIOMAS_PERU_C4).select(band_names).clip(region)
    valid = stack.gt(0).And(stack.neq(27)).reduce(ee.Reducer.min()).eq(1)
    first = stack.select(band_names[0]).rename("class_start").updateMask(valid)
    last = stack.select(band_names[-1]).rename("class_end").updateMask(valid)
    annual_changes = []
    for i in range(len(band_names) - 1):
        annual_changes.append(
            stack.select(band_names[i]).neq(stack.select(band_names[i + 1]))
            .rename("change").updateMask(valid)
        )
    changes = ee.ImageCollection.fromImages(annual_changes).sum().rename("change_count").updateMask(valid)
    transition = first.multiply(1000).add(last).rename("transition_code").updateMask(valid)
    stable = changes.eq(0).rename("stable").updateMask(valid)
    distinct_classes = stack.updateMask(valid).reduce(ee.Reducer.countDistinct()).rename("classes_count")
    area = ee.Image.pixelArea()
    total = area.updateMask(valid).reduceRegion(
        ee.Reducer.sum(), region, 30, maxPixels=1e10, bestEffort=True, tileScale=4
    ).getInfo() or {}
    region_area = area.reduceRegion(
        ee.Reducer.sum(), region, 30, maxPixels=1e10, bestEffort=True, tileScale=4
    ).getInfo() or {}
    stable_area = area.updateMask(stable).reduceRegion(
        ee.Reducer.sum(), region, 30, maxPixels=1e10, bestEffort=True, tileScale=4
    ).getInfo() or {}
    total_km2 = float(total.get("area", 0) or 0) / 1e6
    region_km2 = float(region_area.get("area", 0) or 0) / 1e6
    stable_km2 = float(stable_area.get("area", 0) or 0) / 1e6
    start_areas = pixel_area_grouped(first, region)
    end_areas = pixel_area_grouped(last, region)
    trans_result = area.rename("area").addBands(transition).reduceRegion(
        ee.Reducer.sum().group(groupField=1, groupName="transition_code"),
        region, 30, maxPixels=1e10, bestEffort=True, tileScale=4
    ).getInfo() or {}
    transitions = []
    for item in trans_result.get("groups", []):
        code = int(item["transition_code"])
        origin, destination = code // 1000, code % 1000
        transitions.append({
            "from_code": origin, "to_code": destination,
            "from_class": CLC_LEGEND_C4.get(origin, ("Clase " + str(origin), ""))[0],
            "to_class": CLC_LEGEND_C4.get(destination, ("Clase " + str(destination), ""))[0],
            "area_km2": float(item["sum"]) / 1e6,
            "changed": origin != destination
        })
    transitions.sort(key=lambda x: x["area_km2"], reverse=True)
    distinct_mean = distinct_classes.reduceRegion(
        ee.Reducer.mean(), region, 30, maxPixels=1e10, bestEffort=True, tileScale=4
    ).getInfo() or {}
    return {
        "region": region, "years": years, "stack": stack, "valid": valid,
        "first": first, "last": last, "changes": changes, "transition": transition,
        "stable": stable, "distinct_classes": distinct_classes,
        "total_km2": total_km2, "region_km2": region_km2,
        "stable_km2": stable_km2, "changed_km2": max(0, total_km2-stable_km2),
        "no_observed_km2": max(0, region_km2-total_km2),
        "classes_count_mean": float(distinct_mean.get("classes_count", 0) or 0),
        "start_areas": start_areas, "end_areas": end_areas,
        "transitions": transitions
    }


def pixel_area_grouped(class_image, region):
    result = ee.Image.pixelArea().rename("area").addBands(class_image.rename("class")).reduceRegion(
        reducer=ee.Reducer.sum().group(groupField=1, groupName="class"),
        geometry=region, scale=30, maxPixels=1e10, bestEffort=True, tileScale=4
    ).getInfo() or {}
    out = {}
    for item in result.get("groups", []):
        code = int(item["class"])
        legend = CLC_LEGEND_C4.get(code, ("Clase " + str(code), "#808080"))
        out[str(code)] = {"area_km2": float(item["sum"])/1e6, "label": legend[0], "color": legend[1]}
    return out


@app.post("/clc-descargar-geotiff")
def clc_descargar_geotiff(datos: ConsultaMapa):
    """Exporta un GeoTIFF multibanda de CLC y métricas de cambio a 30 m."""
    try:
        result = _clc_export_layers(datos)
        export_image = ee.Image.cat([
            result["first"], result["last"], result["transition"],
            result["changes"], result["stable"].toByte(),
            result["distinct_classes"].toByte()
        ]).toInt32().rename([
            "CLC_inicio_" + str(result["years"][0]),
            "CLC_final_" + str(result["years"][-1]),
            "codigo_transicion_inicio_x_1000_mas_final",
            "numero_cambios_entre_anios",
            "area_estable_1_si_0_no",
            "numero_clases_distintas_en_intervalo"
        ]).clip(result["region"])
        url = export_image.getDownloadURL({
            "name": "GEOVISOR_PERU_CLC_" + str(result["years"][0]) + "_" + str(result["years"][-1]),
            "scale": 30, "region": result["region"], "format": "GEO_TIFF",
            "filePerBand": False
        })
        response = requests.get(url, timeout=180)
        response.raise_for_status()
        if not response.content[:4] in (b"II*\x00", b"MM\x00*"):
            raise RuntimeError("Earth Engine no devolvió un GeoTIFF válido. Reduce el tamaño del área de estudio e inténtalo nuevamente.")
        return StreamingResponse(
            io.BytesIO(response.content), media_type="image/tiff",
            headers={"Content-Disposition": "attachment; filename=GEOVISOR_PERU_CLC_" + str(result["years"][0]) + "_" + str(result["years"][-1]) + ".tif"}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/clc-descargar-csv")
def clc_descargar_csv(datos: ConsultaMapa):
    """Exporta tablas completas de áreas por clase y transiciones a CSV UTF-8."""
    try:
        r = _clc_export_layers(datos)
        out = io.StringIO()
        import csv
        writer = csv.writer(out, delimiter=";")
        writer.writerow(["GEOVISOR PERU - MAPBIOMAS PERU COLECCION 4"])
        writer.writerow(["anio_inicio",r["years"][0],"anio_final",r["years"][-1],"resolucion_m",30])
        writer.writerow([])
        writer.writerow(["TIPO","CODIGO_INICIAL","CLASE_INICIAL","CODIGO_FINAL","CLASE_FINAL","AREA_KM2","AREA_INICIAL_KM2","AREA_FINAL_KM2","VARIACION_KM2"])
        codes = sorted(set(r["start_areas"]) | set(r["end_areas"]))
        for code in codes:
            a = r["start_areas"].get(code,{}).get("area_km2",0)
            b = r["end_areas"].get(code,{}).get("area_km2",0)
            label = r["end_areas"].get(code,r["start_areas"].get(code,{})).get("label","Clase "+code)
            writer.writerow(["CLASE",code,label,"","",round(b,6),round(a,6),round(b,6),round(b-a,6)])
        for t in r["transitions"]:
            writer.writerow(["TRANSICION",t["from_code"],t["from_class"],t["to_code"],t["to_class"],
                             round(t["area_km2"],6),"","",""])
        writer.writerow([])
        writer.writerow(["INDICADOR","VALOR"])
        writer.writerow(["area_poligono_km2",round(r["region_km2"],6)])
        writer.writerow(["area_observada_km2",round(r["total_km2"],6)])
        writer.writerow(["area_no_observada_km2",round(r["no_observed_km2"],6)])
        writer.writerow(["area_estable_km2",round(r["stable_km2"],6)])
        writer.writerow(["area_cambiada_km2",round(r["changed_km2"],6)])
        writer.writerow(["promedio_clases_distintas_por_pixel",round(r["classes_count_mean"],4)])
        content = ("\ufeff" + out.getvalue()).encode("utf-8")
        return StreamingResponse(io.BytesIO(content),media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":"attachment; filename=DATOS_CLC_MAPBIOMAS_"+str(r["years"][0])+"_"+str(r["years"][-1])+".csv"})
    except Exception as e:
        raise HTTPException(status_code=500,detail=str(e))


@app.post("/clc-descargar-pdf")
def clc_descargar_pdf(datos: ConsultaMapa):
    """Informe cartográfico CLC con mapas, leyenda, estadísticas y transiciones."""
    if not REPORTLAB_DISPONIBLE:
        raise HTTPException(status_code=500, detail="ReportLab no está disponible en el servidor.")
    try:
        r = _clc_export_layers(datos)
        region, years = r["region"], r["years"]
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=34, leftMargin=34, topMargin=48, bottomMargin=44)
        page_chrome = make_page_chrome("INFORME CLC MULTITEMPORAL", "MapBiomas Perú · Colección 4")
        styles = getSampleStyleSheet()
        title = ParagraphStyle("CLCTitle", parent=styles["Title"], fontSize=19, leading=23, textColor=colors.HexColor("#123B35"), alignment=1, spaceAfter=8)
        sub = ParagraphStyle("CLCSub", parent=styles["Heading2"], fontSize=11, textColor=colors.HexColor("#176B5B"), spaceBefore=12, spaceAfter=6)
        normal = ParagraphStyle("CLCNormal", parent=styles["BodyText"], fontSize=8, leading=11, textColor=colors.HexColor("#334155"))
        cell = ParagraphStyle("CLCCell", parent=normal, fontSize=7, leading=8)
        safe = lambda v: html.escape(str(v if v is not None else "—"))
        story = [
            Paragraph("GEOVISOR PERÚ · INFORME CLC MULTITEMPORAL", title),
            Paragraph("MapBiomas Perú · Colección 4 · Cobertura y uso del suelo", normal),
            Paragraph("Periodo: <b>" + str(years[0]) + "–" + str(years[-1]) + "</b> · Resolución: <b>30 m</b> · Mapas anuales analizados: <b>" + str(len(years)) + "</b>", normal),
            Paragraph("RESUMEN EJECUTIVO", sub),
            Paragraph("Se comparan mapas anuales de cobertura y uso del suelo de MapBiomas Perú Colección 4. La estabilidad y las transiciones se calculan únicamente sobre píxeles con observación válida durante el intervalo completo; los sectores sin datos no se imputan como una clase ni se interpretan como estabilidad.", normal),
            Paragraph("1. Indicadores territoriales", sub)
        ]
        metric_rows = [[Paragraph("<b>Indicador</b>",cell),Paragraph("<b>Resultado</b>",cell)]]
        for label, value in [
            ("Área total del polígono (km²)", r["region_km2"]),
            ("Área con observación válida en todo el periodo (km²)", r["total_km2"]),
            ("Área sin observación completa (km²)", r["no_observed_km2"]),
            ("Área estable durante todo el intervalo (km²)", r["stable_km2"]),
            ("Área con al menos una transición (km²)", r["changed_km2"]),
            ("Estabilidad espacial (%)", (r["stable_km2"]/r["total_km2"]*100) if r["total_km2"] else 0),
            ("Área transformada (%)", (r["changed_km2"]/r["total_km2"]*100) if r["total_km2"] else 0),
            ("Promedio de clases distintas por píxel", r["classes_count_mean"])
        ]:
            metric_rows.append([Paragraph(safe(label),cell),Paragraph(safe(round(value,3)),cell)])
        mt = Table(metric_rows, colWidths=[330,150], repeatRows=1)
        mt.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),("PADDING",(0,0),(-1,-1),5)]))
        story.append(mt)
        class_codes = list(CLC_LEGEND_C4.keys())
        palette = [CLC_LEGEND_C4[k][1] for k in class_codes]
        sequential = list(range(1,len(class_codes)+1))
        map_specs = [
            ("Mapa 1 · Cobertura y uso al inicio ("+str(years[0])+")",r["first"]),
            ("Mapa 2 · Cobertura y uso al final ("+str(years[-1])+")",r["last"]),
            ("Mapa 3 · Número de cambios por píxel",r["changes"]),
            ("Mapa 4 · Áreas estables",r["stable"].toByte()),
            ("Mapa 5 · Áreas con al menos una transición",r["changes"].gt(0).toByte())
        ]
        story.append(Paragraph("2. Productos cartográficos", sub))
        for caption, image in map_specs:
            try:
                vis = image
                if caption.startswith("Mapa 1") or caption.startswith("Mapa 2"):
                    vis = image.remap(class_codes,sequential,0)
                    params = {"region":region,"dimensions":1500,"format":"png","min":0,"max":len(class_codes),"palette":["000000"]+palette}
                elif caption.startswith("Mapa 3"):
                    params = {"region":region,"dimensions":1500,"format":"png","min":0,"max":max(1,len(years)-1),"palette":["1f8d49","f1c40f","d4271e"]}
                elif caption.startswith("Mapa 4"):
                    params = {"region":region,"dimensions":1500,"format":"png","min":0,"max":1,"palette":["d4271e","1f8d49"]}
                else:
                    params = {"region":region,"dimensions":1500,"format":"png","min":0,"max":1,"palette":["000000","d7191c"]}
                thumb = requests.get(vis.getThumbURL(params),timeout=120)
                thumb.raise_for_status()
                bounds_coords = region.bounds().coordinates().getInfo()[0]
                min_lon = min(pt[0] for pt in bounds_coords); max_lon = max(pt[0] for pt in bounds_coords)
                min_lat = min(pt[1] for pt in bounds_coords); max_lat = max(pt[1] for pt in bounds_coords)
                mid_lat = (min_lat + max_lat) / 2
                width_km = max(0.01, (max_lon-min_lon) * 111.32 * math.cos(math.radians(mid_lat)))
                class_legend = [CLC_LEGEND_C4[k][1] for k in class_codes]
                map_year = years[-1] if "final" in caption.lower() else years[0] if "inicio" in caption.lower() else f"{years[0]}–{years[-1]}"
                story.append(PremiumMapPlate(thumb.content,caption.upper(),map_year,"Landsat / MapBiomas","30 m",
                    width_km*0.20,"Fuente: MapBiomas Perú · Colección 4 · Landsat",
                    subtitle="Cobertura y uso del suelo · análisis multitemporal del área delimitada",
                    palette=class_legend[:8]))
                story.append(Paragraph("Lectura técnica: las clases representan categorías oficiales de cobertura y uso del suelo. La comparación temporal considera píxeles observados válidamente; las áreas sin observación se reportan por separado.",normal))
                story.append(Spacer(1,8))

            except Exception as map_error:
                story.append(Paragraph("<b>" + safe(caption) + "</b> · Mapa no disponible: " + safe(map_error), normal))
        story.append(Paragraph("3. Leyenda temática MapBiomas Perú · Colección 4",sub))
        legend_rows = []
        legend_items = list(CLC_LEGEND_C4.items())
        for i in range(0,len(legend_items),2):
            row = []
            for code, item in legend_items[i:i+2]:
                row.extend([Paragraph(safe(str(code)+" · "+item[0]),cell),""])
            while len(row)<4: row.extend(["",""])
            legend_rows.append(row)
        legend_table = Table(legend_rows,colWidths=[215,25,215,25])
        legend_style=[("GRID",(0,0),(-1,-1),0.2,colors.HexColor("#dbe3ec")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("PADDING",(0,0),(-1,-1),3)]
        for row_idx in range(len(legend_items)//2+len(legend_items)%2):
            for col_idx, item_idx in enumerate([row_idx*2,row_idx*2+1]):
                if item_idx < len(legend_items):
                    legend_style.append(("BACKGROUND",(col_idx*2+1,row_idx),(col_idx*2+1,row_idx),colors.HexColor(legend_items[item_idx][1][1])))
        legend_table.setStyle(TableStyle(legend_style))
        story.append(legend_table)
        story.append(Paragraph("4. Superficie por clase: comparación inicial y final",sub))
        class_rows = [[Paragraph("<b>Clase</b>",cell),Paragraph("<b>Inicial km²</b>",cell),Paragraph("<b>Final km²</b>",cell),Paragraph("<b>Δ km²</b>",cell)]]
        all_codes = sorted(set(r["start_areas"]) | set(r["end_areas"]), key=lambda k: float(r["end_areas"].get(k,{}).get("area_km2",0)), reverse=True)
        for code in all_codes:
            a = r["start_areas"].get(code,{}).get("area_km2",0)
            b = r["end_areas"].get(code,{}).get("area_km2",0)
            label = r["end_areas"].get(code,r["start_areas"].get(code,{})).get("label","Clase "+code)
            class_rows.append([Paragraph(safe(label),cell),Paragraph(safe(round(a,3)),cell),Paragraph(safe(round(b,3)),cell),Paragraph(safe(round(b-a,3)),cell)])
        ct = Table(class_rows,colWidths=[230,80,80,80],repeatRows=1)
        ct.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#176B5B")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.3,colors.HexColor("#cbd5e1")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),("PADDING",(0,0),(-1,-1),4)]))
        story.append(ct)
        story.append(Paragraph("5. Matriz de transiciones: principales cambios",sub))
        trans_rows = [[Paragraph("<b>Clase inicial</b>",cell),Paragraph("<b>Clase final</b>",cell),Paragraph("<b>Área km²</b>",cell),Paragraph("<b>Tipo</b>",cell)]]
        for t in r["transitions"]:
            trans_rows.append([Paragraph(safe(t["from_class"]),cell),Paragraph(safe(t["to_class"]),cell),Paragraph(safe(round(t["area_km2"],4)),cell),Paragraph("Cambio" if t["changed"] else "Estable",cell)])
        tt=Table(trans_rows,colWidths=[155,155,75,75],repeatRows=1)
        tt.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#92400e")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.3,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
        story.append(tt)
        story.append(Paragraph("6. Metodología, interpretación y limitaciones",sub))
        story.append(Paragraph("Se utilizaron directamente los mapas anuales oficiales de MapBiomas Perú, Colección 4, basados en Landsat a 30 m. La metodología de la colección integra mosaicos anuales, variables espectrales, temporales, texturales y topográficas, clasificación Random Forest, posclasificación, integración y validación. Este informe realiza el análisis espacial de esos mapas para el polígono seleccionado; no reproduce ni sustituye el entrenamiento ni la validación del clasificador original. Para calcular estabilidad del intervalo se consideran únicamente píxeles con clases observadas y válidas durante todos los años seleccionados; la clase No observado se excluye de los cambios y se reporta por separado.",normal))
        story.append(Paragraph("Fuente de datos: MapBiomas Perú, Colección 4.0. Asset: "+safe(MAPBIOMAS_PERU_C4)+". Cite MapBiomas Perú y la versión de colección al reutilizar los productos.",normal))
        doc.build(story, onFirstPage=page_chrome, onLaterPages=page_chrome)
        return pdf_response(buffer, "INFORME_CLC_MAPBIOMAS_" + str(years[0]) + "_" + str(years[-1]) + ".pdf")
    except Exception as e:
        raise HTTPException(status_code=500,detail=str(e))



@app.post("/premium-map-tiles")
def premium_map_tiles(datos: ConsultaMapa):
    """Devuelve capas cartográficas de inicio, final y diferencia para el análisis espectral."""
    try:
        geo = dict(datos.geometria)
        year_end = int(geo.pop("_anio_final", datos.anio))
        year_start = int(datos.anio)
        region = ee.Geometry(geo)
        base_start = obtener_imagen_por_año(year_start, region, datos.satelite, datos.nubosidad_max)
        base_end = obtener_imagen_por_año(year_end, region, datos.satelite, datos.nubosidad_max)
        image_start = calcular_todos_los_indices(base_start, datos.indice, year_start, datos.satelite).clip(region)
        image_end = calcular_todos_los_indices(base_end, datos.indice, year_end, datos.satelite).clip(region)
        palette, vmin, vmax = obtener_paleta_y_rangos(datos.indice)
        start_tile = image_start.getMapId({"min":vmin,"max":vmax,"palette":palette})["tile_fetcher"].url_format
        end_tile = image_end.getMapId({"min":vmin,"max":vmax,"palette":palette})["tile_fetcher"].url_format
        delta_tile = None
        if year_start != year_end:
            delta = image_end.subtract(image_start).rename("delta")
            delta_tile = delta.getMapId({"min":-0.3,"max":0.3,"palette":["b91c1c","f8fafc","15803d"]})["tile_fetcher"].url_format
        return {"status":"success","year_start":year_start,"year_end":year_end,
                "start_tile_url":start_tile,"end_tile_url":end_tile,
                "delta_tile_url":delta_tile,"index":datos.indice}
    except Exception as e:
        raise HTTPException(status_code=500,detail=str(e))


@app.post("/descargar-geotiff")
def descargar_geotiff_indice(datos: ConsultaMapa):
    """Exporta el raster del índice seleccionado a GeoTIFF, conservando la máscara."""
    try:
        region = ee.Geometry(datos.geometria)
        base = obtener_imagen_por_año(datos.anio, region, datos.satelite, datos.nubosidad_max)
        image = calcular_todos_los_indices(base, datos.indice, datos.anio, datos.satelite).rename(datos.indice).clip(region)
        url = image.getDownloadURL({
            "name": "GEOVISOR_PERU_" + datos.indice + "_" + str(datos.anio),
            "scale": int(base.get("scale_m").getInfo() or 30),
            "region": region, "format": "GEO_TIFF", "filePerBand": False
        })
        response = requests.get(url,timeout=180)
        response.raise_for_status()
        if response.content[:4] not in (b"II*\x00",b"MM\x00*"):
            raise RuntimeError("Earth Engine no devolvió un GeoTIFF válido. Reduce el área de estudio.")
        return StreamingResponse(io.BytesIO(response.content),media_type="image/tiff",
            headers={"Content-Disposition":"attachment; filename=GEOVISOR_PERU_"+datos.indice+"_"+str(datos.anio)+".tif"})
    except Exception as e:
        raise HTTPException(status_code=500,detail=str(e))


@app.post("/descargar-png")
def descargar_mapa_png(datos: ConsultaMapa):
    """Entrega un mapa PNG renderizado por Earth Engine; no depende de capturas del navegador."""
    try:
        region = ee.Geometry(datos.geometria)
        base = obtener_imagen_por_año(datos.anio, region, datos.satelite, datos.nubosidad_max)
        indice = calcular_todos_los_indices(base, datos.indice, datos.anio, datos.satelite).clip(region)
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
    final_stats = {}
    initial_stats = {}
    try:
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=38, leftMargin=38, topMargin=48, bottomMargin=45)
        story = []
        styles = getSampleStyleSheet()
        page_chrome = make_page_chrome("INFORME TÉCNICO · ANÁLISIS ESPACIAL", "Laboratorio de análisis espacial")
        title = ParagraphStyle("GeoTitle", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=21, leading=25, alignment=1, textColor=colors.HexColor("#123B35"), spaceAfter=8)
        sub = ParagraphStyle("GeoSub", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=11, textColor=colors.HexColor("#176B5B"), spaceBefore=13, spaceAfter=7)
        normal = ParagraphStyle("GeoNormal", parent=styles["BodyText"], fontName="Helvetica", fontSize=8.5, leading=12, textColor=colors.HexColor("#334155"))
        cell = ParagraphStyle("GeoCell", parent=normal, fontSize=7.5, leading=9)
        story.append(Paragraph("GEOVISOR PERÚ — INFORME TÉCNICO DE ANÁLISIS ESPACIAL", title))
        safe = lambda value: html.escape(str(value if value is not None else "—"))
        def safe_number(value, digits=3):
            try:
                number = float(value)
                return safe(round(number, digits)) if math.isfinite(number) else "No disponible"
            except (TypeError, ValueError, OverflowError):
                return "No disponible"
        story.append(Paragraph(f"<b>Área:</b> {safe(datos.departamento)} / {safe(datos.provincia)} / {safe(datos.distrito)}", normal))
        story.append(Paragraph(f"<b>Índice:</b> {safe(datos.indice.upper())} &nbsp;&nbsp; <b>Periodo:</b> {datos.anio}–{datos.anio_final or datos.anio} &nbsp;&nbsp; <b>Sensor:</b> {safe(datos.satelite)}", normal))
        all_results = datos.resultados if isinstance(datos.resultados, dict) else {}
        final_candidate = all_results.get("final", all_results)
        initial_candidate = all_results.get("inicio", {})
        final_stats = final_candidate if isinstance(final_candidate, dict) else {}
        initial_stats = initial_candidate if isinstance(initial_candidate, dict) else {}
        story.append(Paragraph("RESUMEN EJECUTIVO", sub))
        try:
            area_exec = float(final_stats.get("area_km2")) if final_stats.get("area_km2") is not None else None
        except (TypeError, ValueError):
            area_exec = None
        try:
            delta_exec = float(final_stats.get("val_prom")) - float(initial_stats.get("val_prom")) if initial_stats and final_stats.get("val_prom") is not None and initial_stats.get("val_prom") is not None else None
        except (TypeError, ValueError):
            delta_exec = None
        executive = (f"Se evaluó <b>{safe(datos.indice.upper())}</b> en el área delimitada para el periodo <b>{datos.anio}–{datos.anio_final or datos.anio}</b>. "
                     + (f"El área reportada es <b>{area_exec:,.3f} km²</b>. " if area_exec is not None else "El área no fue devuelta por el servicio estadístico. ")
                     + (f"La diferencia entre las medias inicial y final es <b>{delta_exec:+.5f}</b>. " if delta_exec is not None else "")
                     + "La interpretación depende del índice, sensor, máscara de calidad y cobertura espacial válida.")
        story.append(Paragraph(executive, normal))
        story.append(Paragraph("1. Resultados estadísticos", sub))
        rows = [[Paragraph("<b>Indicador</b>", cell), Paragraph("<b>Resultado</b>", cell)]]
        labels = [("Área analizada (km²)", "area_km2"), ("Media", "val_prom"), ("Mediana", "val_median"),
                  ("Desviación estándar", "val_std"), ("Mínimo", "val_min"), ("Máximo", "val_max"),
                  ("Percentil 25", "val_p25"), ("Percentil 75", "val_p75"), ("Píxeles válidos", "pixel_count"),
                  ("Escenas utilizadas", "scene_count")]
        if initial_stats:
            rows.append([Paragraph("Media del año inicial", cell), Paragraph(safe(initial_stats.get("val_prom", "No disponible")), cell)])
            rows.append([Paragraph("Media del año final", cell), Paragraph(safe(final_stats.get("val_prom", "No disponible")), cell)])
            try:
                delta_mean = float(final_stats.get("val_prom")) - float(initial_stats.get("val_prom"))
                rows.append([Paragraph("Cambio absoluto de la media", cell), Paragraph(safe(round(delta_mean, 5)), cell)])
            except (TypeError, ValueError):
                pass
        for label, key in labels:
            rows.append([Paragraph(label, cell), Paragraph(safe(final_stats.get(key, "No disponible")), cell)])
        table = Table(rows, colWidths=[260, 240], repeatRows=1)
        table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),
            ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),
            ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),
            ("VALIGN",(0,0),(-1,-1),"MIDDLE"),("PADDING",(0,0),(-1,-1),5)]))
        story.append(table)
        story.append(Paragraph("2. Evolución temporal", sub))
        serie = datos.serie_temporal or []
        if serie:
            valid_series = []
            for point in serie:
                try:
                    yy, vv = int(point.get("anio")), float(point.get("media"))
                    if math.isfinite(vv):
                        valid_series.append((yy, vv))
                except (TypeError, ValueError):
                    continue
            if valid_series:
                valid_series.sort(key=lambda item: item[0])
                ys = [item[0] for item in valid_series]
                vs = [item[1] for item in valid_series]
                mean_v = sum(vs) / len(vs)
                mean_y = sum(ys) / len(ys)
                denom = sum((y - mean_y) ** 2 for y in ys)
                ols_slope = sum((y - mean_y) * (v - mean_v) for y, v in valid_series) / denom if denom else None
                pair_slopes = sorted((valid_series[j][1] - valid_series[i][1]) / (valid_series[j][0] - valid_series[i][0])
                                     for i in range(len(valid_series)) for j in range(i + 1, len(valid_series))
                                     if valid_series[j][0] != valid_series[i][0])
                sen_slope = ((pair_slopes[len(pair_slopes)//2] if len(pair_slopes)%2 else
                              (pair_slopes[len(pair_slopes)//2-1] + pair_slopes[len(pair_slopes)//2])/2)
                             if pair_slopes else None)
                kendall_s = sum((1 if valid_series[j][1] > valid_series[i][1] else -1 if valid_series[j][1] < valid_series[i][1] else 0)
                                for i in range(len(valid_series)) for j in range(i + 1, len(valid_series)))
                pairs = len(valid_series) * (len(valid_series)-1) // 2
                tau = kendall_s / pairs if pairs else None
                trend_rows = [[Paragraph("<b>Estadístico descriptivo</b>",cell),Paragraph("<b>Valor</b>",cell)],
                              [Paragraph("Pendiente OLS anual",cell),Paragraph(safe(round(ols_slope,6)) if ols_slope is not None else "N/D",cell)],
                              [Paragraph("Pendiente de Sen anual",cell),Paragraph(safe(round(sen_slope,6)) if sen_slope is not None else "N/D",cell)],
                              [Paragraph("Kendall τ",cell),Paragraph(safe(round(tau,4)) if tau is not None else "N/D",cell)],
                              [Paragraph("Años con valor válido",cell),Paragraph(str(len(valid_series)),cell)]]
                trend_table = Table(trend_rows,colWidths=[260,240],repeatRows=1)
                trend_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
                story.append(trend_table)
                story.append(Paragraph("OLS, Sen y Kendall τ son descriptores de tendencia; no se calcula significancia estadística ni se demuestra causalidad o atribución.", normal))
                if len(valid_series) > 1:
                    chart = Drawing(500, 150)
                    vmin, vmax = min(vs), max(vs)
                    span = vmax - vmin or 1.0
                    left, bottom, width, height = 38, 28, 430, 95
                    chart.add(Line(left,bottom,left+width,bottom,strokeColor=colors.HexColor("#94a3b8")))
                    chart.add(Line(left,bottom,left,bottom+height,strokeColor=colors.HexColor("#94a3b8")))
                    pts = [(left+(y-ys[0])/(ys[-1]-ys[0] or 1)*width,bottom+(v-vmin)/span*height) for y,v in valid_series]
                    for k in range(1,len(pts)):
                        chart.add(Line(pts[k-1][0],pts[k-1][1],pts[k][0],pts[k][1],strokeColor=colors.HexColor("#0f766e"),strokeWidth=2))
                    for x,y in pts:
                        chart.add(Rect(x-2,y-2,4,4,fillColor=colors.HexColor("#1d4ed8"),strokeColor=None))
                    chart.add(String(left,bottom-14,str(ys[0]),fontSize=7,fillColor=colors.HexColor("#475569")))
                    chart.add(String(left+width-18,bottom-14,str(ys[-1]),fontSize=7,fillColor=colors.HexColor("#475569")))
                    story.append(chart)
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

        story.append(Paragraph("4. Indicadores ambientales y medias multíndice", sub))
        metric_rows = [[Paragraph("<b>Indicador</b>",cell),Paragraph("<b>Valor</b>",cell),Paragraph("<b>Fuente / interpretación</b>",cell)]]
        metrics = datos.indicadores or {}
        for label,key,source in [
            ("Temperatura media anual (°C)","temperature_c","ERA5-Land · temperatura del aire a 2 m"),
            ("Precipitación anual (mm)","precipitation_mm","CHIRPS · acumulado anual"),
            ("Productividad primaria neta (kg C/ha/año)","npp_kg_c_ha_year","MODIS MOD17 · no es stock de carbono"),
            ("Estabilidad temporal (0–1)","stability_index","Coeficiente de variación · proxy"),
            ("Recuperación relativa","resilience_proxy","Respecto al mínimo de la serie · proxy"),
            ("Estrés vegetal (0–1)","vegetation_stress_proxy","Proxy derivado del índice")
        ]:
            value=metrics.get(key)
            metric_rows.append([Paragraph(label,cell),Paragraph(safe_number(value,3),cell),Paragraph(source,cell)])
        for key,value in (datos.indices or {}).items():
            metric_rows.append([Paragraph("Media espacial "+safe(key),cell),Paragraph(safe_number(value,5),cell),Paragraph("Promedio de píxeles válidos en el área",cell)])
        mt=Table(metric_rows,colWidths=[175,95,195],repeatRows=1)
        mt.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#176B5B")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#F3F7F6")]),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#D5E0DD")),("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),6),("RIGHTPADDING",(0,0),(-1,-1),6),("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5)]))
        story.append(mt)
        story.append(Paragraph("5. Mapas del análisis", sub))
        try:
            region = ee.Geometry(datos.geometria)
            paleta, vmin, vmax = obtener_paleta_y_rangos(datos.indice)
            years_for_maps = [int(datos.anio)]
            if datos.anio_final and int(datos.anio_final) != int(datos.anio):
                years_for_maps.append(int(datos.anio_final))
            for year in years_for_maps:
                base_map = obtener_imagen_por_año(year, region, datos.satelite, datos.nubosidad_max)
                index_map = calcular_todos_los_indices(base_map, datos.indice, year, datos.satelite).clip(region)
                thumb_url = index_map.getThumbURL({"region": region, "dimensions": 1400, "format": "png", "min": vmin, "max": vmax, "palette": paleta})
                thumb_response = requests.get(thumb_url, timeout=90)
                thumb_response.raise_for_status()
                bounds_coords = region.bounds().coordinates().getInfo()[0]
                min_lon = min(pt[0] for pt in bounds_coords); max_lon = max(pt[0] for pt in bounds_coords)
                min_lat = min(pt[1] for pt in bounds_coords); max_lat = max(pt[1] for pt in bounds_coords)
                mid_lat = (min_lat + max_lat) / 2
                width_km = max(0.01, (max_lon-min_lon) * 111.32 * math.cos(math.radians(mid_lat)))
                scale_m = final_stats.get("scale_m") or (10 if "Sentinel" in str(datos.satelite) else 30)
                story.append(PremiumMapPlate(thumb_response.content,f"ÍNDICE {safe(datos.indice).upper()} · MAPA TEMÁTICO",
                    year,datos.satelite,f"{scale_m} m nominales",width_km*0.20,
                    "Fuente: composiciones satelitales procesadas con Google Earth Engine",
                    subtitle=f"Área delimitada · periodo {datos.anio}–{datos.anio_final or datos.anio}",
                    palette=paleta,value_range=f"{vmin} a {vmax}"))
                story.append(Paragraph(_technical_index_note(datos.indice),normal))
                story.append(Spacer(1,10))
            if len(years_for_maps) == 2:
                ini, fin = years_for_maps
                idx_ini = calcular_todos_los_indices(obtener_imagen_por_año(ini, region, datos.satelite, datos.nubosidad_max), datos.indice, ini, datos.satelite)
                idx_fin = calcular_todos_los_indices(obtener_imagen_por_año(fin, region, datos.satelite, datos.nubosidad_max), datos.indice, fin, datos.satelite)
                delta = idx_fin.subtract(idx_ini).rename("cambio").clip(region)
                change_url = delta.getThumbURL({"region": region, "dimensions": 1400, "format": "png", "min": -0.3, "max": 0.3, "palette": ["#b91c1c", "#f8fafc", "#15803d"]})
                change_response = requests.get(change_url, timeout=90)
                change_response.raise_for_status()
                bounds_coords = region.bounds().coordinates().getInfo()[0]
                min_lon = min(pt[0] for pt in bounds_coords); max_lon = max(pt[0] for pt in bounds_coords)
                min_lat = min(pt[1] for pt in bounds_coords); max_lat = max(pt[1] for pt in bounds_coords)
                mid_lat = (min_lat + max_lat) / 2
                width_km = max(0.01, (max_lon-min_lon) * 111.32 * math.cos(math.radians(mid_lat)))
                story.append(PremiumMapPlate(change_response.content,f"CAMBIO DEL ÍNDICE · {fin} MENOS {ini}",
                    f"{ini}–{fin}",datos.satelite,f"{final_stats.get('scale_m') or 30} m nominales",width_km*0.20,
                    "Fuente: composiciones satelitales procesadas con Google Earth Engine",
                    subtitle="Diferencia entre fechas · rojo: disminución relativa · verde: aumento relativo",
                    palette=["#b91c1c","#f8fafc","#15803d"],value_range="−0.30 a +0.30"))
                story.append(Paragraph("La diferencia representa el valor final menos el inicial. Los tonos describen el signo de la variación del índice; no deben traducirse automáticamente en pérdida o ganancia de cobertura sin validación temática.",normal))
        except Exception as map_error:
            story.append(Paragraph("No fue posible adjuntar las vistas cartográficas: " + safe(map_error), normal))
        story.append(Paragraph("6. Gráficos del análisis", sub))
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
        story.append(Paragraph("7. Control de calidad y trazabilidad", sub))
        quality_rows = [[Paragraph("<b>Control</b>",cell),Paragraph("<b>Resultado</b>",cell)]]
        for label, key in [("Píxeles válidos","pixel_count"),("Escenas utilizadas","scene_count"),("Área evaluada (km²)","area_km2")]:
            value = final_stats.get(key)
            quality_rows.append([Paragraph(label,cell),Paragraph(safe(value if value is not None else "No informado"),cell)])
        fallback = final_stats.get("cloud_filter_fallback")
        quality_rows.append([Paragraph("Relajación del filtro de nubosidad",cell),Paragraph("Sí" if fallback else ("No" if fallback is False else "No informado"),cell)])
        quality_table=Table(quality_rows,colWidths=[260,240],repeatRows=1)
        quality_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#176B5B")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
        story.append(quality_table)
        story.append(Paragraph("8. Metodología, fuentes y limitaciones", sub))
        story.append(Paragraph("Los resultados corresponden a composiciones anuales de imágenes satelitales según disponibilidad del sensor, con máscaras de calidad y cálculo del índice seleccionado. La comparación se calcula como valor final menos inicial. Las clases representan variación del índice; no equivalen automáticamente a pérdida o ganancia de cobertura forestal. Las áreas sin observación válida se mantienen como NoData y no se interpretan como cero. La escala de cálculo no incrementa la resolución nativa de los insumos.", normal))
        story.append(Paragraph("Parámetros: " + safe(datos.satelite) + " · nubosidad máxima configurada: " + safe(datos.nubosidad_max) + "% · periodo: " + safe(datos.anio) + "–" + safe(datos.anio_final or datos.anio) + ". Generación UTC: " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), normal))
        doc.build(story, onFirstPage=page_chrome, onLaterPages=page_chrome)
        return pdf_response(buffer, f"INFORME_{datos.indice.upper()}_{datos.anio}_{datos.anio_final or datos.anio}.pdf")
    except Exception as e:
        logging.exception("Fallo en informe PDF completo; se intentará generar un PDF de respaldo sin mapas.")
        try:
            fallback_results = datos.resultados if isinstance(datos.resultados, dict) else {}
            fallback_final = fallback_results.get("final", fallback_results)
            fallback_initial = fallback_results.get("inicio", {})
            fallback_final = fallback_final if isinstance(fallback_final, dict) else {}
            fallback_initial = fallback_initial if isinstance(fallback_initial, dict) else {}
            fallback_buffer = io.BytesIO()
            fallback_doc = SimpleDocTemplate(fallback_buffer, pagesize=A4, rightMargin=38, leftMargin=38, topMargin=48, bottomMargin=45)
            fallback_styles = getSampleStyleSheet()
            fallback_title = ParagraphStyle("FallbackTitle", parent=fallback_styles["Title"], fontName="Helvetica-Bold", fontSize=17, leading=21, alignment=1, textColor=colors.HexColor("#123B35"), spaceAfter=10)
            fallback_normal = ParagraphStyle("FallbackNormal", parent=fallback_styles["BodyText"], fontName="Helvetica", fontSize=8.5, leading=12, textColor=colors.HexColor("#334155"))
            fallback_cell = ParagraphStyle("FallbackCell", parent=fallback_normal, fontSize=8, leading=10)
            esc = lambda value: html.escape(str(value if value is not None else "No disponible"))[:500]
            fallback_story = [
                Paragraph("GEOVISOR PERÚ — INFORME CIENTÍFICO DE RESPALDO", fallback_title),
                Paragraph("<b>Área:</b> " + esc(datos.departamento) + " / " + esc(datos.provincia) + " / " + esc(datos.distrito), fallback_normal),
                Paragraph("<b>Índice:</b> " + esc(datos.indice).upper() + " &nbsp; <b>Periodo:</b> " + esc(datos.anio) + "–" + esc(datos.anio_final or datos.anio) + " &nbsp; <b>Sensor:</b> " + esc(datos.satelite), fallback_normal),
                Paragraph("El generador cartográfico completo encontró un error. Se conserva este informe de respaldo con los indicadores, estadísticas y observaciones temporales recibidas; no se recalculan ni se inventan valores.", fallback_normal),
                Spacer(1, 8),
                Paragraph("1. Estadísticas disponibles", fallback_styles["Heading2"])
            ]
            stat_rows = [[Paragraph("<b>Indicador</b>", fallback_cell), Paragraph("<b>Valor</b>", fallback_cell)]]
            for label, key in [("Área (km²)","area_km2"),("Media","val_prom"),("Mediana","val_median"),("Desviación estándar","val_std"),("Mínimo","val_min"),("Máximo","val_max"),("Píxeles válidos","pixel_count"),("Escenas utilizadas","scene_count")]:
                value = fallback_final.get(key)
                stat_rows.append([Paragraph(label, fallback_cell), Paragraph(esc(value), fallback_cell)])
            if fallback_initial:
                stat_rows.append([Paragraph("Media inicial", fallback_cell), Paragraph(esc(fallback_initial.get("val_prom")), fallback_cell)])
            fallback_table = Table(stat_rows, colWidths=[250,250], repeatRows=1)
            fallback_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#14532d")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),("PADDING",(0,0),(-1,-1),5)]))
            fallback_story.append(fallback_table)
            fallback_story.append(Spacer(1, 8))
            fallback_story.append(Paragraph("2. Indicadores ambientales y espectrales", fallback_styles["Heading2"]))
            metric_rows = [[Paragraph("<b>Indicador</b>", fallback_cell), Paragraph("<b>Valor</b>", fallback_cell)]]
            for group in (datos.indicadores or {}, datos.indices or {}):
                if isinstance(group, dict):
                    for key, value in group.items():
                        if value is not None and not isinstance(value, (dict, list)):
                            metric_rows.append([Paragraph(esc(key), fallback_cell), Paragraph(esc(value), fallback_cell)])
            metric_table = Table(metric_rows, colWidths=[250,250], repeatRows=1)
            metric_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#176B5B")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f8fafc")]),("PADDING",(0,0),(-1,-1),5)]))
            fallback_story.append(metric_table)
            fallback_story.append(Spacer(1, 8))
            fallback_story.append(Paragraph("3. Serie temporal recibida", fallback_styles["Heading2"]))
            series_rows = [[Paragraph("<b>Año</b>", fallback_cell), Paragraph("<b>Media</b>", fallback_cell)]]
            for point in (datos.serie_temporal or []):
                if isinstance(point, dict):
                    series_rows.append([Paragraph(esc(point.get("anio")), fallback_cell), Paragraph(esc(point.get("media")), fallback_cell)])
            series_table = Table(series_rows, colWidths=[150,200], repeatRows=1)
            series_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#1e3a8a")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#cbd5e1")),("PADDING",(0,0),(-1,-1),4)]))
            fallback_story.append(series_table)
            fallback_story.append(Spacer(1, 8))
            fallback_story.append(Paragraph("Nota técnica: este archivo es una salida de contingencia sin mapas. Los valores proceden de las respuestas del análisis y deben interpretarse considerando sensor, resolución, cobertura válida y calidad de observación.", fallback_normal))
            fallback_chrome = make_page_chrome("INFORME CIENTÍFICO DE RESPALDO", "Laboratorio de análisis espacial · salida de contingencia")
            fallback_doc.build(fallback_story, onFirstPage=fallback_chrome, onLaterPages=fallback_chrome)
            return pdf_response(fallback_buffer, f"INFORME_RESPALDO_{datos.indice.upper()}_{datos.anio}_{datos.anio_final or datos.anio}.pdf")
        except Exception as fallback_error:
            logging.exception("También falló el generador PDF de respaldo.")
            raise HTTPException(status_code=500, detail="Falló la generación del informe completo y del PDF de respaldo: " + str(fallback_error))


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
        
        respuesta_gee = requests.get(url_shp_gee, timeout=90)
        respuesta_gee.raise_for_status()
        if not respuesta_gee.content.startswith(b"PK"):
            raise RuntimeError("Google Earth Engine no devolvió un ZIP SHP válido.")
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


# Módulo adicional aislado: análisis multicriterio del Laboratorio Premium.
from amc_api import router as amc_router
app.include_router(amc_router)
