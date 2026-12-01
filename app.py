# -*- coding: utf-8 -*-
"""
Descarga SAT - varios RFC
-------------------------
App local: corre en esta computadora y se usa desde el navegador
(http://127.0.0.1). Dos formas de acceso por contribuyente:
  * e.firma  -> Web Service oficial de Descarga Masiva del SAT (v1.5)
  * RFC y contraseña (CIEC) -> portal de CFDI del SAT, con captcha
Nada sale de esta PC salvo las peticiones que van directo al SAT.
"""
import base64
import calendar
import csv
import io
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
import webbrowser
import zipfile
from collections import deque
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lxml import etree

import portal

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATOS = os.path.join(APP_DIR, "datos")
EFIRMAS = os.path.join(DATOS, "efirmas")
CONFIG = os.path.join(DATOS, "config.json")
SOLICITUDES = os.path.join(DATOS, "solicitudes.json")
BITACORA = os.path.join(DATOS, "bitacora.log")
SERVICIO_LLAVERO = "DescargaMasivaSAT"
TOKEN = secrets.token_urlsafe(24)

lock = threading.RLock()
log_mem = deque(maxlen=300)
sesiones = {}          # rfc -> objeto SAT con la e.firma abierta (solo en memoria)
sesiones_portal = {}   # rfc -> portal.SesionPortal con sesión iniciada
logins_pendientes = {}  # rfc -> SesionPortal esperando el captcha

ACTIVOS = ("pendiente", "solicitada", "bajando")
RE_RFC = re.compile(r"^[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}$")


# ----------------------------------------------------------------- utilidades
def log(msg):
    linea = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    log_mem.append(linea)
    print(linea, flush=True)
    try:
        with open(BITACORA, "a", encoding="utf-8") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def leer_json(ruta, defecto):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return defecto


def guardar_json(ruta, datos):
    tmp = ruta + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta)


def llavero():
    try:
        import keyring
        return keyring
    except Exception:
        return None


def clave_llavero(rfc, modo):
    return rfc if modo == "efirma" else "CIEC:" + rfc


def password_guardada(rfc, modo):
    k = llavero()
    if not k:
        return None
    try:
        return k.get_password(SERVICIO_LLAVERO, clave_llavero(rfc, modo))
    except Exception:
        return None


def recordar_password(rfc, modo, password, recordar):
    k = llavero()
    if not k:
        return
    try:
        if recordar:
            k.set_password(SERVICIO_LLAVERO, clave_llavero(rfc, modo), password)
        else:
            try:
                k.delete_password(SERVICIO_LLAVERO, clave_llavero(rfc, modo))
            except Exception:
                pass
    except Exception as e:
        log(f"{rfc}: no se pudo usar el almacén de contraseñas de Windows ({e})")


# ------------------------------------------------- catálogo de columnas Excel
# campo -> (título sugerido, tipo)   tipos: t texto, n importe, f fecha, c tipo de cambio
CATALOGO = {
    "UUID": ("UUID", "t"), "Vacio": ("(columna en blanco)", "t"), "EstadoSAT": ("Estado SAT", "t"),
    "Origen": ("Emitido/Recibido", "t"), "CfdiRelacionados": ("CfdiRelacionados", "t"),
    "Serie": ("Serie", "t"), "Folio": ("Folio", "t"), "SerieFolio": ("SerieFolio", "t"),
    "Version": ("Version", "t"), "Tipo": ("TipoComprobante", "t"),
    "FechaEmision": ("FechaEmisionXML", "f"), "FechaTimbrado": ("FechaTimbradoXML", "f"),
    "LugarExpedicion": ("LugarDeExpedicion", "t"),
    "RfcEmisor": ("RFC Emisor", "t"), "Emisor": ("Nombre Emisor", "t"), "RegimenEmisor": ("RegimenFiscal", "t"),
    "RfcReceptor": ("RFC Receptor", "t"), "Receptor": ("Nombre Receptor", "t"), "UsoCFDI": ("UsoCFDI", "t"),
    "RegimenReceptor": ("RegimenFiscalReceptor", "t"), "DomicilioReceptor": ("DomicilioFiscalReceptor", "t"),
    "FormaPago": ("FormaDePago", "t"), "MetodoPago": ("Metodo de Pago", "t"),
    "CondicionesPago": ("CondicionesDePago", "t"), "Complementos": ("Complementos comprobante", "t"),
    "Conceptos": ("Conceptos", "t"), "TipoCambio": ("TIPO DE CAMBIO", "c"),
    "SubTotal": ("SubTotal", "n"), "Descuento": ("Descuento", "n"),
    "TotalTrasladados": ("Total Trasladados", "n"), "TotalRetenidos": ("Total Retenidos", "n"),
    "Total": ("Total", "n"), "Moneda": ("Moneda", "t"), "TotalMXN": ("Total en MXN", "n"),
    "IvaExentoBase": ("IVA Exento Base", "n"), "IvaCeroBase": ("IVA Cero Base", "n"),
    "Iva8": ("IVA 8 Importe", "n"), "Iva16": ("IVA 16 Importe", "n"), "IepsTrasladado": ("IEPS Trasladado", "n"),
    "RetISR": ("ISR Retenido", "n"), "RetIVA": ("IVA Retenido", "n"), "RetIEPS": ("IEPS Retenido", "n"),
    "RetIsr125": ("Ret ISR 1.25 Importe", "n"), "RetIva106667": ("Ret IVA 10.6667 Importe", "n"),
    "RetIva8": ("Ret IVA 8 Importe", "n"), "RetIva6": ("Ret IVA 6 Importe", "n"),
    "RetIva16": ("Ret IVA 16 Importe", "n"),
    "MontoPagos": ("Monto total de pagos (REP)", "n"), "UuidsPagados": ("UUID pagados (REP)", "t"),
    "CertSAT": ("No Certificado SAT", "t"), "CertEmisor": ("No Certificado Emisor", "t"),
    "Archivo": ("Archivo XML", "t"),
}

TIPOS_CFDI = {"I": "Ingreso", "E": "Egreso", "P": "Pago", "N": "Nómina", "T": "Traslado"}

