# -*- coding: utf-8 -*-
"""
Acceso al portal de CFDI del SAT con RFC y contraseña (CIEC).

El portal pide un captcha en cada inicio de sesión: la app lo muestra y la
persona lo escribe. La lógica de formularios sigue la de la librería libre
phpcfdi/cfdi-sat-scraper (licencia MIT), portada a Python.
"""
import os
import re
from datetime import datetime, timedelta

import ssl

import requests
from lxml import html as lhtml
from requests.adapters import HTTPAdapter

PORTAL = "https://portalcfdi.facturaelectronica.sat.gob.mx/"
URL_EMISOR = PORTAL + "ConsultaEmisor.aspx"
URL_RECEPTOR = PORTAL + "ConsultaReceptor.aspx"
URL_LOGIN = "https://cfdiau.sat.gob.mx/nidp/app/login?id=SATUPCFDiCon&sid=0&option=credential&sid=0"
AGENTE = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
TOPE = 500  # el portal muestra como máximo 500 resultados por consulta

CAMPOS = {
    "uuid": "Folio Fiscal", "rfcEmisor": "RFC Emisor",
    "nombreEmisor": "Nombre o Razón Social del Emisor", "rfcReceptor": "RFC Receptor",
    "nombreReceptor": "Nombre o Razón Social del Receptor", "fechaEmision": "Fecha de Emisión",
    "fechaCertificacion": "Fecha de Certificación", "total": "Total",
    "efecto": "Efecto del Comprobante", "estado": "Estado del Comprobante",
    "fechaCancelacion": "Fecha de Cancelación",
}


# Los servidores del SAT ofrecen cifrados DH débiles que Python rechaza, y a veces
# no envían su cadena de certificados completa. Se excluyen esos cifrados y, si
# está instalado "truststore", se usa el almacén de certificados de Windows (que
# sí completa la cadena). La verificación del certificado nunca se desactiva.
CIFRADOS = ("ECDHE+AESGCM:ECDHE+CHACHA20:ECDH+AESGCM:ECDH+AES:RSA+AESGCM:RSA+AES:"
            "HIGH:!aNULL:!eNULL:!MD5:!DSS:!DH")
# Certificado intermedio público (GlobalSign) que portalcfdi no envía. Sin él,
# fuera de Windows (por ejemplo en Vercel) la verificación TLS falla.
INTERMEDIOS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs", "sat_intermedios.pem")


def _contexto_tls():
    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    if os.path.exists(INTERMEDIOS):
        try:
            ctx.load_verify_locations(cafile=INTERMEDIOS)
        except Exception:
            pass
    try:
        ctx.set_ciphers(CIFRADOS)
    except Exception:
        pass
    return ctx


