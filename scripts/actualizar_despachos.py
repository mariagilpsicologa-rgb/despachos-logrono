"""Motor de búsqueda automática de despachos para la clínica de psicología (Logroño).

Qué hace, en orden:
1. Descarga de Idealista (vía Apify) los locales y oficinas en alquiler de Logroño
   de hasta 1.200 €/mes.
2. Los compara con los que ya había en datos.json: conserva la fecha en que se
   vieron por primera vez y el precio inicial, calcula días publicados y bajadas
   de precio, y marca como inactivos los que ya no aparecen.
3. Envía a Gemini SOLO los anuncios que aún no tienen evaluación ("ia").
4. Escribe un resumen diario y guarda todo en datos.json (raíz del repositorio).

Uso: python scripts/actualizar_despachos.py [alquiler|venta]
  alquiler (por defecto) guarda en datos.json; venta (compra, sin tope de precio) en venta.json.

Variables de entorno necesarias: APIFY_TOKEN y GEMINI_API_KEY.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from apify_client import ApifyClient
from google import genai
from google.genai import errors, types

RAIZ = Path(__file__).resolve().parent.parent
DATOS = RAIZ / "datos.json"  # se cambia en configurar() según la operación
ZONA_HORARIA = ZoneInfo("Europe/Madrid")

# Actor de Apify para Idealista. Funciona con parámetros de búsqueda (no con URLs
# pegadas); los parámetros de abajo reproducen exactamente estas búsquedas:
#   Locales:  https://www.idealista.com/alquiler-locales/logrono-la-rioja/con-precio-hasta_1200/
#   Oficinas: https://www.idealista.com/alquiler-oficinas/logrono-la-rioja/con-precio-hasta_1200/
ACTOR_ID = "igolaizola/idealista-scraper"
PRECIO_MAXIMO = 1200  # filtro de la búsqueda en Idealista (sus tramos de precio van de 100 en 100)
PRECIO_DESCARTE = 1150  # por encima de esto el anuncio se descarta sin gastar una consulta a Gemini
SUPERFICIE_MINIMA = 75  # m²; por debajo se descarta sin consultar a Gemini (criterio: al menos 75 m²)
BUSQUEDAS = [
    {
        "tipo": "Local",
        "nombre": "locales",
        "url": "https://www.idealista.com/alquiler-locales/logrono-la-rioja/con-precio-hasta_1200/",
        "propertyType": "premises",
    },
    {
        "tipo": "Oficina",
        "nombre": "oficinas",
        "url": "https://www.idealista.com/alquiler-oficinas/logrono-la-rioja/con-precio-hasta_1200/",
        "propertyType": "offices",
    },
]
# Límites para que el workflow sea rápido y nunca se quede colgado.
MAX_ANUNCIOS_POR_BUSQUEDA = 800  # Logroño no llega a tanto: así se leen todos los anuncios, no solo los más recientes
TIEMPO_MAXIMO_APIFY = timedelta(seconds=360)  # Apify corta la búsqueda a los 6 minutos
ESPERA_MAXIMA_APIFY = timedelta(seconds=420)  # y nosotros dejamos de esperar al minuto 7 pase lo que pase
TIEMPO_MAXIMO_GEMINI_SEG = 12 * 60  # lo que no dé tiempo a evaluar se evalúa en la siguiente ejecución
TIMEOUT_LLAMADA_GEMINI_MS = 60_000
GEMINI_EN_PARALELO = 4

MODELO_GEMINI = "gemini-3.5-flash-lite"
# Errores de modelo o de clave: no tiene sentido reintentar.
ERRORES_GEMINI_FATALES = {401, 403, 404}
# Versión de los criterios: si se cambia el PROMPT, súbela y los anuncios se vuelven a evaluar.
VERSION_CRITERIOS = 3
PROMPT = """
Eres un analista inmobiliario especializado en normativa de Registro Sanitario para clínicas de psicología en La Rioja (Logroño).

