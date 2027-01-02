import re
import tempfile
import time
from datetime import datetime
from pathlib import Path

import requests
from PIL import Image

from utils.config import get
from utils.image_host import _upload_to_github, upload_to_imgbb
from utils.logger import get_logger

logger = get_logger("instagram")

GRAPH_VERSION = "v19.0"
MAX_CAPTION = 2200  # límite de Instagram


# INSTAGRAM SIN LINKS (regla del usuario, 18/10/2026: «sacá el link a la nota en los reels o carruseles de
# IG… para todas las categorías»): en Instagram los links no se pueden tocar; va el sitio y nada más. Es la
# ÚLTIMA barrera: publish, publish_carousel y publish_reel pasan el texto por _acotar, que lo limpia acá.
_LINK = re.compile(r"(?:https?://|www\.)\S+", re.I)
_LINK_INVITA = re.compile(r"(nota completa|seguí leyendo|segui leyendo|leé|lee la nota|leela|más info|mas info|"
                          r"más noticias|mas noticias|en nuestra web|link)", re.I)


def _sitio() -> str:
    from utils.branding import sitio_web
    return sitio_web()


def _es_link_prohibido(url: str) -> bool:
    """El sitio pelado (www.diariolacampaña.com.ar) se permite; cualquier otra dirección, no."""
    limpio = re.sub(r"^https?://", "", url.rstrip(".,;:)»\"'").lower()).rstrip("/")
    sitio = _sitio().lower()
    return limpio not in {sitio, sitio.removeprefix("www."), "www.diariolacampana.com.ar", "diariolacampana.com.ar"}


def caption_sin_links(texto: str) -> str:
    """El texto de Instagram sin links: el renglón que invita a la nota pasa a ser «📲 Más noticias en
    <sitio>»; otro renglón corto con un link (el canal de YouTube…) se saca; en un párrafo largo se saca
    solo la dirección."""
    if not texto or not any(_es_link_prohibido(u) for u in _LINK.findall(texto)):
        return texto
    sitio = _sitio()
    linea_sitio = f"📲 Más noticias en {sitio}"
    salida, puso_sitio = [], False
    for renglon in texto.split("\n"):
        links = [u for u in _LINK.findall(renglon) if _es_link_prohibido(u)]
        if not links:
            salida.append(renglon)
            continue
        if len(renglon) > 160:                        # un párrafo con una dirección adentro
            for u in links:
                renglon = renglon.replace(u, "")
            salida.append(" ".join(renglon.split()))
            continue
        if _LINK_INVITA.search(renglon) and not puso_sitio:
            salida.append(linea_sitio)
            puso_sitio = True
    texto = "\n".join(salida)
    if sitio.lower() not in texto.lower():
        partes = texto.rstrip().split("\n\n")
        j = len(partes) - 1 if partes and partes[-1].lstrip().startswith("#") else len(partes)
        partes.insert(j, linea_sitio)
        texto = "\n\n".join(partes)
    return re.sub(r"\n{3,}", "\n\n", texto).strip()


def _acotar(caption: str) -> str:
    """Último tope antes de mandar, por si algo llega largo igual. Y sin links (caption_sin_links).

    Antes se hacía `caption[:MAX_CAPTION]`, que corta EN SECO: la última palabra quedaba
    partida al medio. Acá se corta por palabra y se cierra con «…».

    Lo normal es que esto no haga nada: el caption ya viene resumido de
    `transcriber._caption_ig`, que en vez de cortar le pide un resumen a Gemini."""
    caption = caption_sin_links((caption or "").strip())
    if len(caption) <= MAX_CAPTION:
        return caption
    corte = caption[:MAX_CAPTION - 1]
    espacio = corte.rfind(" ")
    return (corte[:espacio] if espacio > 0 else corte).rstrip(" ,.;:-—") + "…"


def _location() -> str:
    """ID de página-lugar de Facebook para etiquetar la UBICACIÓN (ej. Chivilcoy).
    Instagram usa el mismo tipo de ID que Facebook. Configurable en IG_LOCATION_ID."""
    return get("IG_LOCATION_ID") or ""


def permalink(media_id: str) -> str:
    """URL pública del posteo de Instagram a partir de su media id (best-effort; "" si falla)."""
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not media_id or not token:
        return ""
    try:
        r = requests.get(f"https://graph.facebook.com/{GRAPH_VERSION}/{media_id}",
                         params={"fields": "permalink", "access_token": token}, timeout=20)
        if r.ok:
            return (r.json() or {}).get("permalink") or ""
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude obtener el permalink de IG {media_id}: {e}")
    return ""

# Instagram acepta proporciones (ancho/alto) entre 4:5 (0.8) y 1.91:1 (1.91).
MIN_RATIO = 0.8
MAX_RATIO = 1.91
# Lado máximo de la imagen al subirla. Instagram la muestra a ~1080px; mandarla
# más liviana evita que su descarga se agote (error 2207003 con imágenes pesadas
# como la tapa en alta resolución).
MAX_DIM = 1440


