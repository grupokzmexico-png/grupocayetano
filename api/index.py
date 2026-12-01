# -*- coding: utf-8 -*-
"""Punto de entrada en Vercel: Flask con login de Supabase y las rutas /api/*."""
import json
import os
import sys
import traceback

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)

from flask import Flask, Response, g, request, send_from_directory  # noqa: E402

from nube import servicio, supa  # noqa: E402

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2_000_000

COOKIE_AT, COOKIE_RT = "sb_at", "sb_rt"
UI = {"tabler.min.css", "tabler.min.js"}


def _json(datos, codigo=200):
    return Response(json.dumps(datos, ensure_ascii=False), codigo, mimetype="application/json",
                    headers={"Cache-Control": "no-store"})


def _poner_cookies(resp, tok):
    seguro = request.scheme == "https" or request.host.split(":")[0] != "localhost"
    resp.set_cookie(COOKIE_AT, tok["access_token"], max_age=int(tok.get("expires_in") or 3600),
                    httponly=True, secure=seguro, samesite="Lax", path="/")
    resp.set_cookie(COOKIE_RT, tok["refresh_token"], max_age=30 * 24 * 3600,
                    httponly=True, secure=seguro, samesite="Lax", path="/")


def _usuario():
    """Valida la sesión con Supabase Auth; si el token venció, lo renueva."""
    u, at, rt = None, request.cookies.get(COOKIE_AT), request.cookies.get(COOKIE_RT)
    if at:
        u = supa.auth_usuario(at)
    if not u and rt:
        tok = supa.auth_renovar(rt)
        if tok:
            g.tokens_nuevos = tok
            u = tok.get("user")
    if not u:
        return None
    meta = u.get("user_metadata") or {}
    email = u.get("email", "")
    return {"email": email, "nombre": meta.get("nombre") or meta.get("full_name") or email.split("@")[0]}


@app.after_request
def _despues(resp):
    tok = g.pop("tokens_nuevos", None)
    if tok:
        _poner_cookies(resp, tok)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    return resp


def _protegido():
    if request.method == "POST" and request.headers.get("X-Requested-With") != "fetch":
        return None, _json({"error": "Petición no permitida."}, 403)
    try:
        u = _usuario()
    except supa.ErrorSupabase as e:
        return None, _json({"error": str(e)}, 500)
    if not u:
        return None, _json({"error": "Inicia sesión.", "login": True}, 401)
    return u, None


# ------------------------------------------------------------------ páginas
@app.get("/")
def inicio():
    with open(os.path.join(RAIZ, "web", "interfaz_nube.html"), encoding="utf-8") as f:
        html = f.read().replace('"__CATALOGO__"', json.dumps(servicio.CATALOGO_TITULOS, ensure_ascii=False))
    return Response(html, mimetype="text/html", headers={"Cache-Control": "no-store"})


@app.get("/ui/<nombre>")
def ui(nombre):
    if nombre not in UI:
        return _json({"error": "No encontrado"}, 404)
    resp = send_from_directory(os.path.join(RAIZ, "ui"), nombre)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.get("/api/salud")
def salud():
    faltan = [v for v in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_ANON_KEY", "APP_SECRET")
              if not os.environ.get(v)]
    return _json({"ok": not faltan, "faltan": faltan})


# ------------------------------------------------------------------ sesión
@app.post("/api/login")
def login():
    if request.headers.get("X-Requested-With") != "fetch":
        return _json({"error": "Petición no permitida."}, 403)
    d = request.get_json(silent=True) or {}
    try:
        tok = supa.auth_entrar(str(d.get("email", "")).strip(), str(d.get("password", "")))
    except ValueError as e:
        return _json({"error": str(e)}, 401)
    except supa.ErrorSupabase as e:
        return _json({"error": str(e)}, 500)
    resp = _json({"ok": True})
    _poner_cookies(resp, tok)
    servicio.log("Inició sesión en la app", (tok.get("user") or {}).get("email", ""))
    return resp


@app.post("/api/logout")
def logout():
    at = request.cookies.get(COOKIE_AT)
    if at:
        supa.auth_salir(at)
    resp = _json({"ok": True})
    resp.delete_cookie(COOKIE_AT, path="/")
    resp.delete_cookie(COOKIE_RT, path="/")
    return resp


# ------------------------------------------------------------------ API
def _ejecutar(fn):
    try:
        return fn()
    except (ValueError, KeyError) as e:  # incluye portal.ErrorPortal
        return _json({"error": str(e) or type(e).__name__}, 400)
    except supa.ErrorSupabase as e:
        return _json({"error": str(e)}, 500)
    except Exception as e:
        traceback.print_exc()
        servicio.log("Error:\n" + traceback.format_exc()[-1500:])
        return _json({"error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/estado")
def api_estado():
    u, err = _protegido()
    return err or _ejecutar(lambda: _json(servicio.estado(u)))


@app.get("/api/almacen")
def api_almacen():
    u, err = _protegido()
    return err or _ejecutar(lambda: _json(servicio.almacen()))


@app.post("/api/<path:accion>")
def api_accion(accion):
    u, err = _protegido()
    if err:
        return err
    d = request.get_json(silent=True) or {}
    return _ejecutar(lambda: _json({"ok": True, "datos": servicio.accion("/api/" + accion, d, u)}))


@app.errorhandler(404)
def no_encontrado(_):
    return _json({"error": "No encontrado"}, 404)


if __name__ == "__main__":  # prueba local:  python api/index.py
    app.run(host="127.0.0.1", port=5050, debug=False)
