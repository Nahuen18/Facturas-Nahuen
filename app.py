"""
Bot de Facturas por WhatsApp - Meta API directo (sin Twilio)
Recibe fotos o PDFs de facturas por WhatsApp, extrae datos con Claude,
y agrega filas en Google Sheets.

Columnas (B-J):
B: Fecha Emision | C: N Factura | D: Proveedor | E: Neto | F: Iva |
G: Impuesto Espec. | H: Total | I: Item (vacio) | J: Detalle

Variables de entorno necesarias:
- ANTHROPIC_API_KEY
- WHATSAPP_VERIFY_TOKEN
- WHATSAPP_ACCESS_TOKEN
- GOOGLE_CREDENTIALS_JSON
- SPREADSHEET_ID
"""

import os
import json
import time
import base64
import math
import queue
import threading
import datetime
import requests
from flask import Flask, request, jsonify
import anthropic
import gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__)

# ---------- Configuracion ----------
ANTHROPIC_API_KEY       = os.environ["ANTHROPIC_API_KEY"]
VERIFY_TOKEN            = os.environ["WHATSAPP_VERIFY_TOKEN"]
WHATSAPP_ACCESS_TOKEN   = os.environ["WHATSAPP_ACCESS_TOKEN"]
GOOGLE_CREDENTIALS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]
SPREADSHEET_ID          = os.environ["SPREADSHEET_ID"]

# timeout y reintentos del cliente de Claude: si una llamada se cuelga, corta
# a los 60s en vez de quedarse esperando para siempre y bloquear el worker.
claude = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=2)

# Timeouts de red (segundos) para las llamadas a Meta. (conexion, lectura)
HTTP_TIMEOUT = (15, 60)
# Reintentos del worker ante cortes transitorios de red
MAX_REINTENTOS = 3

# ---------- Idempotencia, cola y control de fila ----------
mensajes_procesados = set()   # guarda los wamid ya procesados
MAX_IDS_MEMORIA = 1000        # tope para que el set no crezca sin limite
cola_facturas = queue.Queue() # facturas pendientes de procesar en segundo plano
# Contadores separados POR PESTAÑA (clave = titulo de la hoja), para que el
# contador de un mes no se mezcle con el de otro.
proxima_fila = {}             # {titulo_hoja: siguiente fila a escribir}
ultima_escritura_ts = {}      # {titulo_hoja: momento de la ultima escritura}
# Si paso mas de este tiempo sin escribir, se asume que empieza una tanda nueva
# y se vuelve a leer la planilla para recolocar el contador (maneja cambio de
# mes, limpieza manual de filas o reinicios). Dentro de una rafaga rapida de
# facturas NO se re-sincroniza, para no chocar por el retraso de Google Sheets.
SEGUNDOS_IDLE_RESYNC = 30

# ---------- Palabras clave de combustible ----------
PALABRAS_COMBUSTIBLE = [
    "bencina", "gasolina", "diesel", "diésel", "combustible",
    "gas oil", "kerosene", "petróleo", "petroleo", "gnc",
]

def es_combustible(detalle):
    detalle_lower = (detalle or "").lower()
    return any(palabra in detalle_lower for palabra in PALABRAS_COMBUSTIBLE)


# ---------- Conexion a Google Sheets ----------
# Nombre de la pestaña por mes (deben coincidir con los nombres en la planilla)
MESES_ABREV = {
    1: "Ene", 2: "Feb", 3: "Mar", 4: "Abr", 5: "May", 6: "Jun",
    7: "Jul", 8: "Ago", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dic",
}


def mes_actual_abrev():
    """Abreviatura del mes actual en horario de Chile (respaldo)."""
    try:
        from zoneinfo import ZoneInfo
        ahora = datetime.datetime.now(ZoneInfo("America/Santiago"))
    except Exception:
        # Respaldo si no hay base de zonas horarias: Chile es UTC-3 / UTC-4
        ahora = datetime.datetime.utcnow() - datetime.timedelta(hours=3)
    return MESES_ABREV[ahora.month]


