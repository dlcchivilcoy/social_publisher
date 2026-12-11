import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from utils.branding import sitio_web
from utils.config import get
from utils.image_host import url_imagen_verificada
from utils.logger import get_logger

logger = get_logger("wix")

# Zona horaria de Argentina (UTC-3) para las fechas de los datos estructurados.
TZ_AR = timezone(timedelta(hours=-3))


# ── Llamadas con REINTENTO ────────────────────────────────────────────────────
# Por qué (2026-08-31): se perdió una nota de corresponsal con
# «Wix (importar imagen): 500 <!DOCTYPE html>…» — Wix devolvió un error interno (una
# página HTML, ni siquiera JSON) y el desgrabador abandonó la nota entera. Las 16 llamadas
# a Wix eran de UN SOLO INTENTO: cualquier hipo momentáneo del servidor tiraba abajo todo
# el trabajo ya hecho (desgrabación, reel, subida a YouTube).
#
# Se reintenta SOLO lo que puede arreglarse solo: 5xx (error del servidor), 429 (límite de
# tasa) y las caídas de red. Un 4xx (payload mal, permisos) NO se reintenta: volvería a
# fallar igual y solo haría perder tiempo.
def _reintentos() -> int:
    try:
        return max(1, int(get("WIX_REINTENTOS") or 4))
    except ValueError:
        return 4


def _pedir(metodo: str, url: str, **kw):
    """`requests.request` con reintentos ante fallas TRANSITORIAS de Wix."""
    import time
    intentos, ultimo, r = _reintentos(), None, None
    for i in range(1, intentos + 1):
        try:
            r = requests.request(metodo, url, **kw)
            if r.status_code < 500 and r.status_code != 429:
                return r                       # OK, o un 4xx que no va a mejorar solo
            ultimo = f"{r.status_code} {r.text[:120]}"
        except requests.RequestException as e:
            ultimo, r = str(e)[:120], None
        if i == intentos:
            break
        espera = min(30, 3 * (2 ** (i - 1)))    # 3s, 6s, 12s…
        logger.warning(f"{metodo} {url.rsplit('/', 1)[-1][:40]} falló ({ultimo}); "
                       f"reintento {i}/{intentos - 1} en {espera}s…")
        time.sleep(espera)
    if r is not None:
        return r                               # lo maneja el `_raise_for_status` del llamador
    raise RuntimeError(f"Wix: sin respuesta tras {intentos} intentos ({ultimo})")


def _post(url, **kw):
    return _pedir("POST", url, **kw)


def _get(url, **kw):
    return _pedir("GET", url, **kw)


def _patch(url, **kw):
    return _pedir("PATCH", url, **kw)


def _delete(url, **kw):
    return _pedir("DELETE", url, **kw)