Tu tarea es evaluar el siguiente anuncio inmobiliario y devolver ÚNICAMENTE un objeto JSON válido, sin texto adicional.

CRITERIOS DEL CLIENTE:
- Operación: Alquiler de local comercial u oficina INDEPENDIENTE (descartar despachos compartidos, coworkings o habitaciones dentro de otras clínicas).
- Presupuesto: Ideal <= 1.000 €/mes. Aceptable como negociable hasta 1.150 €/mes. Descartar > 1.150 €/mes.
- Capacidad: Ideal 3 despachos + sala de espera + aseo (aprox. >= 85 m²). Aceptable si tiene al menos 2 despachos y superficie suficiente (>= 75 m²).
- Zonas prioritarias (buen aparcamiento): La Cava, Cascajos, Yagüe, Valdegastea, Los Lirios, La Estrella, El Arco, El Campillo, Zona Oeste.
- Zonas a DESCARTAR: Centro de Logroño (Gran Vía, Espolón, Casco Antiguo, Laurel, Portales, Vara de Rey céntrico) o cualquier zona donde el aparcamiento sea muy difícil.
- Aparcamiento: los pacientes deben poder aparcar GRATIS y con facilidad cerca del local. Descartar si la calle o la zona está en aparcamiento regulado de pago (zona azul / ORA) o si solo hay parking de pago. Usa tu conocimiento de Logroño y lo que diga el anuncio; si no estás seguro, indícalo en "aparcamiento" como "No seguro".
- Estado: SOLO listos para entrar (acondicionados). Descartar locales en bruto, de obra, diáfanos sin baño o que requieran reforma integral.

CRITERIOS DE REGISTRO SANITARIO (LA RIOJA):
- Imprescindible o muy positivo: planta baja a pie de calle (cota cero) o edificio con ascensor accesible sin barreras; aseo (ideal si menciona adaptado); ventilación/climatización; licencia de actividad previa (clínica, consulta, academia, oficina).
- Señales de alerta (bajan nota): entreplanta sin ascensor, escalones insalvables en la entrada, sin baño, sin ventanas/ventilación.

DEVUELVE EXACTAMENTE ESTE JSON:
{
  "puntuacion": <entero del 1 al 10>,
  "descartado": <true si incumple zona, aparcamiento de pago, estado en bruto, compartido o >1150€, false si es viable>,
  "motivo_descarte": "<texto breve si descartado=true, o null>",
  "zona_normalizada": "<La Cava | Cascajos | Yagüe | Valdegastea | Los Lirios | Otra periferia | Centro>",
  "presupuesto_estado": "<En presupuesto | Negociable | Fuera de presupuesto>",
  "aparcamiento": "<Gratis y fácil | Gratis pero difícil | De pago (zona azul) | No seguro>",
  "despachos_estimados": "<número o 'No especificado'>",
  "etiquetas": ["<máximo 4 etiquetas cortas, ej: 'Cota cero', 'Ya fue clínica', 'Aseo adaptado', '3 despachos', 'Climatizado'>"],
  "resumen_sanitario": "<2 frases directas explicando por qué encaja o qué habría que verificar en la visita para el registro sanitario>"
}
"""

# Compra: mismos criterios de local, zona, estado y registro sanitario, pero todavía sin tope de precio.
VERSION_CRITERIOS_VENTA = 1
PROMPT_VENTA = """
Eres un analista inmobiliario especializado en normativa de Registro Sanitario para clínicas de psicología en La Rioja (Logroño).

Tu tarea es evaluar el siguiente anuncio inmobiliario y devolver ÚNICAMENTE un objeto JSON válido, sin texto adicional.