def mes_de_factura(fecha_emision):
    """
    Abreviatura del mes SEGUN la fecha de emision de la factura.
    Espera el formato 'DD-MM-AAAA' (tambien tolera '/' o '.'). Si no se puede
    interpretar, devuelve None para que se use el mes actual como respaldo.
    """
    if not fecha_emision:
        return None
    partes = str(fecha_emision).replace("/", "-").replace(".", "-").split("-")
    if len(partes) >= 2 and partes[1].strip().isdigit():
        mes = int(partes[1])
        if 1 <= mes <= 12:
            return MESES_ABREV[mes]
    return None


def get_sheet(fecha_emision=None):
    """
    Devuelve la pestaña que corresponde a la FECHA DE LA FACTURA (p.ej. una
    factura del 05-10-2026 va a la pestaña 'Oct'). Si la fecha no se puede
    leer, usa el mes actual; si tampoco existe esa pestaña, usa la primera.
    """
    creds_dict = json.loads(GOOGLE_CREDENTIALS_JSON)
    creds = Credentials.from_service_account_info(
        creds_dict,
        scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ],
    )
    gc = gspread.authorize(creds)
    ss = gc.open_by_key(SPREADSHEET_ID)
    nombre_mes = mes_de_factura(fecha_emision) or mes_actual_abrev()
    try:
        return ss.worksheet(nombre_mes)
    except Exception:
        print(f"ADVERTENCIA: no existe la pestaña '{nombre_mes}'; se usa la primera pestaña.")
        return ss.get_worksheet(0)


# ---------- Extraccion de datos con Claude ----------
PROMPT_EXTRACCION = """Eres un asistente que extrae datos de facturas de compras agricolas chilenas.

Analiza esta factura y devuelve SOLO un JSON valido (sin texto adicional, sin
markdown, sin backticks) con esta estructura exacta:

{
  "fecha_emision": "DD-MM-AAAA",
  "numero_factura": "string",
  "proveedor": "string",
  "neto_factura": numero,
  "monto_exento": numero,
  "iva_factura": numero,
  "total_factura": numero,
  "descuento": numero,
  "productos": [
    {
      "detalle": "nombre del producto o servicio",
      "neto": numero
    }
  ]
}

Reglas CRITICAS:
- La columna "Valor" de cada item SIEMPRE es el valor que aparece junto al producto en el detalle.
- "neto_factura" es el MONTO NETO total impreso en el resumen final de la factura
  (puede llamarse "Neto", "Monto Neto", "Base imponible" o similar).
- "monto_exento" es el MONTO EXENTO impreso en el resumen de la factura (si no aparece, usa 0).
- "iva_factura" es el valor del I.V.A. impreso en el resumen de la factura (copialo tal cual, no lo calcules).
- "total_factura" es el TOTAL FINAL impreso en la factura (incluyendo IVA e impuestos adicionales).
- "descuento" es el monto total de descuento que aparece en la factura (si no hay, usa 0).
- NO calcules IVA ni impuesto especifico, eso lo hace el sistema.
- Una entrada en "productos" por cada item distinto.
- Numeros sin puntos de miles ni simbolos (ej. 78990).
- Si un dato no aparece, usa null.
"""


def extraer_datos_factura(file_bytes, media_type="image/jpeg"):
    """Extrae datos de una factura, ya sea imagen o PDF."""
    b64 = base64.standard_b64encode(file_bytes).decode("utf-8")

    if media_type == "application/pdf":
        contenido = [
            {
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": b64},
            },
            {"type": "text", "text": PROMPT_EXTRACCION},
        ]
    else:
        contenido = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": b64},
            },
            {"type": "text", "text": PROMPT_EXTRACCION},
        ]

    response = claude.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1500,
        messages=[{"role": "user", "content": contenido}],
    )
    texto = response.content[0].text.strip().replace("```json", "").replace("```", "").strip()
    return json.loads(texto)