# ── SEO ───────────────────────────────────────────────────────────────────────
def _slugify(text: str, max_len: int = 70) -> str:
    """URL limpia: sin acentos ni ñ, minúsculas, separadas por guiones."""
    t = unicodedata.normalize("NFD", text or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")  # quita tildes
    t = t.replace("ñ", "n").replace("Ñ", "n").lower()
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    if len(t) > max_len:
        t = t[:max_len].rsplit("-", 1)[0]
    return t or "nota"


def _meta_descripcion(description: str, body: str, limit: int = 155) -> str:
    texto = (description or "").strip() or (body or "").split("\n")[0].strip()
    texto = re.sub(r"\s+", " ", texto)
    if len(texto) <= limit:
        return texto
    return texto[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"


def _titulo_wix(title: str, limit: int = 200) -> str:
    """Wix exige título de máx. 200 caracteres. Recorta prolijo (en una palabra,
    con '…') si se pasa; si no, lo deja igual. Evita el error 400 de draftPost.title."""
    t = re.sub(r"\s+", " ", (title or "").strip())
    if len(t) <= limit:
        return t
    corte = t[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:—-")
    return (corte + "…") if corte else t[:limit]


def _chivilcoy_web(title: str, body: str, page: int = 0, seccion: str = "") -> tuple:
    """Las notas locales dicen «Chivilcoy» en el título y en la primera línea (utils/chivilcoy_web.py,
    informe de Google Noticias del 30/10/2026). Solo en la web; nunca impide que la nota salga."""
    try:
        from utils import chivilcoy_web
        return chivilcoy_web.ajustar(title, body, page=page, seccion=seccion)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[chivilcoy web] no se pudo ajustar ({e})")
        return title, body


def _marca() -> str:
    return get("SEO_PUBLISHER_NAME") or "Diario La Campaña"


def _sitio_url() -> str:
    """URL canónica del sitio (con https). Configurable; usa el dominio con ñ."""
    raw = sitio_web()
    raw = re.sub(r"^https?://", "", raw).strip("/")
    return f"https://{raw}"


def _json_ld_newsarticle(title: str, descripcion: str, image_url: str) -> str:
    """Datos estructurados NewsArticle (Schema.org) para Google Noticias/Discover.

    Le dice a Google que esto es una NOTICIA: titular, imagen, fecha, autor y
    editor. Es lo que habilita los carruseles de noticias y la pestaña Noticias.
    """
    ahora = datetime.now(TZ_AR).isoformat(timespec="seconds")
    headline = (title or "").strip()
    if len(headline) > 110:  # Google recomienda titulares de hasta 110 caracteres
        headline = headline[:110].rsplit(" ", 1)[0]

    data = {
        "@context": "https://schema.org",
        "@type": "NewsArticle",
        "headline": headline,
        "description": descripcion,
        "datePublished": ahora,
        "dateModified": ahora,
        "inLanguage": "es-AR",
        "author": {"@type": "Organization", "name": _marca(), "url": _sitio_url()},
        "publisher": {
            "@type": "Organization",
            "name": _marca(),
            "url": _sitio_url(),
        },
    }
    if image_url:
        data["image"] = [image_url]
    logo = get("SEO_PUBLISHER_LOGO_URL")
    if logo:
        data["publisher"]["logo"] = {"@type": "ImageObject", "url": logo}
    return json.dumps(data, ensure_ascii=False)


def _seo_tags(title: str, descripcion: str, image_url: str) -> list[dict]:
    ahora = datetime.now(TZ_AR).isoformat(timespec="seconds")
    tags = [
        {"type": "title", "children": title, "custom": False, "disabled": False},
        {"type": "meta", "props": {"name": "description", "content": descripcion},
         "custom": False, "disabled": False},
        {"type": "meta", "props": {"property": "og:title", "content": title}},
        {"type": "meta", "props": {"property": "og:description", "content": descripcion}},
        {"type": "meta", "props": {"property": "og:type", "content": "article"}},
        {"type": "meta", "props": {"property": "og:site_name", "content": _marca()}},
        {"type": "meta", "props": {"property": "og:locale", "content": "es_AR"}},
        # Señales de artículo de noticias (fecha y autor) para buscadores.
        {"type": "meta", "props": {"property": "article:published_time", "content": ahora}},
        {"type": "meta", "props": {"property": "article:modified_time", "content": ahora}},
        {"type": "meta", "props": {"property": "article:author", "content": _marca()}},
        {"type": "meta", "props": {"name": "twitter:card", "content": "summary_large_image"}},
        {"type": "meta", "props": {"name": "twitter:title", "content": title}},
        {"type": "meta", "props": {"name": "twitter:description", "content": descripcion}},
    ]
    if image_url:
        tags.append({"type": "meta", "props": {"property": "og:image", "content": image_url}})
        tags.append({"type": "meta", "props": {"property": "og:image:alt", "content": title}})
        tags.append({"type": "meta", "props": {"name": "twitter:image", "content": image_url}})
    # Datos estructurados NewsArticle (JSON-LD) — lo más importante para Google Noticias.
    tags.append({
        "type": "script",
        "props": {"type": "application/ld+json"},
        "children": _json_ld_newsarticle(title, descripcion, image_url),
        "custom": True,
        "disabled": False,
    })
    return tags

POSTS_QUERY_URL = "https://www.wixapis.com/blog/v3/posts/query"
MEDIA_IMPORT_URL = "https://www.wixapis.com/site-media/v1/files/import"
DRAFT_POSTS_URL = "https://www.wixapis.com/blog/v3/draft-posts"


def _headers() -> dict:
    api_key = get("WIX_API_KEY")
    site_id = get("WIX_SITE_ID")
    if not api_key or not site_id:
        raise ValueError("WIX_API_KEY o WIX_SITE_ID no configurados en .env")
    return {"Authorization": api_key, "wix-site-id": site_id, "Content-Type": "application/json"}


def _get_member_id(headers: dict) -> str:
    """Toma el autor de un post existente (o el de .env si está definido)."""
    configured = get("WIX_MEMBER_ID")
    if configured:
        return configured
    r = _post(POSTS_QUERY_URL, headers=headers, json={"query": {"paging": {"limit": 1}}}, timeout=30)
    _raise_for_status(r, "buscar autor")
    posts = r.json().get("posts", [])
    if not posts or not posts[0].get("memberId"):
        raise RuntimeError("No se pudo determinar el autor (memberId) del blog. Definí WIX_MEMBER_ID en .env")
    return posts[0]["memberId"]


DEPORTES_PAGES = {8, 9}
LOCALES_PAGES  = {2, 3, 5, 7}


def _category_ids(page: int = 0, title: str = "", body: str = "",
                  seccion: str = "") -> list[str]:
    """IDs de categoría de Wix para la nota: «Inicio» + la sección que le corresponde.

    Antes la sección salía SOLO del número de página del diario de papel. Cuando la
    edición pasó a notas sueltas numeradas, el escáner dejó de saber la página y mandó
    `page=0` para todas: desde el 17/6/2026 TODAS las notas se publicaron únicamente en
    «Inicio» y las secciones de la web se congelaron. Ahora la sección se deduce del
    CONTENIDO (ver utils/secciones.py); `page` sigue sirviendo de atajo (8 y 9 eran
    Deportes) y `seccion` permite forzarla a mano.
    """
    from utils import secciones

    inicio = [secciones.id_inicio()]
    slug = (seccion or "").strip().lower()
    if slug == "inicio":
        return inicio          # a propósito SIN sección (ej. sepelios: nunca fueron Locales)
    if slug not in secciones.SLUGS:
        try:
            slug = secciones.clasificar(title, body, pagina=page)
        except Exception as e:  # clasificar no puede impedir que la nota salga
            logger.warning(f"No se pudo decidir la sección ({e}); va solo a Inicio.")
            return inicio
    cats = secciones.ids_de_categoria(slug)
    logger.info(f"Sección de la nota: {secciones.ETIQUETA.get(slug, slug)}")
    return cats


MEDIA_UPLOAD_URL = "https://www.wixapis.com/site-media/v1/files/generate-upload-url"


def _subir_imagen_directo(headers: dict, image_path: Path, nombre: str, mime: str) -> tuple[str, str]:
    """Sube la imagen DIRECTO al Media Manager de Wix (pide una URL de subida y le manda los bytes),
    sin pasar por un hosting intermedio. Devuelve (file_id, url de la imagen en Wix).

    2026-11-02: el Editor de notas de la notebook no podía crear notas («ImgBB rechaza la clave»):
    ImgBB dio de baja la clave el 18/10 y el respaldo en GitHub necesita un GITHUB_TOKEN que en la
    PC no está. Así ninguna nota depende de ImgBB ni de GitHub para su foto."""
    ext = Path(image_path).suffix.lower() or ".jpg"
    r = _post(MEDIA_UPLOAD_URL, headers=headers,
              json={"mimeType": mime, "fileName": f"{nombre}{ext}"}, timeout=30)
    _raise_for_status(r, "pedir la URL de subida de la imagen")
    subida = r.json()["uploadUrl"]
    put = requests.put(subida, params={"filename": f"{nombre}{ext}"}, headers={"Content-Type": mime},
                       data=Path(image_path).read_bytes(), timeout=120)
    _raise_for_status(put, "subir la imagen a Wix")
    f = put.json().get("file") or {}
    if not f.get("id"):
        raise RuntimeError(f"Wix no devolvió el archivo subido: {put.text[:200]}")
    return f["id"], f.get("url") or ""


def _importar_imagen(headers: dict, image_path: Path, title: str) -> tuple[str, str]:
    """Sube la imagen al Media Manager de Wix con nombre descriptivo. Devuelve (file_id, image_url).
    Primero DIRECTO a Wix (`_subir_imagen_directo`); si eso falla, como antes: ImgBB (o GitHub si
    ImgBB no sirve) y Wix la importa desde esa URL."""
    mime = "image/png" if Path(image_path).suffix.lower() == ".png" else "image/jpeg"
    nombre_archivo = _slugify(title)[:80] or "nota"
    try:
        return _subir_imagen_directo(headers, Path(image_path), nombre_archivo, mime)
    except Exception as e:  # noqa: BLE001 — queda el camino de siempre
        logger.warning(f"[wix] la subida directa de la imagen falló ({e}); pruebo importándola desde una URL…")
    image_url = url_imagen_verificada(image_path)
    imp = _post(MEDIA_IMPORT_URL, headers=headers,
                        json={"mediaType": "IMAGE", "url": image_url, "mimeType": mime,
                              "displayName": nombre_archivo}, timeout=30)
    _raise_for_status(imp, "importar imagen")
    return imp.json()["file"]["id"], image_url


def _importar_video(headers: dict, video_url: str, display_name: str) -> str:
    """Importa un .mp4 (desde una URL pública, ej. el GitHub Release del reel) al
    Media Manager de Wix como VIDEO. Devuelve el file_id para usarlo en un nodo VIDEO.

    El procesamiento del video es asíncrono: el file_id sirve igual, y el video queda
    listo a los pocos segundos (antes de que el editor termine de revisar el borrador).
    """
    imp = _post(MEDIA_IMPORT_URL, headers=headers,
                        json={"mediaType": "VIDEO", "url": video_url,
                              "mimeType": "video/mp4",
                              "displayName": (_slugify(display_name)[:80] or "video")},
                        timeout=60)
    _raise_for_status(imp, "importar video")
    return imp.json()["file"]["id"]


def crear_borrador(title: str, body: str, image_path: Path, page: int = 0,
                   description: str = "", video_url: str = "", seccion: str = "") -> dict:
    """Crea un BORRADOR (draft) en el blog de Wix SIN publicarlo. La foto va como
    portada + dentro del cuerpo; si se pasa `video_url`, se importa a Wix y se embebe
    un nodo VIDEO arriba del texto. Devuelve {draft_id, file_id, image_url}."""
    headers = _headers()
    member_id = _get_member_id(headers)
    title, body = _chivilcoy_web(title, body, page, seccion)
    title = _titulo_wix(title)  # Wix limita el título a 200 caracteres

    # La FOTO no puede hacer perder la nota (2026-08-31). Antes esto era una llamada dura:
    # un 500 momentáneo de Wix tiraba abajo la desgrabación, el reel y la subida a YouTube
    # que ya estaban hechos. Ahora, si tras los reintentos igual falla, la nota se crea SIN
    # foto y se avisa: la foto se agrega a mano en el borrador en diez segundos; rehacer el
    # video no. Mismo criterio que el video embebido, acá abajo.
    try:
        file_id, image_url = _importar_imagen(headers, image_path, title)
    except Exception as e:  # noqa: BLE001
        file_id, image_url = "", ""
        logger.error(f"No pude importar la foto de portada a Wix: {e}. La nota SALE IGUAL, "
                     f"sin foto — agregala a mano en el borrador.")

    paragraphs = [p for p in body.split("\n") if p.strip()]
    nodes = []
    if file_id:
        nodes.append({
            "type": "IMAGE",
            "id": "img0",
            "nodes": [],
            "imageData": {
                "containerData": {"width": {"size": "CONTENT"}, "alignment": "CENTER",
                                  "textWrap": True},
                "image": {"src": {"id": file_id}},
            },
        })
    # Video nativo embebido (arriba del texto, debajo de la foto). Best-effort: si el
    # import falla, se sigue sin video (la nota igual sale con foto).
    if video_url:
        try:
            video_id = _importar_video(headers, video_url, title)
            nodes.append({
                "type": "VIDEO",
                "id": "video0",
                "nodes": [],
                "videoData": {
                    "containerData": {"width": {"size": "CONTENT"}, "alignment": "CENTER"},
                    "video": {"src": {"id": video_id}},
                },
            })
            logger.info(f"Video importado a Wix (file_id={video_id}) y embebido en la nota.")
        except Exception as e:
            logger.error(f"No se pudo embeber el video nativo en Wix: {e}. La nota sale sin video.")

    for i, para in enumerate(paragraphs):
        nodes.append({
            "type": "PARAGRAPH",
            "id": f"p{i}",
            "nodes": [{"type": "TEXT", "id": "", "textData": {"text": para, "decorations": []}}],
        })

    category_ids = _category_ids(page, title, body, seccion)
    descripcion = _meta_descripcion(description, body)
    slug = _slugify(title)
    seo_data = {
        "tags": _seo_tags(title, descripcion, image_url),
        "settings": {"preventAutoRedirect": False},
    }

    draft_payload = {
        "draftPost": {
            "title": title,
            "memberId": member_id,
            "categoryIds": category_ids,
            "featured": True,
            "richContent": {"nodes": nodes},
            "seoSlug": slug,
            "seoData": seo_data,
        }
    }
    if file_id:   # sin foto no se manda `media`: Wix rechaza un id vacío
        draft_payload["draftPost"]["media"] = {
            "wixMedia": {"image": {"id": file_id}}, "displayed": True, "custom": True}
    draft = _post(DRAFT_POSTS_URL, headers=headers, json=draft_payload, timeout=30)
    _raise_for_status(draft, "crear borrador")
    draft_id = draft.json()["draftPost"]["id"]
    logger.info(f"Borrador de Wix creado (sin publicar): draft_id={draft_id}")
    return {"draft_id": draft_id, "file_id": file_id, "image_url": image_url}


def _youtube_id(url_or_id: str) -> str:
    """Saca el ID de 11 chars de cualquier forma de URL de YouTube (watch, youtu.be,
    shorts, embed) o lo devuelve tal cual si ya es el ID."""
    s = (url_or_id or "").strip()
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([0-9A-Za-z_-]{11})", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", s):
        return s
    return s


def _youtube_oembed(watch_url: str) -> dict:
    """oEmbed de YouTube (best-effort) para sacar miniatura y dimensiones del player."""
    try:
        r = requests.get("https://www.youtube.com/oembed",
                         params={"url": watch_url, "format": "json"}, timeout=20)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        logger.debug(f"oEmbed de YouTube falló: {e}")
    return {}


def _nodo_video_youtube(url_or_id: str) -> dict:
    """Nodo VIDEO de Ricos para un video EXTERNO de YouTube (reproductor embebido,
    responsive en móvil y escritorio). Usa la URL pública del video como `src.url`."""
    vid = _youtube_id(url_or_id)
    watch = f"https://www.youtube.com/watch?v={vid}"
    oe = _youtube_oembed(watch)
    video_data = {
        "containerData": {"width": {"size": "CONTENT"}, "alignment": "CENTER"},
        "video": {"src": {"url": watch}},
    }
    thumb = oe.get("thumbnail_url") or f"https://img.youtube.com/vi/{vid}/hqdefault.jpg"
    if thumb:
        video_data["thumbnail"] = {"src": {"url": thumb}}
        w, h = oe.get("thumbnail_width"), oe.get("thumbnail_height")
        if w and h:
            video_data["thumbnail"]["width"] = int(w)
            video_data["thumbnail"]["height"] = int(h)
    if oe.get("title"):
        video_data["title"] = oe["title"][:100]
    return {"type": "VIDEO", "id": f"yt-{vid}", "nodes": [], "videoData": video_data}


def _get_draft(headers: dict, draft_id: str) -> dict:
    # `fieldsets=RICH_CONTENT` es obligatorio: sin él, Wix NO devuelve el richContent.
    r = _get(f"{DRAFT_POSTS_URL}/{draft_id}", headers=headers,
                     params={"fieldsets": "RICH_CONTENT"}, timeout=30)
    _raise_for_status(r, "leer borrador")
    return r.json()["draftPost"]


def leer_borrador_texto(draft_id: str) -> dict:
    """Lee el borrador ACTUAL y devuelve {title, texto}. `texto` = los párrafos del cuerpo
    unidos con doble salto (ignora imagen/video/galería). Sirve para releer una nota que se
    CORRIGIÓ después de crearla (botón «Corregir texto» / edición a mano en Wix), así las redes
    (FB/IG/YouTube) salen con el texto ya corregido y no con el viejo del ledger."""
    headers = _headers()
    draft = _get_draft(headers, draft_id)
    parrafos = []
    for n in (draft.get("richContent") or {}).get("nodes") or []:
        if n.get("type") != "PARAGRAPH":
            continue
        t = "".join((sub.get("textData") or {}).get("text", "")
                    for sub in (n.get("nodes") or []) if sub.get("type") == "TEXT")
        if t.strip():
            parrafos.append(t.strip())
    titulo, texto = (draft.get("title") or "").strip(), "\n\n".join(parrafos)
    # Las marcas de «Chivilcoy» son de la web: las redes siguen con el texto de siempre.
    try:
        from utils import chivilcoy_web
        titulo, texto = chivilcoy_web.deshacer(titulo, texto)
    except Exception:  # noqa: BLE001
        pass
    return {"title": titulo, "texto": texto}


def insertar_video_youtube(draft_id: str, youtube_url: str) -> bool:
    """Inserta el reproductor de YouTube DENTRO del borrador, DEBAJO de la imagen
    principal y ENCIMA del cuerpo. Si ya había un video (el nativo del paso 1), lo
    REEMPLAZA por el de YouTube (un solo reproductor). Re-envía `media` para NO perder
    la portada (gotcha de Wix al editar por API). El PATCH es atómico: si falla, el
    borrador queda intacto (con su video nativo) y la nota igual se puede publicar.
    """
    headers = _headers()
    draft = _get_draft(headers, draft_id)
    rich = draft.get("richContent") or {}
    nodes = list(rich.get("nodes") or [])
    if not nodes:
        # Sin contenido recuperado: NO tocamos el borrador (no queremos pisar el cuerpo).
        logger.warning(f"El borrador {draft_id} no devolvió richContent; no embebo el YouTube.")
        return False

    yt_node = _nodo_video_youtube(youtube_url)  # se arma primero (si falla, no toco nada)
    # Saca cualquier VIDEO previo (el nativo) para no duplicar reproductores.
    nodes = [n for n in nodes if n.get("type") != "VIDEO"]
    # Ubica después de la 1ª imagen (debajo de la foto principal); si no hay, al principio.
    idx = next((i for i, n in enumerate(nodes) if n.get("type") == "IMAGE"), -1)
    nodes.insert(idx + 1, yt_node)
    rich["nodes"] = nodes

    payload = {
        "draftPost": {"id": draft_id, "richContent": rich, "media": draft.get("media")},
        "fieldMask": ["richContent", "media"],  # media reenviado o se borra la portada
    }
    r = _patch(f"{DRAFT_POSTS_URL}/{draft_id}", headers=headers, json=payload, timeout=30)
    _raise_for_status(r, "embeber YouTube")
    logger.info(f"Reproductor de YouTube embebido en el borrador {draft_id}.")
    return True


def publicar_borrador(draft_id: str) -> dict:
    """Publica un borrador ya creado. Devuelve {success, id, url}."""
    headers = _headers()
    pub = _post(f"{DRAFT_POSTS_URL}/{draft_id}/publish", headers=headers, json={}, timeout=30)
    _raise_for_status(pub, "publicar")

    post_url = ""
    try:
        r_url = _post(
            POSTS_QUERY_URL, headers=headers,
            json={"query": {"filter": {"id": {"$eq": draft_id}}, "paging": {"limit": 1}}, "fieldsets": ["URL"]},
            timeout=30,
        )
        posts = r_url.json().get("posts", [])
        if posts:
            url_obj = posts[0].get("url", {})
            post_url = url_obj.get("base", "") + url_obj.get("path", "")
    except Exception as e:
        logger.warning(f"No se pudo obtener la URL del post: {e}")

    logger.debug(f"Wix post publicado, draft_id={draft_id}, url={post_url}")
    return {"success": True, "id": draft_id, "url": post_url}


def publish(title: str, body: str, image_path: Path, page: int = 0,
            description: str = "", seccion: str = "") -> dict:
    """Crea el borrador y lo publica de una (flujo normal del diario)."""
    info = crear_borrador(title, body, image_path, page=page, description=description,
                          seccion=seccion)
    return publicar_borrador(info["draft_id"])


def _sin_chivilcoy(titulo: str) -> str:
    """El título de la web SIN el «Chivilcoy: » que `_chivilcoy_web` le agrega a las notas locales.

    2026-11-02: la carga de la mañana lo pone en la web (79f15b5, 30/10), pero el posteo de Facebook
    busca la nota con el título del .docx («Básquet — Pura contundencia…» contra «Básquet — Chivilcoy:
    Pura contundencia…»): 7 notas quedaron «sin link» y no salieron en Facebook."""
    try:
        from utils import chivilcoy_web
        return chivilcoy_web.deshacer(titulo, "")[0]
    except Exception:  # noqa: BLE001
        return titulo


def url_de_nota(titulo: str, buscar: int = 100) -> str:
    """Devuelve la URL pública (dominio real) de una nota YA publicada, buscándola por
    TÍTULO entre las últimas `buscar` publicaciones (match por slug, robusto a acentos/
    puntuación). '' si no la encuentra. Sirve para compartir el link (ej. a Facebook).
    Busca entre 100 (tope de Wix) para que aguante días con muchas notas (15-20+) sin
    que ninguna quede sin link."""
    objetivo = _slugify(titulo)
    if not objetivo:
        return ""
    headers = _headers()
    try:
        r = _post(
            POSTS_QUERY_URL, headers=headers,
            json={"query": {"paging": {"limit": min(100, buscar)},
                            "sort": [{"fieldName": "firstPublishedDate", "order": "DESC"}]},
                  "fieldsets": ["URL"]},
            timeout=30,
        )
        _raise_for_status(r, "buscar URL de nota")
        for p in r.json().get("posts", []):
            t = p.get("title", "")
            if _slugify(t) == objetivo or _slugify(_sin_chivilcoy(t)) == objetivo:
                u = p.get("url", {})
                return u.get("base", "") + u.get("path", "")
    except Exception as e:
        logger.warning(f"No se pudo buscar la URL de «{titulo[:40]}»: {e}")
    return ""


def _es_intertitulo(nodo: dict) -> bool:
    """Un párrafo corto sin punto final («Lo que viene», «Datos clave»): hace de intertítulo."""
    t = "".join((s.get("textData") or {}).get("text", "") for s in nodo.get("nodes") or []).strip()
    return 0 < len(t) <= 70 and t[-1] not in ".!?…»\"”:;,"


def _intercalar(cabeza: list, medios: list, parrafos: list) -> list:
    """Las fotos y los videos REPARTIDOS a lo largo de la nota, no todos juntos arriba (pedido del editor,
    03/11/2026). `cabeza` (la portada) va primero; cada uno de `medios` va en su lugar parejo entre los
    párrafos, nunca antes del primero ni justo debajo de un intertítulo (en ese caso, antes de él)."""
    if not medios or len(parrafos) < 2:
        return list(cabeza) + list(medios) + list(parrafos)
    n = len(parrafos)
    despues_de = {}                                   # índice del párrafo → medios que van después
    for k, m in enumerate(medios):
        i = max(1, min(n - 1, round((k + 1) * n / (len(medios) + 1))))
        while i > 1 and _es_intertitulo(parrafos[i - 1]):
            i -= 1
        despues_de.setdefault(i, []).append(m)
    salida = list(cabeza)
    for i, p in enumerate(parrafos, 1):
        salida.append(p)
        salida += despues_de.get(i, [])
    return salida


def crear_borrador_galeria(title: str, body: str, image_paths, video_urls=None,
                           page: int = 0, description: str = "", seccion: str = "") -> dict:
    """Crea un borrador con VARIAS fotos (galería) + VARIOS videos nativos COMPLETOS +
    el texto. La 1ª foto va de portada. Pensado para «notas para web». Devuelve
    {draft_id, file_id, image_url}."""
    headers = _headers()
    member_id = _get_member_id(headers)
    title, body = _chivilcoy_web(title, body, page, seccion)
    title = _titulo_wix(title)
    image_paths = [Path(p) for p in (image_paths or []) if p]
    if not image_paths:
        raise ValueError("crear_borrador_galeria necesita al menos una foto")

    file_ids, cover_url = [], ""
    for i, img in enumerate(image_paths):
        fid, url = _importar_imagen(headers, img, title)
        file_ids.append(fid)
        if i == 0:
            cover_url = url

    nodes = []
    # Galería: una imagen por nodo (la 1ª también es portada).
    imagenes = [{
        "type": "IMAGE", "id": f"img{i}", "nodes": [],
        "imageData": {
            "containerData": {"width": {"size": "CONTENT"}, "alignment": "CENTER", "textWrap": True},
            "image": {"src": {"id": fid}},
        },
    } for i, fid in enumerate(file_ids)]
    # Videos nativos completos (cada uno desde una URL pública ya hosteada).
    videos = []
    for j, vurl in enumerate(video_urls or []):
        try:
            video_id = _importar_video(headers, vurl, title)
            videos.append({
                "type": "VIDEO", "id": f"video{j}", "nodes": [],
                "videoData": {
                    "containerData": {"width": {"size": "CONTENT"}, "alignment": "CENTER"},
                    "video": {"src": {"id": video_id}},
                },
            })
        except Exception as e:
            logger.error(f"No se pudo embeber el video {j} en Wix: {e} (la nota sigue sin ese video).")

    parrafos = [{
        "type": "PARAGRAPH", "id": f"p{i}",
        "nodes": [{"type": "TEXT", "id": "", "textData": {"text": para, "decorations": []}}],
    } for i, para in enumerate(p for p in body.split("\n") if p.strip())]
    # La portada arriba; los videos y las demás fotos, repartidos a lo largo del texto.
    nodes = _intercalar(imagenes[:1], videos + imagenes[1:], parrafos)

    descripcion = _meta_descripcion(description, body)
    draft_payload = {
        "draftPost": {
            "title": title, "memberId": member_id,
            "categoryIds": _category_ids(page, title, body, seccion),
            "featured": True, "richContent": {"nodes": nodes},
            "media": {"wixMedia": {"image": {"id": file_ids[0]}}, "displayed": True, "custom": True},
            "seoSlug": _slugify(title),
            "seoData": {"tags": _seo_tags(title, descripcion, cover_url),
                        "settings": {"preventAutoRedirect": False}},
        }
    }
    draft = _post(DRAFT_POSTS_URL, headers=headers, json=draft_payload, timeout=30)
    _raise_for_status(draft, "crear borrador galería")
    draft_id = draft.json()["draftPost"]["id"]
    logger.info(f"Borrador de galería creado: draft_id={draft_id} "
                f"({len(file_ids)} foto/s, {len(video_urls or [])} video/s)")
    return {"draft_id": draft_id, "file_id": file_ids[0], "image_url": cover_url}


def borrar_post(post_id: str) -> dict:
    """Borra del blog (manda a la papelera y despublica) un post por su id (= draft_id).
    Se usa para el botón «Borrar de la web» de las notas para web."""
    headers = _headers()
    slug = _slug_de_post(post_id)  # antes de borrar: después ya no se puede consultar
    # (11/12/2026) Una nota PUBLICADA se borra por posts/: por draft-posts/ Wix contesta 404 «Post not found»
    # aunque la nota esté en la web (así falló el «Borrar TODO» del panel). draft-posts/ queda para un
    # borrador que nunca se publicó.
    r = _delete(f"https://www.wixapis.com/blog/v3/posts/{post_id}", headers=headers, timeout=30)
    if r.status_code == 404:
        r = _delete(f"{DRAFT_POSTS_URL}/{post_id}", headers=headers, timeout=30)
    _raise_for_status(r, "borrar post")
    logger.info(f"Post borrado de Wix: {post_id}")
    web_revalidar(slug)  # que la web deje de mostrarla ya, no en 6 horas
    return {"success": True, "id": post_id}


def _reel_headline(title: str) -> str:
    """Saca el titular limpio del 'title' de Wix (que viene 'VOLANTA — titular').
    Quita la volanta (parte antes del em-dash) y devuelve el titular COMPLETO, sin
    recortar: el reel necesita el título entero (la placa lo autoajusta para que
    entre sin puntos suspensivos)."""
    t = re.sub(r"\s+", " ", (title or "").strip())
    for sep in (" — ", " – "):  # em-dash y en-dash con espacios
        if sep in t:
            izq, der = (s.strip() for s in t.split(sep, 1))
            # La parte izquierda suele ser la volanta/titular; pero si es muy corta
            # (ej. "TENIS"), el titular real está a la derecha.
            t = der if len(izq) < 20 and der else izq
            break
    return t


def top_posts_today(limit: int = 5) -> list[dict]:
    """Las notas MÁS LEÍDAS publicadas HOY (para el reel del cierre del día).

    Filtra por firstPublishedDate >= hoy 00:00 (hora AR), ordena por
    metrics.views DESC y toma las primeras `limit`. Devuelve por cada una:
    {headline, excerpt, image_url, views, url}. Si hoy no hay notas, lista vacía.
    """
    hoy0 = datetime.now(TZ_AR).replace(hour=0, minute=0, second=0, microsecond=0)
    body = {
        "query": {
            "filter": {"firstPublishedDate": {"$gte": hoy0.isoformat()}},
            "sort": [{"fieldName": "metrics.views", "order": "DESC"}],
            "paging": {"limit": max(1, limit)},
        },
        "fieldsets": ["METRICS", "URL"],
    }
    r = _post(POSTS_QUERY_URL, headers=_headers(), json=body, timeout=30)
    _raise_for_status(r, "consultar más leídas")
    out = []
    for p in r.json().get("posts", []):
        media = p.get("media") or {}
        img = (((media.get("wixMedia") or {}).get("image") or {}).get("url")) or media.get("url") or ""
        url = p.get("url", {})
        out.append({
            "title": p.get("title", ""),  # título completo (para emparejar con la nota local)
            "headline": _reel_headline(p.get("title", "")),
            "excerpt": re.sub(r"\s+", " ", (p.get("excerpt") or "").strip()),
            "image_url": img,
            "views": (p.get("metrics") or {}).get("views") or 0,
            "url": url.get("base", "") + url.get("path", ""),
        })
    logger.info(f"Top {len(out)} notas más leídas de hoy obtenidas de Wix")
    return out


def views_de_post(post_id: str) -> int:
    """Cantidad de vistas (metrics.views) de una nota publicada, por su id (= draft_id).
    Best-effort: 0 si no se pudo consultar. Se usa en el ranking de corresponsales."""
    if not post_id:
        return 0
    try:
        r = _post(
            POSTS_QUERY_URL, headers=_headers(),
            json={"query": {"filter": {"id": {"$eq": post_id}}, "paging": {"limit": 1}},
                  "fieldsets": ["METRICS"]}, timeout=30,
        )
        posts = r.json().get("posts", [])
        if posts:
            return int((posts[0].get("metrics") or {}).get("views") or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[wix views] {post_id}: {e}")
    return 0


def _raise_for_status(resp: requests.Response, step: str) -> None:
    if resp.status_code == 401:
        raise PermissionError(f"Wix ({step}): API key inválida (401) — revisá .env")
    if resp.status_code == 403:
        raise PermissionError(f"Wix ({step}): permisos insuficientes (403)")
    if resp.status_code == 429:
        raise RuntimeError(f"Wix ({step}): límite de tasa (429) — se reintentará la próxima vez")
    if resp.status_code >= 400:
        raise RuntimeError(f"Wix ({step}): {resp.status_code} {resp.text[:200]}")


# ── Edición manual de notas (para el «Editor de notas» de escritorio) ──────────
def slug_de_link(link: str) -> str:
    """Saca el slug de una nota a partir de su LINK (URL de la web) o lo devuelve tal
    cual si ya es un slug. Tolera `/single-post/<slug>`, `/post/<slug>`, query y hash."""
    s = (link or "").strip()
    s = s.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    m = re.search(r"/(?:single-post|post)/([^/]+)$", s)
    if m:
        return m.group(1)
    return s.rsplit("/", 1)[-1]


def _texto_de_parrafo(nodo: dict) -> str:
    return "".join(x.get("textData", {}).get("text", "") for x in nodo.get("nodes", []))


def cargar_nota(link_or_slug: str) -> dict:
    """Busca una nota publicada por su LINK/slug y devuelve lo editable:
    {id, title, paragraphs, cover_url, url, slug}. `paragraphs` son los párrafos del
    cuerpo (texto plano); `title` es el título completo de Wix («VOLANTA — titular»)."""
    headers = _headers()
    slug = slug_de_link(link_or_slug)
    r = _post(POSTS_QUERY_URL, headers=headers, json={
        "query": {"filter": {"slug": {"$eq": slug}}, "paging": {"limit": 1}},
        "fieldsets": ["URL"],
    }, timeout=30)
    _raise_for_status(r, "buscar nota")
    posts = r.json().get("posts", [])
    if not posts:
        raise LookupError(f"No encontré ninguna nota con ese link (slug «{slug}»). "
                          "Revisá que el link sea de una nota publicada.")
    post_id = posts[0]["id"]
    draft = _get_draft(headers, post_id)
    nodes = (draft.get("richContent") or {}).get("nodes") or []
    paragraphs = [_texto_de_parrafo(n) for n in nodes if n.get("type") == "PARAGRAPH"]
    media = draft.get("media") or {}
    cover = (((media.get("wixMedia") or {}).get("image") or {}).get("url")) or media.get("url") or ""
    url = posts[0].get("url", {})
    return {
        "id": post_id,
        "title": draft.get("title", ""),
        "paragraphs": paragraphs,
        "cover_url": cover,
        "url": url.get("base", "") + url.get("path", ""),
        "slug": slug,
    }


def editar_nota(post_id: str, title: str, paragraphs: list, nueva_portada_path=None) -> dict:
    """Reemplaza el TÍTULO y el CUERPO (lista de párrafos) de una nota ya publicada y la
    vuelve a publicar. Conserva las imágenes/videos del cuerpo (gotcha de Wix: se reenvía
    `media` para no perder la portada). Si se pasa `nueva_portada_path`, sube esa imagen y
    reemplaza la portada (y la 1ª imagen del cuerpo). Devuelve {success, id, url}."""
    headers = _headers()
    title = _titulo_wix(title)
    draft = _get_draft(headers, post_id)
    old_nodes = (draft.get("richContent") or {}).get("nodes") or []
    # Conservamos los nodos que NO son párrafos (IMAGE/VIDEO) en su orden original.
    keep = [n for n in old_nodes if n.get("type") != "PARAGRAPH"]
    media = draft.get("media")

    if nueva_portada_path:
        file_id, _ = _importar_imagen(headers, Path(nueva_portada_path), title)
        reemplazado = False
        for n in keep:
            if n.get("type") == "IMAGE":
                n.setdefault("imageData", {}).setdefault("image", {})["src"] = {"id": file_id}
                reemplazado = True
                break
        if not reemplazado:  # la nota no tenía imagen en el cuerpo: la agregamos arriba
            keep.insert(0, {
                "type": "IMAGE", "id": "imgcover", "nodes": [],
                "imageData": {
                    "containerData": {"width": {"size": "CONTENT"}, "alignment": "CENTER", "textWrap": True},
                    "image": {"src": {"id": file_id}},
                },
            })
        media = {"wixMedia": {"image": {"id": file_id}}, "displayed": True, "custom": True}

    nodes = list(keep)
    for i, para in enumerate(p for p in paragraphs if str(p).strip()):
        nodes.append({
            "type": "PARAGRAPH", "id": f"ep{i}",
            "nodes": [{"type": "TEXT", "id": "", "textData": {"text": para, "decorations": []}}],
        })

    payload = {
        "draftPost": {"id": post_id, "title": title,
                      "richContent": {"nodes": nodes}, "media": media},
        "fieldMask": ["title", "richContent", "media"],  # media reenviado o se borra la portada
    }
    r = _patch(f"{DRAFT_POSTS_URL}/{post_id}", headers=headers, json=payload, timeout=60)
    _raise_for_status(r, "editar nota")
    logger.info(f"Nota {post_id} editada; re-publicando…")
    res = publicar_borrador(post_id)
    web_revalidar(_slug_de_post(post_id))
    return res


def _slug_de_post(post_id: str) -> str:
    """Slug de un post publicado (para armar su URL en la web). '' si no se pudo."""
    try:
        r = _get(f"https://www.wixapis.com/blog/v3/posts/{post_id}", headers=_headers(), timeout=30)
        return (r.json().get("post") or {}).get("slug", "") if r.ok else ""
    except Exception:  # noqa: BLE001
        return ""


def web_revalidar(slug: str) -> bool:
    """Le pide a la web (Vercel) que regenere YA la página de esa nota.

    Desde el 2026-10-11 las notas de la web se regeneran solas cada 6 horas (antes cada 5
    minutos, y eso era la mitad de la factura de Vercel). Para que una corrección o un borrado
    se vean al instante, se pide la página con el header `x-prerender-revalidate` y el token
    del ISR (diario_web/astro.config.mjs → `bypassToken`; acá va en WEB_ISR_TOKEN).
    Best-effort: si falla, la nota se actualiza sola en el próximo ciclo de 6 h."""
    tok = (get("WEB_ISR_TOKEN") or "").strip()
    if not slug or not tok:
        if not tok:
            logger.warning("Falta WEB_ISR_TOKEN: la web mostrará el cambio en hasta 6 horas.")
        return False
    from urllib.parse import quote
    base = (get("WEB_BASE_URL") or "https://www.xn--diariolacampaa-2nb.com.ar").rstrip("/")
    ruta = "/single-post/" + "/".join(quote(t, safe="-_.!~*'()") for t in slug.split("/"))
    try:
        r = requests.get(base + ruta, headers={"x-prerender-revalidate": tok},
                         timeout=60, allow_redirects=False)
        ok = r.status_code < 500
        logger.info(f"Web: nota regenerada ({r.status_code}) {ruta}" if ok
                    else f"Web: no se pudo regenerar {ruta} ({r.status_code})")
        return ok
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Web: no se pudo regenerar {ruta} ({e}); se actualiza sola en hasta 6 h.")
        return False