# Mismo orden que la hoja "XML" del archivo de cierre mensual de Ulises (44 columnas).
PLANTILLA_CIERRE = {
    "nombre": "Cierre mensual (hoja XML)", "fila": 3, "numerar": False, "tipos": ["I", "E"],
    "columnas": [["UUID", "UUID"], ["Vacio", "Verificado o Asoc"], ["EstadoSAT", "Estado SAT"],
                 ["CfdiRelacionados", "CfdiRelacionados"], ["Serie", "Serie"], ["Folio", "Folio"],
                 ["Version", "Version"], ["Tipo", "TipoComprobante"], ["FechaEmision", "FechaEmisionXML"],
                 ["LugarExpedicion", "LugarDeExpedicion"], ["RfcEmisor", "RFC Emisor"],
                 ["Emisor", "Nombre Emisor"], ["RegimenEmisor", "RegimenFiscal"],
                 ["RfcReceptor", "RFC Receptor"], ["Receptor", "Nombre Receptor"], ["UsoCFDI", "UsoCFDI"],
                 ["RegimenReceptor", "RegimenFiscalReceptor"], ["DomicilioReceptor", "DomicilioFiscalReceptor"],
                 ["FormaPago", "FormaDePago"], ["MetodoPago", "Metodo de Pago"],
                 ["Complementos", "Complementos comprobante"], ["Conceptos", "Conceptos"],
                 ["TipoCambio", "TIPO DE CAMBIO"], ["SubTotal", "SubTotal"], ["Descuento", "Descuento"],
                 ["TotalTrasladados", "Total Trasladados"], ["TotalRetenidos", "Total Retenidos"],
                 ["Total", "Total"], ["Moneda", "Moneda"], ["IvaExentoBase", "IVA Exento Base"],
                 ["IvaCeroBase", "IVA Cero Base"], ["Iva8", "IVA 8 Importe"], ["Iva16", "IVA 16 Importe"],
                 ["RetISR", "ISR Retenido"], ["RetIVA", "IVA Retenido"], ["RetIEPS", "IEPS Retenido"],
                 ["RetIsr125", "Ret ISR 1.25 Importe"], ["RetIva106667", "Ret IVA 10.6667 Importe"],
                 ["RetIva8", "Ret IVA 8 Importe"], ["RetIva6", "Ret IVA 6 Importe"],
                 ["RetIva16", "Ret IVA 16 Importe"], ["CertSAT", "No Certificado SAT"],
                 ["CertEmisor", "No Certificado Emisor"], ["Archivo", "Archivo XML"]],
}
PLANTILLA_BASICA = {
    "nombre": "Básico", "fila": 1, "numerar": False, "tipos": ["I", "E", "P", "N", "T"],
    "columnas": [[c, CATALOGO[c][0]] for c in (
        "UUID", "EstadoSAT", "FechaEmision", "Serie", "Folio", "Tipo", "RfcEmisor", "Emisor",
        "RfcReceptor", "Receptor", "SubTotal", "Descuento", "Iva16", "RetISR", "RetIVA", "Total",
        "Moneda", "TipoCambio", "MetodoPago", "FormaPago")],
}

os.makedirs(EFIRMAS, exist_ok=True)
config = leer_json(CONFIG, {})
config.setdefault("rfcs", [])
config.setdefault("carpeta", os.path.join(APP_DIR, "Descargas"))
config.setdefault("plantillas", [PLANTILLA_CIERRE, PLANTILLA_BASICA])
for _r in config["rfcs"]:
    _r.setdefault("modo", "efirma")
for _p in config["plantillas"]:
    _p.setdefault("tipos", ["I", "E"] if _p["nombre"] == PLANTILLA_CIERRE["nombre"] else list(TIPOS_CFDI))
jobs = leer_json(SOLICITUDES, [])
for _j in jobs:
    _j.setdefault("via", "ws")
    if _j["estado"] == "bajando":
        _j.update(estado="pendiente", mensaje="En cola")


def guardar():
    with lock:
        guardar_json(CONFIG, config)
        guardar_json(SOLICITUDES, jobs)


def rfc_info(rfc):
    return next((r for r in config["rfcs"] if r["rfc"] == rfc), None)


def poner_rfc(datos):
    with lock:
        config["rfcs"] = [r for r in config["rfcs"] if r["rfc"] != datos["rfc"]]
        config["rfcs"].append(datos)
        config["rfcs"].sort(key=lambda r: r["rfc"])
        guardar()


# -------------------------------------------------------------------- e.firma
def abrir_efirma(cer, key, password):
    from satcfdi.models import Signer
    from satcfdi.pacs.sat import SAT
    try:
        signer = Signer.load(certificate=cer, key=key, password=password)
    except Exception as e:
        raise ValueError("No se pudo abrir la e.firma: revisa que el .cer y el .key "
                         "sean del mismo contribuyente y que la contraseña sea correcta.") from e
    if signer.rfc is None:
        raise ValueError("El certificado no contiene un RFC; no parece una e.firma del SAT.")
    return SAT(signer=signer), signer


def datos_certificado(signer):
    vence = datetime.strptime(signer.certificate.get_notAfter().decode()[:14], "%Y%m%d%H%M%S")
    tipo = getattr(signer.type, "name", "") or ""
    return {"rfc": str(signer.rfc), "nombre": signer.legal_name or "",
            "vence": vence.strftime("%Y-%m-%d"), "es_fiel": tipo.lower() == "fiel"}


def registrar_rfc(cer, key, password, recordar):
    sat, signer = abrir_efirma(cer, key, password)
    d = datos_certificado(signer)
    if not d["es_fiel"]:
        raise ValueError("Ese certificado es un CSD (sello para facturar), no una e.firma. "
                         "El SAT solo acepta la e.firma para la descarga masiva.")
    if d["vence"] < date.today().isoformat():
        raise ValueError(f"La e.firma de {d['rfc']} venció el {d['vence']}.")
    carpeta = os.path.join(EFIRMAS, d["rfc"])
    os.makedirs(carpeta, exist_ok=True)
    with open(os.path.join(carpeta, "efirma.cer"), "wb") as f:
        f.write(cer)
    with open(os.path.join(carpeta, "efirma.key"), "wb") as f:
        f.write(key)
    poner_rfc({"rfc": d["rfc"], "nombre": d["nombre"], "vence": d["vence"], "modo": "efirma"})
    sesiones[d["rfc"]] = sat
    recordar_password(d["rfc"], "efirma", password, recordar)
    log(f"{d['rfc']}: e.firma registrada ({d['nombre']}), vence {d['vence']}")
    return d


def desbloquear(rfc, password, recordar=False):
    carpeta = os.path.join(EFIRMAS, rfc)
    with open(os.path.join(carpeta, "efirma.cer"), "rb") as f:
        cer = f.read()
    with open(os.path.join(carpeta, "efirma.key"), "rb") as f:
        key = f.read()
    sat, _ = abrir_efirma(cer, key, password)
    sesiones[rfc] = sat
    if recordar:
        recordar_password(rfc, "efirma", password, True)


def desbloquear_guardados():
    for r in config["rfcs"]:
        if r.get("modo") != "efirma":
            continue
        p = password_guardada(r["rfc"], "efirma")
        if p:
            try:
                desbloquear(r["rfc"], p)
                log(f"{r['rfc']}: e.firma abierta con la contraseña guardada")
            except Exception as e:
                log(f"{r['rfc']}: no se pudo abrir con la contraseña guardada ({e})")