# ---------- Logica de precios ----------
def redondear(valor):
    """Redondea al entero mas cercano: >=0.5 sube, <0.5 baja."""
    return math.floor(valor + 0.5)


def corregir_iva_incluido(productos, neto_factura):
    """
    Detecta cuando los valores del detalle vienen con IVA incluido y los corrige
    dividiendo por 1.19.

    Un caso real de IVA incluido deja la suma del detalle ~19% por encima del
    MONTO NETO impreso. Por eso se exige un MARGEN (5%) antes de corregir: asi
    una diferencia de pocos pesos por redondeo de la propia factura (p.ej. items
    que suman 55.799 contra un neto impreso de 55.798) NO gatilla la correccion
    y los netos se respetan tal cual.
    """
    suma_detalle = sum(p.get("neto") or 0 for p in productos)
    if neto_factura and suma_detalle > neto_factura * 1.05:
        for p in productos:
            p["neto"] = redondear((p.get("neto") or 0) / 1.19)
    return productos


# ---------- Escribir en Google Sheets ----------
def primera_fila_libre(sheet):
    """
    Devuelve la fila inmediatamente DESPUES del ultimo dato de la columna B,
    es decir, agrega siempre al final del bloque de datos.

    gspread recorta las celdas vacias del final, asi que len(columna_b) es la
    fila del ultimo dato. Si quedan filas en blanco intermedias (por una
    limpieza manual, p.ej.) se ignoran: NO se escribe en medio, siempre al
    final. Minimo fila 3 (fila 1 y 2 son titulo/encabezados).
    """
    columna_b = sheet.col_values(2)
    return max(len(columna_b) + 1, 3)


def factura_duplicada(sheet, numero_factura):
    """Verifica si el numero de factura ya existe en la columna C."""
    columna_c = sheet.col_values(3)
    return str(numero_factura) in [str(v).strip() for v in columna_c]


def formato_pesos(valor):
    """Formatea un monto al estilo chileno: 70000 -> $70.000"""
    return "$" + f"{round(valor or 0):,}".replace(",", ".")


def poner_nota(sheet, fila, columna, texto):
    """Pone una nota (la que aparece al pasar el mouse) en una celda.
    columna: indice base 0 (B=1, E=4)."""
    sheet.spreadsheet.batch_update({"requests": [{
        "updateCells": {
            "range": {
                "sheetId": sheet.id,
                "startRowIndex": fila - 1,
                "endRowIndex": fila,
                "startColumnIndex": columna,
                "endColumnIndex": columna + 1,
            },
            "rows": [{"values": [{"note": texto}]}],
            "fields": "note",
        }
    }]})


def aplicar_color(sheet, filas, color, col_inicio=1, col_fin=10):
    """Aplica un color a un rango de columnas de las filas indicadas."""
    requests_body = []
    for fila_num in filas:
        requests_body.append({
            "repeatCell": {
                "range": {
                    "sheetId": sheet.id,
                    "startRowIndex": fila_num - 1,
                    "endRowIndex": fila_num,
                    "startColumnIndex": col_inicio,
                    "endColumnIndex": col_fin,
                },
                "cell": {"userEnteredFormat": {"backgroundColor": color}},
                "fields": "userEnteredFormat.backgroundColor"
            }
        })
    if requests_body:
        sheet.spreadsheet.batch_update({"requests": requests_body})


FORMATO_FECHA = {"type": "DATE", "pattern": "d/M/yyyy"}   # p.ej. 13/12/2026


def formatear_fechas(sheet, fila_inicio, fila_fin):
    """Deja la columna B (Fecha Emision) de esas filas con formato d/M/yyyy."""
    sheet.spreadsheet.batch_update({"requests": [{
        "repeatCell": {
            "range": {
                "sheetId": sheet.id,
                "startRowIndex": fila_inicio - 1,
                "endRowIndex": fila_fin,
                "startColumnIndex": 1,
                "endColumnIndex": 2,
            },
            "cell": {"userEnteredFormat": {"numberFormat": FORMATO_FECHA}},
            "fields": "userEnteredFormat.numberFormat",
        }
    }]})