def _as_jpeg(image_path: Path) -> Path:
    """Prepara la imagen para Instagram: la convierte a JPG y ajusta la proporción
    (agregando borde blanco, sin recortar) si está fuera del rango permitido.
    Devuelve un archivo temporal nuevo si hizo falta algún cambio, o la original si ya servía."""
    img = Image.open(image_path)
    if img.mode in ("RGBA", "P", "LA"):
        img = img.convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")

    w, h = img.size
    ratio = w / h
    needs_pad = ratio < MIN_RATIO or ratio > MAX_RATIO
    too_big = max(w, h) > MAX_DIM
    is_jpg = image_path.suffix.lower() in (".jpg", ".jpeg")

    if not needs_pad and not too_big and is_jpg:
        return image_path  # ya sirve tal cual

    if needs_pad:
        if ratio < MIN_RATIO:
            # Muy angosta/alta → ensancho el lienzo
            new_w = round(h * MIN_RATIO)
            new_h = h
        else:
            # Muy ancha → agrando el alto
            new_w = w
            new_h = round(w / MAX_RATIO)
        canvas = Image.new("RGB", (new_w, new_h), (255, 255, 255))
        canvas.paste(img, ((new_w - w) // 2, (new_h - h) // 2))
        img = canvas
        logger.debug(f"Proporción ajustada para Instagram: {w}x{h} → {new_w}x{new_h}")

    # Achicar para que Instagram pueda descargarla rápido (evita timeout 2207003).
    if max(img.size) > MAX_DIM:
        img.thumbnail((MAX_DIM, MAX_DIM), Image.LANCZOS)

    tmp = Path(tempfile.gettempdir()) / (image_path.stem + "_ig.jpg")
    img.save(tmp, "JPEG", quality=85, optimize=True)
    logger.debug(f"Imagen preparada para Instagram: {tmp.name}")
    return tmp


# Las historias se muestran a 1080x1920; no hace falta más. Si la imagen viene más
# grande (o muy pesada), Instagram tarda en descargarla y falla con 2207003/2207052.
STORY_MAX_DIM = 1920


def _story_jpeg(image_path: Path) -> Path:
    """Prepara una imagen 9:16 para subir como HISTORIA: a diferencia de _as_jpeg,
    NO cambia la proporción (no rellena con bordes, así no rompe el 9:16), pero SÍ
    la re-comprime (quality 85 + optimize, y la limita a 1080x1920) para que quede
    liviana. Sin esto, la tapa en alta resolución pesaba tanto que Instagram no
    alcanzaba a descargarla (2207003) y la rechazaba (2207052 'Only photo or video
    can be accepted as media type'). Devuelve SIEMPRE un archivo temporal nuevo."""
    img = Image.open(image_path)
    if img.mode != "RGB":
        img = img.convert("RGB")
    if max(img.size) > STORY_MAX_DIM:
        img.thumbnail((STORY_MAX_DIM, STORY_MAX_DIM), Image.LANCZOS)
    tmp = Path(tempfile.gettempdir()) / (image_path.stem + "_igstory.jpg")
    img.save(tmp, "JPEG", quality=85, optimize=True)
    logger.debug(f"Historia preparada para Instagram: {tmp.name}")
    return tmp


class ContenedorFallo(RuntimeError):
    """El contenedor de Instagram terminó mal mientras IG procesaba el medio.

    El contenedor queda QUEMADO: para reintentar hay que crear uno NUEVO (no sirve
    volver a esperar el mismo id). `estado` es ERROR / EXPIRED / TIMEOUT y `detalle`
    trae el motivo que da Instagram.
    """

    def __init__(self, mensaje: str, *, estado: str = "", detalle: str = ""):
        super().__init__(mensaje)
        self.estado = estado
        self.detalle = detalle


def _wait_container_ready(creation_id: str, token: str, *, timeout: int = 90,
                          intervalo: int = 3, que: str = "la imagen") -> None:
    """Espera a que Instagram TERMINE de procesar el medio del contenedor antes
    de publicarlo. Sin esto, publicar de inmediato una imagen grande (p. ej. la
    tapa) falla con 'Media ID is not available' (code 9007 / subcode 2207027)
    porque el medio todavía está en proceso. Consulta el estado del contenedor
    hasta que quede en FINISHED (o falla si da ERROR/EXPIRED o se agota el tiempo).

    Se pide `status` ADEMÁS de `status_code`: ahí Instagram explica QUÉ pasó
    (ej. «Error: 2207020 - Unable to fetch the media»). Antes se descartaba, y el
    aviso por mail decía «quedó en estado ERROR» sin decir por qué (2026-09-10).
    """
    fin = time.time() + timeout
    detalle = ""
    while time.time() < fin:
        r = requests.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{creation_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=30,
        )
        estado = None
        if r.ok:
            d = r.json() or {}
            estado = d.get("status_code")
            detalle = d.get("status") or detalle
        if estado == "FINISHED":
            return
        if estado in ("ERROR", "EXPIRED"):
            raise ContenedorFallo(
                f"Instagram: el medio quedó en estado {estado} al procesar {que}"
                + (f" — {detalle}" if detalle else ""),
                estado=estado, detalle=detalle)
        time.sleep(intervalo)
    raise ContenedorFallo(
        f"Instagram: {que} no terminó de procesarse a tiempo (timeout de {timeout}s)"
        + (f" — {detalle}" if detalle else ""),
        estado="TIMEOUT", detalle=detalle)


def _url_viva(url: str) -> bool:
    """¿Nuestro propio .mp4 sigue accesible? Si no lo está, Instagram no puede bajarlo y
    reintentar no sirve de nada: conviene decirlo en vez de insistir a ciegas."""
    try:
        r = requests.head(url, timeout=20, allow_redirects=True)
        return r.status_code < 400
    except Exception:  # noqa: BLE001
        return False


def _crear_contenedor(user_id: str, token: str, data: dict, *, intentos: int = 3) -> str:
    """Crea el contenedor de media y devuelve su id. Reintenta ante el timeout
    transitorio de Instagram al descargar la imagen (subcode 2207003)."""
    ultimo = None
    for i in range(intentos):
        resp = requests.post(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{user_id}/media",
            params={"access_token": token},
            data=data,
            timeout=60,
        )
        if resp.ok:
            return resp.json()["id"]
        ultimo = resp
        if "2207003" in resp.text and i < intentos - 1:
            logger.warning(f"Instagram tardó en descargar la imagen; reintento {i + 1}/{intentos - 1}…")
            time.sleep(5)
            continue
        break
    _raise_for_status(ultimo, "crear contenedor")


# --------------------------- publicar el contenedor ---------------------------
# El paso final (media_publish) a veces contesta 500 "is_transient" AUNQUE la
# publicación HAYA SALIDO BIEN. Pasó el 2026-09-01 con dos reels de corresponsal:
# quedaron publicados en Instagram (21:47 y 22:27 UTC) y el bot los reportó como
# fallidos. Por eso acá NO se reintenta a ciegas —eso duplicaría el posteo—: ante un
# error transitorio primero se le pregunta a Instagram si el media ya está.
_PUBLICAR_ESPERAS = (10, 30, 60)
_MARGEN_RELOJ = 180   # segundos de tolerancia entre nuestro reloj y el de Meta


def _es_transitorio(resp) -> bool:
    """True si el error de Instagram es un bache momentáneo y vale la pena reintentar."""
    if resp is None:
        return False
    if resp.status_code in (429, 500, 502, 503, 504):
        return True
    try:
        err = (resp.json() or {}).get("error") or {}
    except ValueError:
        return False
    # 9007 / 2207027 «Media ID is not available: el contenido no está listo» (02/01/2027, el carrusel de Viglietti): el
    # contenedor ya decía FINISHED y al publicarlo Instagram contestó que no. Dice is_transient=false, pero con esperar
    # unos segundos sale.
    return (bool(err.get("is_transient")) or err.get("code") in (1, 2, 4, 17, 32, 341, 9007)
            or err.get("error_subcode") == 2207027)


def _clave_caption(texto: str) -> str:
    """Arranque normalizado del caption, para reconocer nuestro propio posteo."""
    return " ".join((caption_sin_links(texto) or "").split())[:80].lower()


def _epoch(ts: str) -> float:
    """Marca de tiempo ISO de Instagram (2026-09-01T22:27:00+0000) a segundos."""
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (ValueError, TypeError):
        return 0.0


def _ya_publicado(user_id: str, token: str, *, caption: str = "", desde: float = 0.0,
                  historia: bool = False) -> str:
    """Id de una publicación nuestra posterior a `desde` que coincida con `caption`.

    Devuelve "" si no está. Sirve para distinguir un fallo REAL de un error transitorio
    mentiroso. Con caption compara el arranque del texto (identifica el posteo sin lugar
    a dudas); sin caption —las historias no tienen— se guía por la marca de tiempo.
    """
    edge = "stories" if historia else "media"
    try:
        r = requests.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{user_id}/{edge}",
            params={"fields": "id,caption,timestamp", "limit": 10, "access_token": token},
            timeout=30,
        )
        if not r.ok:
            return ""
        datos = (r.json() or {}).get("data") or []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No pude verificar si el posteo de Instagram salió igual: {e}")
        return ""

    buscado = _clave_caption(caption)
    # Sin caption el único indicio es la hora, así que el margen se achica para no
    # confundir el posteo anterior de la misma tanda con el que estamos publicando.
    piso = desde - (_MARGEN_RELOJ if buscado else 5)
    for m in datos:
        cuando = _epoch(m.get("timestamp") or "")
        if not cuando or cuando < piso:
            continue
        if not buscado or _clave_caption(m.get("caption") or "") == buscado:
            return m.get("id") or ""
    return ""


def _publicar_contenedor(user_id: str, token: str, creation_id: str, paso: str, *,
                         caption: str = "", historia: bool = False,
                         timeout: int = 30, esperas: tuple = _PUBLICAR_ESPERAS) -> str:
    """Publica un contenedor ya listo y devuelve el media id.

    Reintenta solo ante errores transitorios, y siempre chequeando antes que el posteo
    no haya salido igual, para no duplicarlo.
    """
    desde = time.time()
    ultimo = None
    for intento in range(len(esperas) + 1):
        if intento:
            time.sleep(esperas[intento - 1])
            ya = _ya_publicado(user_id, token, caption=caption, desde=desde, historia=historia)
            if ya:
                logger.warning(f"Instagram ({paso}): el error era falso, el posteo SÍ salió "
                               f"(id={ya}). No se reintenta.")
                return ya
        resp = requests.post(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{user_id}/media_publish",
            params={"access_token": token},
            data={"creation_id": creation_id},
            timeout=timeout,
        )
        if resp.ok:
            return resp.json()["id"]
        ultimo = resp
        if not _es_transitorio(resp) or intento == len(esperas):
            break
        logger.warning(f"Instagram ({paso}): error transitorio {resp.status_code}; "
                       f"reintento en {esperas[intento]}s…")

    # Último chequeo: pudo haber salido en el intento que acaba de "fallar".
    if _es_transitorio(ultimo):
        time.sleep(10)
        ya = _ya_publicado(user_id, token, caption=caption, desde=desde, historia=historia)
        if ya:
            logger.warning(f"Instagram ({paso}): el error era falso, el posteo SÍ salió (id={ya})")
            return ya
    _raise_for_status(ultimo, paso)


def _url_imagen(jpeg_path: Path, intento: int) -> str:
    """URL pública de la imagen para que Instagram la baje. 1er intento: ImgBB. Desde el
    2do: GitHub Release (otro dominio/CDN). El 27/9/2026 la API de ImgBB subía bien pero
    su CDN i.ibb.co respondía vacío, e IG rechazaba todas las URLs con 2207052 (FB, que
    no usa ImgBB, salía OK). Sin GITHUB_TOKEN (p. ej. en local) sigue con ImgBB."""
    if intento >= 1:
        try:
            return _upload_to_github(jpeg_path)
        except Exception as gh_err:  # noqa: BLE001
            logger.warning(f"Respaldo GitHub no disponible ({gh_err}); sigo con ImgBB.")
    return upload_to_imgbb(jpeg_path)


def _colaborador(caption: str, colab: bool, user_id: str) -> str:
    """@diarioyradioagro si el posteo es del campo (utils/colab_agro, 27/10/2026); "" si no."""
    if not colab:
        return ""
    try:
        from utils import colab_agro
        # colab="siempre" (23/11/2026): la nota fija de agro del Drive, aunque el texto no sea del campo.
        return colab_agro.colaborador_para(caption, user_id, siempre=(colab == "siempre"), p6=(colab == "p6"))
    except Exception as e:  # noqa: BLE001 — la colab nunca puede costar el posteo
        logger.warning(f"colab agro: no pude decidir ({e}); sale sin colab")
        return ""


def _con_colab(data: dict, colaborador: str) -> dict:
    from utils import colab_agro
    return colab_agro.con_colab(data, colaborador)


def _aceptar_colab(media_id: str, colaborador: str) -> str:
    if not (colaborador and media_id):
        return ""
    try:
        from utils import colab_agro
        return colab_agro.aceptar(media_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"colab agro: no pude aceptar ({e})")
        return "pendiente"


def _crear_con_colab(user_id: str, token: str, data: dict, colaborador: str, crear) -> tuple:
    """(id, colaborador que quedó): primero con @diarioyradioagro y, si Instagram no crea el contenedor
    con la colab, sin ella. Los errores de PROCESO del medio (ContenedorFallo) no tienen que ver con la
    colab y suben tal cual."""
    if not colaborador:
        return crear(data), ""
    try:
        return crear(_con_colab(data, colaborador)), colaborador
    except ContenedorFallo:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Instagram no tomó la colab con @{colaborador} ({e}); sale sin colab")
        return crear(data), ""


def publish(body: str, image_path: Path, colab: bool = True, etiquetas=None) -> dict:
    """`colab=False`: nunca invita a @diarioyradioagro (las publicidades, por ejemplo).
    `etiquetas`: cuentas a etiquetar en la foto (si falla con ellas, sale sin)."""
    return _sin_etiquetas_si_falla(lambda et: _publish(body, image_path, colab, et), etiquetas,
                                   "publicación")


def _publish(body: str, image_path: Path, colab: bool = True, etiquetas=None) -> dict:
    user_id = get("INSTAGRAM_USER_ID")
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not user_id or not token:
        raise ValueError("INSTAGRAM_USER_ID o INSTAGRAM_ACCESS_TOKEN no configurados en .env")

    caption = _acotar(body)
    colaborador = _colaborador(caption, colab, user_id)
    jpeg_path = _as_jpeg(image_path)
    temp_created = jpeg_path != image_path

    try:
        # Paso 1: crear contenedor con URL FRESCA en cada intento (2207003/2207052) y
        # cambiando de hosting desde el 2do (ver _url_imagen). Solo se reintenta la
        # creación: el publish va una vez afuera para no arriesgar un posteo doble.
        ultimo = None
        creation_id = None
        for intento in range(3):
            try:
                datos = {"image_url": _url_imagen(jpeg_path, intento), "caption": caption}
                if etiquetas:
                    datos["user_tags"] = _user_tags(etiquetas, con_posicion=True)
                creation_id = _crear_contenedor(
                    user_id, token, _con_colab(datos, colaborador), intentos=1,
                )
                # Paso 1.5: esperar a que Instagram procese la imagen (evita 2207027)
                _wait_container_ready(creation_id, token)
                break
            except Exception as e:  # noqa: BLE001
                ultimo = e
                creation_id = None
                if colaborador:
                    logger.warning(f"Instagram (posteo con colab @{colaborador}) falló: {e}; sigo sin colab")
                    colaborador = ""
                if intento < 2:
                    logger.warning(f"Instagram (crear posteo) falló (intento {intento + 1}/3): {e}. "
                                   f"Reintento subiendo la imagen de nuevo…")
                    time.sleep(5)
        if not creation_id:
            raise ultimo

        # Paso 2: publicar contenedor
        media_id = _publicar_contenedor(user_id, token, creation_id, "publicar media",
                                        caption=caption)
        logger.debug(f"Instagram media publicado id={media_id}")
        return {"success": True, "id": media_id, "colab": _aceptar_colab(media_id, colaborador)}
    finally:
        if temp_created and jpeg_path.exists():
            jpeg_path.unlink()


MAX_CAROUSEL = 10  # Instagram permite hasta 10 imágenes por carrusel


# Esperas entre reintentos de un hijo del carrusel. Generosas A PROPÓSITO: el 2026-08-26
# el carrusel no salió porque los 3 reintentos (5s fijos) cayeron TODOS dentro del mismo
# bache transitorio de Instagram — 21 segundos en total (13:01:51→13:02:12). Minutos
# después la MISMA imagen y la MISMA URL de ImgBB entraban perfecto. Con este backoff la
# ventana de reintentos pasa a ~2,5 minutos, que sí cubre un bache corto.
_HIJO_ESPERAS = (15, 45, 90)


def _crear_hijo_carousel(user_id: str, token: str, jpeg_path: Path, *, intentos: int = 4,
                         etiquetas=None) -> str:
    """Crea un contenedor HIJO del carrusel, resiliente al fallo transitorio de descarga
    de la imagen por parte de Instagram (2207003 timeout / 2207052 "Only photo or video…").

    Dos defensas, porque un solo tropiezo tumba el carrusel entero:
      1. URL FRESCA en cada intento (reintentar la MISMA URL no destraba), con esperas
         CRECIENTES (_HIJO_ESPERAS) para no agotar los intentos dentro del mismo bache.
      2. A partir del 3er intento cambia de HOSTING: sube a un GitHub Release en vez de
         ImgBB. Es otro dominio/CDN, así que cubre el caso de que Instagram puntualmente
         no pueda descargar de i.ibb.co."""
    ultimo = None
    for intento in range(intentos):
        try:
            # Los últimos intentos van por el hosting alternativo (otro dominio/CDN).
            # Si el respaldo no está disponible (sin GITHUB_TOKEN, p. ej. en local),
            # se sigue con ImgBB en vez de quemar el intento.
            image_url = ""
            if intento >= 2:
                try:
                    image_url = _upload_to_github(jpeg_path)
                except Exception as gh_err:  # noqa: BLE001
                    logger.warning(f"Respaldo GitHub no disponible ({gh_err}); sigo con ImgBB.")
            if not image_url:
                image_url = upload_to_imgbb(jpeg_path)  # URL fresca en cada intento
            datos = {"image_url": image_url, "is_carousel_item": "true"}
            if etiquetas:
                datos["user_tags"] = _user_tags(etiquetas, con_posicion=True)
            cid = _crear_contenedor(user_id, token, datos, intentos=1)
            _wait_container_ready(cid, token)
            return cid
        except Exception as e:
            ultimo = e
            if intento < intentos - 1:
                espera = _HIJO_ESPERAS[min(intento, len(_HIJO_ESPERAS) - 1)]
                hosting = "GitHub Release" if intento + 1 >= 2 else "ImgBB"
                logger.warning(f"Hijo del carrusel falló (intento {intento + 1}/{intentos}): {e}. "
                               f"Reintento en {espera}s subiendo la imagen a {hosting}…")
                time.sleep(espera)
    raise ultimo


def publish_carousel(caption: str, image_paths: list[Path], colab: bool = True,
                     video_url="", etiquetas=None, mezcla=None) -> dict:
    """Carrusel de Instagram (ver `_publish_carousel`). `etiquetas`: cuentas a etiquetar; van en
    las fotos, de a 5 por lámina desde la primera (si falla con ellas, sale sin)."""
    return _sin_etiquetas_si_falla(
        lambda et: _publish_carousel(caption, image_paths, colab, video_url, et, mezcla), etiquetas, "carrusel")


def orden_carrusel(videos: list, paths: list, mezcla=None) -> list:
    """[("video", url) | ("imagen", ruta)] en el orden en que salen. Sin `mezcla`, los videos primero y las
    imágenes después (como siempre). `mezcla` (14/11/2026, corresponsales): el orden exacto, para que la
    portada sea lo primero que mandó el vecino aunque sea una foto. Solo entran los videos y las imágenes que
    quedaron después de los topes."""
    if not mezcla:
        return [("video", v) for v in videos] + [("imagen", p) for p in paths]
    quedan_v, quedan_p = list(videos), list(paths)
    salida = []
    for tipo, x in mezcla:
        lista = quedan_v if tipo == "video" else quedan_p
        if x in lista:
            lista.remove(x)
            salida.append((tipo, x))
    return salida


def _publish_carousel(caption: str, image_paths: list[Path], colab: bool = True,
                      video_url="", etiquetas=None, mezcla=None) -> dict:
    """Publica un CARRUSEL (varias imágenes en un solo posteo) en Instagram.

    Flujo: por cada imagen se crea un contenedor hijo (is_carousel_item=true);
    luego un contenedor padre media_type=CAROUSEL con todos los hijos; se publica.
    IG exige entre 2 y 10 imágenes (si llega 1, cae a publish() simple; si llegan
    más de 10, toma las primeras 10). Todas las imágenes deben tener la MISMA
    proporción (el compositor las genera 1080x1350).

    `video_url` (07/11/2026, carrusel cruzado de corresponsales): un .mp4 público de hasta 60 s,
    que va PRIMERO, antes de las imágenes. Desde el 10/11/2026 también una LISTA de URLs: varios videos, uno
    por lámina y en ese orden, antes de las imágenes."""
    user_id = get("INSTAGRAM_USER_ID")
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not user_id or not token:
        raise ValueError("INSTAGRAM_USER_ID o INSTAGRAM_ACCESS_TOKEN no configurados en .env")

    videos = [video_url] if isinstance(video_url, str) else list(video_url or [])
    videos = [v for v in videos if v][:MAX_CAROUSEL - 1]
    paths = list(image_paths)[:MAX_CAROUSEL - len(videos)]
    if videos and not paths:
        raise ValueError("un carrusel con video necesita al menos una imagen")
    if len(paths) < 2 and not videos:
        return _publish(caption, paths[0], colab=colab, etiquetas=etiquetas)
    cuentas = list(etiquetas or [])

    caption = _acotar(caption)
    colaborador = _colaborador(caption, colab, user_id)
    temps: list[Path] = []
    try:
        child_ids: list[str] = []
        i = 0                                       # cuántas imágenes van (las etiquetas, de a 5 por foto)
        for tipo, x in orden_carrusel(videos, paths, mezcla):
            if tipo == "video":
                child_ids.append(_contenedor_video_listo(
                    user_id, token, {"media_type": "VIDEO", "video_url": x, "is_carousel_item": "true"},
                    x, "video del carrusel"))
                continue
            jpeg = _as_jpeg(x)
            if jpeg != x:
                temps.append(jpeg)
            lote = cuentas[i * MAX_ETIQUETAS_LAMINA:(i + 1) * MAX_ETIQUETAS_LAMINA]
            i += 1
            child_ids.append(_crear_hijo_carousel(user_id, token, jpeg, etiquetas=lote or None))

        parent_data = {
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "caption": caption,
        }
        if _location():
            parent_data["location_id"] = _location()
        carousel_id, colaborador = _crear_con_colab(
            user_id, token, parent_data, colaborador, lambda d: _crear_contenedor(user_id, token, d))
        if videos:
            _wait_container_ready_long(carousel_id, token)
        else:
            _wait_container_ready(carousel_id, token)

        media_id = _publicar_contenedor(user_id, token, carousel_id, "publicar carrusel",
                                        caption=caption)
        logger.debug(f"Instagram carrusel publicado id={media_id} ({len(child_ids)} imágenes)")
        return {"success": True, "id": media_id, "colab": _aceptar_colab(media_id, colaborador)}
    finally:
        for t in temps:
            if t.exists():
                t.unlink()


def _user_tags(etiquetas, *, con_posicion: bool = False) -> str:
    """El campo `user_tags`: [{"username": …}] en JSON. En historias y reels va solo el usuario
    (historias admitidas por la API desde el 9/7/2025; el sticker de mención sigue sin poderse).
    En las FOTOS del feed y del carrusel Instagram exige además x/y (0 a 1 desde arriba a la
    izquierda): se reparten en una columna al centro para que no se encimen al tocar la foto."""
    import json
    cuentas = [str(u).lstrip("@") for u in (etiquetas or []) if u]
    if not con_posicion:
        return json.dumps([{"username": u} for u in cuentas])
    n = len(cuentas)
    return json.dumps([{"username": u, "x": 0.5, "y": round(0.5 if n == 1 else 0.3 + 0.4 * i / (n - 1), 3)}
                       for i, u in enumerate(cuentas)])


MAX_ETIQUETAS_LAMINA = 5   # Instagram: hasta 5 cuentas por lámina del carrusel (20 en total)


_ERROR_ETIQUETA = r"user_?tag|username|usuario|invalid param|invalid user|\b100\b|\b110\b|2207018"


def etiquetas_validas(etiquetas) -> list[str]:
    """Las cuentas que Instagram SÍ deja etiquetar. Instagram rechaza el posteo entero si UNA es
    privada o está mal escrita, sin decir cuál (10/11/2026: de 4 cuentas pedidas, 3 privadas). Se
    prueba cada una armando un borrador de historia con una imagen en blanco, que NUNCA se publica
    (Instagram lo descarta solo a las 24 h). Si la prueba falla por otra cosa, la cuenta se queda."""
    import json
    cuentas = [str(u).lstrip("@") for u in (etiquetas or []) if u]
    user_id, token = get("INSTAGRAM_USER_ID"), get("INSTAGRAM_ACCESS_TOKEN")
    if not cuentas or not user_id or not token:
        return cuentas
    # La imagen de prueba: la foto de perfil de la propia cuenta, que ya vive en el CDN de
    # Instagram (en la PC del Editor no hay dónde subir una: ImgBB murió y no hay GITHUB_TOKEN).
    url = ""
    try:
        url = requests.get(f"https://graph.facebook.com/v21.0/{user_id}", timeout=30, params={
            "fields": "profile_picture_url", "access_token": token}).json().get("profile_picture_url", "")
    except Exception:  # noqa: BLE001
        pass
    if not url:
        blanco = Path(tempfile.gettempdir()) / "prueba_etiquetas.jpg"
        Image.new("RGB", (1080, 1920), "white").save(blanco, "JPEG", quality=70)
        try:
            url = _url_imagen(blanco, 1)
        except Exception as e:  # noqa: BLE001 — sin imagen no se puede probar: quedan todas
            logger.warning(f"No pude probar las etiquetas ({e}).")
            return cuentas
    buenas = []
    for u in cuentas:
        try:
            r = requests.post(f"https://graph.facebook.com/v21.0/{user_id}/media", timeout=60, data={
                "media_type": "STORIES", "image_url": url, "access_token": token,
                "user_tags": json.dumps([{"username": u}])})
            j = r.json()
        except Exception:  # noqa: BLE001
            buenas.append(u)
            continue
        err = j.get("error") or {}
        if "id" in j or not re.search(_ERROR_ETIQUETA, json.dumps(err, ensure_ascii=False), re.I):
            buenas.append(u)
        else:
            logger.warning(f"Instagram no deja etiquetar a @{u}: "
                           f"{err.get('error_user_title') or err.get('message')}")
    return buenas


def _sin_etiquetas_si_falla(hacer, etiquetas, que: str) -> dict:
    """Publica con las etiquetas; si Instagram las rechaza, vuelve a probar SOLO con las cuentas
    que sí se pueden etiquetar (ver `etiquetas_validas`), y si no queda ninguna, sin etiquetas:
    una cuenta privada o mal escrita no puede dejar al anunciante sin su posteo ni a las otras
    cuentas sin su etiqueta. El resultado avisa con cuáles salió y cuáles se cayeron."""
    if not etiquetas:
        return hacer(None)
    etiquetas = list(etiquetas)
    primero = None
    try:
        res = hacer(etiquetas)
        res["etiquetas"] = etiquetas
        return res
    except Exception as e:  # noqa: BLE001
        # Solo si el error es de las etiquetas (parámetro inválido, usuario que no existe). Con
        # cualquier otro no se reintenta: Instagram a veces da error habiendo publicado, y una
        # segunda vuelta duplicaría la historia del anunciante.
        if not re.search(_ERROR_ETIQUETA, str(e), re.I):
            raise
        primero = e
    buenas = etiquetas_validas(etiquetas) if len(etiquetas) > 1 else []
    buenas = [u for u in buenas if u in etiquetas]
    rechazadas = [u for u in etiquetas if u not in buenas]
    logger.warning(f"Instagram: la {que} con etiquetas {etiquetas} falló ({primero}); "
                   f"sale con {buenas or 'ninguna'}.")
    res = None
    if buenas:
        try:
            res = hacer(buenas)
        except Exception as e:  # noqa: BLE001
            if not re.search(_ERROR_ETIQUETA, str(e), re.I):
                raise
            rechazadas, buenas = etiquetas, []
    if res is None:
        res = hacer(None)
    res["etiquetas"] = buenas
    res["etiquetas_rechazadas"] = rechazadas
    res["etiquetas_error"] = str(primero)[:200]
    return res


def publish_story(image_path: Path, etiquetas=None) -> dict:
    """Publica la imagen como HISTORIA (story) de Instagram. `etiquetas`: cuentas a etiquetar."""
    return _sin_etiquetas_si_falla(lambda et: _publish_story(image_path, et), etiquetas, "historia")


def _publish_story(image_path: Path, etiquetas=None) -> dict:
    """Publica la imagen como HISTORIA (story) de Instagram.

    Las historias por API no llevan caption ni stickers: solo la imagen (y, si vienen, las
    cuentas etiquetadas en `user_tags`).
    Requiere una URL pública (ImgBB) y el permiso instagram_content_publish.
    """
    user_id = get("INSTAGRAM_USER_ID")
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not user_id or not token:
        raise ValueError("INSTAGRAM_USER_ID o INSTAGRAM_ACCESS_TOKEN no configurados en .env")

    # OJO: las historias son 9:16 (ratio 0.5625). NO usar _as_jpeg() acá porque
    # rellenaría con bordes para forzar la proporción del feed y rompería el 9:16.
    # Sí la recomprimimos (sin tocar la proporción) para que quede liviana: la tapa
    # en alta resolución pesaba tanto que Instagram no la descargaba a tiempo.
    jpeg_path = _story_jpeg(image_path)
    try:
        ultimo = None
        for intento in range(3):
            try:
                # URL FRESCA en cada intento: si Instagram no logró descargar la
                # anterior (2207003) o la rechazó (2207052), reintentar la MISMA URL
                # no sirve; volver a subir a ImgBB da una URL nueva que sí baja.
                image_url = _url_imagen(jpeg_path, intento)
                datos = {"media_type": "STORIES", "image_url": image_url}
                if etiquetas:
                    datos["user_tags"] = _user_tags(etiquetas)
                creation_id = _crear_contenedor(user_id, token, datos, intentos=1)
                # Esperar a que Instagram procese la imagen antes de publicar (evita 2207027)
                _wait_container_ready(creation_id, token)
                # esperas cortas: el bucle de afuera ya reintenta con imagen nueva
                media_id = _publicar_contenedor(user_id, token, creation_id, "publicar story",
                                                historia=True, esperas=(15,))
                logger.debug(f"Instagram story publicada id={media_id}")
                return {"success": True, "id": media_id}
            except Exception as e:
                ultimo = e
                if intento < 2:
                    logger.warning(f"Historia de Instagram falló (intento {intento + 1}/3): {e}. "
                                   f"Reintento subiendo la imagen de nuevo…")
                    time.sleep(5)
        raise ultimo
    finally:
        if jpeg_path != image_path and jpeg_path.exists():
            jpeg_path.unlink()


def _wait_container_ready_long(creation_id: str, token: str, *, timeout: int = 300,
                              intervalo: int = 5) -> None:
    """Igual que _wait_container_ready pero con timeout amplio: procesar un VIDEO
    (reel/historia de video) tarda mucho más que una imagen."""
    _wait_container_ready(creation_id, token, timeout=timeout, intervalo=intervalo,
                          que="el video")


# Esperas entre reintentos cuando el contenedor de un VIDEO termina en ERROR. Instagram
# baja el .mp4 de nuestra URL pública y a veces esa descarga o el transcode se le caen;
# con un contenedor NUEVO suele salir. El contenedor viejo no se puede reusar.
_ESPERAS_VIDEO = (20, 60, 120)


def _contenedor_video_listo(user_id: str, token: str, data: dict, video_url: str,
                            que: str, *, intentos: int = 4) -> str:
    """Crea el contenedor de un video y espera a que Instagram lo procese, reintentando
    con un contenedor NUEVO si queda en ERROR/EXPIRED. Devuelve el creation_id listo.

    No reintenta ante TIMEOUT (si IG viene lentísimo, insistir sólo alarga la corrida)
    ni si nuestro propio .mp4 dejó de estar accesible (ahí el reintento no puede ayudar).
    """
    ultimo = None
    for i in range(max(1, intentos)):
        if i:
            time.sleep(_ESPERAS_VIDEO[min(i - 1, len(_ESPERAS_VIDEO) - 1)])
        creation_id = _crear_contenedor(user_id, token, data)
        try:
            _wait_container_ready_long(creation_id, token)
            return creation_id
        except ContenedorFallo as e:
            ultimo = e
            if e.estado == "TIMEOUT" or i == intentos - 1:
                raise
            if not _url_viva(video_url):
                raise ContenedorFallo(
                    f"{e} · Además nuestro propio video ya no responde ({video_url}): "
                    "Instagram no puede bajarlo, por eso no reintento.",
                    estado=e.estado, detalle=e.detalle) from e
            logger.warning(f"Instagram ({que}): el contenedor falló ({e}). "
                           f"Reintento {i + 1}/{intentos - 1} con un contenedor nuevo…")
    raise ultimo  # pragma: no cover — el for siempre sale por return o raise


def publish_reel(video_url: str, caption: str, cover_url: str = "", colab: bool = True,
                 etiquetas=None, portada_ms: int = 0) -> dict:
    """Reel de Instagram (ver `_publish_reel`). `etiquetas`: cuentas a etiquetar (solo el usuario,
    los reels no llevan posición); si falla con ellas, sale sin."""
    return _sin_etiquetas_si_falla(
        lambda et: _publish_reel(video_url, caption, cover_url, colab, et, portada_ms), etiquetas, "reel")


def _publish_reel(video_url: str, caption: str, cover_url: str = "", colab: bool = True,
                  etiquetas=None, portada_ms: int = 0) -> dict:
    """Publica un REEL (video vertical) en Instagram a partir de una URL pública del .mp4.

    Flujo: crear contenedor media_type=REELS con video_url → esperar a que IG
    termine de procesar el video (FINISHED, puede tardar minutos) → media_publish.

    `cover_url`: URL pública de una imagen para la PORTADA del reel (la que se ve en el
    perfil). Sin ella, Instagram usa el primer cuadro del video.
    """
    user_id = get("INSTAGRAM_USER_ID")
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not user_id or not token:
        raise ValueError("INSTAGRAM_USER_ID o INSTAGRAM_ACCESS_TOKEN no configurados en .env")

    reel_data = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": _acotar(caption),
        "share_to_feed": "true",
    }
    if cover_url:
        reel_data["cover_url"] = cover_url
    elif portada_ms:
        # Sin imagen de portada: el cuadro del propio video en ese milisegundo (15/11/2026, la historia de
        # los entrevistados, que arranca con la pantalla casi vacía).
        reel_data["thumb_offset"] = str(int(portada_ms))
    if etiquetas:
        reel_data["user_tags"] = _user_tags(etiquetas)
    if _location():
        reel_data["location_id"] = _location()
    colaborador = _colaborador(reel_data["caption"], colab, user_id)
    creation_id, colaborador = _crear_con_colab(
        user_id, token, reel_data, colaborador,
        lambda d: _contenedor_video_listo(user_id, token, d, video_url, "reel"))

    media_id = _publicar_contenedor(user_id, token, creation_id, "publicar reel",
                                    caption=reel_data["caption"], timeout=60)
    logger.debug(f"Instagram reel publicado id={media_id}")
    return {"success": True, "id": media_id, "colab": _aceptar_colab(media_id, colaborador)}


