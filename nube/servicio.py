# -*- coding: utf-8 -*-
"""
Descarga SAT en la nube (Vercel + Supabase), solo con RFC y contraseña (CIEC).

En Vercel no hay disco permanente ni procesos de fondo:
  * Todo se guarda en Supabase (tablas + Storage "cfdi").
  * La cola avanza en tramos cortos cada vez que la página llama /api/procesar,
    así que la descarga corre mientras alguien tenga la app abierta (igual
    que antes, la sesión del SAT con captcha necesita a una persona).
  * Las cookies de la sesión del SAT se guardan cifradas entre llamadas.
"""
import calendar
import csv
import io
import json
import re
import secrets
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import portal
from cfdi_lib import (CATALOGO, PLANTILLA_BASICA, PLANTILLA_CIERRE, TIPOS_CFDI, escribir_libro,
                      leer_cfdi, plantilla_con_tipos, resumen_cfdi, validar_plantilla)
from nube import supa
from nube.cifrado import cifrar, descifrar

MX = timezone(timedelta(hours=-6), "CDMX")  # sin horario de verano desde 2022
ACTIVOS = ("pendiente", "solicitada", "bajando")
RE_RFC = re.compile(r"^[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}$")
PRESUPUESTO = 50          # segundos de trabajo por llamada a /api/procesar
PAUSA_XML = 0.15          # pausa entre XML para no saturar al SAT
LOTE_GUARDADO = 20        # cada cuántos XML se guarda el avance
MSG_SIN_SESION = "En espera: entra al SAT con la contraseña y el captcha de este RFC"


# ----------------------------------------------------------------- utilidades
def ahora_utc():
    return datetime.now(timezone.utc)


def iso_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hoy():
    return datetime.now(MX).date()


def log(msg, usuario=""):
    try:
        supa.insertar("bitacora", {"usuario": usuario or "", "mensaje": str(msg)[:2000]})
    except Exception:
        pass


def dir_tipo(job):
    return "Emitidos" if job["tipo"] == "emitidos" else "Recibidos"


def rfc_info(rfc):
    filas = supa.seleccionar("contribuyentes", {"rfc": f"eq.{rfc}"})
    return filas[0] if filas else None


def exigir_rfc(rfc):
    if not rfc or not rfc_info(rfc):
        raise ValueError("RFC no registrado.")


def validar_fecha(v):
    if v:
        date.fromisoformat(v)
    return v or None


# ------------------------------------------------------------------- estado
def plantillas():
    filas = supa.seleccionar("plantillas", {"select": "nombre,datos", "order": "orden.asc"})
    if not filas:
        supa.insertar("plantillas", [{"nombre": p["nombre"], "datos": p} for p in (PLANTILLA_CIERRE, PLANTILLA_BASICA)],
                      conflicto="nombre", ignorar=True)
        filas = supa.seleccionar("plantillas", {"select": "nombre,datos", "order": "orden.asc"})
    return [plantilla_con_tipos(f["datos"]) for f in filas]


def estado(usuario):
    sesiones = {s["rfc"]: s["estado"] for s in supa.seleccionar("sesiones_sat", {"select": "rfc,estado"})}
    rfcs = [dict(r, modo="ciec", vence="", abierto=sesiones.get(r["rfc"]) == "activa")
            for r in supa.seleccionar("contribuyentes", {"select": "rfc,nombre", "order": "rfc.asc"})]
    jobs = supa.seleccionar("solicitudes", {"select": "*", "order": "creado.desc", "limit": "500"})
    log_filas = supa.seleccionar("bitacora", {"select": "ts,usuario,mensaje", "order": "id.desc", "limit": "120"})
    lineas = []
    for f in reversed(log_filas):
        ts = datetime.fromisoformat(f["ts"].replace("Z", "+00:00")).astimezone(MX)
        quien = f"  [{f['usuario']}]" if f.get("usuario") else ""
        lineas.append(f"{ts:%Y-%m-%d %H:%M:%S}{quien}  {f['mensaje']}")
    for j in jobs:
        j["via"] = "portal"
    return {"rfcs": rfcs, "jobs": jobs, "log": lineas, "plantillas": plantillas(), "usuario": usuario,
            "llavero": False, "carpeta": ""}