def ordenar_por_fecha(sheet):
    """
    Ordena las filas de datos (desde la fila 3, columnas B-J) por Fecha
    Emision, del dia 1 arriba al 30/31 abajo. El orden es estable: las filas
    del mismo dia mantienen su orden relativo. Las notas y colores se mueven
    junto con su fila.
    """
    ultima = len(sheet.col_values(2))
    if ultima < 4:          # 0 o 1 fila de datos: nada que ordenar
        return
    sheet.spreadsheet.batch_update({"requests": [{
        "sortRange": {
            "range": {
                "sheetId": sheet.id,
                "startRowIndex": 2,        # fila 3
                "endRowIndex": ultima,
                "startColumnIndex": 1,     # columna B
                "endColumnIndex": 10,      # hasta J inclusive
            },
            "sortSpecs": [{"dimensionIndex": 1, "sortOrder": "ASCENDING"}],
        }
    }]})


def agregar_filas(datos):
    sheet = get_sheet(datos.get("fecha_emision"))
    titulo = sheet.title   # pestaña segun la fecha de la factura (p.ej. "Nov")
    total_factura = round(datos.get("total_factura") or 0)
    neto_factura  = datos.get("neto_factura") or 0
    descuento     = datos.get("descuento") or 0
    productos     = datos.get("productos", []) or []
    numero_factura = datos.get("numero_factura") or ""
    proveedor_nombre = datos.get("proveedor", "") or ""
    es_duplicada  = factura_duplicada(sheet, numero_factura)

    # ----- Decidir en que fila escribir (contador propio de esta pestaña) -----
    # Siempre se consulta donde terminan los datos reales de la planilla.
    fila_sheet = primera_fila_libre(sheet)
    inactivo = (time.time() - ultima_escritura_ts.get(titulo, 0.0)) > SEGUNDOS_IDLE_RESYNC

    if titulo not in proxima_fila or inactivo:
        # Primera factura de esta pestaña, o empieza una tanda nueva tras una
        # pausa: se confia en la planilla (asi se recoloca tras cambio de mes o
        # limpieza manual, aunque implique volver a una fila mas arriba).
        fila_destino = fila_sheet
    else:
        # Dentro de una rafaga rapida: Google Sheets puede no reflejar aun la
        # fila recien escrita, asi que se usa el mayor entre el contador en
        # memoria y lo que dice la planilla, para no pisar filas.
        fila_destino = max(proxima_fila[titulo], fila_sheet)
    proxima_fila[titulo] = fila_destino

    # ===== Una sola fila por factura (sin desglose por item) =====
    # Se usan los valores IMPRESOS en el resumen de la factura:
    #   neto  = MONTO NETO + MONTO EXENTO
    #   iva   = I.V.A. impreso (si no viene, neto afecto x 19%)
    #   total = TOTAL impreso
    # El descuento no se aplica aparte: ya viene reflejado en el neto impreso.
    # En la columna Detalle va el item de mayor valor neto (el "mas caro").
    monto_exento = datos.get("monto_exento") or 0

    if neto_factura:
        neto_afecto = neto_factura
    else:
        # Respaldo si no se pudo leer el neto impreso: suma del detalle
        # (corrigiendo IVA incluido) menos el descuento.
        productos_tmp = corregir_iva_incluido([dict(p) for p in productos], neto_factura)
        neto_afecto = sum(p.get("neto") or 0 for p in productos_tmp) - descuento
    neto = round((neto_afecto or 0) + monto_exento)

    iva_impreso = datos.get("iva_factura")
    iva = round(iva_impreso) if iva_impreso is not None else round((neto_afecto or 0) * 0.19)

    total_impreso = total_factura or (neto + iva)

    detalle = ""
    if productos:
        detalle_top = max(productos, key=lambda p: p.get("neto") or 0)
        detalle = (detalle_top.get("detalle") or "").capitalize()

    # Impuesto especifico: solo si algun item es combustible, igual que antes
    hay_combustible = any(es_combustible(p.get("detalle")) for p in productos)
    impuesto_esp = max(total_impreso - neto - iva, 0) if hay_combustible else 0
    total = neto + iva + impuesto_esp if hay_combustible else total_impreso

    matriz = [[
        datos.get("fecha_emision") or "",
        numero_factura,
        proveedor_nombre.title(),
        neto,
        iva,
        impuesto_esp if impuesto_esp > 0 else "",
        total,
        "",        # item (vacio, se llena a mano)
        detalle,
    ]]

    # ----- Escribir la fila -----
    fila_inicio = fila_destino
    fila_fin    = fila_destino + len(matriz) - 1
    sheet.update(f"B{fila_inicio}:J{fila_fin}", matriz, value_input_option="USER_ENTERED")
    filas_escritas = list(range(fila_inicio, fila_fin + 1))
    proxima_fila[titulo] = fila_fin + 1        # avanzar el contador de esta pestaña
    ultima_escritura_ts[titulo] = time.time()  # marcar la ultima escritura de esta pestaña

    # ----- Nota en la celda Neto con el detalle de items -----
    # Solo si la factura tiene mas de un item. Los valores son los netos de
    # cada linea tal como vienen en la factura (corrigiendo IVA incluido si
    # corresponde). El descuento, si lo hay, se anota como linea aparte.
    if len(productos) > 1:
        items_nota = corregir_iva_incluido([dict(p) for p in productos], neto_factura)
        lineas = [
            f"{(p.get('detalle') or '').capitalize()}: {formato_pesos(p.get('neto'))}"
            for p in items_nota
        ]
        suma_items = sum(round(p.get("neto") or 0) for p in items_nota)
        lineas.append(f"Total: {formato_pesos(suma_items)}")
        if descuento and descuento > 0:
            lineas.append(f"Descuento: -{formato_pesos(descuento)}")
        try:
            poner_nota(sheet, fila_inicio, 4, "\n".join(lineas))   # columna E = Neto
        except Exception as e:
            print(f"No se pudo poner la nota en la factura {numero_factura}: {e}")

    # ----- Color: solo rojo para duplicadas -----
    if es_duplicada:
        rojo = {"red": 0.918, "green": 0.298, "blue": 0.235}
        aplicar_color(sheet, filas_escritas, rojo, col_inicio=1, col_fin=10)
        print(f"DUPLICADA: Factura {numero_factura} ya existia en la planilla.")

    # ----- Formato de fecha y orden por dia (al final, porque mueve filas) -----
    try:
        formatear_fechas(sheet, fila_inicio, fila_fin)
    except Exception as e:
        print(f"No se pudo dar formato a la fecha de la factura {numero_factura}: {e}")
    try:
        ordenar_por_fecha(sheet)
    except Exception as e:
        print(f"No se pudo ordenar la pestaña {titulo}: {e}")

    return len(matriz), (proveedor_nombre or "proveedor desconocido").title(), es_duplicada