def publish_video_story(video_url: str, etiquetas=None) -> dict:
    """Publica un VIDEO como HISTORIA de Instagram (media_type=STORIES + video_url).
    `etiquetas`: cuentas a etiquetar (si falla con ellas, sale sin)."""
    return _sin_etiquetas_si_falla(lambda et: _publish_video_story(video_url, et), etiquetas,
                                   "historia de video")


def _publish_video_story(video_url: str, etiquetas=None) -> dict:
    user_id = get("INSTAGRAM_USER_ID")
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not user_id or not token:
        raise ValueError("INSTAGRAM_USER_ID o INSTAGRAM_ACCESS_TOKEN no configurados en .env")

    datos = {"media_type": "STORIES", "video_url": video_url}
    if etiquetas:
        datos["user_tags"] = _user_tags(etiquetas)
    creation_id = _contenedor_video_listo(user_id, token, datos, video_url, "historia de video")

    media_id = _publicar_contenedor(user_id, token, creation_id, "publicar historia de video",
                                    historia=True, timeout=60, esperas=(15, 45))
    logger.debug(f"Instagram historia de video publicada id={media_id}")
    return {"success": True, "id": media_id}


def _raise_for_status(resp: requests.Response, step: str) -> None:
    if resp.status_code == 401:
        raise PermissionError(f"Instagram ({step}): token inválido o expirado (401)")
    if resp.status_code == 403:
        raise PermissionError(f"Instagram ({step}): permisos insuficientes (403)")
    if resp.status_code == 429:
        raise RuntimeError(f"Instagram ({step}): límite de tasa (429) — se reintentará la próxima vez")
    if resp.status_code >= 400:
        raise RuntimeError(f"Instagram ({step}): {resp.status_code} {resp.text[:200]}")