def eliminar_rfc(rfc):
    info = rfc_info(rfc)
    with lock:
        config["rfcs"] = [r for r in config["rfcs"] if r["rfc"] != rfc]
        sesiones.pop(rfc, None)
        s = sesiones_portal.pop(rfc, None)
        guardar()
    if s:
        s.salir()
    carpeta = os.path.join(EFIRMAS, rfc)
    for n in ("efirma.cer", "efirma.key"):
        try:
            os.remove(os.path.join(carpeta, n))
        except OSError:
            pass
    try:
        os.rmdir(carpeta)
    except OSError:
        pass
    for modo in ("efirma", "ciec"):
        recordar_password(rfc, modo, "", False)
    if info:
        log(f"{rfc}: eliminado de esta app (los XML descargados se conservan)")


# ------------------------------------------------- acceso con RFC y contraseña
def ciec_captcha(rfc):
    rfc = (rfc or "").strip().upper()
    if not RE_RFC.match(rfc):
        raise ValueError("Escribe un RFC válido (12 o 13 caracteres).")
    s = portal.SesionPortal(bitacora=log, carpeta_diagnostico=os.path.join(DATOS, "diagnostico"))
    try:
        imagen = s.captcha()
    except portal.ErrorPortal:
        raise
    except Exception as e:
        log(f"{rfc}: fallo al pedir el captcha -> {type(e).__name__}: {e}")
        raise ValueError(f"No se pudo conectar con el SAT ({type(e).__name__}). El detalle quedó en la Bitácora.") from e
    logins_pendientes[rfc] = s
    return {"rfc": rfc, "imagen": imagen, "recordada": bool(password_guardada(rfc, "ciec"))}


def ciec_entrar(rfc, password, captcha, recordar, nombre=""):
    rfc = (rfc or "").strip().upper()
    s = logins_pendientes.pop(rfc, None)
    if s is None:
        raise ValueError("El captcha ya no es válido; pide otra imagen.")
    password = password or password_guardada(rfc, "ciec") or ""
    if not password:
        raise ValueError("Escribe la contraseña del SAT de este RFC.")
    if not (captcha or "").strip():
        raise ValueError("Escribe el texto del captcha.")
    try:
        s.entrar(rfc, password, captcha)
    except portal.ErrorPortal:
        raise
    except Exception as e:
        log(f"{rfc}: fallo al entrar -> {type(e).__name__}: {e}")
        lento = "Timeout" in type(e).__name__
        raise ValueError(("El SAT tardó demasiado en responder; intenta de nuevo." if lento else
                          f"No se pudo conectar con el SAT ({type(e).__name__}).") + " El detalle quedó en la Bitácora.") from e
    info = rfc_info(rfc)
    if info is None:
        poner_rfc({"rfc": rfc, "nombre": nombre.strip(), "vence": "", "modo": "ciec"})
    elif nombre.strip() and not info.get("nombre"):
        info["nombre"] = nombre.strip()
        guardar()
    sesiones_portal[rfc] = s
    if recordar:
        recordar_password(rfc, "ciec", password, True)
    log(f"{rfc}: sesión iniciada en el portal del SAT con contraseña")
    return {"rfc": rfc}


# ----------------------------------------------------------------- solicitudes
def partir_por_mes(desde, hasta):
    tramos, d = [], desde
    while d <= hasta:
        fin = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        tramos.append((d, min(fin, hasta)))
        d = fin + timedelta(days=1)
    return tramos


def crear_jobs(rfcs, desde, hasta, tipos, formato):
    if desde > hasta:
        raise ValueError("La fecha inicial es mayor que la final.")
    if hasta > date.today():
        hasta = date.today()
    if not rfcs:
        raise ValueError("Selecciona al menos un RFC.")
    if not tipos:
        raise ValueError("Marca Emitidos, Recibidos o ambos.")
    nuevos = 0
    with lock:
        for rfc in rfcs:
            info = rfc_info(rfc)
            if not info:
                continue
            via = "ws" if info.get("modo", "efirma") == "efirma" else "portal"
            for d, h in partir_por_mes(desde, hasta):
                for tipo in tipos:
                    jobs.append({
                        "id": secrets.token_hex(6), "rfc": rfc, "tipo": tipo, "formato": formato, "via": via,
                        "desde": d.isoformat(), "hasta": h.isoformat(),
                        "estado": "pendiente", "mensaje": "En cola", "id_solicitud": "",
                        "num_cfdis": None, "archivos": 0, "descargados": [], "proxima": 0,
                        "creado": datetime.now().isoformat(timespec="seconds"),
                    })
                    nuevos += 1
        guardar()
    return nuevos


def carpeta_rfc(rfc):
    return os.path.join(config["carpeta"], rfc)


def dir_tipo(job):
    return "Emitidos" if job["tipo"] == "emitidos" else "Recibidos"


# --- estados (vigente / cancelado): el XML no lo trae, se guarda aparte ------
def anotar_estados(rfc, nuevos):
    if not nuevos:
        return
    ruta = os.path.join(carpeta_rfc(rfc), "_estados.json")
    os.makedirs(carpeta_rfc(rfc), exist_ok=True)
    with lock:
        actual = leer_json(ruta, {})
        actual.update({k.upper(): v for k, v in nuevos.items() if v})
        guardar_json(ruta, actual)


def estados_de_metadata(texto):
    """Archivo de metadata del SAT: columnas separadas por '~'."""
    lineas = texto.splitlines()
    if not lineas:
        return {}
    cab = [c.strip().lower() for c in lineas[0].split("~")]
    if "uuid" not in cab or "estatus" not in cab:
        return {}
    iu, ie = cab.index("uuid"), cab.index("estatus")
    res = {}
    for ln in lineas[1:]:
        p = ln.split("~")
        if len(p) > max(iu, ie):
            res[p[iu].strip()] = {"1": "Vigente", "0": "Cancelado"}.get(p[ie].strip(), p[ie].strip())
    return res


def guardar_xml(data, base, tipo_dir, fecha_defecto, nombre_defecto):
    c = leer_cfdi(data)
    fecha = (c or {}).get("FechaEmision") or fecha_defecto
    uuid = (c or {}).get("UUID") or nombre_defecto
    destino = os.path.join(base, tipo_dir, fecha[:4], fecha[5:7])
    os.makedirs(destino, exist_ok=True)
    with open(os.path.join(destino, re.sub(r"[^\w\-]", "_", uuid.upper()) + ".xml"), "wb") as f:
        f.write(data)
    return uuid.upper()


def uuids_en_disco(carpeta):
    encontrados = set()
    for _, _, archivos in os.walk(carpeta):
        for n in archivos:
            if n.lower().endswith(".xml"):
                encontrados.add(n[:-4].upper())
    return encontrados


# --- vía e.firma (web service) ----------------------------------------------
def rango_fechas(job):
    ini = datetime.fromisoformat(job["desde"])
    fin = datetime.fromisoformat(job["hasta"]) + timedelta(hours=23, minutes=59, seconds=59)
    tope = datetime.now().replace(microsecond=0) - timedelta(minutes=5)
    return ini, min(fin, tope)