# ---------- Descargar archivo desde Meta ----------
def descargar_archivo_meta(media_id):
    headers = {"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"}
    # 1) Pedir la URL del media (con timeout para que no se cuelgue)
    r_info = requests.get(
        f"https://graph.facebook.com/v19.0/{media_id}",
        headers=headers,
        timeout=HTTP_TIMEOUT,
    )
    r_info.raise_for_status()
    url_info = r_info.json()
    download_url = url_info.get("url")
    mime_type = url_info.get("mime_type", "image/jpeg")
    # 2) Descargar el archivo (con timeout)
    resp = requests.get(download_url, headers=headers, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.content, mime_type


# ---------- Worker de fondo: procesa la cola una factura a la vez ----------
def worker_facturas():
    """
    Corre en un hilo aparte. Toma facturas de la cola y las procesa de a una,
    en orden. Al ser secuencial y unico, evita colisiones al escribir en la
    planilla y no satura la API de Google Sheets.
    """
    while True:
        media_id, message_id = cola_facturas.get()
        try:
            # Reintentar ante cortes de red transitorios (connection reset,
            # timeouts). Como la escritura a la planilla es la ultima llamada,
            # un fallo antes de ella no deja nada a medias y es seguro reintentar.
            ultimo_error = None
            for intento in range(1, MAX_REINTENTOS + 1):
                try:
                    file_bytes, mime_type = descargar_archivo_meta(media_id)
                    datos = extraer_datos_factura(file_bytes, mime_type)
                    n_productos, proveedor, es_duplicada = agregar_filas(datos)
                    if es_duplicada:
                        print(f"Factura DUPLICADA de {proveedor} agregada y marcada en rojo.")
                    else:
                        print(f"Factura de {proveedor} registrada: {n_productos} linea(s).")
                    ultimo_error = None
                    break
                except (requests.exceptions.RequestException, ConnectionError) as e:
                    ultimo_error = e
                    print(f"Intento {intento}/{MAX_REINTENTOS} fallo (red) en {message_id}: {e}")
                    time.sleep(2 * intento)   # espera creciente antes de reintentar

            if ultimo_error is not None:
                # Agotados los reintentos: liberar el id para que Meta pueda reenviar
                if message_id:
                    mensajes_procesados.discard(message_id)
                print(f"Factura {message_id} NO procesada tras {MAX_REINTENTOS} intentos: {ultimo_error}")

        except Exception as e:
            # Cualquier otro error (ej. JSON invalido de Claude): liberar el id
            if message_id:
                mensajes_procesados.discard(message_id)
            print(f"Error procesando factura {message_id}: {e}")
        finally:
            cola_facturas.task_done()


# Iniciar el worker de fondo al arrancar la app (funciona bajo gunicorn tambien)
threading.Thread(target=worker_facturas, daemon=True).start()


# ---------- Webhook ----------
@app.route("/webhook", methods=["GET"])
def verificar_webhook():
    mode      = request.args.get("hub.mode")
    token     = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "Token invalido", 403


@app.route("/webhook", methods=["POST"])
def recibir_mensaje():
    """
    Responde 200 de inmediato y encola cada factura para procesarla en segundo
    plano. Asi Meta nunca hace timeout ni reintenta, y no se pierde ninguna.
    """
    data = request.get_json(silent=True) or {}

    try:
        entry   = data["entry"][0]
        changes = entry["changes"][0]["value"]

        # Iterar TODOS los mensajes del payload (Meta puede enviar varios juntos)
        for mensaje in changes.get("messages", []):
            message_id = mensaje.get("id")   # wamid unico de cada mensaje
            tipo       = mensaje.get("type")

            # Idempotencia: ignorar reintentos del mismo mensaje
            if message_id in mensajes_procesados:
                print(f"Mensaje {message_id} ya encolado; se ignora el reintento.")
                continue

            if tipo == "image":
                media_id = mensaje["image"]["id"]
            elif tipo == "document":
                media_id = mensaje["document"]["id"]
            else:
                continue

            mensajes_procesados.add(message_id)
            if len(mensajes_procesados) > MAX_IDS_MEMORIA:
                mensajes_procesados.pop()

            cola_facturas.put((media_id, message_id))
            print(f"Factura encolada ({message_id}). Pendientes: {cola_facturas.qsize()}")

    except Exception as e:
        print(f"Error encolando mensaje: {e}")

    # Responder de inmediato, sin esperar el procesamiento
    return jsonify({"status": "ok"}), 200


@app.route("/", methods=["GET"])
def health():
    return "Bot de facturas activo.", 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)
