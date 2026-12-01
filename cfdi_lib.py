# -*- coding: utf-8 -*-
"""
Lógica de CFDI compartida por la app local (app.py) y la versión en la nube
(api/index.py): catálogo de columnas, plantillas, lectura de XML y Excel.
"""
from datetime import datetime

from lxml import etree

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

# Mismo orden que la hoja "XML" del archivo de cierre mensual (44 columnas).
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


def resumen_cfdi(c):
    """Lo mínimo que necesita la pantalla de Comprobantes."""
    return {"uuid": c["UUID"], "fecha": c["FechaEmision"], "folio": c["SerieFolio"],
            "tipo": c["Tipo"], "metodo": c["MetodoPago"], "moneda": c["Moneda"], "tc": c["TipoCambio"],
            "subtotal": round(c["SubTotal"] - c["Descuento"], 2), "iva": c["TotalTrasladados"],
            "ret": c["TotalRetenidos"], "total": c["Total"],
            "emisor": [c["RfcEmisor"], c["Emisor"]], "receptor": [c["RfcReceptor"], c["Receptor"]]}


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


# --------------------------------------------------------------- plantillas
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


def plantilla_con_tipos(p):
    p.setdefault("tipos", ["I", "E"] if p["nombre"] == PLANTILLA_CIERRE["nombre"] else list(TIPOS_CFDI))
    return p


# --------------------------------------------------------------- Excel
def _fecha(valor):
    try:
        return datetime.fromisoformat(valor[:19])
    except (ValueError, TypeError):
        return None


def escribir_libro(destino, plantilla, hojas):
    """
    destino: ruta o BytesIO. hojas: lista de (nombre_hoja, filas) donde cada fila
    es el diccionario de leer_cfdi() ya con Archivo, Origen y EstadoSAT puestos.
    """
    import xlsxwriter
    opciones = {"remove_timezone": True}
    if not isinstance(destino, str):
        opciones["in_memory"] = True
    wb = xlsxwriter.Workbook(destino, opciones)
    f_enc = wb.add_format({"bold": True, "bg_color": "#17324D", "font_color": "#FFFFFF", "border": 1, "text_wrap": True, "valign": "vcenter"})
    f_num = wb.add_format({"num_format": "#,##0.00"})
    f_tc = wb.add_format({"num_format": "#,##0.0000"})
    f_fec = wb.add_format({"num_format": "dd/mm/yyyy"})
    f_idx = wb.add_format({"font_color": "#7A8794", "align": "center"})
    cols = plantilla["columnas"]
    fila_enc = plantilla["fila"] - 1
    for hoja, filas in hojas:
        ws = wb.add_worksheet(hoja)
        filas = sorted(filas, key=lambda c: (c["FechaEmision"], c["Serie"], c["Folio"]))
        for i, (campo, titulo) in enumerate(cols):
            clase = CATALOGO[campo][1]
            ancho = {"n": 14, "c": 11, "f": 12}.get(clase, 38 if campo in ("UUID", "Emisor", "Receptor", "Conceptos") else 16)
            ws.set_column(i, i, ancho, {"n": f_num, "c": f_tc, "f": f_fec}.get(clase))
            if plantilla["numerar"]:
                ws.write(0, i, i + 1, f_idx)
            ws.write(fila_enc, i, titulo, f_enc)
        for n_fila, c in enumerate(filas, start=fila_enc + 1):
            for i, (campo, _) in enumerate(cols):
                valor, clase = c.get(campo, ""), CATALOGO[campo][1]
                if clase == "f":
                    fecha = _fecha(valor)
                    if fecha:
                        ws.write_datetime(n_fila, i, datetime(fecha.year, fecha.month, fecha.day), f_fec)
                elif clase == "n":
                    if valor:
                        ws.write_number(n_fila, i, valor, f_num)
                elif clase == "c":
                    ws.write_number(n_fila, i, valor or 1.0, f_tc)
                elif valor != "":
                    ws.write_string(n_fila, i, str(valor))
        ws.freeze_panes(fila_enc + 1, 1)
        if filas:
            ws.autofilter(fila_enc, 0, fila_enc + len(filas), len(cols) - 1)
    wb.close()