def solicitar(job, sat):
    ini, fin = rango_fechas(job)
    if fin <= ini:
        job.update(estado="error", mensaje="El periodo todavía no tiene información (empieza hoy).")
        return
    if job["tipo"] == "emitidos":
        r = sat.recover_comprobante_emitted_request(
            fecha_inicial=ini, fecha_final=fin, tipo_solicitud=job["formato"])
    else:
        # Desde la v1.5 el SAT solo entrega XML recibidos vigentes (error 5012 si no).
        r = sat.recover_comprobante_received_request(
            fecha_inicial=ini, fecha_final=fin, tipo_solicitud=job["formato"],
            estado_comprobante="Vigente" if job["formato"] == "CFDI" else None)
    cod, msg = r.get("CodEstatus", ""), r.get("Mensaje", "")
    if cod == "5000" and r.get("IdSolicitud"):
        job.update(estado="solicitada", id_solicitud=r["IdSolicitud"],
                   mensaje="Aceptada por el SAT; esperando que prepare los paquetes",
                   proxima=time.time() + 30)
        log(f"{job['rfc']} {job['tipo']} {job['desde']}: solicitud aceptada {r['IdSolicitud']}")
        return
    ayuda = {
        "5002": "El SAT ya no permite más solicitudes con exactamente este periodo. "
                "Cambia un día el rango de fechas.",
        "5005": "Ya hay una solicitud vigente con este mismo periodo en el SAT. "
                "Espera a que termine o cambia el rango.",
        "5003": "El periodo supera 200,000 comprobantes; divide el rango en menos días.",
        "305": "El SAT rechazó el certificado (e.firma vencida, revocada o no válida).",
        "300": "El SAT no reconoció al usuario (revisa la e.firma).",
    }.get(cod, "")
    job.update(estado="error", mensaje=f"[{cod}] {msg}. {ayuda}".strip())
    log(f"{job['rfc']} {job['tipo']} {job['desde']}: rechazada [{cod}] {msg}")


def verificar(job, sat):
    r = sat.recover_comprobante_status(job["id_solicitud"])
    est = r.get("EstadoSolicitud")
    cod = r.get("CodigoEstadoSolicitud", "")
    job["num_cfdis"] = r.get("NumeroCFDIs")
    if est in (1, 2):
        job.update(mensaje="El SAT sigue preparando los paquetes", proxima=time.time() + 60)
    elif est == 3:
        for pid in r.get("IdsPaquetes", []):
            if pid not in job["descargados"]:
                job["archivos"] += bajar_paquete(job, sat, pid)
                job["descargados"].append(pid)
                guardar()
        job.update(estado="descargada",
                   mensaje=f"Listo: {job['archivos']} archivo(s) en {len(job['descargados'])} paquete(s)")
        log(f"{job['rfc']} {job['tipo']} {job['desde']}: {job['mensaje']}")
    elif cod == "5004":
        job.update(estado="sin_datos", mensaje="El SAT no tiene comprobantes en este periodo")
    else:
        nombres = {4: "Error", 5: "Rechazada", 6: "Vencida"}
        job.update(estado="error",
                   mensaje=f"{nombres.get(est, est)} [{cod}] {r.get('Mensaje', '')}".strip())
        log(f"{job['rfc']} {job['tipo']} {job['desde']}: {job['mensaje']}")


def bajar_paquete(job, sat, pid):
    try:
        resp, b64 = sat.recover_comprobante_download(pid)
    except AttributeError:
        raise RuntimeError("El SAT no entregó el paquete (puede haberse agotado el "
                           "límite de 2 descargas por paquete).")
    if not b64:
        raise RuntimeError(f"El SAT no entregó el paquete: {resp}")
    contenido = base64.b64decode(b64)
    base = carpeta_rfc(job["rfc"])
    os.makedirs(os.path.join(base, "_paquetes"), exist_ok=True)
    with open(os.path.join(base, "_paquetes", re.sub(r"[^\w\-]", "_", pid) + ".zip"), "wb") as f:
        f.write(contenido)
    return extraer(contenido, base, job)


def extraer(contenido_zip, base, job):
    n, estados = 0, {}
    solo_vigentes = job["tipo"] == "recibidos" and job["formato"] == "CFDI"
    with zipfile.ZipFile(io.BytesIO(contenido_zip)) as z:
        for info in z.infolist():
            nombre = os.path.basename(info.filename)
            if info.is_dir() or not nombre:
                continue
            data = z.read(info)
            if nombre.lower().endswith(".xml"):
                uuid = guardar_xml(data, base, dir_tipo(job), job["desde"], os.path.splitext(nombre)[0])
                if solo_vigentes:
                    estados[uuid] = "Vigente"
            else:
                destino = os.path.join(base, "Metadata", dir_tipo(job))
                os.makedirs(destino, exist_ok=True)
                with open(os.path.join(destino, nombre), "wb") as f:
                    f.write(data)
                if nombre.lower().endswith(".txt"):
                    estados.update(estados_de_metadata(data.decode("utf-8", "replace")))
            n += 1
    anotar_estados(job["rfc"], estados)
    return n


def procesar_cola_ws():
    with lock:
        pendientes = [j for j in jobs if j["via"] == "ws" and j["estado"] in ("pendiente", "solicitada")]
    for job in pendientes:
        sat = sesiones.get(job["rfc"])
        if sat is None:
            job["mensaje"] = "En espera: escribe la contraseña de la e.firma de este RFC"
            continue
        if job["estado"] == "solicitada" and time.time() < job.get("proxima", 0):
            continue
        try:
            if job["estado"] == "pendiente":
                solicitar(job, sat)
            else:
                verificar(job, sat)
            job["fallos"] = 0
        except Exception as e:
            job["fallos"] = job.get("fallos", 0) + 1
            detalle = f"{type(e).__name__}: {e}"[:300]
            log(f"{job['rfc']} {job['tipo']} {job['desde']}: fallo ({detalle})")
            if job["fallos"] >= 5:
                job.update(estado="error", mensaje=f"Falló 5 veces seguidas. {detalle}")
            else:
                job.update(mensaje=f"Reintentando ({job['fallos']}/5): {detalle}",
                           proxima=time.time() + 60)
                if job["estado"] == "pendiente":
                    time.sleep(5)
        guardar()


# --- vía contraseña (portal) -------------------------------------------------
COLS_LISTADO = ["uuid", "estado", "fechaEmision", "rfcEmisor", "nombreEmisor", "rfcReceptor",
                "nombreReceptor", "total", "efecto", "fechaCertificacion", "fechaCancelacion"]