# ------------------------------------------------- sesiones del portal del SAT
def _guardar_sesion(s, estado_sesion):
    supa.insertar("sesiones_sat", {"rfc": s.rfc or getattr(s, "_rfc_pendiente", ""), "estado": estado_sesion,
                                   "datos": cifrar(s.exportar()), "actualizado": iso_utc(ahora_utc()),
                                   "bloqueo_hasta": None}, conflicto="rfc")


def _cargar_sesion(rfc, estado_sesion):
    filas = supa.seleccionar("sesiones_sat", {"rfc": f"eq.{rfc}", "estado": f"eq.{estado_sesion}"})
    if not filas:
        return None
    datos = descifrar(filas[0]["datos"])
    if datos is None:
        return None
    return portal.SesionPortal.importar(datos, bitacora=log)


def _borrar_sesion(rfc):
    supa.borrar("sesiones_sat", {"rfc": f"eq.{rfc}"})


def ciec_captcha(rfc, usuario):
    rfc = (rfc or "").strip().upper()
    if not RE_RFC.match(rfc):
        raise ValueError("Escribe un RFC válido (12 o 13 caracteres).")
    s = portal.SesionPortal(bitacora=lambda m: log(m, usuario))
    try:
        imagen = s.captcha()
    except portal.ErrorPortal:
        raise
    except Exception as e:
        log(f"{rfc}: fallo al pedir el captcha -> {type(e).__name__}: {e}", usuario)
        raise ValueError(f"No se pudo conectar con el SAT ({type(e).__name__}). El detalle quedó en la Bitácora.") from e
    s._rfc_pendiente = rfc
    _guardar_sesion(s, "captcha")
    return {"rfc": rfc, "imagen": imagen, "recordada": False}


def ciec_entrar(rfc, password, captcha, nombre, usuario):
    rfc = (rfc or "").strip().upper()
    s = _cargar_sesion(rfc, "captcha")
    if s is None:
        raise ValueError("El captcha ya no es válido; pide otra imagen.")
    if not password:
        raise ValueError("Escribe la contraseña del SAT de este RFC.")
    if not (captcha or "").strip():
        raise ValueError("Escribe el texto del captcha.")
    s.bitacora = lambda m: log(m, usuario)
    try:
        s.entrar(rfc, password, captcha)
    except portal.ErrorPortal:
        _borrar_sesion(rfc)
        raise
    except Exception as e:
        _borrar_sesion(rfc)
        log(f"{rfc}: fallo al entrar -> {type(e).__name__}: {e}", usuario)
        lento = "Timeout" in type(e).__name__
        raise ValueError(("El SAT tardó demasiado en responder; intenta de nuevo." if lento else
                          f"No se pudo conectar con el SAT ({type(e).__name__}).") + " El detalle quedó en la Bitácora.") from e
    info = rfc_info(rfc)
    if info is None:
        supa.insertar("contribuyentes", {"rfc": rfc, "nombre": (nombre or "").strip()[:120]})
    elif (nombre or "").strip() and not info.get("nombre"):
        supa.actualizar("contribuyentes", {"rfc": f"eq.{rfc}"}, {"nombre": nombre.strip()[:120]})
    _guardar_sesion(s, "activa")
    log(f"{rfc}: sesión iniciada en el portal del SAT con contraseña", usuario)
    return {"rfc": rfc}


def eliminar_rfc(rfc, usuario):
    s = _cargar_sesion(rfc, "activa")
    if s:
        s.salir()
    _borrar_sesion(rfc)
    supa.borrar("contribuyentes", {"rfc": f"eq.{rfc}"})  # sus solicitudes se borran en cascada
    log(f"{rfc}: eliminado de la app (los XML descargados se conservan)", usuario)


# ----------------------------------------------------------------- solicitudes
def partir_por_mes(desde, hasta):
    tramos, d = [], desde
    while d <= hasta:
        fin = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        tramos.append((d, min(fin, hasta)))
        d = fin + timedelta(days=1)
    return tramos


