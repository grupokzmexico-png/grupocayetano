# -*- coding: utf-8 -*-
"""
Cliente mínimo de Supabase (PostgREST, Storage y Auth) con requests.
Del lado del servidor se usa la llave service_role: nunca llega al navegador.
"""
import os
from urllib.parse import quote

import requests

BUCKET = "cfdi"
_http = requests.Session()


class ErrorSupabase(RuntimeError):
    pass


def _cfg():
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    srv = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if not url or not srv:
        raise ErrorSupabase("Faltan SUPABASE_URL o SUPABASE_SERVICE_ROLE_KEY en las variables de entorno.")
    return url, srv


def _cab(extra=None):
    _, srv = _cfg()
    h = {"apikey": srv, "Authorization": f"Bearer {srv}"}
    h.update(extra or {})
    return h


def _revisar(r):
    if r.status_code >= 400:
        try:
            d = r.json()
            msg = d.get("message") or d.get("msg") or d.get("error_description") or d.get("error") or r.text
        except ValueError:
            msg = r.text
        raise ErrorSupabase(f"Supabase {r.status_code}: {str(msg)[:300]}")
    return r


# ------------------------------------------------------------------ PostgREST
def seleccionar(tabla, params=None, todo=False, pagina=1000):
    """GET /rest/v1/tabla. Con todo=True recorre todas las páginas."""
    url, _ = _cfg()
    params = params or {}  # dict o lista de tuplas (para repetir una columna)
    if not todo:
        return _revisar(_http.get(f"{url}/rest/v1/{tabla}", params=params, headers=_cab(), timeout=60)).json()
    filas, desde = [], 0
    while True:
        cab = _cab({"Range-Unit": "items", "Range": f"{desde}-{desde + pagina - 1}"})
        lote = _revisar(_http.get(f"{url}/rest/v1/{tabla}", params=params, headers=cab, timeout=60)).json()
        filas += lote
        if len(lote) < pagina:
            return filas
        desde += pagina


def insertar(tabla, filas, conflicto=None, ignorar=False, devolver=False):
    """POST; con conflicto= hace upsert (merge, o ignora duplicados si ignorar=True)."""
    if isinstance(filas, list) and not filas:
        return []
    url, _ = _cfg()
    pref = ["return=representation" if devolver else "return=minimal"]
    params = {}
    if conflicto:
        pref.append("resolution=ignore-duplicates" if ignorar else "resolution=merge-duplicates")
        params["on_conflict"] = conflicto
    r = _revisar(_http.post(f"{url}/rest/v1/{tabla}", params=params, json=filas, timeout=60,
                            headers=_cab({"Prefer": ",".join(pref), "Content-Type": "application/json"})))
    return r.json() if devolver else None


def insertar_lotes(tabla, filas, conflicto=None, ignorar=False, lote=500):
    for i in range(0, len(filas), lote):
        insertar(tabla, filas[i:i + lote], conflicto=conflicto, ignorar=ignorar)


def actualizar(tabla, filtros, datos, devolver=False):
    url, _ = _cfg()
    r = _revisar(_http.patch(f"{url}/rest/v1/{tabla}", params=filtros, json=datos, timeout=60,
                             headers=_cab({"Prefer": "return=representation" if devolver else "return=minimal",
                                           "Content-Type": "application/json"})))
    return r.json() if devolver else None


def borrar(tabla, filtros):
    url, _ = _cfg()
    if not filtros:
        raise ValueError("Borrar sin filtro no está permitido.")
    _revisar(_http.delete(f"{url}/rest/v1/{tabla}", params=filtros, headers=_cab(), timeout=60))


def en_lista(valores):
    """Filtro PostgREST in.(...) con comillas para valores con símbolos."""
    return "in.(" + ",".join('"' + str(v).replace('"', '') + '"' for v in valores) + ")"


# ------------------------------------------------------------------ Storage
def _ruta(ruta):
    return quote(ruta, safe="/")


def subir(ruta, datos, tipo="application/octet-stream"):
    url, _ = _cfg()
    _revisar(_http.post(f"{url}/storage/v1/object/{BUCKET}/{_ruta(ruta)}", data=datos, timeout=120,
                        headers=_cab({"Content-Type": tipo, "x-upsert": "true", "Cache-Control": "no-store"})))


def bajar(ruta):
    url, _ = _cfg()
    return _revisar(_http.get(f"{url}/storage/v1/object/{BUCKET}/{_ruta(ruta)}", headers=_cab(), timeout=60)).content


def url_firmada(ruta, segundos=600, nombre=None):
    url, _ = _cfg()
    d = _revisar(_http.post(f"{url}/storage/v1/object/sign/{BUCKET}/{_ruta(ruta)}", json={"expiresIn": segundos},
                            headers=_cab({"Content-Type": "application/json"}), timeout=30)).json()
    firmada = d.get("signedURL") or d.get("signedUrl") or ""
    if not firmada:
        raise ErrorSupabase("Supabase no devolvió el enlace de descarga.")
    final = f"{url}/storage/v1{firmada}" if firmada.startswith("/") else firmada
    if nombre:
        final += ("&" if "?" in final else "?") + "download=" + quote(nombre)
    return final


# ------------------------------------------------------------------ Auth
def _cab_auth(token=None):
    url, srv = _cfg()
    anon = os.environ.get("SUPABASE_ANON_KEY") or srv
    h = {"apikey": anon, "Content-Type": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return url, h


def auth_entrar(email, password):
    url, h = _cab_auth()
    r = _http.post(f"{url}/auth/v1/token", params={"grant_type": "password"}, headers=h,
                   json={"email": email, "password": password}, timeout=30)
    if r.status_code >= 400:
        raise ValueError("Correo o contraseña incorrectos.")
    return r.json()


def auth_renovar(refresh_token):
    url, h = _cab_auth()
    r = _http.post(f"{url}/auth/v1/token", params={"grant_type": "refresh_token"}, headers=h,
                   json={"refresh_token": refresh_token}, timeout=30)
    return r.json() if r.status_code < 400 else None


def auth_usuario(access_token):
    url, h = _cab_auth(access_token)
    r = _http.get(f"{url}/auth/v1/user", headers=h, timeout=30)
    return r.json() if r.status_code < 400 else None


def auth_salir(access_token):
    url, h = _cab_auth(access_token)
    try:
        _http.post(f"{url}/auth/v1/logout", headers=h, timeout=15)
    except requests.RequestException:
        pass
