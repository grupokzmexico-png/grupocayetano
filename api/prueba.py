# -*- coding: utf-8 -*-
"""Versión de PRUEBA para Vercel: solo muestra la interfaz.

No guarda nada y no se conecta al SAT. La app real sigue siendo app.py
(se abre con Iniciar.bat en la PC).
"""
import json
import os
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)

from flask import Flask, Response, send_from_directory  # noqa: E402

from cfdi_lib import CATALOGO, PLANTILLA_BASICA, PLANTILLA_CIERRE, TIPOS_CFDI  # noqa: E402

AVISO = "Versión de prueba en línea: aquí no se conecta al SAT. Usa la app en tu PC (Iniciar.bat)."

app = Flask(__name__)


def _json(datos, codigo=200):
    return Response(json.dumps(datos, ensure_ascii=False), codigo,
                    mimetype="application/json", headers={"Cache-Control": "no-store"})


def _plantillas():
    salida = []
    for p in (PLANTILLA_CIERRE, PLANTILLA_BASICA):
        p = dict(p)
        p.setdefault("tipos", ["I", "E"] if p["nombre"] == PLANTILLA_CIERRE["nombre"] else list(TIPOS_CFDI))
        salida.append(p)
    return salida


@app.get("/")
def inicio():
    with open(os.path.join(RAIZ, "interfaz.html"), encoding="utf-8") as f:
        html = f.read().replace("__TOKEN__", "prueba").replace(
            '"__CATALOGO__"', json.dumps({k: v[0] for k, v in CATALOGO.items()}, ensure_ascii=False))
    return Response(html, mimetype="text/html")


@app.get("/ui/<nombre>")
def ui(nombre):
    return send_from_directory(os.path.join(RAIZ, "ui"), nombre)


@app.get("/api/estado")
def estado():
    return _json({"rfcs": [], "jobs": [], "log": [AVISO], "carpeta": "(prueba)",
                  "llavero": False, "plantillas": _plantillas()})


@app.get("/api/almacen")
def almacen():
    return _json([])


@app.route("/api/<path:accion>", methods=["GET", "POST"])
def accion(accion):
    return _json({"error": AVISO}, 400)
