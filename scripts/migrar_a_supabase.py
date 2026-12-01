# -*- coding: utf-8 -*-
"""
Sube a Supabase lo que ya tienes en la app de escritorio: contribuyentes,
plantillas, estatus (vigente/cancelado) y todos los XML descargados.

Uso (desde la carpeta de la app, con el Python de la app de escritorio):
    .venv\\Scripts\\python.exe scripts\\migrar_a_supabase.py

Lee SUPABASE_URL y SUPABASE_SERVICE_ROLE_KEY del archivo .env de esta carpeta
(o de las variables de entorno). Se puede volver a ejecutar: lo que ya está
en Supabase no se vuelve a subir.
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)


def cargar_env():
    ruta = os.path.join(RAIZ, ".env")
    if not os.path.exists(ruta):
        return
    with open(ruta, encoding="utf-8") as f:
        for linea in f:
            linea = linea.strip()
            if linea and not linea.startswith("#") and "=" in linea:
                k, v = linea.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


cargar_env()

from cfdi_lib import plantilla_con_tipos, validar_plantilla  # noqa: E402
from nube import supa  # noqa: E402
from nube.servicio import _fila_cfdi  # noqa: E402


def leer_json(ruta, defecto):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return defecto


def main():
    config = leer_json(os.path.join(RAIZ, "datos", "config.json"), {})
    carpeta = config.get("carpeta") or os.path.join(RAIZ, "Descargas")
    if not os.path.isdir(carpeta):
        carpeta = os.path.join(RAIZ, "Descargas")
    print(f"Carpeta de XML: {carpeta}")

    for p in config.get("plantillas", []):
        p = validar_plantilla(plantilla_con_tipos(p))
        supa.insertar("plantillas", {"nombre": p["nombre"], "datos": p}, conflicto="nombre")
    print(f"Plantillas: {len(config.get('plantillas', []))}")

    rfcs = [r for r in config.get("rfcs", [])]
    # También los RFC que solo tienen carpeta de descargas.
    vistos = {r["rfc"] for r in rfcs}
    if os.path.isdir(carpeta):
        for n in sorted(os.listdir(carpeta)):
            tiene_xml = any(os.path.isdir(os.path.join(carpeta, n, o)) for o in ("Emitidos", "Recibidos"))
            if n not in vistos and tiene_xml:
                rfcs.append({"rfc": n, "nombre": ""})
                vistos.add(n)

    for r in rfcs:
        rfc = r["rfc"]
        supa.insertar("contribuyentes", {"rfc": rfc, "nombre": r.get("nombre", "")}, conflicto="rfc", ignorar=True)
        base = os.path.join(carpeta, rfc)
        estados = leer_json(os.path.join(base, "_estados.json"), {})
        supa.insertar_lotes("estados", [{"rfc": rfc, "uuid": u.upper(), "estado": e} for u, e in estados.items() if e],
                            conflicto="rfc,uuid")
        for origen in ("Emitidos", "Recibidos"):
            raiz = os.path.join(base, origen)
            if not os.path.isdir(raiz):
                continue
            ya = {f["uuid"] for f in supa.seleccionar("cfdis", {"rfc": f"eq.{rfc}", "origen": f"eq.{origen}",
                                                                 "select": "uuid"}, todo=True)}
            archivos = [os.path.join(d, n) for d, _, ns in os.walk(raiz) for n in ns if n.lower().endswith(".xml")]
            pendientes = [a for a in archivos if os.path.splitext(os.path.basename(a))[0].upper() not in ya]
            print(f"{rfc} {origen}: {len(archivos)} XML, {len(pendientes)} por subir")

            def subir(ruta_local):
                with open(ruta_local, "rb") as f:
                    data = f.read()
                nombre = os.path.splitext(os.path.basename(ruta_local))[0]
                partes = os.path.relpath(ruta_local, raiz).split(os.sep)
                fecha_defecto = f"{partes[0]}-{partes[1]}-01" if len(partes) >= 3 else "2000-01-01"
                ruta, fila = _fila_cfdi(rfc, origen, nombre, fecha_defecto, data)
                supa.subir(ruta, data, "application/xml")
                return fila

            for i in range(0, len(pendientes), 200):
                with ThreadPoolExecutor(8) as ex:
                    filas = list(ex.map(subir, pendientes[i:i + 200]))
                unicas = {(f["rfc"], f["origen"], f["uuid"]): f for f in filas}
                supa.insertar("cfdis", list(unicas.values()), conflicto="rfc,origen,uuid")
                print(f"  subidos {min(i + 200, len(pendientes))} de {len(pendientes)}")
    print("Listo.")


if __name__ == "__main__":
    main()