def crear_jobs(rfcs, desde, hasta, tipos, formato, usuario):
    if desde > hasta:
        raise ValueError("La fecha inicial es mayor que la final.")
    hasta = min(hasta, hoy())
    if not rfcs:
        raise ValueError("Selecciona al menos un RFC.")
    if not tipos:
        raise ValueError("Marca Emitidos, Recibidos o ambos.")
    validos = {r["rfc"] for r in supa.seleccionar("contribuyentes", {"select": "rfc"})}
    nuevos = []
    for rfc in rfcs:
        if rfc not in validos:
            continue
        for d, h in partir_por_mes(desde, hasta):
            for tipo in tipos:
                nuevos.append({"id": secrets.token_hex(6), "rfc": rfc, "tipo": tipo, "formato": formato,
                               "desde": d.isoformat(), "hasta": h.isoformat(), "estado": "pendiente",
                               "mensaje": "En cola", "creado_por": usuario.get("email", "")})
    supa.insertar("solicitudes", nuevos)
    return len(nuevos)


def _guardar_job(job, *campos):
    supa.actualizar("solicitudes", {"id": f"eq.{job['id']}"}, {c: job[c] for c in campos})


def _tomar_rfc(rfc):
    """Bloquea la sesión de un RFC para que solo una llamada la use a la vez."""
    ahora = ahora_utc()
    filas = supa.actualizar(
        "sesiones_sat",
        {"rfc": f"eq.{rfc}", "estado": "eq.activa",
         "or": f"(bloqueo_hasta.is.null,bloqueo_hasta.lt.{iso_utc(ahora)})"},
        {"bloqueo_hasta": iso_utc(ahora + timedelta(seconds=PRESUPUESTO + 150))}, devolver=True)
    return bool(filas)


def procesar(usuario):
    """Avanza una solicitud durante ~PRESUPUESTO segundos. La página la llama en bucle."""
    limite = time.monotonic() + PRESUPUESTO
    jobs = supa.seleccionar("solicitudes", {"estado": "in.(pendiente,bajando)", "order": "creado.asc"})
    if not jobs:
        return {"trabajando": False}
    activas = {s["rfc"] for s in supa.seleccionar("sesiones_sat", {"select": "rfc", "estado": "eq.activa"})}
    for job in jobs:
        if job["rfc"] not in activas:
            if job["mensaje"] != MSG_SIN_SESION:
                job["mensaje"] = MSG_SIN_SESION
                _guardar_job(job, "mensaje")
            continue
        if not _tomar_rfc(job["rfc"]):
            continue
        s = _cargar_sesion(job["rfc"], "activa")
        if s is None:
            _borrar_sesion(job["rfc"])
            continue
        s.bitacora = lambda m: log(m, usuario.get("email", ""))
        try:
            avanzar(job, s, limite)
        except portal.SesionExpirada as e:
            _borrar_sesion(job["rfc"])
            job.update(estado="pendiente", mensaje=str(e))
            _guardar_job(job, "estado", "mensaje")
            log(f"{job['rfc']}: la sesión del portal se cerró")
            return {"trabajando": True}
        except Exception as e:
            detalle = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
            job.update(estado="error", mensaje=detalle[:400])
            _guardar_job(job, "estado", "mensaje")
            log(f"{job['rfc']} {job['tipo']} {job['desde']}: {detalle[:300]}")
        if s.activa:
            _guardar_sesion(s, "activa")  # también libera el bloqueo
        else:
            _borrar_sesion(job["rfc"])
        return {"trabajando": True}
    return {"trabajando": False}


def avanzar(job, s, limite):
    if job["estado"] == "pendiente":
        job.update(estado="bajando", mensaje="Consultando el portal del SAT")
        _guardar_job(job, "estado", "mensaje")
    if job["fase"] == "listar":
        _listar(job, s, limite)
    if job["fase"] == "bajar" and job["estado"] == "bajando" and time.monotonic() < limite:
        _bajar(job, s, limite)


# --- fase 1: listado de comprobantes (por día, se puede reanudar) -------------
def _guardar_listado(job, lista):
    if not lista:
        return
    filas, estados = {}, {}
    for r in lista:
        uuid = r["uuid"].upper()
        filas[uuid] = {"solicitud_id": job["id"], "uuid": uuid, "rfc": job["rfc"],
                       "datos": {k: v for k, v in r.items() if k != "url_xml"}, "url_xml": r.get("url_xml", "")}
        if r.get("estado"):
            estados[uuid] = {"rfc": job["rfc"], "uuid": uuid, "estado": r["estado"]}
    supa.insertar_lotes("listado", list(filas.values()), conflicto="solicitud_id,uuid")
    supa.insertar_lotes("estados", list(estados.values()), conflicto="rfc,uuid")