CRITERIOS DEL CLIENTE:
- Operación: COMPRA de local comercial u oficina INDEPENDIENTE (descartar despachos compartidos, coworkings, garajes, trasteros, naves industriales o habitaciones dentro de otras clínicas).
- Presupuesto: todavía sin tope definido. NO descartes por precio; en "presupuesto_estado" pon siempre "Sin tope definido".
- Capacidad: Ideal 3 despachos + sala de espera + aseo (aprox. >= 85 m²). Aceptable si tiene al menos 2 despachos y superficie suficiente (>= 75 m²).
- Zonas prioritarias (buen aparcamiento): La Cava, Cascajos, Yagüe, Valdegastea, Los Lirios, La Estrella, El Arco, El Campillo, Zona Oeste.
- Zonas a DESCARTAR: Centro de Logroño (Gran Vía, Espolón, Casco Antiguo, Laurel, Portales, Vara de Rey céntrico) o cualquier zona donde el aparcamiento sea muy difícil.
- Aparcamiento: los pacientes deben poder aparcar GRATIS y con facilidad cerca del local. Descartar si la calle o la zona está en aparcamiento regulado de pago (zona azul / ORA) o si solo hay parking de pago. Usa tu conocimiento de Logroño y lo que diga el anuncio; si no estás seguro, indícalo en "aparcamiento" como "No seguro".
- Estado: SOLO listos para entrar (acondicionados). Descartar locales en bruto, de obra, diáfanos sin baño o que requieran reforma integral.

CRITERIOS DE REGISTRO SANITARIO (LA RIOJA):
- Imprescindible o muy positivo: planta baja a pie de calle (cota cero) o edificio con ascensor accesible sin barreras; aseo (ideal si menciona adaptado); ventilación/climatización; licencia de actividad previa (clínica, consulta, academia, oficina).
- Señales de alerta (bajan nota): entreplanta sin ascensor, escalones insalvables en la entrada, sin baño, sin ventanas/ventilación.