class AdaptadorSAT(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = _contexto_tls()
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["ssl_context"] = _contexto_tls()
        return super().proxy_manager_for(*args, **kwargs)


def nueva_sesion_http():
    s = requests.Session()
    s.mount("https://", AdaptadorSAT())
    return s


class ErrorPortal(ValueError):
    """Error con mensaje listo para mostrarse."""


class SesionExpirada(ErrorPortal):
    pass


def _texto(resp):
    datos = resp.content
    if datos[:2] in (b"\xfe\xff", b"\xff\xfe"):
        texto = datos.decode("utf-16", "replace")
    else:
        texto = datos.decode("utf-8", "replace")
    # Algunas páginas del portal declaran utf-16 aunque llegan en utf-8.
    return texto.replace("charset=utf-16", "charset=utf-8")


def valores_formulario(pagina, excluir=()):
    """Campos que un navegador enviaría al mandar el <form> de la página."""
    try:
        doc = lhtml.fromstring(pagina)
    except Exception:
        return {}
    datos = {}
    for e in doc.xpath("//form//input"):
        nombre = e.get("name") or ""
        tipo = (e.get("type") or "").lower()
        if not nombre or any(re.search(p, nombre) for p in excluir):
            continue
        if tipo in ("submit", "reset", "button"):
            continue
        if tipo in ("radio", "checkbox") and e.get("checked") is None:
            continue
        datos[nombre] = e.get("value") or ""
    for e in doc.xpath("//form//select"):
        nombre = e.get("name") or ""
        if not nombre or any(re.search(p, nombre) for p in excluir):
            continue
        sel = e.xpath("./option[@selected]")
        datos[nombre] = (sel[0].get("value") or "") if sel else ""
    return datos


def valores_ajax(respuesta):
    """Las respuestas parciales de ASP.NET vienen separadas por '|'."""
    partes = respuesta.split("|")
    datos = {}
    for clave in ("__EVENTTARGET", "__EVENTARGUMENT", "__LASTFOCUS", "__VIEWSTATE"):
        if clave in partes:
            i = partes.index(clave)
            datos[clave] = partes[i + 1] if i + 1 < len(partes) else ""
    return datos


def extraer_resultados(pagina):
    """Lista de comprobantes de la tabla de resultados del portal."""
    m = re.search(r"<table[^>]*id=\"ctl00_MainContent_tblResult\".*", pagina, re.S)
    if not m:
        return []
    try:
        doc = lhtml.fromstring(m.group(0))
    except Exception:
        return []
    tablas = doc.xpath('//table[@id="ctl00_MainContent_tblResult"]')
    if not tablas:
        return []
    filas = tablas[0].xpath("./tbody/tr | ./tr")
    if len(filas) < 2:
        return []
    encabezados = [c.text_content().strip() for c in filas[0]]
    posiciones = {k: encabezados.index(v) for k, v in CAMPOS.items() if v in encabezados}
    lista = []
    for fila in filas[1:]:
        celdas = list(fila)
        r = {k: celdas[p].text_content().strip() for k, p in posiciones.items() if p < len(celdas)}
        if not r.get("uuid"):
            continue
        boton = fila.xpath('.//span[@id="BtnDescarga"]/@onclick')
        r["url_xml"] = ""
        if boton:
            m2 = re.search(r"AccionCfdi\('([^']+)'", boton[0])
            if m2:
                r["url_xml"] = PORTAL + m2.group(1)
        lista.append(r)
    return lista


def _n(valor):
    return str(int(valor))


class SesionPortal:
    def __init__(self, http=None, bitacora=None, carpeta_diagnostico=None):
        self.http = http or nueva_sesion_http()
        self.rfc = ""
        self.activa = False
        self.bitacora = bitacora or (lambda m: None)
        self.carpeta_diagnostico = carpeta_diagnostico

    # ---------------------------------------------- guardar / restaurar sesión
    def exportar(self):
        """Estado serializable (cookies incluidas) para continuar en otra petición."""
        cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
                    "secure": c.secure, "expires": c.expires} for c in self.http.cookies]
        return {"rfc": self.rfc, "activa": self.activa, "cookies": cookies}

    @classmethod
    def importar(cls, estado, bitacora=None):
        s = cls(bitacora=bitacora)
        for c in estado.get("cookies", []):
            s.http.cookies.set(c["name"], c["value"], domain=c.get("domain") or "",
                               path=c.get("path") or "/", secure=bool(c.get("secure")),
                               expires=c.get("expires"))
        s.rfc = estado.get("rfc", "")
        s.activa = bool(estado.get("activa"))
        return s

    def _diagnostico(self, nombre, pagina):
        """Guarda la respuesta del SAT (nunca la contraseña) para poder revisar un fallo."""
        if not self.carpeta_diagnostico:
            return
        try:
            os.makedirs(self.carpeta_diagnostico, exist_ok=True)
            with open(os.path.join(self.carpeta_diagnostico, nombre), "w", encoding="utf-8") as f:
                f.write(pagina)
        except OSError:
            pass

    # ------------------------------------------------------------- peticiones
    def _get(self, url, referer=""):
        cab = {"User-Agent": AGENTE, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
               "Accept-Language": "es-MX,es;q=0.9"}
        if referer:
            cab["Referer"] = referer
        return self.http.get(url, headers=cab, timeout=(20, 60))

    def _post(self, url, datos, referer, ajax=False):
        cab = {"User-Agent": AGENTE, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
               "Accept-Language": "es-MX,es;q=0.9", "Referer": referer, "Pragma": "no-cache",
               "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}
        if ajax:
            cab.update({"X-MicrosoftAjax": "Delta=true", "X-Requested-With": "XMLHttpRequest"})
        return self.http.post(url, data=datos, headers=cab, timeout=(20, 90))

    def _revisar_sesion(self, pagina):
        # Sin sesión, el SAT devuelve el formulario de acceso o una redirección a la salida.
        if "Ecom_User_ID" in pagina or "logout.aspx%3Fsalir%3Dy" in pagina or "logout.aspx%3fsalir%3dy" in pagina:
            self.activa = False
            raise SesionExpirada("La sesión del SAT se cerró. Vuelve a entrar con el captcha.")

    # ------------------------------------------------------------------ login
    def captcha(self):
        """Devuelve la imagen del captcha como data URI para mostrarla."""
        pagina = _texto(self._get(URL_LOGIN))
        try:
            src = lhtml.fromstring(pagina).xpath('//*[@id="divCaptcha"]//img/@src')
        except Exception:
            src = []
        if not src:
            raise ErrorPortal("El SAT no mostró el captcha. Intenta de nuevo en unos minutos.")
        return src[0]

    def entrar(self, rfc, ciec, captcha):
        rfc = rfc.strip().upper()
        self.bitacora(f"{rfc}: enviando acceso al SAT")
        resp = _texto(self._post(URL_LOGIN, {
            "Ecom_User_ID": rfc, "Ecom_Password": ciec, "option": "credential",
            "submit": "Enviar", "userCaptcha": captcha.strip().upper()}, URL_LOGIN))
        if "Ecom_User_ID" in resp:
            self._diagnostico("login_rechazado.html", resp)
            self.bitacora(f"{rfc}: el SAT devolvió otra vez el formulario de acceso")
            raise ErrorPortal("El SAT no aceptó el acceso: revisa la contraseña y el captcha (letras y números tal cual, sin espacios).")
        self.bitacora(f"{rfc}: acceso aceptado; abriendo el portal de CFDI")
        pagina = _texto(self._get(PORTAL))
        for paso in range(4):
            if "RFC Autenticado: " + rfc in pagina:
                break
            campos = valores_formulario(pagina)
            if not campos:
                break
            self.bitacora(f"{rfc}: paso {paso + 1} de entrada al portal")
            pagina = _texto(self._post(PORTAL, campos, PORTAL))
        if "RFC Autenticado: " + rfc not in pagina:
            self._diagnostico("portal_sin_sesion.html", pagina)
            self.bitacora(f"{rfc}: el portal no mostró 'RFC Autenticado'")
            raise ErrorPortal("El SAT aceptó el acceso pero su portal de CFDI no abrió la sesión. "
                              "Intenta de nuevo; si se repite, avísale a Claude.")
        self.rfc, self.activa = rfc, True

    def salir(self):
        try:
            self._get(PORTAL + "logout.aspx", PORTAL)
        except Exception:
            pass
        self.activa = False

    # --------------------------------------------------------------- consultas
    def _buscar(self, tipo, ini, fin, mes_completo=False):
        url = URL_EMISOR if tipo == "emitidos" else URL_RECEPTOR
        pagina = _texto(self._get(url, PORTAL))
        self._revisar_sesion(pagina)
        base = valores_formulario(pagina, excluir=(r"^ctl00\$MainContent\$Btn.+", r"^seleccionador$"))
        if "__VIEWSTATE" not in base:
            raise ErrorPortal("El portal del SAT respondió algo inesperado (puede estar saturado).")
        ajax = {"__ASYNCPOST": "true", "__EVENTARGUMENT": "", "__EVENTTARGET": "ctl00$MainContent$RdoFechas",
                "__LASTFOCUS": "", "ctl00$MainContent$FiltroCentral": "RdoFechas",
                "ctl00$ScriptManager1": "ctl00$MainContent$UpnlBusqueda|ctl00$MainContent$RdoFechas"}
        r1 = _texto(self._post(url, {**base, **ajax}, url, ajax=True))
        self._revisar_sesion(r1)
        consulta = {"ctl00$MainContent$BtnBusqueda": "Buscar CFDI",
                    "ctl00$MainContent$ddlComplementos": "-1",
                    "ctl00$MainContent$DdlEstadoComprobante": "-1",
                    "ctl00$MainContent$TxtRfcReceptor": "", "ctl00$MainContent$TxtRfcTercero": ""}
        if tipo == "emitidos":
            consulta.update({
                "ctl00$MainContent$hfInicial": str(ini.year),
                "ctl00$MainContent$CldFechaInicial2$Calendario_text": ini.strftime("%d/%m/%Y"),
                "ctl00$MainContent$CldFechaInicial2$DdlHora": _n(ini.hour),
                "ctl00$MainContent$CldFechaInicial2$DdlMinuto": _n(ini.minute),
                "ctl00$MainContent$CldFechaInicial2$DdlSegundo": _n(ini.second),
                "ctl00$MainContent$hfFinal": str(fin.year),
                "ctl00$MainContent$CldFechaFinal2$Calendario_text": fin.strftime("%d/%m/%Y"),
                "ctl00$MainContent$CldFechaFinal2$DdlHora": _n(fin.hour),
                "ctl00$MainContent$CldFechaFinal2$DdlMinuto": _n(fin.minute),
                "ctl00$MainContent$CldFechaFinal2$DdlSegundo": _n(fin.second)})
        else:
            consulta.update({
                "ctl00$MainContent$CldFecha$DdlAnio": str(ini.year),
                "ctl00$MainContent$CldFecha$DdlMes": _n(ini.month),
                "ctl00$MainContent$CldFecha$DdlDia": "0" if mes_completo else "%02d" % ini.day,
                "ctl00$MainContent$CldFecha$DdlHora": _n(ini.hour),
                "ctl00$MainContent$CldFecha$DdlMinuto": _n(ini.minute),
                "ctl00$MainContent$CldFecha$DdlSegundo": _n(ini.second),
                "ctl00$MainContent$CldFecha$DdlHoraFin": _n(fin.hour),
                "ctl00$MainContent$CldFecha$DdlMinutoFin": _n(fin.minute),
                "ctl00$MainContent$CldFecha$DdlSegundoFin": _n(fin.second)})
        r2 = _texto(self._post(url, {**base, **ajax, **valores_ajax(r1), **consulta}, url, ajax=True))
        self._revisar_sesion(r2)
        return extraer_resultados(r2)

    def _buscar_dia(self, tipo, dia, avisos):
        """Un día completo; si llega al tope de 500 lo parte por horas/segundos."""
        base = datetime(dia.year, dia.month, dia.day)
        encontrados, s_ini, s_fin, tope, consultas = [], 0, 86399, 86399, 0
        while True:
            consultas += 1
            if consultas > 300:
                raise ErrorPortal(f"{dia}: demasiados comprobantes para bajarlos por el portal; usa la e.firma para este RFC.")
            lista = self._buscar(tipo, base + timedelta(seconds=s_ini), base + timedelta(seconds=s_fin))
            if len(lista) >= TOPE and s_fin > s_ini:
                s_fin = s_ini + (s_fin - s_ini) // 2
                continue
            if len(lista) >= TOPE:
                avisos.append(f"{dia}: más de {TOPE} comprobantes en el mismo segundo; puede faltar alguno.")
            encontrados += lista
            if s_fin >= tope:
                return encontrados
            s_ini, s_fin = s_fin + 1, tope

    def listar(self, tipo, desde, hasta, progreso=None):
        """Comprobantes entre dos fechas (date). Devuelve (lista, avisos)."""
        avisos, vistos, total = [], set(), []

        def agregar(lista):
            for r in lista:
                clave = r["uuid"].upper()
                if clave not in vistos:
                    vistos.add(clave)
                    total.append(r)

        siguiente_mes = (hasta.replace(day=28) + timedelta(days=4)).replace(day=1)
        es_mes = (desde.day == 1 and (desde.year, desde.month) == (hasta.year, hasta.month)
                  and hasta == siguiente_mes - timedelta(days=1))
        if es_mes:
            ini = datetime(desde.year, desde.month, 1)
            fin = datetime(hasta.year, hasta.month, hasta.day, 23, 59, 59)
            lista = self._buscar(tipo, ini, fin, mes_completo=True)
            if len(lista) < TOPE:
                agregar(lista)
                return total, avisos
        dias = (hasta - desde).days + 1
        for i in range(dias):
            dia = desde + timedelta(days=i)
            if progreso:
                progreso(f"Consultando día {i + 1} de {dias} ({len(total)} encontrados)")
            agregar(self._buscar_dia(tipo, dia, avisos))
        return total, avisos

    def bajar_xml(self, url):
        """Bytes del XML, o None si el SAT no lo entregó."""
        resp = self._get(url, PORTAL)
        contenido = resp.content
        inicio = contenido[:600].lstrip(b"\xef\xbb\xbf \r\n\t")
        if inicio.startswith(b"<?xml") or b"Comprobante" in inicio:
            return contenido
        self._revisar_sesion(contenido[:20000].decode("utf-8", "replace"))
        return None