def _es_mes_completo(desde, hasta):
    siguiente = (hasta.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (desde.day == 1 and (desde.year, desde.month) == (hasta.year, hasta.month)
            and hasta == siguiente - timedelta(days=1))


def _listar(job, s, limite):
    desde = date.fromisoformat(job["desde"])
    hasta = min(date.fromisoformat(job["hasta"]), hoy())
    dias = (hasta - desde).days + 1
    if job["cursor"] == 0 and _es_mes_completo(desde, hasta):
        lista = s._buscar(job["tipo"], datetime(desde.year, desde.month, 1),
                          datetime(hasta.year, hasta.month, hasta.day, 23, 59, 59), mes_completo=True)
        if len(lista) < portal.TOPE:
            _guardar_listado(job, lista)
            return _terminar_listado(job)
    avisos = job.get("avisos") or []
    while job["cursor"] < dias:
        dia = desde + timedelta(days=job["cursor"])
        job["mensaje"] = f"Consultando día {job['cursor'] + 1} de {dias}"
        _guardar_job(job, "mensaje")
        _guardar_listado(job, s._buscar_dia(job["tipo"], dia, avisos))
        job["cursor"] += 1
        job["avisos"] = avisos
        _guardar_job(job, "cursor", "avisos")
        if time.monotonic() > limite and job["cursor"] < dias:
            return
    _terminar_listado(job)


COLS_LISTADO = ["uuid", "estado", "fechaEmision", "rfcEmisor", "nombreEmisor", "rfcReceptor",
                "nombreReceptor", "total", "efecto", "fechaCertificacion", "fechaCancelacion"]


def _terminar_listado(job):
    filas = supa.seleccionar("listado", {"solicitud_id": f"eq.{job['id']}", "select": "uuid,datos"}, todo=True)
    job["num_cfdis"] = len(filas)
    if not filas:
        job.update(estado="sin_datos", mensaje="El SAT no tiene comprobantes en este periodo")
        return _guardar_job(job, "estado", "mensaje", "num_cfdis")
    texto = io.StringIO()
    w = csv.writer(texto)
    w.writerow(COLS_LISTADO)
    for f in filas:
        w.writerow([f["datos"].get(c, "") for c in COLS_LISTADO])
    supa.subir(f"{job['rfc']}/Listados/{dir_tipo(job)}_{job['desde']}_a_{job['hasta']}.csv",
               texto.getvalue().encode("utf-8-sig"), "text/csv")
    if job["formato"] == "Metadata":
        job.update(estado="descargada", mensaje=f"Listado con {len(filas)} comprobantes (en Almacén > Listados)")
        return _guardar_job(job, "estado", "mensaje", "num_cfdis")
    job.update(fase="bajar", mensaje=f"{len(filas)} comprobantes encontrados; descargando XML")
    _guardar_job(job, "fase", "mensaje", "num_cfdis")


# --- fase 2: descarga de XML (por lotes, se puede reanudar) -------------------
def _fila_cfdi(rfc, origen, uuid_defecto, fecha_defecto, data):
    c = leer_cfdi(data)
    uuid = ((c or {}).get("UUID") or uuid_defecto).upper()
    fecha = (c or {}).get("FechaEmision") or fecha_defecto
    archivo = re.sub(r"[^\w-]", "_", uuid)
    ruta = f"{rfc}/{origen}/{fecha[:4]}/{fecha[5:7]}/{archivo}.xml"
    return ruta, {"rfc": rfc, "origen": origen, "uuid": uuid, "mes": fecha[:7], "fecha": fecha,
                  "tipo": (c or {}).get("Tipo", ""), "ruta": ruta,
                  "resumen": resumen_cfdi(c) if c else None, "datos": c}


def _bajar(job, s, limite):
    origen = dir_tipo(job)
    nuevos, marcados = [], []

    def guardar_avance():
        if nuevos:
            supa.insertar("cfdis", nuevos, conflicto="rfc,origen,uuid")
        if marcados:
            supa.actualizar("listado", {"solicitud_id": f"eq.{job['id']}", "uuid": supa.en_lista(marcados)},
                            {"descargado": True})
        job["mensaje"] = f"Descargando XML: {job['archivos']} nuevos, {job['ya']} ya estaban"
        _guardar_job(job, "archivos", "ya", "sin_xml", "fallos", "mensaje")
        nuevos.clear()
        marcados.clear()

    while True:
        pend = supa.seleccionar("listado", {"solicitud_id": f"eq.{job['id']}", "descargado": "is.false",
                                            "select": "uuid,url_xml,datos", "limit": "100"})
        if not pend:
            break
        existentes = {r["uuid"] for r in supa.seleccionar(
            "cfdis", {"rfc": f"eq.{job['rfc']}", "origen": f"eq.{origen}",
                      "uuid": supa.en_lista([p["uuid"] for p in pend]), "select": "uuid"})}
        for p in pend:
            if p["uuid"] in existentes:
                job["ya"] += 1
                marcados.append(p["uuid"])
            elif not p["url_xml"]:
                job["sin_xml"] += 1
                marcados.append(p["uuid"])
        for p in pend:
            if p["uuid"] in existentes or not p["url_xml"]:
                continue
            if time.monotonic() > limite:
                return guardar_avance()
            data = s.bajar_xml(p["url_xml"])
            marcados.append(p["uuid"])
            if data is None:
                job["fallos"] += 1
                if job["fallos"] >= 3:
                    guardar_avance()
                    raise ValueError(
                        f"El SAT dejó de entregar XML después de {job['archivos']}. Lo más probable es que este RFC "
                        "alcanzó el límite de 2,000 descargas diarias. Pulsa Reintentar mañana: lo ya "
                        "descargado no se vuelve a bajar.")
                continue
            job["fallos"] = 0
            fecha = p["datos"].get("fechaEmision") or job["desde"]
            ruta, fila = _fila_cfdi(job["rfc"], origen, p["uuid"], fecha, data)
            supa.subir(ruta, data, "application/xml")
            nuevos.append(fila)
            job["archivos"] += 1
            if len(marcados) >= LOTE_GUARDADO:
                guardar_avance()
            time.sleep(PAUSA_XML)
        guardar_avance()
    partes = [f"{job['archivos']} XML nuevos"]
    if job["ya"]:
        partes.append(f"{job['ya']} ya estaban")
    if job["sin_xml"]:
        partes.append(f"{job['sin_xml']} sin XML disponible (cancelados)")
    avisos = job.get("avisos") or []
    job.update(estado="descargada", mensaje="Listo: " + ", ".join(partes) + (". " + " ".join(avisos) if avisos else ""))
    _guardar_job(job, "estado", "mensaje")
    log(f"{job['rfc']} {job['tipo']} {job['desde']}: {job['mensaje']}")


# ------------------------------------------------------------ comprobantes
def estados_de(rfc):
    return {f["uuid"]: f["estado"] for f in
            supa.seleccionar("estados", {"rfc": f"eq.{rfc}", "select": "uuid,estado"}, todo=True)}


def _filtro_fechas(params, desde, hasta):
    if desde:
        params.append(("fecha", f"gte.{desde}"))
    if hasta:
        params.append(("fecha", f"lte.{hasta}T23:59:59"))
    return params


def listar_cfdis(rfc, desde=None, hasta=None, limite=20000):
    estados = estados_de(rfc)
    todas = supa.seleccionar("cfdis", [("rfc", f"eq.{rfc}"), ("resumen", "not.is.null"),
                                       ("select", "origen,fecha,resumen"), ("order", "fecha.desc")], todo=True)
    filas, meses = [], {}
    for f in todas:
        r = f["resumen"]
        origen = f["origen"][:-1]
        otro = r["receptor"] if f["origen"] == "Emitidos" else r["emisor"]
        fila = {k: v for k, v in r.items() if k not in ("emisor", "receptor")} | {
            "origen": origen, "rfc": otro[0], "nombre": otro[1], "estado": estados.get(r["uuid"].upper(), "")}
        # Resumen mensual: ingresos menos egresos, sin cancelados, en MXN.
        if fila["tipo"] in ("I", "E") and fila["estado"] != "Cancelado":
            m = meses.setdefault(fila["fecha"][:7], {"emitido": 0.0, "recibido": 0.0, "iva_emitido": 0.0, "iva_recibido": 0.0})
            signo = -1 if fila["tipo"] == "E" else 1
            clave = "emitido" if origen == "Emitido" else "recibido"
            m[clave] += signo * fila["total"] * fila["tc"]
            m["iva_" + clave] += signo * fila["iva"] * fila["tc"]
        dia = fila["fecha"][:10]
        if (desde and dia < desde) or (hasta and dia > hasta):
            continue
        filas.append(fila)
    resumen = [dict(mes=k, **{c: round(v, 2) for c, v in m.items()}) for k, m in sorted(meses.items())][-12:]
    return {"total": len(filas), "filas": filas[:limite], "meses": resumen}


# --------------------------------------------------------------- reportes
def generar_reporte(rfc, plantilla_nombre, desde, hasta, tipos, comprobantes, usuario):
    todas = plantillas()
    plantilla = next((q for q in todas if q["nombre"] == plantilla_nombre), todas[0])
    comprobantes = [t for t in TIPOS_CFDI if t in (comprobantes or plantilla.get("tipos") or TIPOS_CFDI)]
    estados = estados_de(rfc)
    hojas = []
    for tipo in tipos:
        hoja = "Emitidos" if tipo == "emitidos" else "Recibidos"
        params = _filtro_fechas([("rfc", f"eq.{rfc}"), ("origen", f"eq.{hoja}"), ("datos", "not.is.null"),
                                 ("tipo", supa.en_lista(comprobantes)), ("select", "uuid,datos")], desde, hasta)
        filas = []
        for f in supa.seleccionar("cfdis", params, todo=True):
            c = f["datos"]
            c.update(Archivo=f["uuid"] + ".xml", Origen=hoja[:-1], EstadoSAT=estados.get(f["uuid"], ""))
            filas.append(c)
        hojas.append((hoja, filas))
    total = sum(len(f) for _, f in hojas)
    if not total:
        raise ValueError("No hay XML de este contribuyente con esos filtros.")
    salida = io.BytesIO()
    escribir_libro(salida, plantilla, hojas)
    periodo = f"{desde}_a_{hasta}" if desde and hasta else "todo"
    nombre = f"{rfc}_{periodo}_{datetime.now(MX):%Y%m%d_%H%M%S}.xlsx"
    ruta = f"{rfc}/Reportes/{nombre}"
    supa.subir(ruta, salida.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    log(f"{rfc}: reporte '{plantilla['nombre']}' ({', '.join(TIPOS_CFDI[t] for t in comprobantes)}) "
        f"con {total} comprobantes -> {nombre}", usuario)
    return {"archivo": nombre, "comprobantes": total, "url": supa.url_firmada(ruta, 600, nombre)}


def guardar_plantilla(p):
    p = validar_plantilla(p)
    supa.insertar("plantillas", {"nombre": p["nombre"], "datos": p}, conflicto="nombre")
    return p


def eliminar_plantilla(nombre):
    if len(plantillas()) <= 1:
        raise ValueError("Debe quedar al menos una plantilla.")
    supa.borrar("plantillas", {"nombre": f"eq.{nombre}"})


# --------------------------------------------------------------- almacén
def almacen():
    meses = {}
    for f in supa.seleccionar("almacen_resumen", {"select": "rfc,mes,emitidos,recibidos"}, todo=True):
        meses.setdefault(f["rfc"], []).append({"mes": f["mes"], "Emitidos": f["emitidos"], "Recibidos": f["recibidos"]})
    return [{"rfc": r["rfc"], "nombre": r.get("nombre", ""),
             "meses": sorted(meses.get(r["rfc"], []), key=lambda m: m["mes"], reverse=True)}
            for r in supa.seleccionar("contribuyentes", {"select": "rfc,nombre", "order": "rfc.asc"})]


def zip_mes(rfc, mes, usuario):
    if not re.fullmatch(r"\d{4}-\d{2}", mes or ""):
        raise ValueError("Mes inválido.")
    filas = supa.seleccionar("cfdis", {"rfc": f"eq.{rfc}", "mes": f"eq.{mes}", "select": "origen,uuid,ruta"}, todo=True)
    if not filas:
        raise ValueError("No hay XML de ese mes.")
    with ThreadPoolExecutor(8) as ex:
        contenidos = list(ex.map(lambda f: supa.bajar(f["ruta"]), filas))
    salida = io.BytesIO()
    with zipfile.ZipFile(salida, "w", zipfile.ZIP_DEFLATED) as z:
        for f, data in zip(filas, contenidos):
            z.writestr(f"{f['origen']}/{f['uuid']}.xml", data)
    nombre = f"{rfc}_{mes}_XML.zip"
    ruta = f"{rfc}/Zips/{nombre}"
    supa.subir(ruta, salida.getvalue(), "application/zip")
    log(f"{rfc}: ZIP de {mes} con {len(filas)} XML", usuario)
    return {"url": supa.url_firmada(ruta, 600, nombre), "archivos": len(filas)}


# ----------------------------------------------------------------- acciones
def accion(ruta, d, usuario):
    quien = usuario.get("email", "")
    if ruta == "/api/procesar":
        return procesar(usuario)
    if ruta == "/api/rfc/eliminar":
        exigir_rfc(d.get("rfc"))
        return eliminar_rfc(d["rfc"], quien)
    if ruta == "/api/rfc/nombre":
        exigir_rfc(d.get("rfc"))
        return supa.actualizar("contribuyentes", {"rfc": f"eq.{d['rfc']}"}, {"nombre": str(d.get("nombre", "")).strip()[:120]})
    if ruta == "/api/ciec/captcha":
        return ciec_captcha(d.get("rfc"), quien)
    if ruta == "/api/ciec/entrar":
        return ciec_entrar(d.get("rfc"), d.get("password", ""), d.get("captcha", ""), d.get("nombre", ""), quien)
    if ruta == "/api/descargar":
        n = crear_jobs(d.get("rfcs", []), date.fromisoformat(d["desde"]), date.fromisoformat(d["hasta"]),
                       [t for t in ("emitidos", "recibidos") if d.get(t)],
                       "Metadata" if d.get("formato") == "Metadata" else "CFDI", usuario)
        log(f"{n} solicitud(es) nuevas", quien)
        return {"creadas": n}
    if ruta == "/api/job/reintentar":
        filas = supa.actualizar("solicitudes", {"id": f"eq.{d['id']}", "estado": "eq.error"},
                                {"estado": "pendiente", "mensaje": "En cola", "fallos": 0, "ya": 0, "sin_xml": 0},
                                devolver=True)
        if filas:  # lo que no se bajó se vuelve a intentar; lo ya guardado se salta
            supa.actualizar("listado", {"solicitud_id": f"eq.{d['id']}"}, {"descargado": False})
        return None
    if ruta == "/api/job/limpiar":
        return supa.borrar("solicitudes", {"estado": "not.in.(pendiente,solicitada,bajando)"})
    if ruta == "/api/job/cancelar":
        return supa.borrar("solicitudes", {"id": f"eq.{d['id']}"})
    if ruta == "/api/reporte":
        exigir_rfc(d.get("rfc"))
        desde, hasta = validar_fecha(d.get("desde")), validar_fecha(d.get("hasta"))
        tipos = [t for t in ("emitidos", "recibidos") if d.get(t, True)]
        if not tipos:
            raise ValueError("Marca Emitidos, Recibidos o ambos.")
        comprobantes = [t for t in TIPOS_CFDI if t in (d.get("comprobantes") or [])]
        if "comprobantes" in d and not comprobantes:
            raise ValueError("Marca al menos un tipo de comprobante (Ingreso, Egreso...).")
        return generar_reporte(d["rfc"], d.get("plantilla"), desde, hasta, tipos, comprobantes or None, quien)
    if ruta == "/api/cfdis":
        if not d.get("rfc") or not rfc_info(d["rfc"]):
            raise ValueError("Elige un contribuyente.")
        return listar_cfdis(d["rfc"], validar_fecha(d.get("desde")), validar_fecha(d.get("hasta")))
    if ruta == "/api/zip":
        exigir_rfc(d.get("rfc"))
        return zip_mes(d["rfc"], d.get("mes"), quien)
    if ruta == "/api/plantilla/guardar":
        return guardar_plantilla(d["plantilla"])
    if ruta == "/api/plantilla/eliminar":
        return eliminar_plantilla(d["nombre"])
    raise ValueError("Acción desconocida.")


CATALOGO_TITULOS = {k: v[0] for k, v in CATALOGO.items()}