def guardar_listado(job, lista):
    destino = os.path.join(carpeta_rfc(job["rfc"]), "Listados")
    os.makedirs(destino, exist_ok=True)
    ruta = os.path.join(destino, f"{dir_tipo(job)}_{job['desde']}_a_{job['hasta']}.csv")
    with open(ruta, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(COLS_LISTADO)
        for r in lista:
            w.writerow([r.get(c, "") for c in COLS_LISTADO])
    anotar_estados(job["rfc"], {r["uuid"]: r.get("estado", "") for r in lista})


def bajar_por_portal(job, s, pausa=0.25):
    job.update(estado="bajando", mensaje="Consultando el portal del SAT")
    desde = date.fromisoformat(job["desde"])
    hasta = min(date.fromisoformat(job["hasta"]), date.today())
    lista, avisos = s.listar(job["tipo"], desde, hasta, progreso=lambda m: job.update(mensaje=m))
    job["num_cfdis"] = len(lista)
    if not lista:
        job.update(estado="sin_datos", mensaje="El SAT no tiene comprobantes en este periodo")
        return
    guardar_listado(job, lista)
    if job["formato"] == "Metadata":
        job.update(estado="descargada", mensaje=f"Listado con {len(lista)} comprobantes (carpeta Listados)")
        return
    base = carpeta_rfc(job["rfc"])
    existentes = uuids_en_disco(os.path.join(base, dir_tipo(job)))
    ya = sum(1 for r in lista if r["uuid"].upper() in existentes)
    pendientes = [r for r in lista if r["uuid"].upper() not in existentes and r["url_xml"]]
    sin_xml = len(lista) - ya - len(pendientes)
    bajados, seguidos = 0, 0
    for i, r in enumerate(pendientes, start=1):
        job["mensaje"] = f"Descargando XML {i} de {len(pendientes)}"
        data = s.bajar_xml(r["url_xml"])
        if data is None:
            seguidos += 1
            if seguidos >= 3:
                job["archivos"] += bajados
                raise ValueError(
                    f"El SAT dejó de entregar XML después de {bajados}. Lo más probable es que este RFC "
                    "alcanzó el límite de 2,000 descargas diarias. Pulsa Reintentar mañana: lo ya "
                    "descargado no se vuelve a bajar.")
            continue
        seguidos = 0
        guardar_xml(data, base, dir_tipo(job), r.get("fechaEmision") or job["desde"], r["uuid"])
        bajados += 1
        time.sleep(pausa)
    job["archivos"] += bajados
    partes = [f"{bajados} XML nuevos"]
    if ya:
        partes.append(f"{ya} ya estaban")
    if sin_xml:
        partes.append(f"{sin_xml} sin XML disponible (cancelados)")
    job.update(estado="descargada", mensaje="Listo: " + ", ".join(partes) + (". " + " ".join(avisos) if avisos else ""))
    log(f"{job['rfc']} {job['tipo']} {job['desde']}: {job['mensaje']}")


def procesar_cola_portal():
    with lock:
        pendientes = [j for j in jobs if j["via"] == "portal" and j["estado"] in ("pendiente", "bajando")]
    for job in pendientes:
        s = sesiones_portal.get(job["rfc"])
        if s is None or not s.activa:
            job["mensaje"] = "En espera: entra al SAT con la contraseña y el captcha de este RFC"
            continue
        try:
            bajar_por_portal(job, s)
        except portal.SesionExpirada as e:
            sesiones_portal.pop(job["rfc"], None)
            job.update(estado="pendiente", mensaje=str(e))
            log(f"{job['rfc']}: la sesión del portal se cerró")
        except Exception as e:
            detalle = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
            job.update(estado="error", mensaje=detalle[:400])
            log(f"{job['rfc']} {job['tipo']} {job['desde']}: {detalle[:300]}")
        guardar()


def trabajador(funcion):
    while True:
        try:
            funcion()
        except Exception:
            log("Error interno:\n" + traceback.format_exc())
        time.sleep(5)


# ------------------------------------------------------------- lectura de CFDI
def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _tasa(nodo, valor):
    return abs(_f(nodo.get("TasaOCuota")) - valor) < 0.00006


def leer_cfdi(data):
    try:
        root = etree.fromstring(data)
    except etree.XMLSyntaxError:
        return None
    if etree.QName(root).localname != "Comprobante":
        return None
    a = root.attrib
    e = getattr(root.find("{*}Emisor"), "attrib", {})
    r = getattr(root.find("{*}Receptor"), "attrib", {})
    comp = root.find("{*}Complemento")
    timbre = comp.find("{*}TimbreFiscalDigital") if comp is not None else None
    t = timbre.attrib if timbre is not None else {}
    imp = root.find("{*}Impuestos")
    c = {k: 0.0 for k, v in CATALOGO.items() if v[1] == "n"}
    c.update({
        "UUID": t.get("UUID", ""), "Vacio": "", "EstadoSAT": "", "Origen": "",
        "CfdiRelacionados": ", ".join(x.get("UUID", "") for x in root.iterfind("{*}CfdiRelacionados/{*}CfdiRelacionado")),
        "Serie": a.get("Serie", ""), "Folio": a.get("Folio", ""),
        "SerieFolio": a.get("Serie", "") + a.get("Folio", ""),
        "Version": a.get("Version", a.get("version", "")), "Tipo": a.get("TipoDeComprobante", ""),
        "FechaEmision": a.get("Fecha", a.get("fecha", "")), "FechaTimbrado": t.get("FechaTimbrado", ""),
        "LugarExpedicion": a.get("LugarExpedicion", ""),
        "RfcEmisor": e.get("Rfc", e.get("rfc", "")), "Emisor": e.get("Nombre", e.get("nombre", "")),
        "RegimenEmisor": e.get("RegimenFiscal", ""),
        "RfcReceptor": r.get("Rfc", r.get("rfc", "")), "Receptor": r.get("Nombre", r.get("nombre", "")),
        "UsoCFDI": r.get("UsoCFDI", ""), "RegimenReceptor": r.get("RegimenFiscalReceptor", ""),
        "DomicilioReceptor": r.get("DomicilioFiscalReceptor", ""),
        "FormaPago": a.get("FormaPago", ""), "MetodoPago": a.get("MetodoPago", ""),
        "CondicionesPago": a.get("CondicionesDePago", ""),
        "Complementos": ", ".join(etree.QName(x).localname for x in (comp if comp is not None else [])
                                  if etree.QName(x).localname != "TimbreFiscalDigital"),
        "Conceptos": " | ".join(x.get("Descripcion", "") for x in root.iterfind("{*}Conceptos/{*}Concepto")),
        "TipoCambio": _f(a.get("TipoCambio")) or 1.0, "Moneda": a.get("Moneda", ""),
        "SubTotal": _f(a.get("SubTotal")), "Descuento": _f(a.get("Descuento")), "Total": _f(a.get("Total")),
        "CertSAT": t.get("NoCertificadoSAT", ""), "CertEmisor": a.get("NoCertificado", ""),
        "UuidsPagados": "", "Archivo": "",
    })
    c["TotalMXN"] = round(c["Total"] * c["TipoCambio"], 2)
    if imp is not None:
        c["TotalTrasladados"] = _f(imp.get("TotalImpuestosTrasladados"))
        c["TotalRetenidos"] = _f(imp.get("TotalImpuestosRetenidos"))
        for x in imp.iterfind("{*}Traslados/{*}Traslado"):
            if x.get("Impuesto") == "002":
                if x.get("TipoFactor") == "Exento":
                    c["IvaExentoBase"] += _f(x.get("Base"))
                elif _tasa(x, 0.16):
                    c["Iva16"] += _f(x.get("Importe"))
                elif _tasa(x, 0.08):
                    c["Iva8"] += _f(x.get("Importe"))
                elif _tasa(x, 0.0):
                    c["IvaCeroBase"] += _f(x.get("Base"))
            elif x.get("Impuesto") == "003":
                c["IepsTrasladado"] += _f(x.get("Importe"))
        for x in imp.iterfind("{*}Retenciones/{*}Retencion"):
            campo = {"001": "RetISR", "002": "RetIVA", "003": "RetIEPS"}.get(x.get("Impuesto"))
            if campo:
                c[campo] += _f(x.get("Importe"))
    # Las retenciones por tasa solo vienen a nivel concepto.
    for x in root.iterfind("{*}Conceptos/{*}Concepto/{*}Impuestos/{*}Retenciones/{*}Retencion"):
        if x.get("Impuesto") == "001" and _tasa(x, 0.0125):
            c["RetIsr125"] += _f(x.get("Importe"))
        elif x.get("Impuesto") == "002":
            for valor, campo in ((0.106667, "RetIva106667"), (0.08, "RetIva8"), (0.06, "RetIva6"), (0.16, "RetIva16")):
                if _tasa(x, valor):
                    c[campo] += _f(x.get("Importe"))
    if comp is not None:
        pagos = comp.find("{*}Pagos")
        if pagos is not None:
            c["MontoPagos"] = sum(_f(p.get("Monto")) for p in pagos.iterfind("{*}Pago"))
            c["UuidsPagados"] = ", ".join(d.get("IdDocumento", "") for d in pagos.iterfind("{*}Pago/{*}DoctoRelacionado"))
    for k, v in c.items():
        if isinstance(v, float) and k != "TipoCambio":
            c[k] = round(v, 2)
    return c


# --------------------------------------------------------------- reporte Excel
def validar_plantilla(p):
    nombre = str(p.get("nombre", "")).strip()[:60]
    if not nombre:
        raise ValueError("Ponle nombre a la plantilla.")
    columnas = []
    for col in p.get("columnas", []):
        campo, titulo = col[0], str(col[1]).strip()[:80]
        if campo not in CATALOGO:
            raise ValueError(f"Columna desconocida: {campo}")
        columnas.append([campo, titulo or ("" if campo == "Vacio" else CATALOGO[campo][0])])
    if not columnas:
        raise ValueError("La plantilla necesita al menos una columna.")
    fila = max(1, min(20, int(p.get("fila", 1) or 1)))
    tipos = [t for t in TIPOS_CFDI if t in (p.get("tipos") or list(TIPOS_CFDI))]
    if not tipos:
        raise ValueError("Marca al menos un tipo de comprobante.")
    return {"nombre": nombre, "fila": fila, "numerar": bool(p.get("numerar")) and fila > 1,
            "tipos": tipos, "columnas": columnas}


def guardar_plantilla(p):
    p = validar_plantilla(p)
    with lock:
        lista = config["plantillas"]
        for i, q in enumerate(lista):
            if q["nombre"] == p["nombre"]:
                lista[i] = p
                break
        else:
            lista.append(p)
        guardar()
    return p


def eliminar_plantilla(nombre):
    with lock:
        if len(config["plantillas"]) <= 1:
            raise ValueError("Debe quedar al menos una plantilla.")
        config["plantillas"] = [q for q in config["plantillas"] if q["nombre"] != nombre]
        guardar()


def _fecha(valor):
    try:
        return datetime.fromisoformat(valor[:19])
    except (ValueError, TypeError):
        return None


def generar_reporte(rfc, plantilla_nombre=None, desde=None, hasta=None, tipos=("emitidos", "recibidos"),
                    comprobantes=None):
    import xlsxwriter
    base = carpeta_rfc(rfc)
    if not os.path.isdir(base):
        raise ValueError("Todavía no hay XML descargados de este RFC.")
    plantilla = next((q for q in config["plantillas"] if q["nombre"] == plantilla_nombre), config["plantillas"][0])
    comprobantes = set(comprobantes or plantilla.get("tipos") or TIPOS_CFDI)
    estados = leer_json(os.path.join(base, "_estados.json"), {})
    periodo = f"{desde}_a_{hasta}" if desde and hasta else "todo"
    os.makedirs(os.path.join(base, "Reportes"), exist_ok=True)
    ruta = os.path.join(base, "Reportes", f"{rfc}_{periodo}_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    wb = xlsxwriter.Workbook(ruta, {"remove_timezone": True})
    f_enc = wb.add_format({"bold": True, "bg_color": "#17324D", "font_color": "#FFFFFF", "border": 1, "text_wrap": True, "valign": "vcenter"})
    f_num = wb.add_format({"num_format": "#,##0.00"})
    f_tc = wb.add_format({"num_format": "#,##0.0000"})
    f_fec = wb.add_format({"num_format": "dd/mm/yyyy"})
    f_idx = wb.add_format({"font_color": "#7A8794", "align": "center"})
    cols = plantilla["columnas"]
    fila_enc = plantilla["fila"] - 1
    total = 0
    for tipo in tipos:
        hoja = "Emitidos" if tipo == "emitidos" else "Recibidos"
        ws = wb.add_worksheet(hoja)
        filas = []
        for raiz, _, archivos in os.walk(os.path.join(base, hoja)):
            for n in archivos:
                if not n.lower().endswith(".xml"):
                    continue
                with open(os.path.join(raiz, n), "rb") as f:
                    c = leer_cfdi(f.read())
                if not c:
                    continue
                dia = c["FechaEmision"][:10]
                if (desde and dia < desde) or (hasta and dia > hasta):
                    continue
                if c["Tipo"] not in comprobantes:
                    continue
                c["Archivo"] = n
                c["Origen"] = hoja[:-1]
                c["EstadoSAT"] = estados.get(c["UUID"].upper(), "")
                filas.append(c)
        filas.sort(key=lambda c: (c["FechaEmision"], c["Serie"], c["Folio"]))
        for i, (campo, titulo) in enumerate(cols):
            clase = CATALOGO[campo][1]
            ancho = {"n": 14, "c": 11, "f": 12}.get(clase, 38 if campo in ("UUID", "Emisor", "Receptor", "Conceptos") else 16)
            ws.set_column(i, i, ancho, {"n": f_num, "c": f_tc, "f": f_fec}.get(clase))
            if plantilla["numerar"]:
                ws.write(0, i, i + 1, f_idx)
            ws.write(fila_enc, i, titulo, f_enc)
        for n_fila, c in enumerate(filas, start=fila_enc + 1):
            for i, (campo, _) in enumerate(cols):
                valor, clase = c[campo], CATALOGO[campo][1]
                if clase == "f":
                    fecha = _fecha(valor)
                    if fecha:
                        ws.write_datetime(n_fila, i, datetime(fecha.year, fecha.month, fecha.day), f_fec)
                elif clase == "n":
                    if valor:
                        ws.write_number(n_fila, i, valor, f_num)
                elif clase == "c":
                    ws.write_number(n_fila, i, valor, f_tc)
                elif valor != "":
                    ws.write_string(n_fila, i, str(valor))
        ws.freeze_panes(fila_enc + 1, 1)
        if filas:
            ws.autofilter(fila_enc, 0, fila_enc + len(filas), len(cols) - 1)
        total += len(filas)
    wb.close()
    log(f"{rfc}: reporte '{plantilla['nombre']}' ({', '.join(TIPOS_CFDI[t] for t in TIPOS_CFDI if t in comprobantes)}) "
        f"con {total} comprobantes -> {ruta}")
    return ruta, total


def almacen():
    """Cuántos XML hay por RFC, tipo y mes."""
    res = []
    for r in config["rfcs"]:
        base, meses = carpeta_rfc(r["rfc"]), {}
        for hoja in ("Emitidos", "Recibidos"):
            raiz = os.path.join(base, hoja)
            if not os.path.isdir(raiz):
                continue
            for anio in sorted(os.listdir(raiz)):
                d_anio = os.path.join(raiz, anio)
                if not os.path.isdir(d_anio):
                    continue
                for mes in sorted(os.listdir(d_anio)):
                    d_mes = os.path.join(d_anio, mes)
                    if os.path.isdir(d_mes):
                        n = sum(1 for x in os.listdir(d_mes) if x.lower().endswith(".xml"))
                        if n:
                            meses.setdefault(f"{anio}-{mes}", {"Emitidos": 0, "Recibidos": 0})[hoja] = n
        res.append({"rfc": r["rfc"], "nombre": r.get("nombre", ""),
                    "meses": [dict(mes=m, **v) for m, v in sorted(meses.items(), reverse=True)]})
    return res


_cache_cfdi = {}  # ruta -> (mtime, resumen)


def listar_cfdis(rfc, desde=None, hasta=None, limite=20000):
    """Resumen de los XML del almacén de un RFC, para verlos en pantalla."""
    base = carpeta_rfc(rfc)
    estados = leer_json(os.path.join(base, "_estados.json"), {})
    filas = []
    for hoja in ("Emitidos", "Recibidos"):
        raiz_hoja = os.path.join(base, hoja)
        if not os.path.isdir(raiz_hoja):
            continue
        for raiz, _, archivos in os.walk(raiz_hoja):
            # Las carpetas son AAAA/MM: se saltan los meses fuera del periodo sin abrir archivos.
            rel = os.path.relpath(raiz, raiz_hoja).replace(os.sep, "-")
            if re.fullmatch(r"\d{4}-\d{2}", rel):
                if (desde and rel < desde[:7]) or (hasta and rel > hasta[:7]):
                    continue
            for n in archivos:
                if not n.lower().endswith(".xml"):
                    continue
                ruta = os.path.join(raiz, n)
                try:
                    mt = os.path.getmtime(ruta)
                    if _cache_cfdi.get(ruta, (None,))[0] != mt:
                        with open(ruta, "rb") as f:
                            c = leer_cfdi(f.read())
                        _cache_cfdi[ruta] = (mt, None if not c else {
                            "uuid": c["UUID"], "fecha": c["FechaEmision"], "folio": c["SerieFolio"],
                            "tipo": c["Tipo"], "metodo": c["MetodoPago"], "moneda": c["Moneda"], "tc": c["TipoCambio"],
                            "subtotal": round(c["SubTotal"] - c["Descuento"], 2), "iva": c["TotalTrasladados"],
                            "ret": c["TotalRetenidos"], "total": c["Total"],
                            "emisor": [c["RfcEmisor"], c["Emisor"]], "receptor": [c["RfcReceptor"], c["Receptor"]]})
                    r = _cache_cfdi[ruta][1]
                except OSError:
                    continue
                if not r:
                    continue
                dia = r["fecha"][:10]
                if (desde and dia < desde) or (hasta and dia > hasta):
                    continue
                otro = r["receptor"] if hoja == "Emitidos" else r["emisor"]
                filas.append({k: v for k, v in r.items() if k not in ("emisor", "receptor")} | {
                    "origen": hoja[:-1], "rfc": otro[0], "nombre": otro[1],
                    "estado": estados.get(r["uuid"].upper(), "")})
    filas.sort(key=lambda r: r["fecha"], reverse=True)
    return {"total": len(filas), "filas": filas[:limite]}


def resumen_mensual(rfc):
    """Emitido y recibido neto por mes (ingresos menos egresos, sin cancelados, en MXN)."""
    meses = {}
    for r in listar_cfdis(rfc, limite=10 ** 9)["filas"]:
        if r["tipo"] not in ("I", "E") or r["estado"] == "Cancelado":
            continue
        m = meses.setdefault(r["fecha"][:7], {"emitido": 0.0, "recibido": 0.0, "iva_emitido": 0.0, "iva_recibido": 0.0})
        signo = -1 if r["tipo"] == "E" else 1
        clave = "emitido" if r["origen"] == "Emitido" else "recibido"
        m[clave] += signo * r["total"] * r["tc"]
        m["iva_" + clave] += signo * r["iva"] * r["tc"]
    return [dict(mes=k, **{c: round(v, 2) for c, v in m.items()}) for k, m in sorted(meses.items())][-12:]


def abrir_en_explorador(ruta):
    if hasattr(os, "startfile"):
        os.startfile(ruta)  # solo Windows


# ------------------------------------------------------------------ servidor
def estado():
    with lock:
        rfcs = []
        for r in config["rfcs"]:
            modo = r.get("modo", "efirma")
            abierto = r["rfc"] in sesiones if modo == "efirma" else bool(
                sesiones_portal.get(r["rfc"]) and sesiones_portal[r["rfc"]].activa)
            rfcs.append(dict(r, modo=modo, abierto=abierto))
        return {
            "rfcs": rfcs,
            "jobs": [{k: v for k, v in j.items() if k != "descargados"} for j in reversed(jobs)],
            "log": list(log_mem)[-120:], "carpeta": config["carpeta"], "llavero": llavero() is not None,
            "plantillas": config["plantillas"],
        }


def accion(ruta, d):
    if ruta == "/api/rfc":
        return registrar_rfc(base64.b64decode(d["cer"]), base64.b64decode(d["key"]),
                             d.get("password", ""), bool(d.get("recordar")))
    if ruta == "/api/rfc/eliminar":
        return eliminar_rfc(d["rfc"])
    if ruta == "/api/rfc/nombre":
        info = rfc_info(d["rfc"])
        if not info:
            raise ValueError("RFC no registrado.")
        info["nombre"] = str(d.get("nombre", "")).strip()[:120]
        return guardar()
    if ruta == "/api/desbloquear":
        if not rfc_info(d["rfc"]):
            raise ValueError("RFC no registrado.")
        return desbloquear(d["rfc"], d.get("password", ""), bool(d.get("recordar")))
    if ruta == "/api/ciec/captcha":
        return ciec_captcha(d.get("rfc"))
    if ruta == "/api/ciec/entrar":
        return ciec_entrar(d.get("rfc"), d.get("password", ""), d.get("captcha", ""),
                           bool(d.get("recordar")), d.get("nombre", ""))
    if ruta == "/api/descargar":
        n = crear_jobs(d.get("rfcs", []), date.fromisoformat(d["desde"]), date.fromisoformat(d["hasta"]),
                       [t for t in ("emitidos", "recibidos") if d.get(t)],
                       "Metadata" if d.get("formato") == "Metadata" else "CFDI")
        return {"creadas": n}
    if ruta == "/api/job/reintentar":
        with lock:
            for j in jobs:
                if j["id"] == d["id"] and j["estado"] == "error":
                    j.update(estado="pendiente", mensaje="En cola", fallos=0, proxima=0)
            guardar()
        return None
    if ruta == "/api/job/limpiar":
        with lock:
            jobs[:] = [j for j in jobs if j["estado"] in ACTIVOS]
            guardar()
        return None
    if ruta == "/api/job/cancelar":
        with lock:
            jobs[:] = [j for j in jobs if j["id"] != d["id"] or j["estado"] == "bajando"]
            guardar()
        return None
    if ruta == "/api/reporte":
        if not rfc_info(d["rfc"]):
            raise ValueError("RFC no registrado.")
        desde, hasta = d.get("desde") or None, d.get("hasta") or None
        for v in (desde, hasta):
            if v:
                date.fromisoformat(v)
        tipos = [t for t in ("emitidos", "recibidos") if d.get(t, True)]
        if not tipos:
            raise ValueError("Marca Emitidos, Recibidos o ambos.")
        comprobantes = [t for t in TIPOS_CFDI if t in (d.get("comprobantes") or [])]
        if "comprobantes" in d and not comprobantes:
            raise ValueError("Marca al menos un tipo de comprobante (Ingreso, Egreso...).")
        archivo, n = generar_reporte(d["rfc"], d.get("plantilla"), desde, hasta, tipos, comprobantes or None)
        abrir_en_explorador(archivo)
        return {"archivo": archivo, "comprobantes": n}
    if ruta == "/api/cfdis":
        if not rfc_info(d.get("rfc")):
            raise ValueError("Elige un contribuyente.")
        for v in (d.get("desde"), d.get("hasta")):
            if v:
                date.fromisoformat(v)
        return dict(listar_cfdis(d["rfc"], d.get("desde") or None, d.get("hasta") or None),
                    meses=resumen_mensual(d["rfc"]))
    if ruta == "/api/plantilla/guardar":
        return guardar_plantilla(d["plantilla"])
    if ruta == "/api/plantilla/eliminar":
        return eliminar_plantilla(d["nombre"])
    if ruta == "/api/abrir":
        rfc = d.get("rfc")
        destino = config["carpeta"]
        if rfc and rfc_info(rfc):
            destino = carpeta_rfc(rfc)
        os.makedirs(destino, exist_ok=True)
        abrir_en_explorador(destino)
        return None
    if ruta == "/api/carpeta":
        nueva = os.path.abspath(os.path.expanduser(d["carpeta"].strip().strip('"')))
        os.makedirs(nueva, exist_ok=True)
        with lock:
            config["carpeta"] = nueva
            guardar()
        return None
    raise ValueError("Acción desconocida.")


# Archivos del framework de diseño (Tabler), guardados en la carpeta ui para no depender de internet.
UI_ARCHIVOS = {
    "/ui/tabler.min.css": ("tabler.min.css", "text/css; charset=utf-8"),
    "/ui/tabler.min.js": ("tabler.min.js", "text/javascript; charset=utf-8"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "DescargaSAT"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _enviar(self, codigo, cuerpo, tipo="application/json; charset=utf-8"):
        if not isinstance(cuerpo, bytes):
            cuerpo = json.dumps(cuerpo, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        if not self._host_ok():
            return self._enviar(403, {"error": "Host no permitido"})
        if self.path == "/":
            with open(os.path.join(APP_DIR, "interfaz.html"), encoding="utf-8") as f:
                html = f.read().replace("__TOKEN__", TOKEN).replace(
                    '"__CATALOGO__"', json.dumps({k: v[0] for k, v in CATALOGO.items()}, ensure_ascii=False))
            return self._enviar(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if self.path in UI_ARCHIVOS:
            nombre, tipo = UI_ARCHIVOS[self.path]
            try:
                with open(os.path.join(APP_DIR, "ui", nombre), "rb") as f:
                    return self._enviar(200, f.read(), tipo)
            except OSError:
                return self._enviar(404, {"error": "Falta la carpeta ui; copia de nuevo los archivos de la app."})
        if self.headers.get("X-Token") == TOKEN:
            if self.path == "/api/estado":
                return self._enviar(200, estado())
            if self.path == "/api/almacen":
                return self._enviar(200, almacen())
        self._enviar(404, {"error": "No encontrado"})

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Token") != TOKEN:
            return self._enviar(403, {"error": "No autorizado. Recarga la página."})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 5_000_000:
                raise ValueError("Petición demasiado grande.")
            d = json.loads(self.rfile.read(n) or b"{}")
            self._enviar(200, {"ok": True, "datos": accion(self.path, d)})
        except (ValueError, KeyError, OSError) as e:
            self._enviar(400, {"error": str(e) or type(e).__name__})
        except Exception as e:
            log("Error:\n" + traceback.format_exc())
            self._enviar(500, {"error": f"{type(e).__name__}: {e}"})


def main():
    desbloquear_guardados()
    threading.Thread(target=trabajador, args=(procesar_cola_ws,), daemon=True).start()
    threading.Thread(target=trabajador, args=(procesar_cola_portal,), daemon=True).start()
    servidor = None
    for puerto in range(8765, 8785):
        try:
            servidor = ThreadingHTTPServer(("127.0.0.1", puerto), Handler)
            break
        except OSError:
            continue
    if servidor is None:
        sys.exit("No hay puertos libres entre 8765 y 8784.")
    url = f"http://127.0.0.1:{servidor.server_address[1]}/"
    log(f"Descarga SAT lista en {url}  (cierra esta ventana para detenerla)")
    if "--sin-navegador" not in sys.argv:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