DEVUELVE EXACTAMENTE ESTE JSON:
{
  "puntuacion": <entero del 1 al 10>,
  "descartado": <true si incumple zona, aparcamiento de pago, estado en bruto o compartido, false si es viable>,
  "motivo_descarte": "<texto breve si descartado=true, o null>",
  "zona_normalizada": "<La Cava | Cascajos | Yagüe | Valdegastea | Los Lirios | Otra periferia | Centro>",
  "presupuesto_estado": "Sin tope definido",
  "aparcamiento": "<Gratis y fácil | Gratis pero difícil | De pago (zona azul) | No seguro>",
  "despachos_estimados": "<número o 'No especificado'>",
  "etiquetas": ["<máximo 4 etiquetas cortas, ej: 'Cota cero', 'Ya fue clínica', 'Aseo adaptado', '3 despachos', 'Climatizado'>"],
  "resumen_sanitario": "<2 frases directas explicando por qué encaja o qué habría que verificar en la visita para el registro sanitario>"
}
"""

# Cada operación guarda en su propio archivo, que la web lee en su pestaña.
OPERACIONES = {
    "alquiler": {
        "actor": "rent",
        "archivo": "datos.json",
        "ruta_url": "alquiler",
        "precio_maximo": PRECIO_MAXIMO,
        "precio_descarte": PRECIO_DESCARTE,
        "prompt": PROMPT,
        "version": VERSION_CRITERIOS,
        "max_gemini": None,
    },
    "venta": {
        "actor": "sale",
        "archivo": "venta.json",
        "ruta_url": "venta",
        "precio_maximo": None,  # sin tope: Sergio quiere ver qué hay y cuánto cuesta
        "precio_descarte": None,
        "prompt": PROMPT_VENTA,
        "version": VERSION_CRITERIOS_VENTA,
        # El plan gratuito de Gemini da 500 consultas al día para todo: la carga inicial de
        # venta se reparte en varias ejecuciones para no dejar sin cupo al alquiler.
        "max_gemini": 150,
    },
}
OP = OPERACIONES["alquiler"]


class CuotaGeminiAgotada(Exception):
    """Se ha acabado el cupo diario de Gemini: no tiene sentido seguir hoy."""


def configurar(operacion: str) -> None:
    global OP, DATOS
    if operacion not in OPERACIONES:
        sys.exit(f"Operación desconocida: {operacion}. Usa: {', '.join(OPERACIONES)}.")
    OP = {**OPERACIONES[operacion], "nombre": operacion}
    DATOS = RAIZ / OP["archivo"]


CAMPOS_IA = (
    "puntuacion",
    "descartado",
    "motivo_descarte",
    "zona_normalizada",
    "presupuesto_estado",
    "aparcamiento",
    "despachos_estimados",
    "etiquetas",
    "resumen_sanitario",
)


def log(mensaje: str) -> None:
    print(mensaje, flush=True)


def leer_variable(nombre: str) -> str:
    valor = os.environ.get(nombre, "").strip()
    if not valor:
        sys.exit(f"Falta la variable de entorno {nombre}. Añádela como secreto del repositorio.")
    return valor


# ---------------------------------------------------------------------------
# datos.json
# ---------------------------------------------------------------------------

def cargar_datos() -> dict:
    """Carga datos.json; si no existe todavía, lo crea vacío."""
    vacio = {"ultima_actualizacion": None, "resumen_diario": "", "anuncios": []}
    if not DATOS.exists():
        guardar_datos(vacio)
        return vacio
    try:
        datos = json.loads(DATOS.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        sys.exit(f"{DATOS.name} no es un JSON válido. Revísalo antes de volver a ejecutar.")
    if isinstance(datos, list):  # tolera un archivo que sea solo la lista de anuncios
        datos = {"anuncios": datos}
    return {**vacio, **datos}


def guardar_datos(datos: dict) -> None:
    DATOS.write_text(json.dumps(datos, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Apify / Idealista
# ---------------------------------------------------------------------------

def numero(valor):
    try:
        return round(float(valor), 2) if valor not in (None, "") else None
    except (TypeError, ValueError):
        return None


def normalizar(item: dict, tipo: str) -> dict | None:
    codigo = item.get("propertyCode")
    if not codigo:
        return None
    textos = item.get("suggestedTexts") or {}
    precio = numero(item.get("price"))
    if precio is not None and precio == int(precio):
        precio = int(precio)
    return {
        "id": str(codigo),
        "tipo": tipo,
        "titulo": textos.get("title") or item.get("address") or "",
        "url": item.get("url") or f"https://www.idealista.com/inmueble/{codigo}/",
        "precio_actual": precio,
        "superficie_m2": numero(item.get("size")),
        "direccion": item.get("address"),
        "barrio": item.get("neighborhood") or item.get("district"),
        "distrito": item.get("district"),
        "municipio": item.get("municipality"),
        "planta": item.get("floor"),
        "ascensor": item.get("hasLift"),
        "exterior": item.get("exterior"),
        "estancias": item.get("rooms"),
        "banos": item.get("bathrooms"),
        "foto": item.get("thumbnail"),
        "descripcion": item.get("description") or "",
        "latitud": item.get("latitude"),
        "longitud": item.get("longitude"),
    }


def descargar_anuncios(token: str) -> tuple[dict[str, dict], set[str]]:
    """Ejecuta las dos búsquedas. Si una falla, lo avisa y sigue con la siguiente.

    Devuelve los anuncios y los tipos ("Local", "Oficina") cuya búsqueda ha sido
    completa. Solo en esos tipos se marcan como inactivos los anuncios que ya no
    aparecen: si una búsqueda falla o llega al límite de resultados, no sabemos si
    los que faltan se han retirado o simplemente no se han leído."""
    cliente = ApifyClient(token)
    anuncios: dict[str, dict] = {}
    tipos_completos: set[str] = set()
    for busqueda in BUSQUEDAS:
        tope = OP["precio_maximo"]
        url = busqueda["url"].replace("alquiler-", f"{OP['ruta_url']}-")
        if not tope:
            url = url.replace("con-precio-hasta_1200/", "")
        log(f"Inicio de la búsqueda de {busqueda['nombre']} ({OP['nombre']}) en Idealista: {url}")
        entrada = {
            "operation": OP["actor"],
            "propertyType": busqueda["propertyType"],
            "country": "es",
            "location": "Logroño",
            "maxItems": MAX_ANUNCIOS_POR_BUSQUEDA,
            "fetchDetails": False,  # solo el listado: entrar ficha por ficha es ~50 veces más lento
            "sortBy": "mostRecent",
        }
        if tope:
            entrada["maxPrice"] = str(tope)
        try:
            run = cliente.actor(ACTOR_ID).call(
                run_input=entrada,
                max_items=MAX_ANUNCIOS_POR_BUSQUEDA,
                run_timeout=TIEMPO_MAXIMO_APIFY,
                wait_duration=ESPERA_MAXIMA_APIFY,
                logger=None,
            )
            estado = str(getattr(run, "status", "desconocido")).split(".")[-1].upper()
            if run is None:
                raise RuntimeError("Apify no devolvió ninguna ejecución")
            if estado != "SUCCEEDED":
                log(f"  Aviso: la búsqueda de {busqueda['nombre']} terminó con estado {estado}; "
                    "se usan los anuncios que haya podido leer.")
            items = list(cliente.dataset(run.default_dataset_id).iterate_items())
        except Exception as error:  # noqa: BLE001 - una búsqueda fallida no debe parar el resto
            log(f"  Error en la búsqueda de {busqueda['nombre']}: {error}. Se continúa con la siguiente.")
            continue

        log(f"  Apify ha devuelto {len(items)} anuncios de {busqueda['nombre']}.")
        if not items:
            log(f"  Aviso: 0 resultados en {busqueda['nombre']}; se conservan los datos anteriores.")
            continue

        total = 0
        for item in items:
            anuncio = normalizar(item, busqueda["tipo"])
            if not anuncio:
                continue
            municipio = (anuncio.get("municipio") or "").lower()
            if municipio and "logro" not in municipio:
                continue  # por si el actor amplía la búsqueda a municipios vecinos
            if tope and anuncio["precio_actual"] is not None and anuncio["precio_actual"] > tope:
                continue
            anuncios[anuncio["id"]] = anuncio
            total += 1
        log(f"  {total} anuncios de {busqueda['nombre']} válidos (Logroño" + (f" y hasta {tope} €)." if tope else ")."))
        if estado == "SUCCEEDED" and len(items) < MAX_ANUNCIOS_POR_BUSQUEDA:
            tipos_completos.add(busqueda["tipo"])
        else:
            log(f"  La lista de {busqueda['nombre']} puede estar incompleta: "
                "no se marcará ningún anuncio antiguo de este tipo como retirado.")
    return anuncios, tipos_completos


# ---------------------------------------------------------------------------
# Comparación con los datos anteriores
# ---------------------------------------------------------------------------

def fusionar(
    anteriores: list[dict], actuales: dict[str, dict], tipos_completos: set[str], hoy: date
) -> tuple[list[dict], list[str]]:
    previos = {str(a.get("id")): a for a in anteriores if a.get("id")}
    resultado: list[dict] = []
    nuevos: list[str] = []
    hoy_txt = hoy.isoformat()

    for id_, actual in actuales.items():
        previo = previos.get(id_)
        if previo:
            fecha_primera = previo.get("fecha_primera_vez") or hoy_txt
            precio_inicial = previo.get("precio_inicial", actual["precio_actual"])
            precio_anterior = previo.get("precio_actual")
            ia = previo.get("ia")
        else:
            fecha_primera = hoy_txt
            precio_inicial = actual["precio_actual"]
            precio_anterior = None
            ia = None
            nuevos.append(id_)
        registro = {
            **actual,
            "precio_inicial": precio_inicial,
            "bajada_precio": diferencia(actual["precio_actual"], precio_inicial),
            "cambio_desde_ultima_vez": diferencia(actual["precio_actual"], precio_anterior),
            "fecha_primera_vez": fecha_primera,
            "fecha_ultima_vez": hoy_txt,
            "dias_publicado": (hoy - date.fromisoformat(fecha_primera)).days,
            "activo": True,
            "nuevo": id_ in nuevos,
        }
        if ia:
            registro["ia"] = ia
        resultado.append(registro)

    for id_, previo in previos.items():
        if id_ in actuales:
            continue
        if previo.get("tipo") not in tipos_completos:
            resultado.append({**previo, "nuevo": False})  # búsqueda incompleta o fallida: se deja como estaba
            continue
        retirado = {**previo, "activo": False, "nuevo": False, "cambio_desde_ultima_vez": 0}
        if previo.get("fecha_primera_vez"):
            fin = date.fromisoformat(previo.get("fecha_ultima_vez") or hoy_txt)
            retirado["dias_publicado"] = (fin - date.fromisoformat(previo["fecha_primera_vez"])).days
        resultado.append(retirado)

    return resultado, nuevos


def diferencia(actual, anterior):
    if actual is None or anterior is None:
        return 0
    valor = round(actual - anterior, 2)
    return int(valor) if valor == int(valor) else valor


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

def texto_anuncio(a: dict) -> str:
    datos = {
        "tipo": a["tipo"],
        "titulo": a["titulo"],
        ("precio_eur_mes" if OP["actor"] == "rent" else "precio_venta_eur"): a["precio_actual"],
        "superficie_m2": a["superficie_m2"],
        "direccion": a["direccion"],
        "barrio": a["barrio"],
        "distrito": a["distrito"],
        "planta": a["planta"],
        "ascensor": a["ascensor"],
        "exterior": a["exterior"],
        "estancias": a["estancias"],
        "banos": a["banos"],
        "descripcion": a["descripcion"],
        "url": a["url"],
    }
    return "ANUNCIO:\n" + json.dumps(datos, ensure_ascii=False, indent=2)


def evaluar(cliente: genai.Client, anuncio: dict) -> dict | None:
    config = types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2)
    for intento in range(3):
        try:
            respuesta = cliente.models.generate_content(
                model=MODELO_GEMINI,
                contents=OP["prompt"].strip() + "\n\n" + texto_anuncio(anuncio),
                config=config,
            )
            evaluacion = json.loads(respuesta.text)
            if isinstance(evaluacion, list) and evaluacion:
                evaluacion = evaluacion[0]
            if not isinstance(evaluacion, dict) or "puntuacion" not in evaluacion:
                raise ValueError("respuesta sin el formato esperado")
            ia = {campo: evaluacion.get(campo) for campo in CAMPOS_IA}
            ia["etiquetas"] = list(ia.get("etiquetas") or [])[:4]
            ia["descartado"] = bool(ia.get("descartado"))
            ia["modelo"] = MODELO_GEMINI
            ia["version_criterios"] = OP["version"]
            ia["fecha_evaluacion"] = date.today().isoformat()
            return ia
        except errors.APIError as error:
            if error.code == 429 and "per day" in str(error).lower():
                raise CuotaGeminiAgotada(str(error)) from error
            if error.code in ERRORES_GEMINI_FATALES:
                log(f"Error {error.code} de Gemini (modelo o clave API): {error}")
                sys.exit("Proceso detenido: revisa el modelo de Gemini o el secreto GEMINI_API_KEY.")
            log(f"  Aviso: Gemini falló con {anuncio['id']} (intento {intento + 1}/3): {error}")
            time.sleep(5 * (intento + 1))
        except Exception as error:  # noqa: BLE001 - se reintenta y, si no, se deja para la próxima vez
            log(f"  Aviso: Gemini falló con {anuncio['id']} (intento {intento + 1}/3): {error}")
            time.sleep(5 * (intento + 1))
    return None


def descarte_por_regla(anuncio: dict) -> dict | None:
    """Evaluación fija para lo que incumple precio o superficie: no hace falta preguntar a Gemini."""
    precio = anuncio.get("precio_actual") or 0
    superficie = anuncio.get("superficie_m2")
    descarte = OP["precio_descarte"]
    if descarte and precio > descarte:
        motivo, presupuesto = f"Precio superior a {descarte} €/mes", "Fuera de presupuesto"
    elif superficie and superficie < SUPERFICIE_MINIMA:
        motivo = f"Superficie de {round(superficie)} m², menos de los {SUPERFICIE_MINIMA} m² necesarios"
        if not descarte:
            presupuesto = "Sin tope definido"
        else:
            presupuesto = "En presupuesto" if precio <= 1000 else "Negociable"
    else:
        return None
    return {
        "puntuacion": 1,
        "descartado": True,
        "motivo_descarte": motivo,
        "zona_normalizada": None,
        "presupuesto_estado": presupuesto,
        "aparcamiento": None,
        "despachos_estimados": "No especificado",
        "etiquetas": [],
        "resumen_sanitario": "Descartado automáticamente por precio o superficie, sin análisis.",
        "modelo": "regla",
        "version_criterios": OP["version"],
        "fecha_evaluacion": date.today().isoformat(),
    }


def necesita_evaluacion(anuncio: dict) -> bool:
    ia = anuncio.get("ia")
    if not ia or ia.get("version_criterios") != OP["version"]:
        return True
    # Descartado por regla pero ya no la incumple (p. ej. ha bajado de precio): se evalúa de verdad.
    return str(ia.get("modelo", "")).startswith("regla") and descarte_por_regla(anuncio) is None


def evaluar_pendientes(api_key: str, anuncios: list[dict]) -> int:
    pendientes = []
    for a in anuncios:
        if not a.get("activo") or not necesita_evaluacion(a):
            continue
        regla = descarte_por_regla(a)
        if regla:
            a["ia"] = regla
        else:
            pendientes.append(a)
    if not pendientes:
        log("No hay anuncios nuevos que evaluar con Gemini.")
        return 0
    # Primero lo que no está en el centro (que casi siempre se descarta por zona).
    pendientes.sort(key=lambda a: any(
        palabra in f"{a.get('barrio') or ''} {a.get('distrito') or ''}".lower()
        for palabra in ("centro", "casco antiguo", "gran vía", "gran via")
    ))
    aplazados = 0
    if OP["max_gemini"] and len(pendientes) > OP["max_gemini"]:
        aplazados = len(pendientes) - OP["max_gemini"]
        pendientes = pendientes[: OP["max_gemini"]]
        log(f"Hay más anuncios pendientes que el máximo por ejecución; {aplazados} quedan para la próxima.")
    log(f"Evaluando {len(pendientes)} anuncios nuevos con Gemini ({MODELO_GEMINI})...")
    cliente = genai.Client(
        api_key=api_key, http_options=types.HttpOptions(timeout=TIMEOUT_LLAMADA_GEMINI_MS)
    )
    inicio = time.monotonic()
    total = len(pendientes)

    cuota_agotada = threading.Event()

    def evaluar_uno(numero_anuncio: int, anuncio: dict) -> bool | None:
        if cuota_agotada.is_set() or time.monotonic() - inicio > TIEMPO_MAXIMO_GEMINI_SEG:
            return None  # queda para la próxima ejecución
        log(f"  [{numero_anuncio}/{total}] Evaluando {anuncio['id']}: {(anuncio.get('titulo') or '')[:70]}")
        try:
            ia = evaluar(cliente, anuncio)
        except CuotaGeminiAgotada:
            if not cuota_agotada.is_set():
                log("  Se ha acabado el cupo diario gratuito de Gemini; el resto se evalúa otro día.")
            cuota_agotada.set()
            return None
        if ia:
            anuncio["ia"] = ia
            return True
        return False

    # Varias consultas a la vez: Gemini tarda unos segundos por anuncio y así cabe mucho más.
    with ThreadPoolExecutor(max_workers=GEMINI_EN_PARALELO) as grupo:
        futuros = [grupo.submit(evaluar_uno, n, a) for n, a in enumerate(pendientes, start=1)]
        resultados = [f.result() for f in futuros]  # si un hilo pide parar (clave o modelo mal), se para aquí
    evaluados = sum(1 for r in resultados if r)
    sin_tiempo = sum(1 for r in resultados if r is None)
    if sin_tiempo:
        log(f"  Sin tiempo o sin cupo de Gemini: {sin_tiempo} anuncios quedan para la próxima ejecución.")
    log(f"  {evaluados} de {len(pendientes)} evaluados.")
    return evaluados


# ---------------------------------------------------------------------------
# Resumen
# ---------------------------------------------------------------------------

def es_viable(a: dict) -> bool:
    return bool(a.get("activo") and a.get("ia") and not a["ia"].get("descartado"))


def resumen_diario(anuncios: list[dict], nuevos: list[str]) -> str:
    activos = [a for a in anuncios if a.get("activo")]
    viables = [a for a in activos if es_viable(a)]
    nuevos_viables = [a for a in viables if a["id"] in nuevos]
    bajadas_hoy = [a for a in activos if (a.get("cambio_desde_ultima_vez") or 0) < 0]
    bajadas_total = [a for a in activos if (a.get("bajada_precio") or 0) < 0]

    def plural(n: int, singular: str, varios: str) -> str:
        return f"{n} {singular if n == 1 else varios}"

    frase1 = (
        f"Hoy hay {plural(len(viables), 'local viable', 'locales viables')} "
        f"de {plural(len(activos), 'anuncio activo', 'anuncios activos')}, y han entrado "
        f"{plural(len(nuevos), 'anuncio nuevo', 'anuncios nuevos')}"
        f" ({plural(len(nuevos_viables), 'viable', 'viables')})."
    )
    if bajadas_hoy:
        nombres = ", ".join(
            f"{a['titulo'] or a.get('direccion') or 'anuncio ' + a['id']} ({a['cambio_desde_ultima_vez']} €)" for a in bajadas_hoy[:3]
        )
        frase2 = f"Desde la última revisión han bajado de precio {plural(len(bajadas_hoy), 'anuncio', 'anuncios')}: {nombres}."
    elif bajadas_total:
        frase2 = (
            f"Ninguno ha bajado de precio desde la última revisión, aunque "
            f"{plural(len(bajadas_total), 'anuncio activo está', 'anuncios activos están')} "
            f"por debajo de su precio inicial."
        )
    else:
        frase2 = "Ningún anuncio ha bajado de precio."
    return f"{frase1} {frase2}"


# ---------------------------------------------------------------------------

def main() -> None:
    configurar(sys.argv[1] if len(sys.argv) > 1 else "alquiler")
    apify_token = leer_variable("APIFY_TOKEN")
    gemini_key = leer_variable("GEMINI_API_KEY")

    ahora = datetime.now(ZONA_HORARIA)
    datos = cargar_datos()
    actuales, tipos_completos = descargar_anuncios(apify_token)
    if not actuales:
        log(f"Ninguna búsqueda ha devuelto anuncios; {DATOS.name} se queda como estaba.")
        return
    anuncios, nuevos = fusionar(datos.get("anuncios") or [], actuales, tipos_completos, ahora.date())
    log(f"{len(nuevos)} anuncios nuevos, {sum(1 for a in anuncios if not a['activo'])} retirados en total.")

    evaluar_pendientes(gemini_key, anuncios)

    anuncios.sort(
        key=lambda a: (
            not a.get("activo"),
            not es_viable(a),
            -((a.get("ia") or {}).get("puntuacion") or 0),
            a.get("precio_actual") or 0,
        )
    )
    datos = {
        "ultima_actualizacion": ahora.isoformat(timespec="seconds"),
        "resumen_diario": resumen_diario(anuncios, nuevos),
        "total_activos": sum(1 for a in anuncios if a.get("activo")),
        "total_viables": sum(1 for a in anuncios if es_viable(a)),
        "operacion": OP["nombre"],
        "anuncios": anuncios,
    }
    log(f"Guardando {DATOS.name} ({len(anuncios)} anuncios)...")
    guardar_datos(datos)
    log(f"{DATOS.name} guardado.")
    log(datos["resumen_diario"])


if __name__ == "__main__":
    main()
