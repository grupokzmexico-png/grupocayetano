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

import portal
from cfdi_lib import (CATALOGO, PLANTILLA_BASICA, PLANTILLA_CIERRE, TIPOS_CFDI, escribir_libro,
                      estados_de_metadata, leer_cfdi, resumen_cfdi, validar_plantilla)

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


# --------------------------------------------------------------- reporte Excel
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


def generar_reporte(rfc, plantilla_nombre=None, desde=None, hasta=None, tipos=("emitidos", "recibidos"),
                    comprobantes=None):
    base = carpeta_rfc(rfc)
    if not os.path.isdir(base):
        raise ValueError("Todavía no hay XML descargados de este RFC.")
    plantilla = next((q for q in config["plantillas"] if q["nombre"] == plantilla_nombre), config["plantillas"][0])
    comprobantes = set(comprobantes or plantilla.get("tipos") or TIPOS_CFDI)
    estados = leer_json(os.path.join(base, "_estados.json"), {})
    periodo = f"{desde}_a_{hasta}" if desde and hasta else "todo"
    os.makedirs(os.path.join(base, "Reportes"), exist_ok=True)
    ruta = os.path.join(base, "Reportes", f"{rfc}_{periodo}_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    hojas = []
    for tipo in tipos:
        hoja = "Emitidos" if tipo == "emitidos" else "Recibidos"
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
        hojas.append((hoja, filas))
    escribir_libro(ruta, plantilla, hojas)
    total = sum(len(f) for _, f in hojas)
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
                        _cache_cfdi[ruta] = (mt, resumen_cfdi(c) if c else None)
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