def media_insights(media_id: str) -> dict:
    """Estadísticas de un reel/media de Instagram (para el ranking de corresponsales):
    {vistas, reach, likes, comentarios, shares}. Best-effort: si falla, devuelve {} (no rompe)."""
    token = get("INSTAGRAM_ACCESS_TOKEN")
    if not token or not media_id:
        return {}
    out = {"vistas": 0, "reach": 0, "likes": 0, "comentarios": 0, "shares": 0}
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{media_id}"
    # like_count / comments_count salen del propio media (siempre disponibles).
    try:
        d = requests.get(base, params={"fields": "like_count,comments_count",
                                        "access_token": token}, timeout=30).json()
        out["likes"] = int(d.get("like_count") or 0)
        out["comentarios"] = int(d.get("comments_count") or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ig media] {media_id}: {e}")
    # reach / vistas / shares vienen de insights (puede fallar por permisos/versión).
    try:
        d = requests.get(f"{base}/insights", params={"metric": "reach,views,shares",
                                                      "access_token": token}, timeout=30).json()
        for m in d.get("data", []):
            vals = m.get("values") or []
            val = int((vals[0].get("value") if vals else (m.get("total_value") or {}).get("value")) or 0)
            if m.get("name") == "reach":
                out["reach"] = val
            elif m.get("name") == "views":
                out["vistas"] = val
            elif m.get("name") == "shares":
                out["shares"] = val
        if not out["vistas"]:
            out["vistas"] = out["reach"]  # fallback si «views» no vino
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ig insights] {media_id}: {e}")
    return out


# 29/12/2026: ningún texto sale con las tildes en código («Moquehu&aacute;»). Va al final, con todo ya definido.
from utils.entidades import limpiar_entradas  # noqa: E402

limpiar_entradas(globals(), "publish")
