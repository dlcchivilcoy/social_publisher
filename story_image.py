"""Compositor de imágenes para Historias (stories) 9:16 — 1080x1920.

Las Historias por API NO muestran caption ni stickers, así que TODO el texto
(resumen, dirección web, título) se dibuja DENTRO de la imagen con Pillow.

Funciones públicas:
  - compose_note_story(photo_path, volanta, titular, resumen, site_url) -> Path
  - compose_youtube_story(thumb_path, titulo, etiqueta) -> Path
Ambas devuelven la ruta a un JPG en historias_preview/.
"""
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from utils.logger import get_logger

logger = get_logger("story_image")

# --- Lienzo ---
W, H = 1080, 1920
MARGIN = 70

# --- Paleta CLARA (identidad de la web: blanco + naranja + logo) ---
BG = (255, 255, 255)        # fondo blanco
ACCENT = (226, 98, 12)      # naranja del diario (ajustable)
# OJO: la variable se sigue llamando WHITE por compatibilidad con las funciones
# existentes, pero ahora vale NARANJA: los títulos (antes blancos sobre negro) pasan
# a ser naranjas sobre blanco. El cuerpo va en GRAY (gris oscuro, legible en blanco).
WHITE = (226, 98, 12)       # títulos → naranja
GRAY = (74, 78, 86)         # texto secundario → gris oscuro

PREVIEW_DIR = Path(__file__).parent / "historias_preview"
LOGO_PATH = Path(__file__).parent / "logo.png"
_logo_cache = None


def _paste_logo(canvas: "Image.Image", top: int, target_w: int) -> int:
    """Pega el logo del diario (masthead negro, transparente) centrado arriba.
    Devuelve la 'y' debajo del logo. Si no está el archivo, no rompe."""
    global _logo_cache
    if _logo_cache is None:
        try:
            _logo_cache = Image.open(LOGO_PATH).convert("RGBA")
        except Exception as e:
            logger.warning(f"No se pudo cargar el logo ({LOGO_PATH}): {e}")
            _logo_cache = False
    if not _logo_cache:
        return top
    w, h = _logo_cache.size
    nh = max(1, round(h * target_w / w))
    lg = _logo_cache.resize((target_w, nh), Image.LANCZOS)
    canvas.paste(lg, ((canvas.width - target_w) // 2, top), lg)
    return top + nh

# Fuentes (Windows primero, luego Linux; fallback a la default de Pillow).
# En el server Linux se usan Liberation Sans (métrica idéntica a Arial) o DejaVu.
_FONT_PATHS = {
    "bold": [
        r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\Arialbd.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
    "regular": [
        r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\Arial.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ],
}


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for p in _FONT_PATHS["bold" if bold else "regular"]:
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    """Parte el texto en líneas que entren en max_w píxeles."""
    text = (text or "").strip()
    if not text:
        return []
    lines, line = [], ""
    for word in text.split():
        probe = (line + " " + word).strip()
        if draw.textlength(probe, font=font) <= max_w:
            line = probe
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _draw_block(draw, lines, font, x, y, fill, line_gap) -> int:
    """Dibuja varias líneas y devuelve la Y debajo del bloque."""
    for ln in lines:
        draw.text((x, y), ln, font=font, fill=fill)
        bbox = font.getbbox(ln)
        y += (bbox[3] - bbox[1]) + line_gap
    return y


def _resumen_lineas(draw, text, font, max_w, max_lines) -> list[str]:
    """Resumen recortado a `max_lines` líneas que entren en `max_w`, SIN puntos
    suspensivos. Si el texto no entra, corta en el límite de la última línea
    completa (y, si puede, en el final de una oración para que quede prolijo)."""
    text = (text or "").strip()
    if not text:
        return []
    lines = _wrap(draw, text, font, max_w)
    if len(lines) <= max_lines:
        return lines
    recorte = lines[:max_lines]
    # Intentar terminar en el final de una oración dentro del bloque permitido.
    bloque = " ".join(recorte)
    corte = max(bloque.rfind(". "), bloque.rfind("! "), bloque.rfind("? "))
    if corte >= len(bloque) * 0.5:  # solo si no perdemos demasiado texto
        bloque = bloque[:corte + 1]
        recorte = _wrap(draw, bloque, font, max_w)[:max_lines]
    return recorte


def _cover(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    """Escala la imagen para CUBRIR el box y recorta el sobrante (crop centrado)."""
    img = img.convert("RGB")
    src_w, src_h = img.size
    scale = max(box_w / src_w, box_h / src_h)
    new = img.resize((max(1, round(src_w * scale)), max(1, round(src_h * scale))), Image.LANCZOS)
    nw, nh = new.size
    left = (nw - box_w) // 2
    top = (nh - box_h) // 2
    return new.crop((left, top, left + box_w, top + box_h))


def _contain(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    """Escala la imagen para ENTRAR en el box sin recortar (mantiene proporción)."""
    img = img.convert("RGB")
    out = img.copy()
    out.thumbnail((box_w, box_h), Image.LANCZOS)
    return out


def _fit_blur(img: Image.Image, box_w: int, box_h: int) -> Image.Image:
    """Muestra la foto COMPLETA (sin recortar) dentro del box y rellena el fondo
    con una versión ampliada y desenfocada de la misma foto (estilo Instagram).
    Si la foto ya tiene la proporción del box, queda igual que antes (sin franjas);
    si tiene otra proporción, se ve entera y prolija sobre el fondo borroso."""
    img = img.convert("RGB")
    # Fondo: cubrir el box (recorte) + desenfoque fuerte + oscurecer un poco
    bg = _cover(img, box_w, box_h).filter(ImageFilter.GaussianBlur(40))
    bg = ImageEnhance.Brightness(bg).enhance(0.55)
    # Primer plano: la foto entera escalada para entrar, centrada
    fg = img.copy()
    fg.thumbnail((box_w, box_h), Image.LANCZOS)
    fw, fh = fg.size
    bg.paste(fg, ((box_w - fw) // 2, (box_h - fh) // 2))
    return bg


def _new_canvas() -> Image.Image:
    return Image.new("RGB", (W, H), BG)


def _save(img: Image.Image, stem: str) -> Path:
    PREVIEW_DIR.mkdir(exist_ok=True)
    out = PREVIEW_DIR / f"{stem}.jpg"
    img.save(out, "JPEG", quality=90)
    logger.debug(f"Historia compuesta: {out.name}")
    return out


def _safe_stem(text: str, fallback: str) -> str:
    base = "".join(c if c.isalnum() else "_" for c in (text or "")).strip("_")[:40]
    return base or fallback


def compose_foto_reel(photo_path: Path) -> Path:
    """La foto encuadrada a 9:16, SIN texto ni gráfica, para armar un reel con la/s foto/s
    del editor. Las VERTICALES/CUADRADAS van FULL BLEED (llenan el cuadro, centradas en el
    sujeto con `_encuadrar`, el mismo criterio que las placas). Las HORIZONTALES van enteras
    sobre fondo desenfocado: recortarlas a 9:16 se comería al sujeto (pedido 2026-08-25).
    `REEL_FULLBLEED=0` apaga el full bleed en todos los casos."""
    from video import _fullbleed_aplica  # misma regla que los reels de video
    img = Image.open(photo_path)
    canvas = _encuadrar(img, W, H) if _fullbleed_aplica(img.width, img.height) else _fit_blur(img, W, H)
    return _save(canvas, _safe_stem(Path(photo_path).stem, "foto_reel"))


# ---------------------------------------------------------------------------
# Historia de NOTICIA: foto (cover, full-bleed arriba) + texto abajo
# ---------------------------------------------------------------------------
def compose_note_story(photo_path: Path, volanta: str, titular: str,
                       resumen: str, site_url: str) -> Path:
    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)

    # Encabezado de marca
    f_brand = _font(34, bold=True)
    draw.text((MARGIN, 60), "DIARIO LA CAMPAÑA", font=f_brand, fill=ACCENT)

    # Foto en la franja superior: se ve ENTERA (sin recortar), con fondo borroso
    # para rellenar si la foto tiene otra proporción (evita "fuera de cuadro").
    photo_top = 130
    photo_h = 1080
    try:
        photo = _fit_blur(Image.open(photo_path), W, photo_h)
        canvas.paste(photo, (0, photo_top))
    except Exception as e:
        logger.warning(f"No se pudo abrir la foto {getattr(photo_path,'name',photo_path)}: {e}")
        photo_h = 0

    # Bloque de texto
    text_x = MARGIN
    text_w = W - 2 * MARGIN
    y = photo_top + photo_h + 50

    f_volanta = _font(34, bold=True)
    f_titular = _font(58, bold=True)
    f_resumen = _font(38, bold=False)
    f_footer = _font(34, bold=True)

    if volanta:
        vlines = _wrap(draw, volanta.upper(), f_volanta, text_w)[:1]
        y = _draw_block(draw, vlines, f_volanta, text_x, y, ACCENT, 8)
        y += 6

    if titular:
        tlines = _wrap(draw, titular, f_titular, text_w)[:3]
        y = _draw_block(draw, tlines, f_titular, text_x, y, WHITE, 10)
        y += 18

    # Reservar lugar para el pie (footer) abajo
    footer_text = f"Leé la nota completa en {site_url}"
    footer_lines = _wrap(draw, footer_text, f_footer, text_w)
    footer_h = sum((f_footer.getbbox(l)[3] - f_footer.getbbox(l)[1]) + 12 for l in footer_lines)
    footer_y = H - MARGIN - footer_h

    if resumen:
        # Cuántas líneas de resumen entran antes del footer
        max_y = footer_y - 40
        rlines = _wrap(draw, resumen, f_resumen, text_w)
        fitted = []
        yy = y
        for ln in rlines:
            h = (f_resumen.getbbox(ln)[3] - f_resumen.getbbox(ln)[1]) + 12
            if yy + h > max_y:
                if fitted:
                    fitted[-1] = fitted[-1].rstrip(" .,;:") + "…"
                break
            fitted.append(ln)
            yy += h
        _draw_block(draw, fitted, f_resumen, text_x, y, GRAY, 12)

    # Línea separadora + footer
    draw.line((MARGIN, footer_y - 26, W - MARGIN, footer_y - 26), fill=(60, 64, 74), width=2)
    _draw_block(draw, footer_lines, f_footer, text_x, footer_y, WHITE, 12)

    stem = "nota_" + _safe_stem(titular or volanta, "nota")
    return _save(canvas, stem)


# ---------------------------------------------------------------------------
# Historia de YOUTUBE: miniatura (16:9) centrada + título + pie
# ---------------------------------------------------------------------------
def compose_youtube_story(thumb_path: Path, titulo: str, etiqueta: str,
                          footer: str | None = None, en_vivo: bool = False) -> Path:
    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)

    # Encabezado
    f_brand = _font(34, bold=True)
    draw.text((MARGIN, 60), "RADIO DEL CENTRO", font=f_brand, fill=ACCENT)

    # Cartel "EN VIVO" (rojo) cuando corresponde
    if en_vivo:
        f_live = _font(40, bold=True)
        txt = "EN VIVO"
        tw = draw.textlength(txt, font=f_live)
        bx0, by0 = MARGIN, 118
        pad, dot = 26, 16
        bx1 = bx0 + dot + 18 + tw + pad * 2
        by1 = by0 + 70
        draw.rounded_rectangle((bx0, by0, bx1, by1), radius=18, fill=ACCENT)
        cy = (by0 + by1) // 2
        draw.ellipse((bx0 + pad, cy - dot // 2, bx0 + pad + dot, cy + dot // 2), fill=WHITE)
        draw.text((bx0 + pad + dot + 18, by0 + 14), txt, font=f_live, fill=WHITE)

    # Miniatura: ancho completo, 16:9 → 1080x607, centrada verticalmente arriba
    thumb_w = W
    thumb_h = round(W * 9 / 16)
    thumb_top = 420 if en_vivo else 360
    try:
        thumb = _cover(Image.open(thumb_path), thumb_w, thumb_h)
        canvas.paste(thumb, (0, thumb_top))
    except Exception as e:
        logger.warning(f"No se pudo abrir la miniatura: {e}")

    # Botón play (círculo rojo + triángulo) en el centro de la miniatura
    cx, cy, r = W // 2, thumb_top + thumb_h // 2, 70
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=ACCENT)
    tri = [(cx - 22, cy - 36), (cx - 22, cy + 36), (cx + 40, cy)]
    draw.polygon(tri, fill=WHITE)

    # Título debajo
    text_x = MARGIN
    text_w = W - 2 * MARGIN
    y = thumb_top + thumb_h + 70

    f_titulo = _font(56, bold=True)
    tlines = _wrap(draw, titulo, f_titulo, text_w)[:4]
    y = _draw_block(draw, tlines, f_titulo, text_x, y, WHITE, 12)

    # Pie: triángulo "play" dibujado + texto (sin emojis, para que Arial lo renderice)
    f_footer = _font(40, bold=True)
    footer_text = footer or f"{etiqueta} en YouTube"
    flines = _wrap(draw, footer_text, f_footer, text_w - 70)
    footer_h = sum((f_footer.getbbox(l)[3] - f_footer.getbbox(l)[1]) + 12 for l in flines)
    footer_y = H - MARGIN - footer_h
    draw.line((MARGIN, footer_y - 26, W - MARGIN, footer_y - 26), fill=(60, 64, 74), width=2)
    # triángulo a la izquierda de la primera línea
    fh = f_footer.getbbox("Ay")[3] - f_footer.getbbox("Ay")[1]
    ty = footer_y + 4
    draw.polygon([(text_x, ty), (text_x, ty + fh), (text_x + fh * 0.85, ty + fh / 2)], fill=ACCENT)
    _draw_block(draw, flines, f_footer, text_x + 70, footer_y, ACCENT, 12)

    stem = "yt_" + _safe_stem(titulo, "video")
    return _save(canvas, stem)


# ---------------------------------------------------------------------------
# Historia RESUMEN de YouTube: UNA sola historia con TODAS las notas del día
#   (varias miniaturas + título) + CTA "Mirálas en nuestro canal de YouTube".
# ---------------------------------------------------------------------------
def compose_youtube_resumen_story(videos: list[dict],
                                  titulo_top: str = "NOTAS DE HOY",
                                  cta: str = "Mirálas en nuestro canal de YouTube",
                                  marca: str = "Radio del Centro") -> Path:
    """videos: lista de {"thumb": Path, "titulo": str}. Devuelve un JPG 9:16."""
    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)
    m = MARGIN
    inner = W - 2 * m

    # Encabezado
    draw.text((m, 56), "RADIO DEL CENTRO", font=_font(34, True), fill=ACCENT)
    y = 130

    # Título grande
    f_t = _font(72, True)
    for ln in _wrap(draw, titulo_top, f_t, inner)[:2]:
        draw.text((m, y), ln, font=f_t, fill=WHITE)
        y += _line_h(f_t, "Ay") + 18

    # Subtítulo (cantidad de videos)
    f_s = _font(34, False)
    sub = f"{len(videos)} video{'s' if len(videos) != 1 else ''} de hoy"
    draw.text((m, y), sub, font=f_s, fill=ACCENT)
    y += _line_h(f_s, "Ay") + 22
    draw.line((m, y, W - m, y), fill=(60, 64, 74), width=2)
    y_start = y + 30

    # Pie (CTA en varias líneas + marca) — reservar su altura
    f_cta = _font(40, True)
    f_marca = _font(46, True)
    cta_lines = _wrap(draw, cta, f_cta, inner - 64)
    cta_h = sum(_line_h(f_cta, l) + 8 for l in cta_lines)
    footer_h = cta_h + _line_h(f_marca, "Ay") + 14
    footer_y = H - m - footer_h
    avail = (footer_y - 30) - y_start

    # Cuántas filas mostrar y con qué tamaño de miniatura entran
    GAP = 24
    MAXN = 6
    items = videos[:MAXN]
    extra = len(videos) - len(items)
    n = max(1, len(items))

    thumb_w = 240
    for tw in (460, 420, 380, 340, 300, 260, 240):
        th = round(tw * 9 / 16)
        total = n * th + (n - 1) * GAP + (44 if extra > 0 else 0)
        if total <= avail:
            thumb_w = tw
            break
    thumb_h = round(thumb_w * 9 / 16)

    f_titulo = _font(34, True)
    text_x = m + thumb_w + 28
    text_w = W - m - text_x

    yy = y_start
    for v in items:
        # Miniatura (cover, recorte centrado) con marco sutil
        try:
            th_img = _cover(Image.open(v["thumb"]), thumb_w, thumb_h)
            canvas.paste(th_img, (m, yy))
        except Exception as e:
            logger.warning(f"miniatura no disponible: {e}")
            draw.rectangle((m, yy, m + thumb_w, yy + thumb_h), fill=(40, 44, 54))
        draw.rectangle((m, yy, m + thumb_w, yy + thumb_h), outline=(70, 74, 84), width=2)

        # Botón play (círculo rojo + triángulo)
        bx, by, r = m + thumb_w // 2, yy + thumb_h // 2, 32
        draw.ellipse((bx - r, by - r, bx + r, by + r), fill=ACCENT)
        draw.polygon([(bx - 10, by - 16), (bx - 10, by + 16), (bx + 18, by)], fill=WHITE)

        # Título al costado, centrado vertical respecto a la miniatura
        tlines = _wrap(draw, v.get("titulo", ""), f_titulo, text_w)[:3]
        lh = _line_h(f_titulo, "Ay") + 4
        ty = yy + max(0, (thumb_h - len(tlines) * lh) // 2)
        for ln in tlines:
            draw.text((text_x, ty), ln, font=f_titulo, fill=WHITE)
            ty += lh
        yy += thumb_h + GAP

    if extra > 0:
        draw.text((m, yy), f"… y {extra} más en el canal", font=f_s, fill=GRAY)

    # Pie: triángulo play + CTA (blanco) + marca (acento)
    draw.line((m, footer_y - 20, W - m, footer_y - 20), fill=(60, 64, 74), width=2)
    fh = _line_h(f_cta, "Ay")
    draw.polygon([(m, footer_y + 4), (m, footer_y + 4 + fh),
                  (m + fh * 0.85, footer_y + 4 + fh / 2)], fill=ACCENT)
    yc = footer_y
    for i, ln in enumerate(cta_lines):
        x = m + (int(fh) + 18 if i == 0 else 0)
        draw.text((x, yc), ln, font=f_cta, fill=WHITE)
        yc += _line_h(f_cta, ln) + 8
    draw.text((m, yc + 4), marca, font=f_marca, fill=ACCENT)

    return _save(canvas, "yt_resumen")


# ---------------------------------------------------------------------------
# Historia de TAPA: la tapa del diario entera (contain, sin recortar) + fecha
# ---------------------------------------------------------------------------
def compose_tapa_story(cover_path: Path, fecha_str: str) -> Path:
    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)

    # (Sin logo arriba — pedido del usuario.)
    # Pie (lo dibujamos al final, pero reservamos su altura). Texto CENTRADO.
    f_tapa = _font(56, bold=True)
    f_fecha = _font(40, bold=False)
    footer_block_h = 150
    footer_y = H - MARGIN - footer_block_h

    # Tapa contenida (sin recortar), centrada en TODO el espacio libre de arriba.
    box_top = 90
    box_h = footer_y - 40 - box_top
    box_w = W - 2 * MARGIN
    try:
        cover = _contain(Image.open(cover_path), box_w, box_h)
        cw, ch = cover.size
        cx = (W - cw) // 2
        cy = box_top + (box_h - ch) // 2
        # marco sutil
        draw.rectangle((cx - 4, cy - 4, cx + cw + 4, cy + ch + 4), outline=(70, 74, 84), width=3)
        canvas.paste(cover, (cx, cy))
    except Exception as e:
        logger.warning(f"No se pudo abrir la tapa: {e}")

    # Pie: "TAPA DE HOY" + fecha — CENTRADOS
    draw.line((MARGIN, footer_y - 20, W - MARGIN, footer_y - 20), fill=(60, 64, 74), width=2)
    y = _texto_centrado(draw, ["TAPA DE HOY"], f_tapa, footer_y, WHITE, gap=8)
    if fecha_str:
        _texto_centrado(draw, [fecha_str], f_fecha, y, ACCENT)

    return _save(canvas, "tapa")


# ---------------------------------------------------------------------------
# Compositor GENÉRICO de listados (sirve para sepelios y farmacias)
# ---------------------------------------------------------------------------
GREEN = (60, 175, 110)


def _line_h(font, sample="Ay") -> int:
    b = font.getbbox(sample)
    return b[3] - b[1]


def _draw_marker(draw, x, y, size, color, kind):
    """Dibuja un marcador: 'cross' (cruz sobria), 'plus' (cruz farmacia), 'dot'."""
    if kind == "cross":
        w = max(3, size // 5)
        cx = x + size // 2
        draw.rectangle((cx - w // 2, y, cx + w // 2, y + size), fill=color)          # vertical
        draw.rectangle((x, y + size // 4, x + size, y + size // 4 + w), fill=color)   # horizontal
    elif kind == "plus":
        w = max(4, size // 4)
        cx, cy = x + size // 2, y + size // 2
        draw.rectangle((cx - w // 2, y, cx + w // 2, y + size), fill=color)
        draw.rectangle((x, cy - w // 2, x + size, cy + w // 2), fill=color)
    else:  # dot
        draw.ellipse((x, y + size // 4, x + size // 2, y + size // 4 + size // 2), fill=color)


def _compose_listado(*, size, titulo, subtitulo, items, footer,
                     accent=ACCENT, marker="dot", stem="info",
                     logo=True, center=False) -> Path:
    """
    items: lista de dicts {"main": str, "sub": str (opcional)}.
    Ajusta el tamaño de fuente para que entren todos entre el encabezado y el pie.
    logo=False  → no dibuja el logo de arriba.
    center=True → centra TODO el texto horizontalmente Y apila encabezado, lista y pie
                  como UN SOLO BLOQUE centrado verticalmente.

    Por qué el bloque único (2026-09-14): antes el título quedaba clavado arriba de todo
    y el pie abajo de todo, con la lista flotando en el medio. En la historia de
    farmacias (1080x1920 con tres renglones) eso dejaba dos huecos blancos enormes y el
    título se veía descolgado del resto. Ahora las tres partes viajan juntas.
    """
    W2, H2 = size
    m = 70
    inner = W2 - 2 * m
    canvas = Image.new("RGB", (W2, H2), BG)
    draw = ImageDraw.Draw(canvas)

    def _line(ln, font, yy, fill):
        lx = m + (inner - draw.textlength(ln, font=font)) / 2 if center else m
        draw.text((lx, yy), ln, font=font, fill=fill)

    # --- Encabezado y pie: se MIDEN antes de dibujar, para poder apilarlos ---
    f_t = _font(68, True)
    tit_lineas = _wrap(draw, titulo, f_t, inner)[:2]
    alto_tit = sum(_line_h(f_t, ln) + 16 for ln in tit_lineas)
    f_s = _font(36, False)
    alto_sub = (_line_h(f_s) + 24) if subtitulo else 0

    f_foot = _font(26, False)
    foot_lines = _wrap(draw, footer, f_foot, inner) if footer else []
    foot_h = sum(_line_h(f_foot, l) + 10 for l in foot_lines)

    # Sitio que puede ocupar la lista: el MÁXIMO posible (encabezado pegado arriba y pie
    # pegado abajo). Se mide siempre así, centrado o no, para que el cuerpo de letra que
    # se elige no dependa de dónde termine ubicado el bloque.
    y_arriba = 116 if logo else 90
    avail = (H2 - m - foot_h - 26) - (y_arriba + alto_tit + alto_sub + 30)

    n = max(1, len(items))
    GAP = 24  # espacio entre ítems
    # Aire entre el nombre y sus renglones chicos en el modo centrado: sin esto la 'g' o
    # la 'j' del nombre tocaban el renglón de abajo (se vio en sepelios, 2026-10-03).
    SUB_AIRE = 10 if center else 0

    def layout(main_sz):
        """Calcula fuentes, líneas por ítem y altura total para un tamaño dado."""
        f_main = _font(main_sz, True)
        f_sub = _font(max(22, main_sz - 18), False)
        mk = max(22, _line_h(f_main, "Ay"))
        text_w = inner - mk - 22
        mlh = _line_h(f_main, "Ay")
        slh = _line_h(f_sub, "Ay")
        filas, total = [], 0
        for it in items:
            mlines = _wrap(draw, it.get("main", ""), f_main, text_w)[:2]
            sub = it.get("sub", "")
            sline = _wrap(draw, sub, f_sub, text_w)[:1] if sub else []
            sub2 = it.get("sub2", "")           # línea resaltada (ej: horario)
            sline2 = _wrap(draw, sub2, f_sub, text_w)[:1] if sub2 else []
            h = (len(mlines) * (mlh + 2) + (slh + 4 if sline2 else 0)
                 + (slh + 4 if sline else 0) + (SUB_AIRE if sline or sline2 else 0) + GAP)
            filas.append((mlines, sline2, sline, h))
            total += h
        return f_main, f_sub, mk, mlh, slh, filas, total

    # Elegir el tamaño más grande que entre (contemplando nombres en 2 líneas)
    chosen = None
    for main_sz in (54, 48, 44, 40, 36, 32, 28, 24):
        res = layout(main_sz)
        if res[6] <= avail:
            chosen = res
            break
    if not chosen:
        chosen = layout(24)
    f_main, f_sub, mk, mlh, slh, filas, total = chosen

    # --- Dónde arranca el encabezado y dónde va el pie ---
    if center:
        # Bloque único: encabezado + 30 + lista + 26 + pie, centrado en el alto útil.
        # `y_arriba` es el piso: el bloque nunca sube más que la posición de siempre.
        alto_bloque = alto_tit + alto_sub + 30 + total + 26 + foot_h
        y = max(y_arriba, (H2 - alto_bloque) // 2)
        y_div = y + alto_tit + alto_sub
        foot_y = y_div + 30 + total + 26
    else:
        y = y_arriba
        y_div = y + alto_tit + alto_sub
        foot_y = (H2 - m - foot_h) if foot_lines else (H2 - m)

    # --- Dibujar ---
    if logo:
        _paste_logo(canvas, 40, 360)

    for ln in tit_lineas:
        _line(ln, f_t, y, WHITE)
        y += _line_h(f_t, ln) + 16
    if subtitulo:
        _line(subtitulo, f_s, y, accent)

    draw.line((m, y_div, W2 - m, y_div), fill=(60, 64, 74), width=2)

    yy = y_div + 30
    for idx, (mlines, sline2, sline, h) in enumerate(filas):
        if yy + h > foot_y - 10:
            draw.text((m, yy), f"… y {n - idx} más", font=f_sub, fill=GRAY)
            break
        if center:
            # Texto centrado, sin marcador a la izquierda.
            ly = yy
            for ln in mlines:
                draw.text(((W2 - draw.textlength(ln, font=f_main)) / 2, ly), ln, font=f_main, fill=WHITE)
                ly += mlh + 2
            ly += SUB_AIRE
            if sline2:
                draw.text(((W2 - draw.textlength(sline2[0], font=f_sub)) / 2, ly + 2), sline2[0], font=f_sub, fill=accent)
                ly += slh + 4
            if sline:
                draw.text(((W2 - draw.textlength(sline[0], font=f_sub)) / 2, ly + 2), sline[0], font=f_sub, fill=GRAY)
        else:
            _draw_marker(draw, m, yy + 4, mk, accent, marker)
            tx = m + mk + 22
            ly = yy
            for ln in mlines:
                draw.text((tx, ly), ln, font=f_main, fill=WHITE)
                ly += mlh + 2
            if sline2:   # horario u otra línea destacada → color de acento
                draw.text((tx, ly + 2), sline2[0], font=f_sub, fill=accent)
                ly += slh + 4
            if sline:
                draw.text((tx, ly + 2), sline[0], font=f_sub, fill=GRAY)
        yy += h

    # Pie
    if foot_lines:
        draw.line((m, foot_y - 16, W2 - m, foot_y - 16), fill=(60, 64, 74), width=2)
        if center:
            yy = foot_y
            for ln in foot_lines:
                draw.text(((W2 - draw.textlength(ln, font=f_foot)) / 2, yy), ln, font=f_foot, fill=GRAY)
                yy += _line_h(f_foot, ln) + 10
        else:
            _draw_block(draw, foot_lines, f_foot, m, foot_y, GRAY, 10)

    return _save(canvas, stem)


# ---- SEPELIOS ----
def compose_sepelios_feed(nombres: list[str], fecha_str: str, subs: list[str] | None = None) -> Path:
    subs = subs or [""] * len(nombres)
    items = [{"main": n, "sub": s} for n, s in zip(nombres, subs)]
    return _compose_listado(
        size=(1080, 1350), titulo="SEPELIOS", subtitulo=fecha_str,
        items=items, footer="Q.E.P.D. · Diario La Campaña acompaña a las familias · Fuentes: Grupo Visión y Empresa San Nicolás",
        accent=GRAY, marker="cross", stem="sepelios_feed", logo=False, center=True)


def compose_sepelios_story(nombres: list[str], fecha_str: str, subs: list[str] | None = None) -> Path:
    """Historia de sepelios. Centrada y sin logo, igual que la de farmacias (van seguidas
    en las historias de la mañana). `subs`: renglón chico debajo de cada nombre."""
    subs = subs or [""] * len(nombres)
    items = [{"main": n, "sub": s} for n, s in zip(nombres, subs)]
    return _compose_listado(
        size=(W, H), titulo="SEPELIOS", subtitulo=fecha_str,
        items=items, footer="Q.E.P.D. · Diario La Campaña acompaña a las familias · Fuentes: Grupo Visión y Empresa San Nicolás",
        accent=GRAY, marker="cross", stem="sepelios_story", logo=False, center=True)


# ---- FARMACIAS ----
def compose_farmacias_feed(items: list[dict], fecha_str: str) -> Path:
    return _compose_listado(
        size=(1080, 1350), titulo="FARMACIAS DE TURNO", subtitulo=fecha_str,
        items=items, footer="Turnos de 8:30 a 8:30 hs (la última, de 8:30 a 22 hs)",
        accent=GREEN, marker="plus", stem="farmacias_feed", logo=False, center=True)


def compose_farmacias_story(items: list[dict], fecha_str: str) -> Path:
    return _compose_listado(
        size=(W, H), titulo="FARMACIAS DE TURNO", subtitulo=fecha_str,
        items=items, footer="Turnos de 8:30 a 8:30 hs (la última, de 8:30 a 22 hs)",
        accent=GREEN, marker="plus", stem="farmacias_story",
        logo=False, center=True)


# ---- CLIMA (historia diaria de IG, pedido 2026-10-03) ----
SOL = (247, 170, 40)
NUBE = (176, 182, 192)
NUBE_OSC = (128, 134, 146)
GOTA = (64, 132, 210)


def _icono_clima(tipo: str, size: int) -> Image.Image:
    """Ícono del clima dibujado (RGBA, fondo transparente). Las fuentes del servidor no
    tienen emojis, así que se dibuja a 4x y se achica para que los bordes queden suaves."""
    k = 4
    s = size * k
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    def sol(cx, cy, r):
        import math
        for i in range(8):
            a = math.pi / 4 * i
            d.line((cx + math.cos(a) * r * 1.35, cy + math.sin(a) * r * 1.35,
                    cx + math.cos(a) * r * 1.85, cy + math.sin(a) * r * 1.85),
                   fill=SOL, width=max(2, int(r * 0.22)))
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=SOL)

    def luna(cx, cy, r):
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(150, 160, 190))
        d.ellipse((cx - r * 0.45, cy - r * 1.15, cx + r * 1.35, cy + r * 0.65), fill=(0, 0, 0, 0))

    def nube(x0, y0, w, color):
        h = w * 0.5
        d.ellipse((x0 + w * 0.08, y0 + h * 0.30, x0 + w * 0.48, y0 + h * 1.0), fill=color)
        d.ellipse((x0 + w * 0.28, y0, x0 + w * 0.78, y0 + h * 0.95), fill=color)
        d.ellipse((x0 + w * 0.58, y0 + h * 0.35, x0 + w * 0.95, y0 + h * 1.0), fill=color)
        d.rounded_rectangle((x0 + w * 0.08, y0 + h * 0.55, x0 + w * 0.95, y0 + h * 1.0),
                            radius=int(h * 0.22), fill=color)

    def gotas(y, n=3):
        for i in range(n):
            x = s * (0.30 + 0.20 * i)
            d.line((x + s * 0.04, y, x - s * 0.03, y + s * 0.16), fill=GOTA, width=int(s * 0.05))

    if tipo == "sol":
        sol(s / 2, s / 2, s * 0.24)
    elif tipo == "luna":
        luna(s / 2, s / 2, s * 0.30)
    elif tipo in ("sol_nube", "luna_nube"):
        (sol if tipo == "sol_nube" else luna)(s * 0.38, s * 0.36, s * 0.19)
        nube(s * 0.12, s * 0.40, s * 0.82, NUBE)
    elif tipo == "nube":
        nube(s * 0.06, s * 0.28, s * 0.88, NUBE)
    elif tipo == "niebla":
        for i, w in enumerate((0.70, 0.84, 0.62, 0.78)):
            y = s * (0.28 + 0.14 * i)
            d.rounded_rectangle((s * (1 - w) / 2, y, s * (1 + w) / 2, y + s * 0.06),
                                radius=int(s * 0.03), fill=NUBE)
    elif tipo in ("lluvia", "chaparron", "tormenta", "nieve"):
        if tipo == "chaparron":
            sol(s * 0.36, s * 0.26, s * 0.16)
        nube(s * 0.08, s * 0.14, s * 0.84, NUBE_OSC if tipo != "chaparron" else NUBE)
        y = s * 0.66
        if tipo == "tormenta":
            d.polygon([(s * 0.52, y - s * 0.04), (s * 0.38, y + s * 0.16), (s * 0.49, y + s * 0.16),
                       (s * 0.42, y + s * 0.30), (s * 0.62, y + s * 0.10), (s * 0.51, y + s * 0.10),
                       (s * 0.58, y - s * 0.04)], fill=SOL)
        elif tipo == "nieve":
            for i in range(3):
                x = s * (0.30 + 0.20 * i)
                d.ellipse((x - s * 0.04, y + s * 0.04, x + s * 0.04, y + s * 0.12), fill=GOTA)
        else:
            gotas(y)
    return im.resize((size, size), Image.LANCZOS)


def compose_clima_story(datos: dict, fecha_str: str, site_url: str = "", alto: int = H) -> Path:
    """Historia 9:16 del clima de HOY en Chivilcoy (blanco + naranja, como farmacias):
    título y fecha, ícono grande con el estado del día y la máxima/mínima, la fila de
    horas (9 a 21 hs), viento/humedad/lluvia y al pie la web y la fuente (MET Norway).
    `datos` = clima.pronostico_hoy(). Todo como un bloque centrado en el alto, dentro de
    la zona segura de IG (~250 px arriba y abajo). Con alto=1350 sale la versión 4:5 para
    el muro de Facebook (compose_clima_feed)."""
    es_story = alto >= 1600
    canvas = Image.new("RGB", (W, alto), BG)
    draw = ImageDraw.Draw(canvas)
    inner = W - 2 * MARGIN

    f_t = _font(72, True)
    f_sub = _font(40, False)
    f_estado = _font(50, True)
    f_temp = _font(150, True)
    f_mm = _font(44, True)
    f_hora = _font(36, True)
    f_htemp = _font(42, True)
    f_det = _font(38, False)
    f_foot = _font(34, True)
    f_fuente = _font(26, False)

    horas = datos.get("horas") or []
    lluvia = datos.get("lluvia") or 0
    ahora = datos.get("ahora") or {}
    detalles = [
        f"Ahora {ahora.get('temp')}° · sensación térmica {ahora.get('sensacion')}°",
        f"Viento del {ahora.get('rumbo')}, hasta {datos.get('viento_max')} km/h",
        f"Humedad {ahora.get('humedad')} %",
        (f"Lluvia prevista: {str(lluvia).replace('.', ',')} mm" if lluvia >= 0.2
         else "Sin lluvias previstas"),
    ]

    # Alto del bloque (para centrarlo): título, fecha, ícono+temps, estado, horas, detalles, pie
    ICON = 300 if es_story else 220
    f_lab = _font(34, True)
    # Alto de la fila del ícono: el mayor entre el ícono y la columna MÁXIMA/23°/MÍNIMA
    col_der = _line_h(f_lab) + 24 + _line_h(f_temp, "0") + 40 + _line_h(f_mm)
    fila = max(ICON, col_der)
    bloque = (_line_h(f_t) + 18 + _line_h(f_sub) + 50 + fila + 30 + _line_h(f_estado) + 60
              + (36 + 110 + 14 + 42 + 50 if horas else 0)
              + len(detalles) * (_line_h(f_det) + 18) + 40 + 2 * (_line_h(f_foot) + 14)
              + _line_h(f_fuente))
    y = max(250 if es_story else 40, (alto - bloque) // 2)

    y = _texto_centrado(draw, ["EL CLIMA EN CHIVILCOY"], f_t, y, WHITE, gap=18)
    y = _texto_centrado(draw, [fecha_str], f_sub, y, GRAY, gap=50)

    # Ícono grande del día + máxima (grande) y mínima al lado
    est = datos.get("estado") or {}
    ico = _icono_clima(est.get("icono", "sol_nube"), ICON)
    t_max, t_min = f"{datos.get('max')}°", f"MÍNIMA {datos.get('min')}°"
    w_temp = max(draw.textlength(t_max, font=f_temp), draw.textlength(t_min, font=f_mm))
    x0 = (W - (ICON + 40 + w_temp)) // 2
    canvas.paste(ico, (int(x0), y + (fila - ICON) // 2), ico)
    tx = x0 + ICON + 40
    ty = y + (fila - col_der) // 2
    draw.text((tx + 6, ty), "MÁXIMA", font=f_lab, fill=GRAY)
    ty += _line_h(f_lab) + 24
    draw.text((tx, ty - (f_temp.getbbox("0")[1])), t_max, font=f_temp, fill=WHITE)
    ty += _line_h(f_temp, "0") + 40
    draw.text((tx + 6, ty), t_min, font=f_mm, fill=GRAY)
    y += fila + 30
    y = _texto_centrado(draw, [est.get("texto", "")], f_estado, y, GRAY, gap=60)

    # Fila de horas
    if horas:
        draw.line((MARGIN, y - 24, W - MARGIN, y - 24), fill=(220, 222, 228), width=2)
        col = inner / len(horas)
        for i, h in enumerate(horas):
            cx = MARGIN + col * i + col / 2
            lab = f"{h['hora']} hs"
            draw.text((cx - draw.textlength(lab, font=f_hora) / 2, y + 12), lab, font=f_hora, fill=GRAY)
            hi = _icono_clima(h["estado"]["icono"], 110)
            canvas.paste(hi, (int(cx - 55), y + 36 + 18), hi)
            tt = f"{h['temp']}°"
            draw.text((cx - draw.textlength(tt, font=f_htemp) / 2, y + 36 + 110 + 28), tt,
                      font=f_htemp, fill=WHITE)
        y += 36 + 110 + 14 + 42 + 50
        draw.line((MARGIN, y - 4, W - MARGIN, y - 4), fill=(220, 222, 228), width=2)
        y += 30

    for ln in detalles:
        y = _texto_centrado(draw, [ln], f_det, y, GRAY, gap=18)

    y += 30
    if site_url:
        y = _texto_centrado(draw, ["Pronóstico extendido en", f"{site_url}/clima"], f_foot, y,
                            ACCENT, gap=14)
    _texto_centrado(draw, ["Datos: Instituto Meteorológico de Noruega (MET Norway)"], f_fuente, y,
                    (150, 154, 162))
    return _save(canvas, "clima_story" if es_story else "clima_feed")


def compose_clima_feed(datos: dict, fecha_str: str, site_url: str = "") -> Path:
    """Versión 4:5 (1080x1350) de la placa del clima, para el muro de Facebook."""
    return compose_clima_story(datos, fecha_str, site_url, alto=SLIDE_H)


# ---------------------------------------------------------------------------
# Historia PROMO del CANAL de WhatsApp: QR (escaneable) + invitación a seguirlo.
#   En historias el link no es tocable; el QR sí se escanea desde otro teléfono.
# ---------------------------------------------------------------------------
WHATSAPP_GREEN = (37, 211, 102)


def _texto_centrado(draw, lines, font, y, fill, gap=10):
    for ln in lines:
        w = draw.textlength(ln, font=font)
        draw.text(((W - w) // 2, y), ln, font=font, fill=fill)
        y += _line_h(font, "Ay") + gap
    return y


def compose_canal_story(url: str, *,
                        titulo="Seguinos en nuestro Canal de WhatsApp",
                        subtitulo="Toda la info del día, al instante 📲",
                        cta="Escaneá el código para seguirnos",
                        marca="Diario La Campaña · Radio del Centro") -> Path:
    import qrcode

    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)
    m = MARGIN
    inner = W - 2 * m

    # Marca arriba (centrada)
    _texto_centrado(draw, ["DIARIO LA CAMPAÑA"], _font(36, True), 70, ACCENT)
    y = 175

    # Título (centrado)
    f_t = _font(64, True)
    y = _texto_centrado(draw, _wrap(draw, titulo, f_t, inner)[:3], f_t, y, WHITE, gap=12)
    y += 8

    # Subtítulo (centrado, verde WhatsApp). Sin emoji para que Arial no falle.
    sub = subtitulo.replace("📲", "").strip()
    f_s = _font(38, False)
    y = _texto_centrado(draw, _wrap(draw, sub, f_s, inner)[:2], f_s, y, WHATSAPP_GREEN, gap=8)
    y += 34

    # Panel blanco con el QR centrado
    panel = min(inner, 760)
    px = (W - panel) // 2
    py = y
    draw.rounded_rectangle((px, py, px + panel, py + panel), radius=44, fill=WHITE)

    qr = qrcode.QRCode(border=1, box_size=10,
                       error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color=(17, 19, 26), back_color=(255, 255, 255)).convert("RGB")
    qsize = panel - 96
    qr_img = qr_img.resize((qsize, qsize), Image.NEAREST)
    canvas.paste(qr_img, (px + (panel - qsize) // 2, py + (panel - qsize) // 2))
    y = py + panel + 44

    # CTA (centrada)
    f_cta = _font(44, True)
    y = _texto_centrado(draw, _wrap(draw, cta, f_cta, inner)[:2], f_cta, y, WHITE, gap=8)

    # Marca abajo (verde WhatsApp)
    f_m = _font(34, True)
    _texto_centrado(draw, [marca], f_m, H - m - _line_h(f_m, "Ay"), WHATSAPP_GREEN)

    return _save(canvas, "canal_wsp")


# ---------------------------------------------------------------------------
# GRUPO DE CLASIFICADOS (23/10/2026): la invitación semanal a sumarse al grupo de Facebook. Misma placa
# en 9:16 (historia) y 4:5 (muro): logo, título, el QR al grupo (en la historia el link no se toca, el QR
# sí se escanea) y la llamada a la acción.
# ---------------------------------------------------------------------------
def compose_grupo_placa(url: str, alto: int = H, *,
                        titulo="Sumate a nuestro grupo de CLASIFICADOS",
                        subtitulo="Compra, venta, alquileres, empleos y servicios en Chivilcoy",
                        cta="Buscá el link en nuestra página de Facebook o escaneá el código") -> Path:
    """Todo se arma como un bloque y se centra en la zona segura (en la historia, lejos de la barra de
    arriba y de la caja de respuesta de abajo)."""
    import qrcode

    chico = alto < H                                   # el 4:5 del muro: todo un poco más compacto
    zona = (40, alto - 40) if chico else (260, 1640)
    bloque = Image.new("RGB", (W, 2600), BG)
    draw = ImageDraw.Draw(bloque)
    inner = W - 2 * MARGIN
    y = _paste_logo(bloque, 0, 520 if chico else 600) + (30 if chico else 50)
    f_t = _font(66 if chico else 76, True)
    y = _texto_centrado(draw, _wrap(draw, titulo, f_t, inner)[:3], f_t, y, ACCENT, gap=12) + 6
    f_s = _font(36 if chico else 40, False)
    y = _texto_centrado(draw, _wrap(draw, subtitulo, f_s, inner)[:3], f_s, y, GRAY, gap=8) + 34
    panel = 680 if chico else 700
    px = (W - panel) // 2
    draw.rounded_rectangle((px - 6, y - 6, px + panel + 6, y + panel + 6), radius=44, fill=ACCENT)
    draw.rounded_rectangle((px, y, px + panel, y + panel), radius=40, fill=(255, 255, 255))
    qr = qrcode.QRCode(border=1, box_size=10, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    qsize = panel - 80
    qr_img = qr.make_image(fill_color=(17, 19, 26), back_color=(255, 255, 255)).convert("RGB")
    bloque.paste(qr_img.resize((qsize, qsize), Image.NEAREST), (px + 40, y + 40))
    y += panel + 34
    f_cta = _font(36 if chico else 42, True)
    y = _texto_centrado(draw, _wrap(draw, cta, f_cta, inner)[:2], f_cta, y, GRAY, gap=8) + 22
    f_m = _font(30 if chico else 34, True)
    y = _texto_centrado(draw, ["Diario La Campaña · Radio del Centro"], f_m, y, ACCENT)
    bloque = bloque.crop((0, 0, W, y))
    alto_zona = zona[1] - zona[0]
    if bloque.height > alto_zona:
        k = alto_zona / bloque.height
        bloque = bloque.resize((round(W * k), alto_zona), Image.LANCZOS)
    canvas = Image.new("RGB", (W, alto), BG)
    ImageDraw.Draw(canvas).rectangle((0, 0, W, 12), fill=ACCENT)
    canvas.paste(bloque, ((W - bloque.width) // 2, zona[0] + (alto_zona - bloque.height) // 2))
    return _save(canvas, f"grupo_clasificados_{alto}")


# ---------------------------------------------------------------------------
# Historia de REPOSTEO de publicidad: el flyer del comercio centrado (sin
# recortar) sobre el fondo de marca + un pie discreto. Sirve para cualquier
# proporción de flyer (cuadrado, 4:5, etc.) quedando siempre 9:16 prolijo.
# ---------------------------------------------------------------------------
def compose_repost_story(flyer_path: Path, pie: str = "Espacio publicitario",
                         marca: str = "DIARIO LA CAMPAÑA") -> Path:
    canvas = _new_canvas()
    draw = ImageDraw.Draw(canvas)

    _texto_centrado(draw, [marca], _font(34, True), 60, ACCENT)

    # Pie reservado
    f_pie = _font(32, False)
    pie_y = H - MARGIN - _line_h(f_pie, "Ay")

    # Flyer contenido (sin recortar) y centrado entre encabezado y pie
    box_top = 150
    box_h = (pie_y - 30) - box_top
    box_w = W - 2 * MARGIN
    try:
        flyer = _contain(Image.open(flyer_path), box_w, box_h)
        fw, fh = flyer.size
        cx = (W - fw) // 2
        cy = box_top + (box_h - fh) // 2
        draw.rectangle((cx - 3, cy - 3, cx + fw + 3, cy + fh + 3), outline=(70, 74, 84), width=2)
        canvas.paste(flyer, (cx, cy))
    except Exception as e:
        logger.warning(f"No se pudo abrir el flyer a repostear: {e}")

    if pie:
        _texto_centrado(draw, [pie], f_pie, pie_y, GRAY)

    return _save(canvas, "repost")


# ---------------------------------------------------------------------------
# CARRUSEL (feed 4:5): slide de NOTA, slide de TAPA y placa "Noticias de hoy".
# Las imágenes del carrusel se generan 1080x1350 (Instagram exige que TODAS las
# imágenes del carrusel tengan la misma proporción).
# ---------------------------------------------------------------------------
SLIDE_W, SLIDE_H = 1080, 1350


def _draw_titular_fill(draw, text, x, y, w, h, fill, *, max_size=100, min_size=44, center=False):
    """Dibuja el titular lo MÁS grande posible para llenar la caja (w x h),
    centrado verticalmente (y horizontalmente si center=True). Si no entra ni al
    tamaño mínimo, recorta con '…'."""
    text = (text or "").strip()
    if not text:
        return

    def _emit(f, lines, yy):
        for ln in lines:
            lx = x + (w - draw.textlength(ln, font=f)) / 2 if center else x
            draw.text((lx, yy), ln, font=f, fill=fill)
            yy += _line_h(f, "Ay") + 8

    for size in range(max_size, min_size - 1, -3):
        f = _font(size, bold=True)
        lines = _wrap(draw, text, f, w)
        lh = _line_h(f, "Ay") + 8
        if len(lines) * lh <= h:
            _emit(f, lines, y + max(0, (h - len(lines) * lh) // 2))
            return
    f = _font(min_size, bold=True)
    lh = _line_h(f, "Ay") + 8
    lines = _wrap(draw, text, f, w)[:max(1, h // lh)]
    if lines:
        lines[-1] = lines[-1].rstrip(" .,;:") + "…"
    _emit(f, lines, y)


# ---------------------------------------------------------------------------
# Carrusel de notas — estética editorial (2026-08). Logo NUEVO (isotipo naranja),
# foto a sangre (tamaño orgánico), título imponente sobre degradé, y barra de
# progreso + contador para invitar a DESLIZAR (más alcance en IG).
# ---------------------------------------------------------------------------
ISO_WHITE_PATH = Path(__file__).parent / "logo_reel.png"           # isotipo blanco
ISO_ORANGE_PATH = Path(__file__).parent / "logo_reel_naranja.png"  # isotipo naranja
_iso_cache: dict = {}

SLIDE_DARK = (17, 19, 25)      # fondo/relleno oscuro del slide de foto
SLIDE_TITLE = (255, 255, 255)  # título blanco
SLIDE_VOL = (247, 147, 43)     # volanta: naranja más brillante (legible sobre foto)
SLIDE_CTA = (228, 228, 232)    # pie claro


def _iso(orange: bool = True):
    key = "o" if orange else "w"
    if key not in _iso_cache:
        try:
            _iso_cache[key] = Image.open(ISO_ORANGE_PATH if orange else ISO_WHITE_PATH).convert("RGBA")
        except Exception as e:
            logger.warning(f"No se pudo cargar el isotipo: {e}")
            _iso_cache[key] = False
    return _iso_cache[key]


def _paste_iso(canvas, x, y, target_h, orange=True) -> int:
    """Pega el isotipo (C concéntrica) con la altura pedida. Devuelve la x a su derecha."""
    im = _iso(orange)
    if not im:
        return x
    w, h = im.size
    nw = max(1, round(w * target_h / h))
    lg = im.resize((nw, target_h), Image.LANCZOS)
    canvas.paste(lg, (x, y), lg)
    return x + nw


_face_cascades = None


def _detect_faces(img):
    """Caras detectadas como lista de (x, y, w, h) en coordenadas de la imagen original.
    Usa Haar (frontal + perfil + perfil espejado). Devuelve [] si no hay caras o si cv2
    no está instalado (en ese caso degrada a cover-crop normal, sin romper)."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    global _face_cascades
    if _face_cascades is None:
        base = cv2.data.haarcascades
        _face_cascades = (
            cv2.CascadeClassifier(base + "haarcascade_frontalface_default.xml"),
            cv2.CascadeClassifier(base + "haarcascade_profileface.xml"),
        )
    try:
        gray = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2GRAY)
        gray = cv2.equalizeHist(gray)
    except Exception:
        return []
    h, w = gray.shape[:2]
    minsize = max(24, int(min(w, h) * 0.05))
    frontal, profile = _face_cascades
    boxes = []
    if frontal is not None and not frontal.empty():
        for (x, y, fw, fh) in frontal.detectMultiScale(gray, 1.1, 5, minSize=(minsize, minsize)):
            boxes.append((int(x), int(y), int(fw), int(fh)))
    if profile is not None and not profile.empty():
        for (x, y, fw, fh) in profile.detectMultiScale(gray, 1.1, 5, minSize=(minsize, minsize)):
            boxes.append((int(x), int(y), int(fw), int(fh)))
        flip = cv2.flip(gray, 1)  # perfiles que miran al otro lado
        for (x, y, fw, fh) in profile.detectMultiScale(flip, 1.1, 5, minSize=(minsize, minsize)):
            boxes.append((int(w - x - fw), int(y), int(fw), int(fh)))
    return boxes


def _caras_principales(faces):
    """De las caras detectadas deja las del PRIMER PLANO: las que miden al menos el 40%
    del área de la cara más grande. Descarta caras chicas de fondo/público que inflarían
    el recuadro de los sujetos hacia las gradas/atrás (ej.: en la foto de handball, la
    cara del público a la izquierda estiraba el recorte; sin ella queda sobre las 3)."""
    if not faces:
        return []
    amax = max(f[2] * f[3] for f in faces)
    return [f for f in faces if f[2] * f[3] >= 0.40 * amax]


def _encuadrar(img, box_w, box_h):
    """SIEMPRE devuelve un cover a sangre (full-bleed) que LLENA el cuadro, enfocado en las
    CARAS de los sujetos principales. El recorte se centra en el centro PONDERADO por el
    tamaño de cada cara (las caras grandes = primer plano pesan más), con aire arriba para
    no cortar cabezas y dejar ver el cuerpo. Si las caras no entran todas, se recortan las
    de los extremos priorizando a los sujetos principales (pedido del usuario: las 10 full-
    bleed). Sin caras (paisaje/objeto o cv2 ausente): cover con leve sesgo hacia arriba."""
    img = img.convert("RGB")
    iw, ih = img.size
    scale = max(box_w / iw, box_h / ih)  # escala del cover a sangre
    nw, nh = max(1, round(iw * scale)), max(1, round(ih * scale))
    resized = img.resize((nw, nh), Image.LANCZOS)

    faces = _caras_principales(_detect_faces(img))
    if not faces:
        left = (nw - box_w) // 2
        top = max(0, min(int((nh - box_h) * 0.30), nh - box_h))
        return resized.crop((left, top, left + box_w, top + box_h))

    # Centro horizontal PONDERADO por el tamaño de cada cara (el/los sujetos principales
    # pesan más → el recorte los mantiene aunque haya caras chicas hacia un costado).
    tot = sum(f[2] * f[3] for f in faces)
    cx = sum((f[0] + f[2] / 2) * f[2] * f[3] for f in faces) / tot
    y_top = min(f[1] for f in faces)  # tope de las caras (para dejar aire arriba)

    left = max(0, min(int(round(cx * scale - box_w / 2)), nw - box_w))
    # Caras en el tercio superior: cabezas con aire arriba y cuerpo abajo (aplica a fotos
    # verticales; en apaisadas el alto ya queda fijo por el cover).
    top = max(0, min(int(round(y_top * scale - box_h * 0.14)), nh - box_h))
    return resized.crop((left, top, left + box_w, top + box_h))


def _grad_overlay(canvas, top_y, height, color, a_top, a_bottom, gamma=1.5):
    """Pega un degradé vertical (alpha a_top→a_bottom) de `color` sobre el canvas."""
    if height <= 0:
        return
    g = Image.new("L", (1, height), 0)
    for i in range(height):
        t = (i / (height - 1)) ** gamma if height > 1 else 1
        g.putpixel((0, i), int(a_top + (a_bottom - a_top) * t))
    alpha = g.resize((canvas.width, height))
    canvas.paste(Image.new("RGB", (canvas.width, height), color), (0, top_y), alpha)


def _draw_title_impose(draw, text, x, bottom_y, max_w, *, max_h, max_size=110, min_size=54):
    """Título BLANCO imponente, alineado abajo-izquierda dentro de (max_w × max_h),
    autoescalado con sombra para máxima legibilidad. Devuelve la Y superior usada."""
    text = (text or "").strip()
    if not text:
        return bottom_y
    f = _font(min_size, bold=True)
    lines = _wrap(draw, text, f, max_w)
    for size in range(max_size, min_size - 1, -4):
        f = _font(size, bold=True)
        lines = _wrap(draw, text, f, max_w)
        lh = _line_h(f, "Ay") + 12
        if len(lines) * lh <= max_h:
            break
    lh = _line_h(f, "Ay") + 12
    max_lines = max(1, max_h // lh)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .,;:") + "…"
    total_h = len(lines) * lh
    y = bottom_y - total_h
    for ln in lines:
        draw.text((x + 3, y + 4), ln, font=f, fill=(0, 0, 0))   # sombra
        draw.text((x, y), ln, font=f, fill=SLIDE_TITLE)
        y += lh
    return bottom_y - total_h


def compose_note_slide(photo_path: Path, volanta: str, titular: str, site_url: str = "",
                       idx: int | None = None, total: int | None = None) -> Path:
    """Slide 4:5 del carrusel — estética editorial:
      • foto a sangre (llena el cuadro, recorte orgánico, sin franjas borrosas),
      • isotipo naranja + 'DIARIO LA CAMPAÑA' arriba,
      • barra de progreso + contador 'idx/total' que invitan a deslizar,
      • título BLANCO grande e imponente sobre un degradé oscuro (siempre legible),
      • volanta naranja + 'Seguí leyendo en {web}' al pie."""
    canvas = Image.new("RGB", (SLIDE_W, SLIDE_H), SLIDE_DARK)
    try:
        canvas.paste(_encuadrar(Image.open(photo_path), SLIDE_W, SLIDE_H), (0, 0))
    except Exception as e:
        logger.warning(f"No se pudo abrir la foto del slide {getattr(photo_path, 'name', photo_path)}: {e}")

    _grad_overlay(canvas, 0, 300, SLIDE_DARK, 180, 0)                 # velo arriba (marca)
    _grad_overlay(canvas, SLIDE_H - 900, 900, (10, 11, 16), 0, 242)   # velo abajo (título)
    draw = ImageDraw.Draw(canvas)

    if idx and total:
        draw.rectangle((0, 0, SLIDE_W, 9), fill=(70, 72, 80))
        draw.rectangle((0, 0, int(SLIDE_W * idx / total), 9), fill=ACCENT)

    hy, iso_h = 42, 70
    after = _paste_iso(canvas, MARGIN, hy, iso_h, orange=True)
    f_brand = _font(31, bold=True)
    draw.text((after + 20, hy + (iso_h - _line_h(f_brand, "Ay")) // 2), "DIARIO LA CAMPAÑA",
              font=f_brand, fill=SLIDE_TITLE)

    if idx and total:
        tag = f"{idx} / {total}"
        f_tag = _font(30, bold=True)
        tw = draw.textlength(tag, font=f_tag)
        pad, pill_h = 20, 54
        pill_w = tw + 2 * pad
        px = SLIDE_W - MARGIN - pill_w
        py = hy + (iso_h - pill_h) // 2
        draw.rounded_rectangle((px, py, px + pill_w, py + pill_h), radius=pill_h // 2, fill=ACCENT)
        draw.text((px + pad, py + (pill_h - _line_h(f_tag, "Ay")) // 2 - 2), tag, font=f_tag, fill=SLIDE_TITLE)

    max_w = SLIDE_W - 2 * MARGIN
    yb = SLIDE_H - 50

    f_cta = _font(27, bold=True)
    cta_lines = _wrap(draw, f"Seguí leyendo en {site_url}", f_cta, max_w) if site_url else []
    cta_lh = _line_h(f_cta, "Ay") + 6
    cta_block = len(cta_lines) * cta_lh

    title_bottom = yb - (cta_block + 24 if cta_lines else 0)
    title_top = _draw_title_impose(draw, titular, MARGIN, title_bottom, max_w, max_h=470)

    vol = _sin_dos_puntos(volanta).upper()
    if vol:
        f_vol = _font(30, bold=True)
        vy = title_top - 14 - _line_h(f_vol, "Ay")
        draw.rectangle((MARGIN, vy - 20, MARGIN + 66, vy - 12), fill=ACCENT)
        ln = _wrap(draw, vol, f_vol, max_w)[:1]
        if ln:
            draw.text((MARGIN, vy), ln[0], font=f_vol, fill=SLIDE_VOL)

    if cta_lines:
        yy = yb - cta_block
        for ln in cta_lines:
            draw.text((MARGIN, yy), ln, font=f_cta, fill=SLIDE_CTA)
            yy += cta_lh

    return _save(canvas, "slide_" + _safe_stem(titular or volanta, "nota"))


# ---------------------------------------------------------------------------
# Carrusel estilo «portal» (12/10/2026). Pedido del usuario con ejemplos de Infobae, para el
# carrusel de las 10:00 (tema "claro": fondo blanco) y el de nacionales (tema "grafito"):
#   • Fotos HORIZONTALES: nunca a sangre. Foto arriba y el texto en un panel abajo, y se
#     alternan uno y uno dos estilos: "A" (foto grande, filete naranja, titular en
#     mayúsculas con la volanta en naranja) y "B" (foto más chica con pestaña naranja,
#     titular + bajada).
#   • Fotos CUADRADAS o VERTICALES: también A/B (21/10/2026, pedido del editor: el básquet y
#     los Juegos Bonaerenses salieron «con una estética distinta a la que habíamos quedado»):
#     la foto arriba recortada cuidando las caras y el bloque de texto abajo. "C" (la foto a
#     sangre con el titular en una caja semitransparente) queda solo para las placas SIN foto.
#   • Logo «La Campaña / RADIO DEL CENTRO» arriba a la izquierda, isologo arriba a la
#     derecha. Número de la placa y flecha abajo a la derecha (invitan a deslizar).
# compose_note_slide (arriba) queda para los posteos sueltos de Facebook de nacionales.
# ---------------------------------------------------------------------------
# 6/11/2026: la cuenta de agro (policiales-bsas, agro/carrusel.py) usa estas mismas placas con su marca:
# cambia el nombre de acá y, solo mientras dibuja, _lockup_marca e _iso.
NOMBRE_MARCA = "DIARIO LA CAMPAÑA"
FONTS_DIR = Path(__file__).parent / "fonts"
_vfont_cache: dict = {}

HORIZONTAL_MIN = 1.2            # ancho/alto desde el que una foto cuenta como horizontal
# 01/11/2026 («priorizá mayor ocupación del video o foto por sobre la placa con texto»): la foto ocupa
# más de la mitad de la placa. Una 16:9 en el estilo A ya no entra entera: se recortan los costados
# (cuidando las caras, `_encuadrar`) para llegar al mínimo. Antes: A (600, 760) y B 500.
FOTO_A_H = (760, 840)           # estilo A: la foto a lo ancho, con el alto entre estos dos
FOTO_B_H = 720                  # estilo B: foto más baja (se recorta arriba/abajo cuidando las caras)
FOTO_LAMINA_H = 420             # la foto de una lámina con texto largo (carrusel explicativo)
# 03/11/2026 («no recortes las imágenes de los carruseles de la mañana y los policiales»): la foto va
# ENTERA, nunca recortada (`_entera`). A todo el ancho con su propio alto; si es más alta que el tope del
# estilo (A: FOTO_A_H[1], B: FOTO_B_H), se achica entera y los costados se rellenan con ella misma
# desenfocada; si es muy apaisada (menos de FOTO_MIN_H de alto), lo mismo arriba y abajo.
# CARRUSEL_RECORTE=1 vuelve al recorte a sangre de antes.
FOTO_MIN_H = 480


def _recorte_activo() -> bool:
    import os
    try:
        from utils.config import get as _get
        return (_get("CARRUSEL_RECORTE") or "0").strip() == "1"
    except Exception:  # noqa: BLE001
        return os.environ.get("CARRUSEL_RECORTE", "0").strip() == "1"


def _entera(img, box_w: int, box_h: int, brillo: float = 0.55) -> "Image.Image":
    """La foto COMPLETA (sin recortar nada) en un cuadro de box_w x box_h: escalada para entrar
    (también agrandada si es chica), centrada, sobre una copia de sí misma desenfocada y oscurecida."""
    img = img.convert("RGB")
    esc = min(box_w / img.width, box_h / img.height)
    fw, fh = max(1, round(img.width * esc)), max(1, round(img.height * esc))
    fg = img.resize((fw, fh), Image.LANCZOS)
    if (fw, fh) == (box_w, box_h):
        return fg
    bg = _cover(img, box_w, box_h).filter(ImageFilter.GaussianBlur(40))
    bg = ImageEnhance.Brightness(bg).enhance(brillo)
    bg.paste(fg, ((box_w - fw) // 2, (box_h - fh) // 2))
    return bg


def _alto_foto(foto, tope: int) -> int:
    """El alto del cuadro de la foto a todo el ancho: el suyo propio, entre FOTO_MIN_H y `tope`."""
    if foto is None:
        return tope
    return max(FOTO_MIN_H, min(tope, round(SLIDE_W * foto.height / foto.width)))


# 03/11/2026 (modelos para el carrusel del bot): la forma de la foto decide la placa.
#  · Vertical (alto/ancho desde VERTICAL_MIN, las 9:16): ENTERA contra el margen izquierdo, a todo el alto
#    de la placa; título, texto y pie, juntos en una columna a la derecha.
#  · Horizontal o cuadrada: de borde a borde, con su propio alto, y el texto debajo. Hasta FOTO_ANCHA_MAX
#    no se corta nada (una 4:3 entra entera); solo una cuadrada pierde algo arriba y abajo.
VERTICAL_MIN = 1.15
FOTO_ANCHA_MAX = 860
LAMINA_TEXTO_MIN = 30           # la letra más chica del texto de una lámina
FOTO_LATERAL_W = 740            # más ancha que esto, la columna de texto queda muy angosta


AFICHE_FRANJA = 170             # la franja del logo, arriba de un afiche apaisado
AFICHE_ALTO_MAX = 720           # lo más alto que va un afiche apaisado (un 3:2); uno más cuadrado se achica entero
FRANJA_AFICHE = (34, 34, 34)


def _es_vertical(foto) -> bool:
    return foto is not None and foto.height / foto.width >= VERTICAL_MIN


def _foto_ancha(foto, tope: int = FOTO_ANCHA_MAX) -> "Image.Image":
    """La foto horizontal o cuadrada de borde a borde, con su propio alto (hasta `tope`)."""
    return _encuadrar(foto, SLIDE_W, min(tope, FOTO_ANCHA_MAX, round(SLIDE_W * foto.height / foto.width)))


def _tope_lamina(canvas, volanta: str, titulo: str, texto: str, ancho: int) -> int:
    """El alto máximo de la foto de una lámina para que el texto entre ENTERO debajo (con la letra más
    chica): la lámina nunca corta el texto para agrandar la foto."""
    draw = ImageDraw.Draw(canvas)
    arriba = 10 + 52 + (60 if (volanta or "").strip() else 0)
    alto_tit = 0
    if (titulo or "").strip():
        _f, lt, lht = _medir_texto(draw, [(w, (0, 0, 0)) for w in titulo.split()], ancho, 230,
                                   lambda s_: _sans(s_, 700), max_size=44, min_size=44, salto=1.14,
                                   max_lineas=3, partir=_partir_titular)
        alto_tit = len(lt) * lht + round(lht * 0.25) + 34
    renglones = _partir_palabras(draw, [(w, (0, 0, 0)) for w in (texto or "").split()],
                                 _sans(LAMINA_TEXTO_MIN, 400), ancho)
    alto_txt = len(renglones) * round(LAMINA_TEXTO_MIN * 1.38)
    return SLIDE_H - 66 - 60 - arriba - alto_tit - alto_txt


CARRUSEL_MARGEN = 60
CARRUSEL_LOGO_ANCHO = 280       # logo «La Campaña / RADIO DEL CENTRO» arriba a la izquierda (era 350)
NARANJA_MARCA = (247, 127, 0)   # el naranja de la web (--naranja)

TEMAS_CARRUSEL = {
    "claro": {"fondo": (255, 255, 255), "texto": (18, 19, 22), "suave": (78, 82, 90),
              "acento": (226, 98, 12)},
    "grafito": {"fondo": (32, 34, 38), "texto": (255, 255, 255), "suave": (200, 202, 208),
                "acento": (239, 150, 60)},
    # 01/11/2026: tercer color intercalado, el naranja del isologo con la letra BLANCA. Los acentos
    # (filete, pestaña, volanta, número) van blancos; la flecha, naranja sobre su caja blanca; el
    # isologo, blanco.
    "naranja": {"fondo": (253, 133, 17), "texto": (255, 255, 255), "suave": (255, 241, 228),
                "acento": (255, 255, 255), "flecha": (253, 133, 17), "iso_blanco": True,
                "linea": (255, 196, 140)},
}


def _vfont(nombre: str, size: int, peso: int) -> ImageFont.FreeTypeFont:
    """Fuente variable de fonts/ con el peso pedido (en caché). Sin el archivo, la de siempre."""
    key = (nombre, size, peso)
    f = _vfont_cache.get(key)
    if f is None:
        try:
            f = ImageFont.truetype(str(FONTS_DIR / nombre), size)
            try:
                ejes = f.get_variation_axes()
                valores = [e.get("default", 0) for e in ejes]
                for i, e in enumerate(ejes):
                    n = e.get("name")
                    n = n.decode() if isinstance(n, bytes) else str(n)
                    if n.lower() in ("weight", "wght"):
                        valores[i] = max(e["minimum"], min(e["maximum"], peso))
                f.set_variation_by_axes(valores)
            except Exception:
                pass
        except OSError:
            f = _font(size, bold=peso >= 600)
        _vfont_cache[key] = f
    return f


def _angosta(size: int) -> ImageFont.FreeTypeFont:
    """Titulares en mayúsculas: Archivo Narrow Bold."""
    return _vfont("ArchivoNarrow-Variable.ttf", size, 700)


def _franklin(size: int, peso: int = 400) -> ImageFont.FreeTypeFont:
    return _vfont("LibreFranklin-Variable.ttf", size, peso)


def _sans(size: int, peso: int = 400) -> ImageFont.FreeTypeFont:
    """Google Sans, la letra de los REELS. Desde el 19/10/2026 también la de los carruseles (pedido del
    editor: «usá la misma tipografía que los reels, porque aparece todo el titular en mayúsculas»)."""
    return _vfont("GoogleSans-Variable.ttf", size, peso)


def _abrir_foto(photo_path) -> "Image.Image":
    """La foto derecha (respeta la rotación EXIF de los celulares)."""
    return ImageOps.exif_transpose(Image.open(photo_path)).convert("RGB")


def es_horizontal(photo_path) -> bool:
    try:
        with Image.open(photo_path) as im:
            w, h = ImageOps.exif_transpose(im).size
    except Exception:
        return True
    return w / max(1, h) >= HORIZONTAL_MIN


def estilos_carrusel(fotos: list) -> list:
    """Estilo de cada placa: las que tienen foto (horizontal, cuadrada o vertical) alternan "A", "B",
    "A"… en el orden en que aparecen; "C", solo las que no tienen foto (21/10/2026)."""
    estilos, n = [], 0
    for foto in fotos:
        if foto:
            estilos.append("AB"[n % 2])
            n += 1
        else:
            estilos.append("C")
    return estilos


def _partes_titular(volanta: str, titular: str) -> tuple:
    """(comienzo en naranja, resto) del titular en mayúsculas, como los de Infobae: la volanta
    si hay; si no, lo que va antes de «:»; si no, la primera frase hasta un corte natural
    (coma o «y», «tras», «con»…) cerca de la mitad. El texto no cambia, solo el color."""
    vol = (volanta or "").strip().rstrip(":.")
    tit = (titular or "").strip()
    if vol:
        return vol + ":", tit
    a, sep, b = tit.partition(":")
    if sep and a.strip() and b.strip() and len(a) <= 90:
        return a.strip() + ":", b.strip()
    pal = tit.split()
    if len(pal) < 5:
        return "", tit
    cortes = ("y", "e", "tras", "con", "que", "pero", "mientras", "aunque", "porque", "luego",
              "después", "antes", "ante", "para", "sin", "donde", "cuando")
    mejor = None
    for i in range(max(2, int(len(pal) * 0.3)), int(len(pal) * 0.7) + 1):
        if i >= len(pal):
            break
        if pal[i - 1].endswith(",") or pal[i].lower() in cortes:
            if mejor is None or abs(i - len(pal) / 2) < abs(mejor - len(pal) / 2):
                mejor = i
    if mejor is None:
        mejor = max(2, round(len(pal) * 0.45))
    return " ".join(pal[:mejor]), " ".join(pal[mejor:])


def _sin_dos_puntos(texto: str) -> str:
    """La volanta sin «:» (ni punto o guion) al final."""
    return (texto or "").strip().rstrip(":.;,-–— ").strip()


def _volanta_portada(volanta: str, titular: str) -> tuple:
    """(volanta, comienzo en color, resto) de la PORTADA del carrusel. Desde el 14/11/2026 (pedido del
    usuario: «que no vaya con dos puntos y que el tamaño sea más chico con respecto al título») la volanta
    va SOLA, en su renglón arriba del título, más chica y sin «:». Si no hay volanta pero el título arranca
    con «Algo: …», ese «Algo» hace de volanta. Si no hay ninguna de las dos, como antes: el comienzo del
    título en color, en el mismo renglón (ahí no hay dos puntos)."""
    vol = _sin_dos_puntos(volanta)
    tit = (titular or "").strip()
    if vol:
        return vol, "", tit
    a, sep, b = tit.partition(":")
    if sep and a.strip() and b.strip() and len(a) <= 90:
        b = b.strip()
        return _sin_dos_puntos(a), "", b[:1].upper() + b[1:]
    lead, resto = _partes_titular("", tit)
    return "", lead, resto


def _renglones_volanta(draw, vol: str, color, ancho: int, tope: int) -> tuple:
    """(fuente, renglones, interlínea) de la volanta: en mayúsculas, negrita, hasta 2 renglones y
    como mucho `tope` de cuerpo (siempre bastante más chica que el título)."""
    if not vol:
        return None, [], 0
    tope = max(22, tope)
    pv = [(w, color) for w in vol.upper().split()]
    negrita = lambda s_: _sans(s_, 700)                                                  # noqa: E731
    return _medir_texto(draw, pv, ancho, 2 * round(tope * 1.22), negrita, salto=1.22, max_lineas=2,
                        max_size=_tope_por_palabra(draw, pv, ancho, negrita, tope, 22), min_size=22)


def _partir_palabras(draw, palabras: list, font, max_w: int) -> list:
    """[(palabra, color)] → renglones [[(palabra, color)], …] que entran en max_w."""
    sp = draw.textlength(" ", font=font)
    lineas, actual, ancho = [], [], 0.0
    for w, c in palabras:
        lw = draw.textlength(w, font=font)
        if actual and ancho + sp + lw > max_w:
            lineas.append(actual)
            actual, ancho = [], 0.0
        ancho += (sp if actual else 0) + lw
        actual.append((w, c))
    if actual:
        lineas.append(actual)
    return lineas


# Palabras que no conviene dejar al final de un renglón de título.
_CONECTORES = {"a", "al", "de", "del", "e", "el", "en", "la", "las", "lo", "los", "o", "por", "que", "se",
               "su", "sus", "u", "un", "una", "y", "con", "para", "sin", "tras", "·"}


def _equilibrar(draw, seg: list, font, max_w: int) -> list:
    """Parte un tramo de título en renglones de largo parejo, sin una palabra suelta en el último.
    Prueba con los renglones justos; si así queda una palabra suelta, con uno más."""
    n = len(seg)
    sp = draw.textlength(" ", font=font)
    anchos = [draw.textlength(w, font=font) for w, _c in seg]

    def medida(i, j):
        return sum(anchos[i:j]) + sp * (j - i - 1)

    k0 = len(_partir_palabras(draw, seg, font, max_w))
    mejor = None
    for k in (k0, k0 + 1):
        if k > n:
            break
        ideal = medida(0, n) / k
        costo = {(0, 0): (0.0, None)}
        for lineas in range(1, k + 1):
            for j in range(lineas, n + 1):
                for i in range(lineas - 1, j):
                    previo = costo.get((i, lineas - 1))
                    w = medida(i, j)
                    if previo is None or (w > max_w and j - i > 1):
                        continue
                    c = previo[0] + (ideal - w) ** 2
                    if j < n and seg[j - 1][0] != "·" and seg[j - 1][0].strip(",.").lower() in _CONECTORES:
                        c += (max_w * 0.2) ** 2
                    if (j, lineas) not in costo or c < costo[(j, lineas)][0]:
                        costo[(j, lineas)] = (c, i)
        if (n, k) not in costo:
            continue
        cortes, j = [], n
        for lineas in range(k, 0, -1):
            i = costo[(j, lineas)][1]
            cortes.append(seg[i:j])
            j = i
        renglones = cortes[::-1]
        suelta = len(renglones[-1]) == 1 and n > 1
        if mejor is None or not suelta:
            mejor = renglones
        if not suelta:
            break
    return mejor or _partir_palabras(draw, seg, font, max_w)


def _desparejo(draw, lineas: list, font) -> float:
    """Cuánto difieren los largos de los renglones (0 = iguales). El renglón que termina en «:» no
    cuenta: va solo a propósito."""
    medidas = [draw.textlength(" ".join(w for w, _c in r), font=font) for r in lineas
               if not r[-1][0].endswith(":")]
    return (max(medidas) - min(medidas)) / max(medidas) if len(medidas) > 1 else 0.0


def _partir_titular(draw, palabras: list, font, max_w: int) -> list:
    """Los renglones de un TÍTULO (pedido del usuario, 3/11/2026): después de una frase que termina en
    «:» se baja de renglón, y cada tramo se reparte en renglones parejos (`_equilibrar`)."""
    tramos, actual = [], []
    for w, c in palabras:
        actual.append((w, c))
        if w.endswith(":"):
            tramos.append(actual)
            actual = []
    if actual:
        tramos.append(actual)
    lineas = []
    for tramo in tramos:
        lineas += _equilibrar(draw, tramo, font, max_w)
    return lineas


def _medir_texto(draw, palabras: list, max_w: int, max_h: int, fuente, *, max_size: int,
                 min_size: int, salto: float, max_lineas: int = 0, partir=None) -> tuple:
    """(fuente, renglones, interlínea) con el cuerpo más grande que entra en max_w × max_h.
    Si ni con el mínimo entra, corta con «…». `partir`: cómo se arman los renglones (los títulos,
    `_partir_titular`)."""
    titular = partir is _partir_titular
    partir = partir or _partir_palabras
    opciones = []
    for size in range(max_size, min_size - 1, -2):
        f = fuente(size)
        lineas = partir(draw, palabras, f, max_w)
        lh = round(size * salto)
        if len(lineas) * lh <= max_h and (not max_lineas or len(lineas) <= max_lineas):
            if not titular:
                return f, lineas, lh
            # Un título prefiere una letra algo más chica si con ella los renglones quedan parejos, sin
            # un conector solo en un renglón («de», «y»), pero sin achicarse hasta dejar la placa vacía.
            if any(not o[0] for o in opciones) and len(lineas) * lh < max_h * 0.55:
                break
            suelto = any(len(r) == 1 and r[0][0].lower() in _CONECTORES for r in lineas)
            desparejo = _desparejo(draw, lineas, f)
            if not suelto and desparejo <= 0.28:
                return f, lineas, lh
            opciones.append((suelto, desparejo, -size, f, lineas, lh))
    if opciones:
        return min(opciones, key=lambda o: o[:3])[3:]
    f = fuente(min_size)
    lh = round(min_size * salto)
    lineas = partir(draw, palabras, f, max_w)
    tope = max(1, min(max_lineas or 99, max_h // lh))
    if len(lineas) > tope:
        lineas = lineas[:tope]
        w, c = lineas[-1][-1]
        lineas[-1][-1] = (w.rstrip(" .,;:") + "…", c)
    return f, lineas, lh


def _alto_mayus(font) -> int:
    b = font.getbbox("H", anchor="ls")
    return -b[1]


def _dibujar_renglones(draw, x: int, y_top: int, lineas: list, font, lh: int) -> int:
    """Dibuja los renglones con la cima de las mayúsculas en y_top. Devuelve la línea de base
    del último renglón."""
    sp = draw.textlength(" ", font=font)
    base = y_top + _alto_mayus(font)
    for i, ln in enumerate(lineas):
        if i:
            base += lh
        xx = x
        for w, c in ln:
            draw.text((xx, base), w, font=font, fill=c, anchor="ls")
            xx += draw.textlength(w, font=font) + sp
    return base


def _con_sombra(canvas, im, x: int, y: int, blur: int = 6, fuerza: float = 0.55) -> None:
    """Pega un RGBA con una sombra suave debajo (se lee sobre cualquier foto)."""
    sombra = im.getchannel("A").filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * fuerza))
    canvas.paste((0, 0, 0), (x, y + 2), sombra)
    canvas.paste(im, (x, y), im)


_lockup_cache: dict = {}


def _lockup_marca(ancho: int) -> "Image.Image":
    """El logo del carrusel: «La Campaña» (el logo del diario, en blanco) y debajo
    «RADIO DEL CENTRO» en naranja, espaciado hasta el mismo ancho."""
    if ancho in _lockup_cache:
        return _lockup_cache[ancho]
    global _logo_cache
    if _logo_cache is None:
        try:
            _logo_cache = Image.open(LOGO_PATH).convert("RGBA")
        except Exception as e:
            logger.warning(f"No se pudo cargar el logo ({LOGO_PATH}): {e}")
            _logo_cache = False
    medir = ImageDraw.Draw(Image.new("L", (1, 1)))
    if _logo_cache:
        mh = max(1, round(_logo_cache.height * ancho / _logo_cache.width))
        alfa = _logo_cache.resize((ancho, mh), Image.LANCZOS).getchannel("A")
        arriba = Image.new("RGBA", (ancho, mh), (255, 255, 255, 0))
        arriba.putalpha(alfa)
    else:
        fl = _franklin(round(ancho * 0.13), 900)
        mh = _alto_mayus(fl) + 4
        arriba = Image.new("RGBA", (ancho, mh), (255, 255, 255, 0))
        ImageDraw.Draw(arriba).text((0, mh - 2), "LA CAMPAÑA", font=fl, fill=(255, 255, 255), anchor="ls")

    sub = "RADIO DEL CENTRO"
    size = max(10, round(ancho * 0.075))
    while size > 10 and medir.textlength(sub, font=_franklin(size, 800)) > ancho * 0.88:
        size -= 1
    f = _franklin(size, 800)
    anchos = [medir.textlength(ch, font=f) for ch in sub]
    track = (ancho - sum(anchos)) / (len(sub) - 1)
    gap = round(mh * 0.22)
    alto = mh + gap + _alto_mayus(f)
    lock = Image.new("RGBA", (ancho, alto), (0, 0, 0, 0))
    lock.paste(arriba, (0, 0), arriba)
    d = ImageDraw.Draw(lock)
    x = 0.0
    for ch, aw in zip(sub, anchos):
        d.text((x, alto), ch, font=f, fill=NARANJA_MARCA, anchor="ls")
        x += aw + track
    _lockup_cache[ancho] = lock
    return lock


def _cabecera_carrusel(canvas, iso_blanco: bool = False, velo: bool = True) -> int:
    """Velo arriba + logo a la izquierda + isologo a la derecha. Devuelve la y donde terminan.
    `iso_blanco` (placa naranja sin foto): isologo blanco y sin el velo, que ensucia el naranja."""
    if velo and not iso_blanco:
        _grad_overlay(canvas, 0, 280, (0, 0, 0), 170, 0, gamma=1.2)
    m, y = CARRUSEL_MARGEN, 46
    # 11/12/2026, pedido del usuario: el logo de arriba a la izquierda un poco más chico (350 → 280).
    # El isologo de la derecha y el espacio de la cabecera quedan como antes (medidos con el de 350),
    # y el logo se centra a la altura del isologo.
    alto = _lockup_marca(350).height
    lock = _lockup_marca(CARRUSEL_LOGO_ANCHO)
    _con_sombra(canvas, lock, m, y + (alto - lock.height) // 2)
    iso = _iso(not iso_blanco)
    if iso:
        ih = round(alto * 1.2)
        iw = max(1, round(iso.width * ih / iso.height))
        im = iso.resize((iw, ih), Image.LANCZOS)
        _con_sombra(canvas, im, canvas.width - m - iw, y + (alto - ih) // 2)
    return y + round(alto * 1.2)


def _caja_flecha(lado: int, fondo, color) -> "Image.Image":
    """Cuadrado redondeado con una flecha → (dibujado al cuádruple y achicado: bordes suaves)."""
    L = lado * 4
    im = Image.new("RGBA", (L, L), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, L - 1, L - 1), radius=round(L * 0.14), fill=fondo)
    w = round(L * 0.085)
    d.line([(L * 0.26, L * 0.5), (L * 0.70, L * 0.5)], fill=color, width=w)
    d.line([(L * 0.50, L * 0.30), (L * 0.71, L * 0.5), (L * 0.50, L * 0.70)], fill=color, width=w,
           joint="curve")
    return im.resize((lado, lado), Image.LANCZOS)


def _pie_carrusel(canvas, draw, tema: dict, x0: int, x1: int, y_centro: int, idx, total,
                  site_url: str, color_sitio=None) -> None:
    """A la izquierda, «Deslizá y seguí leyendo» si hay otra placa (pedido del editor, 19/10/2026: que el
    lector sepa que el carrusel sigue y retenerlo) o, en la última, «Seguí leyendo en la web»; número de
    la placa y flecha (si hay otra) a la derecha, todo centrado en y_centro."""
    lado = 58
    derecha = x1
    if idx and total and idx < total:
        fl = _caja_flecha(lado, tema["acento"], tema.get("flecha", (255, 255, 255)))
        canvas.paste(fl, (derecha - lado, y_centro - lado // 2), fl)
        derecha -= lado + 14
    if idx:
        fn = _sans(48, 700)
        num = f"{idx:02d}"
        draw.text((derecha, y_centro), num, font=fn, fill=tema["acento"], anchor="rm")
        derecha -= round(draw.textlength(num, font=fn)) + 28
    if idx and total and idx < total:
        fd = _sans(32, 700)
        texto = "Deslizá y seguí leyendo"
        if draw.textlength(texto, font=fd) > derecha - x0:
            fd = _sans(26, 700)
        draw.text((x0, y_centro), texto, font=fd, fill=tema["acento"], anchor="lm")
    elif site_url:
        fs = _sans(26, 600)
        texto = f"Seguí leyendo en {site_url}"
        if draw.textlength(texto, font=fs) > derecha - x0:
            texto = site_url
        if draw.textlength(texto, font=fs) <= derecha - x0:
            draw.text((x0, y_centro), texto, font=fs, fill=color_sitio or tema["suave"], anchor="lm")


def _zona_caja(caras: list, alto_caja: int, y_min: int, y_max: int) -> tuple:
    """(y de arriba de la caja, cuánto tapa): abajo si no tapa ninguna cara; si no, arriba
    (debajo de los logos); si tapa en los dos lados, donde tape menos."""
    def tapa(y0):
        y1 = y0 + alto_caja
        total = 0
        for (fx, fy, fw, fh) in caras:
            c0, c1 = fy - fh * 0.35, fy + fh * 1.15      # pelo arriba, mentón abajo
            total += max(0, min(y1, c1) - max(y0, c0)) * fw
        return total
    abajo, arriba = y_max - alto_caja, y_min
    ta, tb = tapa(abajo), tapa(arriba)
    if ta == 0 or ta <= tb:
        return abajo, ta
    return arriba, tb


def compose_carrusel_slide(photo_path, volanta: str, titular: str, bajada: str = "",
                           site_url: str = "", idx: int | None = None, total: int | None = None,
                           *, tema: str = "claro", estilo: str | None = None, leyenda: str = "",
                           afiche: bool = False) -> Path:
    """Placa 4:5 del carrusel, estilo portal (ver el bloque de arriba). `afiche` (16/12/2026): la imagen es un
    afiche apaisado; va entera DEBAJO de la franja del logo, que si no le tapa el texto. `leyenda`: el crédito de la foto,
    chico, sobre ella («Imagen generada con IA», «Foto: INTA»). `estilo`: "A", "B" o
    "C"; sin estilo, "A" si hay foto (de cualquier forma) y "C" si no hay (el que alterna es el
    que llama, con estilos_carrusel)."""
    t = TEMAS_CARRUSEL.get(tema, TEMAS_CARRUSEL["claro"])
    if estilo not in ("A", "B", "C"):
        estilo = "A" if photo_path else "C"
    canvas = Image.new("RGB", (SLIDE_W, SLIDE_H), t["fondo"])
    foto = None
    if photo_path:
        try:
            foto = _abrir_foto(photo_path)
        except Exception as e:
            logger.warning(f"No se pudo abrir la foto del slide {getattr(photo_path, 'name', photo_path)}: {e}")
    m = CARRUSEL_MARGEN
    ancho = SLIDE_W - 2 * m
    draw = ImageDraw.Draw(canvas)
    vol, lead, resto = _volanta_portada(volanta, titular)
    # Como en los reels: Google Sans y el titular tal como se escribe (antes, todo en mayúsculas).
    mayus = [(w, t["acento"]) for w in lead.split()] + [(w, t["texto"]) for w in resto.split()]
    _titulo = lambda s_: _sans(s_, 700)                                                  # noqa: E731

    if _es_vertical(foto) and estilo in ("A", "B") and not _recorte_activo():
        return _placa_lateral(foto, t, vol, lead, resto, titular, bajada, site_url, idx, total, leyenda,
                              portada=True)

    # El afiche apaisado: la franja con el logo arriba, el afiche entero debajo y el titular como siempre.
    sube = 0
    if afiche and foto is not None and foto.width / foto.height >= HORIZONTAL_MIN:
        estilo, sube = "A", AFICHE_FRANJA
        canvas.paste(FRANJA_AFICHE, (0, 0, SLIDE_W, sube))
        foto_h = round(SLIDE_W * foto.height / foto.width)
        entera = foto.resize((SLIDE_W, foto_h), Image.LANCZOS)
        if foto_h > AFICHE_ALTO_MAX:              # casi cuadrado: un poco más chico, para que el titular tenga lugar
            entera, foto_h = _entera(foto, SLIDE_W, AFICHE_ALTO_MAX), AFICHE_ALTO_MAX
        canvas.paste(entera, (0, sube))
        foto_h += sube

    if estilo in ("A", "B"):
        if sube:
            pass
        elif foto is not None and not _recorte_activo():
            foto_h = min(FOTO_ANCHA_MAX, round(SLIDE_W * foto.height / foto.width))
        elif _recorte_activo():
            if estilo == "A":
                alto = round(SLIDE_W * foto.height / foto.width) if foto is not None else FOTO_A_H[1]
                foto_h = max(FOTO_A_H[0], min(FOTO_A_H[1], alto))
            else:
                foto_h = FOTO_B_H
        else:
            foto_h = _alto_foto(foto, FOTO_A_H[1] if estilo == "A" else FOTO_B_H)
        if foto is not None:
            if not sube:
                canvas.paste(_encuadrar(foto, SLIDE_W, foto_h) if _recorte_activo() else _foto_ancha(foto), (0, 0))
            _leyenda_foto(canvas, leyenda, SLIDE_W, foto_h)
        _cabecera_carrusel(canvas, velo=not sube)
        draw = ImageDraw.Draw(canvas)
        pie_y = SLIDE_H - 66
        if estilo == "A":
            draw.rectangle((0, foto_h, SLIDE_W, foto_h + 10), fill=t["acento"])
            y0 = foto_h + 10 + 52
            libre = pie_y - 60 - y0
            fv, lv, lhv = _renglones_volanta(draw, vol, t["acento"], ancho, 40)
            alto_vol = (len(lv) * lhv + 16) if lv else 0
            f, lineas, lh = _medir_texto(draw, mayus, ancho, libre - alto_vol, _titulo,
                                         max_size=92, min_size=50, salto=1.06, partir=_partir_titular)
            if lv:
                # La volanta, como mucho la mitad del cuerpo del título.
                fv, lv, lhv = _renglones_volanta(draw, vol, t["acento"], ancho, min(40, round(f.size * 0.5)))
                alto_vol = len(lv) * lhv + 16
            # La volanta y el título centrados en el espacio libre entre la foto y el pie.
            y0 += max(0, (libre - alto_vol - len(lineas) * lh) // 2)
            if lv:
                _dibujar_renglones(draw, m, y0, lv, fv, lhv)
                y0 += alto_vol
            _dibujar_renglones(draw, m, y0, lineas, f, lh)
        else:
            draw.rectangle((m, foto_h - 30, m + 330, foto_h), fill=t["acento"])
            y = foto_h + 50
            fv, lv, lhv = _renglones_volanta(draw, vol, t["acento"], ancho, 32)
            if lv:
                y = _dibujar_renglones(draw, m, y, lv, fv, lhv) + 34
            alto_libre = pie_y - 56 - y
            baj = (bajada or "").strip()
            alto_tit = round(alto_libre * 0.55) if baj else alto_libre
            ft, lt, lht = _medir_texto(draw, [(w, t["texto"]) for w in f"{lead} {resto}".split()], ancho,
                                       alto_tit, lambda s: _sans(s, 700), max_size=72 if baj else 100,
                                       min_size=42, salto=1.14, max_lineas=5, partir=_partir_titular)
            base = _dibujar_renglones(draw, m, y, lt, ft, lht)
            if baj:
                y_baj = base + round(lht * 0.25) + 34
                fb_alto = pie_y - 56 - y_baj
                if fb_alto >= 40:
                    fb, lb, lhb = _medir_texto(draw, [(w, t["texto"]) for w in baj.split()], ancho, fb_alto,
                                               lambda s: _sans(s, 400), max_size=40, min_size=34,
                                               salto=1.35)
                    _dibujar_renglones(draw, m, y_baj, lb, fb, lhb)
        _pie_carrusel(canvas, draw, t, m, SLIDE_W - m, pie_y, idx, total, site_url)
        return _save(canvas, "carrusel_" + _safe_stem(titular or volanta, "nota"))

    # --- Estilo C: foto a sangre + caja semitransparente que no tapa caras ---
    if foto is not None:
        canvas.paste(_encuadrar(foto, SLIDE_W, SLIDE_H), (0, 0))
    caras = _detect_faces(canvas) if foto is not None else []
    tope_logos = _cabecera_carrusel(canvas, iso_blanco=foto is None and t.get("iso_blanco", False)) + 34
    draw = ImageDraw.Draw(canvas)
    pad, fila_pie = 40, 58
    bx0, bx1 = m - 14, SLIDE_W - m + 14
    y_max = SLIDE_H - 50
    # El cuerpo más grande con el que la caja no tapa ninguna cara (abajo o arriba); si con
    # ninguno se puede, el que menos tapa.
    eleccion = None
    cuerpos = list(range(84, 45, -4))
    for size in cuerpos:
        f, lineas, lh = _medir_texto(draw, mayus, bx1 - bx0 - 2 * pad, 6 * round(size * 1.06), _titulo,
                                     max_size=size, min_size=size, salto=1.06, max_lineas=6)
        if lineas and lineas[-1][-1][0].endswith("…") and size != cuerpos[-1]:
            continue                                  # no entra en 6 renglones: más chico
        fv, lv, lhv = _renglones_volanta(draw, vol, t["acento"], bx1 - bx0 - 2 * pad, min(36, round(size * 0.5)))
        alto_vol = (len(lv) * lhv + 14) if lv else 0
        alto_caja = pad + alto_vol + _alto_mayus(f) + (len(lineas) - 1) * lh + 34 + fila_pie + pad - 6
        y_caja, tapa = _zona_caja(caras, alto_caja, tope_logos, y_max)
        if eleccion is None or tapa < eleccion[0]:
            eleccion = (tapa, f, lineas, lh, alto_caja, y_caja, fv, lv, lhv, alto_vol)
        if tapa == 0:
            break
    _, f, lineas, lh, alto_caja, by0, fv, lv, lhv, alto_vol = eleccion
    by1 = by0 + alto_caja
    zona = canvas.crop((bx0, by0, bx1, by1)).filter(ImageFilter.GaussianBlur(10))
    zona = Image.blend(zona, Image.new("RGB", zona.size, t["fondo"]), 0.80)
    mascara = Image.new("L", zona.size, 0)
    ImageDraw.Draw(mascara).rounded_rectangle((0, 0, zona.width - 1, zona.height - 1), radius=18, fill=255)
    canvas.paste(zona, (bx0, by0), mascara)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((bx0 + pad, by0, bx0 + pad + 200, by0 + 9), fill=t["acento"])
    if lv:
        _dibujar_renglones(draw, bx0 + pad, by0 + pad, lv, fv, lhv)
    _dibujar_renglones(draw, bx0 + pad, by0 + pad + alto_vol, lineas, f, lh)
    _pie_carrusel(canvas, draw, t, bx0 + pad, bx1 - pad, by1 - pad - fila_pie // 2 + 6, idx, total,
                  site_url, color_sitio=t["texto"])
    return _save(canvas, "carrusel_" + _safe_stem(titular or volanta, "nota"))


PORTADA_BLOQUE_LOGO = 146
PORTADA_BLOQUE_FOTO_H = (640, 540)      # la foto más alta con la que la lista todavía se lee bien


def _fila_de(w: int, g: int) -> list:
    a = (w - g) // 2
    return [(0, 0, a, 0), (a + g, 0, w - g - a, 0)]


def _repartos_mosaico(n: int, w: int, h: int, g: int):
    """Las maneras de partir un cuadro de w × h en n lugares (x, y, ancho, alto), con un filete de g entre ellos."""
    cortes = [c / 100 for c in range(34, 68, 3)]

    def fila(y, alto, c):
        a = round((w - g) * c)
        return [(0, y, a, alto), (a + g, y, w - g - a, alto)]
    for c in cortes:
        a, b = round((w - g) * c), round((h - g) * c)
        if n == 2:
            yield fila(0, h, c)
        elif n == 3:
            for d in cortes:
                e = round((h - g) * d)
                yield [(0, 0, a, h), (a + g, 0, w - g - a, e), (a + g, e + g, w - g - a, h - g - e)]
                yield [(0, 0, w, b)] + fila(b + g, h - g - b, d)
        elif 0.4 <= c <= 0.6:
            for d in cortes[::2]:
                for e in cortes[::2]:
                    yield fila(0, b, d) + fila(b + g, h - g - b, e)
                # una vertical a todo el alto y, al lado, una arriba y dos abajo
                x = round((w - g) * (d - 0.06))
                yield [(0, 0, x, h), (x + g, 0, w - g - x, b)] + [(x + g + k, b + g, a_, h - g - b) for k, _y, a_, _h in
                                                                 _fila_de(w - g - x, g)]


def _mosaico_bloque(fotos: list, w: int, h: int) -> "Image.Image":
    """De 2 a 4 fotos en un cuadro de w × h separadas por un filete blanco. Se elige el reparto en el que cada foto ocupa
    un lugar de su misma forma: así casi no se recorta nada. La que igual perdería mucho va entera."""
    from itertools import permutations
    from math import log
    g, fotos = 8, list(fotos)[:4]
    formas = [f.width / f.height for f in fotos]

    def queda(forma, caja):
        r = caja[2] / caja[3]
        return min(forma, r) / max(forma, r)
    mejor = None
    for cajas in _repartos_mosaico(len(fotos), w, h, g):
        if min(c[2] for c in cajas) < 300 or min(c[3] for c in cajas) < 190:
            continue
        desparejo = 0.05 * log(max(c[2] * c[3] for c in cajas) / min(c[2] * c[3] for c in cajas))
        for orden in permutations(range(len(fotos))):
            # Al cuadrado: mejor recortar un poco cada una que arruinar una sola.
            nota = -sum(log(queda(formas[k], c)) ** 2 for k, c in zip(orden, cajas)) - desparejo
            if mejor is None or nota > mejor[0]:
                mejor = (nota, orden, cajas)
    lienzo = Image.new("RGB", (w, h), (255, 255, 255))
    for k, c in zip(mejor[1], mejor[2]):
        lienzo.paste((_encuadrar if queda(formas[k], c) >= 0.55 else _entera)(fotos[k], c[2], c[3]), c[:2])
    return lienzo


def compose_portada_bloque(photo_path, categoria: str, titulares: list, site_url: str = "", idx: int = 1,
                           total: int = 1) -> Path:
    """La PORTADA de los carruseles de la mañana por categoría (31/12/2026, carruseles_categoria.py): la foto de una de
    las notas (o, si viene una lista, el mosaico con las de todas) con los logos, la franja naranja con la categoría y
    la lista numerada de las noticias del bloque. La letra de la lista es la más grande con la que entran todas enteras."""
    t, m = TEMAS_CARRUSEL["claro"], CARRUSEL_MARGEN
    canvas = Image.new("RGB", (SLIDE_W, SLIDE_H), t["fondo"])
    draw = ImageDraw.Draw(canvas)
    rutas = list(photo_path) if isinstance(photo_path, (list, tuple)) else [photo_path]
    fotos = [_abrir_foto(r) for r in rutas]
    varias = len(fotos) > 1
    franja, pie_y, sangria = 116 if varias else 150, SLIDE_H - 66, 76
    ancho = SLIDE_W - 2 * m - sangria
    for y0 in ((690, 640, 590) if varias else PORTADA_BLOQUE_FOTO_H):
        arriba = y0 + franja + 36
        libre = pie_y - 50 - arriba
        for size in range(46, 25, -1):
            f, lh = _sans(size, 600), round(size * 1.2)
            bloques = [_partir_palabras(draw, [(w, t["texto"]) for w in tit.split()], f, ancho) for tit in titulares]
            hueco = round(size * 0.85)
            alto = sum(len(b) * lh for b in bloques) + hueco * (len(bloques) - 1)
            if alto <= libre:
                break
        if size >= 38:
            break
    if varias:                                               # el logo va en su franja: no tapa ninguna foto
        canvas.paste(FRANJA_AFICHE, (0, 0, SLIDE_W, PORTADA_BLOQUE_LOGO))
        canvas.paste(_mosaico_bloque(fotos, SLIDE_W, y0 - PORTADA_BLOQUE_LOGO), (0, PORTADA_BLOQUE_LOGO))
    else:
        canvas.paste(_entera(fotos[0], SLIDE_W, y0), (0, 0))      # entera: recortada cortaba cabezas
    _cabecera_carrusel(canvas, velo=not varias)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, y0, SLIDE_W, y0 + franja), fill=TEMAS_CARRUSEL["naranja"]["fondo"])
    grande = 72 if varias else 80
    while grande > 40 and draw.textlength(categoria, font=_sans(grande, 700)) > SLIDE_W - 2 * m:
        grande -= 2
    draw.text((m, y0 + franja // 2), categoria, font=_sans(grande, 700), fill=(255, 255, 255), anchor="lm")
    y = arriba + min(40, (libre - alto) // 2 if libre > alto else 0)
    for i, b in enumerate(bloques, 1):
        draw.text((m, y), str(i), font=_sans(round(size * 1.35), 700), fill=t["acento"])
        for renglon in b:
            draw.text((m + sangria, y), " ".join(w for w, _c in renglon), font=f, fill=t["texto"])
            y += lh
        if i < len(bloques):
            draw.line((m + sangria, y + hueco // 2, SLIDE_W - m, y + hueco // 2), fill=(225, 225, 228), width=2)
        y += hueco
    _pie_carrusel(canvas, draw, t, m, SLIDE_W - m, pie_y, idx, total, site_url)
    return _save(canvas, "portada_bloque_" + _safe_stem(categoria, "bloque"))


def compose_lamina_carrusel(photo_path, volanta: str, titulo: str, texto: str, site_url: str = "",
                            idx: int | None = None, total: int | None = None, *, tema: str = "claro",
                            afiche: bool = False) -> Path:
    """Una LÁMINA del carrusel EXPLICATIVO de cada nota local (pedido del usuario 2026-10-18: las notas
    del carrusel de las 10 salen una por una, cada una como carrusel explicativo). 4:5, misma estética
    que la portada (compose_carrusel_slide, estilo B): la foto de la nota arriba con los logos, la
    franja naranja, la volanta, el título de la lámina y el texto; abajo «Seguí leyendo en…», el número
    y la flecha si hay otra. Sin foto, el texto ocupa todo el alto. `afiche` (16/12/2026): la imagen es un afiche
    apaisado; va entero debajo de la franja del logo, como en la portada."""
    t = TEMAS_CARRUSEL.get(tema, TEMAS_CARRUSEL["claro"])
    canvas = Image.new("RGB", (SLIDE_W, SLIDE_H), t["fondo"])
    m = CARRUSEL_MARGEN
    ancho = SLIDE_W - 2 * m
    foto = None
    if photo_path:
        try:
            foto = _abrir_foto(photo_path)
        except Exception as e:
            logger.warning(f"No se pudo abrir la foto de la lámina: {e}")
    if foto is None:
        return _lamina_solo_texto(volanta, titulo, texto, site_url, idx, total, t)
    if _es_vertical(foto) and not _recorte_activo():
        return _placa_lateral(foto, t, volanta, "", titulo, titulo, texto, site_url, idx, total)
    afiche = afiche and foto.width / foto.height >= HORIZONTAL_MIN
    if afiche:
        propio = round(SLIDE_W * foto.height / foto.width)
        alto = min(propio, AFICHE_ALTO_MAX, max(360, _tope_lamina(canvas, volanta, titulo, texto, ancho) - AFICHE_FRANJA))
        canvas.paste(FRANJA_AFICHE, (0, 0, SLIDE_W, AFICHE_FRANJA))
        canvas.paste(_entera(foto, SLIDE_W, alto), (0, AFICHE_FRANJA))
        foto_h = AFICHE_FRANJA + alto
    elif _recorte_activo():
        foto_h = FOTO_LAMINA_H
        canvas.paste(_encuadrar(foto, SLIDE_W, foto_h), (0, 0))
    else:
        ancha = _foto_ancha(foto, _tope_lamina(canvas, volanta, titulo, texto, ancho))
        foto_h = ancha.height
        canvas.paste(ancha, (0, 0))
    if foto is not None:
        _cabecera_carrusel(canvas, velo=not afiche)
    draw = ImageDraw.Draw(canvas)
    if foto is not None:
        draw.rectangle((0, foto_h, SLIDE_W, foto_h + 10), fill=t["acento"])
        y = foto_h + 10 + 52
    else:
        draw.rectangle((m, 70, m + 200, 79), fill=t["acento"])
        y = 130
    vol = _sin_dos_puntos(volanta).upper()
    if vol:
        fv = _sans(30, 700)
        draw.text((m, y), vol, font=fv, fill=t["acento"], anchor="lt")
        y += 30 + 30
    pie_y = SLIDE_H - 66
    titulo = (titulo or "").strip()
    if titulo:
        ft, lt, lht = _medir_texto(draw, [(w, t["texto"]) for w in titulo.split()], ancho, 230,
                                   lambda s_: _sans(s_, 700), max_size=64 if foto_h <= 650 else 44,
                                   min_size=44, salto=1.14, max_lineas=3, partir=_partir_titular)
        y = _dibujar_renglones(draw, m, y, lt, ft, lht) + round(lht * 0.25) + 34
    alto = pie_y - 60 - y
    if alto >= 40 and (texto or "").strip():
        fx, lx, lhx = _medir_texto(draw, [(w, t["suave"]) for w in texto.split()], ancho, alto,
                                   lambda s_: _sans(s_, 400), max_size=52, min_size=LAMINA_TEXTO_MIN, salto=1.38)
        _dibujar_renglones(draw, m, y, lx, fx, lhx)
    _pie_carrusel(canvas, draw, t, m, SLIDE_W - m, pie_y, idx, total, site_url)
    return _save(canvas, f"lamina_{_safe_stem(titulo or volanta, 'nota')}_{idx or 0:02d}")


def _tope_por_palabra(draw, palabras: list, ancho: int, fuente, tope: int, minimo: int) -> int:
    """El cuerpo más grande en el que la palabra más larga entra en la columna."""
    for size in range(tope, minimo - 1, -2):
        f = fuente(size)
        if all(draw.textlength(w, font=f) <= ancho for w, _c in palabras):
            return size
    return minimo


def _pie_columna(canvas, draw, t: dict, x0: int, x1: int, idx, total, site_url: str) -> int:
    """El pie de la placa vertical, dentro de la columna de texto: arriba «Deslizá y seguí leyendo» (o,
    en la última, el sitio) y abajo el número y la flecha. Devuelve la y donde empieza."""
    y1 = SLIDE_H - 40
    lado = 54
    y_fila = y1 - lado // 2
    derecha = x1
    if idx and total and idx < total:
        fl = _caja_flecha(lado, t["acento"], t.get("flecha", (255, 255, 255)))
        canvas.paste(fl, (derecha - lado, y_fila - lado // 2), fl)
        derecha -= lado + 12
    if idx:
        draw.text((derecha, y_fila), f"{idx:02d}", font=_sans(44, 700), fill=t["acento"], anchor="rm")
    otra = bool(idx and total and idx < total)
    renglones = ["Deslizá y seguí leyendo"] if otra else ["Seguí leyendo en", site_url] if site_url else []
    color = t["acento"] if otra else t["suave"]
    y = y1 - lado - 14
    for texto in reversed(renglones):
        size = 28
        while size > 18 and draw.textlength(texto, font=_sans(size, 700 if otra else 600)) > x1 - x0:
            size -= 1
        f = _sans(size, 700 if otra else 600)
        draw.text((x0, y), texto, font=f, fill=color, anchor="ls")
        y -= size + 10
    return y


def _leyenda_foto(canvas, texto: str, x1: int, y1: int) -> None:
    """El crédito de la foto, chico y sobre una píldora oscura, en el rincón (x1, y1) de abajo a la derecha."""
    if not texto:
        return
    f = _sans(22, 500)
    w = ImageDraw.Draw(canvas).textlength(texto, font=f)
    caja = Image.new("RGBA", (round(w) + 28, 38), (0, 0, 0, 0))
    d = ImageDraw.Draw(caja)
    d.rounded_rectangle((0, 0, caja.width - 1, 37), radius=19, fill=(0, 0, 0, 150))
    d.text((14, 19), texto, font=f, fill=(240, 240, 240, 255), anchor="lm")
    canvas.paste(caja, (x1 - 24 - caja.width, y1 - 16 - caja.height), caja)


def _placa_lateral(foto, t: dict, volanta: str, lead: str, resto: str, titulo: str, texto: str,
                   site_url: str, idx, total, leyenda: str = "", portada: bool = False) -> Path:
    """Placa de una foto VERTICAL: la foto entera contra el margen izquierdo, a todo el alto, y la columna
    de la derecha con el título, el texto y el pie. `lead` + `resto` es el título (la portada lleva el
    comienzo en color y `volanta` vacía; la lámina, al revés). Si la foto no llena el alto (una 3:4), los
    bordes de arriba y abajo se rellenan con ella misma desenfocada, sin cortarla."""
    ancho_f = min(FOTO_LATERAL_W, round(SLIDE_H * foto.width / foto.height))
    canvas = Image.new("RGB", (SLIDE_W, SLIDE_H), t["fondo"])
    cuadro = _entera(foto, ancho_f, SLIDE_H, brillo=0.9)
    _grad_overlay(cuadro, 0, 240, (0, 0, 0), 170, 0, gamma=1.2)
    _con_sombra(cuadro, _lockup_marca(350), CARRUSEL_MARGEN, 46)
    canvas.paste(cuadro, (0, 0))
    _leyenda_foto(canvas, leyenda, ancho_f, SLIDE_H)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((ancho_f, 0, ancho_f + 9, SLIDE_H), fill=t["acento"])

    x0, x1 = ancho_f + 9 + 28, SLIDE_W - 28
    col = x1 - x0
    iso_h = 76
    iso = _iso(not t.get("iso_blanco"))
    if iso:
        iw = max(1, round(iso.width * iso_h / iso.height))
        _paste_iso(canvas, x1 - iw, 42, iso_h, orange=not t.get("iso_blanco"))
    y_min, y_max = 42 + iso_h + 40, _pie_columna(canvas, draw, t, x0, x1, idx, total, site_url) - 24

    negrita = lambda s_: _sans(s_, 700)                                                  # noqa: E731
    normal = lambda s_: _sans(s_, 400)                                                   # noqa: E731
    vol = _sin_dos_puntos(volanta).upper()
    fv, lv, lhv = (None, [], 0)
    if vol:
        pv = [(w, t["acento"]) for w in vol.split()]
        fv, lv, lhv = _medir_texto(draw, pv, col, 90, negrita, salto=1.25, max_lineas=2,
                                   max_size=_tope_por_palabra(draw, pv, col, negrita, 32, 20), min_size=20)
    alto_vol = (len(lv) * lhv + 22) if lv else 0
    pt = ([(w, t["acento"]) for w in (lead or "").split()]
          + [(w, t["texto"]) for w in (resto or "").split()])
    baj = (texto or "").strip()
    if portada:
        # PORTADA vertical: SOLO el título (pedido del usuario, 11/11/2026: «las placas que salgan verticales
        # llevan solo el título en la portada; desde la segunda arranca el texto descriptivo»). La columna es
        # angosta y la bajada achicaba el título. Lo que decía la bajada lo cuentan las láminas.
        baj = ""
    libre = y_max - y_min - alto_vol
    # El título nunca se corta: si es muy largo le saca lugar al texto de abajo.
    for parte in (0.36, 0.6, 1) if baj else (1,):
        ft, lt, lht = _medir_texto(draw, pt, col, round(libre * parte), negrita, salto=1.14,
                                   max_size=_tope_por_palabra(draw, pt, col, negrita, 58 if baj else 70, 30),
                                   min_size=30, partir=_partir_titular)
        if not lt[-1][-1][0].endswith("…"):
            break
    alto_tit = len(lt) * lht
    fx, lx, lhx = (None, [], 0)
    if baj and libre - alto_tit - 28 >= 80:
        px = [(w, t["suave"]) for w in baj.split()]
        # El texto siempre más chico que el título.
        tope = max(26, min(42, ft.size - 6))
        fx, lx, lhx = _medir_texto(draw, px, col, libre - alto_tit - 28, normal, salto=1.36,
                                   max_size=_tope_por_palabra(draw, px, col, normal, tope, 26), min_size=26)
    alto_txt = (len(lx) * lhx + 28) if lx else 0
    y = y_min + max(0, (y_max - y_min - alto_vol - alto_tit - alto_txt) // 2)
    if lv:
        _dibujar_renglones(draw, x0, y, lv, fv, lhv)
        y += alto_vol
    _dibujar_renglones(draw, x0, y, lt, ft, lht)
    y += alto_tit + 28
    if lx:
        _dibujar_renglones(draw, x0, y, lx, fx, lhx)
    return _save(canvas, f"lateral_{_safe_stem(titulo or volanta, 'nota')}_{idx or 0:02d}")


def _lamina_solo_texto(volanta: str, titulo: str, texto: str, site_url: str, idx, total, t: dict) -> Path:
    """La lámina SOLO TEXTO del carrusel explicativo (pedido del usuario 2026-10-18: «la primera con
    imagen y las siguientes enfocate en hacer solo texto bien diseñado»). Arriba el isotipo, el nombre
    del diario y «02 / 06» con un filete (sin número de fondo desde el 14/11/2026); el bloque
    centrado (volanta con su filo naranja, título y texto); abajo el pie de siempre (sitio, número,
    flecha)."""
    W, H = SLIDE_W, SLIDE_H
    m = 84
    ancho = W - 2 * m
    claro = sum(t["fondo"]) > 600
    linea = t.get("linea") or ((226, 228, 233) if claro else (64, 66, 74))
    canvas = Image.new("RGB", (W, H), t["fondo"])
    draw = ImageDraw.Draw(canvas)
    # 14/11/2026 (pedido del usuario: «sacale el número de fondo en las placas»): ya no va el número de la
    # lámina enorme y tenue de fondo; queda el «02 / 06» de arriba y el del pie.
    # Cabecera: isotipo + DIARIO LA CAMPAÑA a la izquierda, «02 / 06» a la derecha.
    x = _paste_iso(canvas, m, 70, 50, orange=not t.get("iso_blanco")) + 16
    draw.text((x, 95), NOMBRE_MARCA, font=_sans(24, 700), fill=t["texto"], anchor="lm")
    if idx and total:
        draw.text((W - m, 95), f"{idx:02d} / {total:02d}", font=_sans(32, 700), fill=t["acento"],
                  anchor="rm")
    draw.line((m, 160, W - m, 160), fill=linea, width=2)
    # El bloque, medido antes de dibujar para centrarlo entre el filete y el pie.
    arriba, abajo = 210, H - 170
    vol = _sin_dos_puntos(volanta).upper()
    alto_vol = 30 + 24 + 8 + 40 if vol else 0
    titulo = (titulo or "").strip()
    ft, lt, lht = _medir_texto(draw, [(w, t["texto"]) for w in titulo.split()], ancho, 330,
                               lambda s_: _sans(s_, 700), max_size=76, min_size=48, salto=1.12,
                               max_lineas=4, partir=_partir_titular) if titulo else (None, [], 0)
    if lt and str(lt[-1][-1][0]).endswith("…") and not titulo.endswith("…"):      # antes de cortarlo, letra más chica
        ft, lt, lht = _medir_texto(draw, [(w, t["texto"]) for w in titulo.split()], ancho, 330,
                                   lambda s_: _sans(s_, 700), max_size=46, min_size=34, salto=1.14,
                                   max_lineas=6, partir=_partir_titular)
    resto = abajo - arriba - alto_vol - len(lt) * lht - 44
    fx, lx, lhx = _medir_texto(draw, [(w, t["suave"]) for w in (texto or "").split()], ancho, max(resto, 120),
                               lambda s_: _sans(s_, 400), max_size=50, min_size=34,
                               salto=1.38) if (texto or "").strip() else (None, [], 0)
    alto = alto_vol + len(lt) * lht + (44 if lt and lx else 0) + len(lx) * lhx
    y = arriba + max(0, (abajo - arriba - alto) // 2)
    if vol:
        draw.text((m, y), vol, font=_sans(30, 700), fill=t["acento"], anchor="lt")
        y += 30 + 24
        draw.rectangle((m, y, m + 96, y + 8), fill=t["acento"])
        y += 8 + 40
    if lt:
        _dibujar_renglones(draw, m, y, lt, ft, lht)
        y += len(lt) * lht + 44
    if lx:
        _dibujar_renglones(draw, m, y, lx, fx, lhx)
    draw.line((m, H - 120, W - m, H - 120), fill=linea, width=2)
    _pie_carrusel(canvas, draw, t, m, W - m, H - 66, idx, total, site_url)
    return _save(canvas, f"lamina_{_safe_stem(titulo or volanta, 'nota')}_{idx or 0:02d}")


def compose_tapa_slide(cover_path: Path) -> Path:
    """Slide 4:5 con la imagen entera (tapa, afiche) sobre ella misma desenfocada. Desde el 16/12/2026 también agranda
    la que es chica: un afiche de 416 px de ancho quedaba perdido en el medio."""
    canvas = Image.new("RGB", (SLIDE_W, SLIDE_H), BG)
    try:
        canvas.paste(_entera(_abrir_foto(cover_path), SLIDE_W, SLIDE_H), (0, 0))
    except Exception as e:
        logger.warning(f"No se pudo abrir la tapa para el slide: {e}")
    return _save(canvas, "slide_tapa")


def _mosaico(photos: list, w: int, h: int) -> "Image.Image":
    """Collage tipo rompecabezas que CUBRE todo el lienzo w x h SIN huecos:
    rellena todas las celdas (cicla fotos si faltan) y las celdas se tocan
    exactamente (sin franjas en blanco), recortando cada foto a su celda."""
    canvas = Image.new("RGB", (w, h), BG)
    fotos = [p for p in (photos or []) if p]
    n = len(fotos)
    if n == 0:
        return canvas
    cols = 1 if n == 1 else (2 if n <= 6 else 3)
    rows = max(1, (n + cols - 1) // cols)
    idx = 0
    for r in range(rows):
        y0, y1 = r * h // rows, (r + 1) * h // rows
        for c in range(cols):
            x0, x1 = c * w // cols, (c + 1) * w // cols
            p = fotos[idx % n]
            idx += 1
            try:
                canvas.paste(_cover(Image.open(p), x1 - x0, y1 - y0), (x0, y0))
            except Exception:
                pass
    return canvas


def compose_noticias_hoy_story(fecha_str: str, site_url: str = "", photos: list = None) -> Path:
    """Placa 9:16 'NOTICIAS DE HOY' (la ÚNICA historia del carrusel de notas):
    las fotos de las noticias arman un rompecabezas de fondo, con un velo blanco
    para que se lea + logo + texto naranja."""
    base = _mosaico(photos, W, H).convert("RGBA")
    velo = Image.new("RGBA", (W, H), (255, 255, 255, 210))
    canvas = Image.alpha_composite(base, velo).convert("RGB")
    draw = ImageDraw.Draw(canvas)

    # Todo MÁS GRANDE para máxima legibilidad
    _paste_logo(canvas, 110, 860)
    _texto_centrado(draw, ["NUEVO POSTEO"], _font(70, bold=True), 390, GRAY)
    _texto_centrado(draw, ["NOTICIAS", "DE HOY"], _font(180, bold=True), 470, ACCENT, gap=2)
    if fecha_str:
        _texto_centrado(draw, [fecha_str], _font(64, bold=True), 940, GRAY)
    draw.line((MARGIN, 1090, W - MARGIN, 1090), fill=ACCENT, width=8)
    msg = "Deslizá nuestro posteo con todas las noticias del día en el perfil"
    _texto_centrado(draw, _wrap(draw, msg, _font(62, bold=True), W - 2 * MARGIN), _font(62, bold=True), 1330, GRAY, gap=16)
    if site_url:
        _texto_centrado(draw, [site_url], _font(58, bold=True), 1660, ACCENT)
    return _save(canvas, "noticias_hoy")


def compose_carrusel_story(slide_path: Path, fecha_str: str = "", total: int = 0,
                           site_url: str = "") -> Path:
    """Historia 9:16 con la PORTADA del carrusel de notas (pedido 2026-10-03): imita el
    'compartir publicación en tu historia' de IG, que la API no permite. La 1ª placa del
    carrusel va como tarjeta (esquinas redondeadas + sombra) sobre la misma imagen
    desenfocada y oscurecida, con 'NUEVO POSTEO' + fecha arriba y la invitación a deslizar
    abajo. Todo dentro de la zona segura (IG tapa ~250 px arriba y abajo)."""
    slide = Image.open(slide_path).convert("RGB")
    bg = _cover(slide, W, H).filter(ImageFilter.GaussianBlur(50))
    canvas = ImageEnhance.Brightness(bg).enhance(0.42)
    draw = ImageDraw.Draw(canvas)

    # Encabezado: píldora naranja 'NUEVO POSTEO' + fecha
    f_pill = _font(40, bold=True)
    tag = "NUEVO POSTEO"
    pad, pill_h = 30, 70
    pill_w = int(draw.textlength(tag, font=f_pill)) + 2 * pad
    px, py = (W - pill_w) // 2, 240
    draw.rounded_rectangle((px, py, px + pill_w, py + pill_h), radius=pill_h // 2, fill=ACCENT)
    draw.text((px + pad, py + (pill_h - _line_h(f_pill, "AY")) // 2 - 4), tag, font=f_pill,
              fill=SLIDE_TITLE)
    if fecha_str:
        f_fecha = _font(46, bold=True)
        _texto_centrado(draw, [f"Noticias de hoy · {fecha_str}"], f_fecha, py + pill_h + 26,
                        SLIDE_TITLE)

    # Tarjeta: la portada del carrusel (4:5) con esquinas redondeadas y sombra suave
    card_w = 840
    card_h = round(card_w * slide.height / slide.width)
    card = slide.resize((card_w, card_h), Image.LANCZOS)
    cx, cy, radio = (W - card_w) // 2, 440, 36
    sombra = Image.new("L", (W, H), 0)
    ImageDraw.Draw(sombra).rounded_rectangle((cx, cy + 16, cx + card_w, cy + card_h + 16),
                                             radius=radio, fill=170)
    canvas.paste((0, 0, 0), (0, 0), sombra.filter(ImageFilter.GaussianBlur(28)))
    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, card_w, card_h), radius=radio, fill=255)
    canvas.paste(card, (cx, cy), mask)

    # Pie: invitación a deslizar el carrusel en el perfil (+ web)
    f_cta = _font(46, bold=True)
    cta = ([f"Deslizá las {total} noticias del día", "en nuestro perfil"] if total > 1
           else ["Mirá el posteo completo", "en nuestro perfil"])
    y = _texto_centrado(draw, cta, f_cta, cy + card_h + 44, SLIDE_TITLE, gap=12)
    if site_url:
        _texto_centrado(draw, [site_url], _font(40, bold=True), y + 10, SLIDE_VOL)
    return _save(canvas, "carrusel_historia")


# ---------------------------------------------------------------------------
# REEL "Las 5 más leídas del día" — placas 9:16 (1080x1920) para armar el video.
# ---------------------------------------------------------------------------
def compose_reel_intro(fecha_str: str, photos: list = None) -> Path:
    """Portada del reel: fondo rompecabezas con las fotos + velo + logo + título."""
    base = _mosaico(photos, W, H).convert("RGBA")
    velo = Image.new("RGBA", (W, H), (255, 255, 255, 214))
    canvas = Image.alpha_composite(base, velo).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    _paste_logo(canvas, 150, 820)
    _texto_centrado(draw, ["LAS 5 MÁS", "LEÍDAS", "DE HOY"], _font(148, bold=True), 470, ACCENT, gap=2)
    if fecha_str:
        _texto_centrado(draw, [fecha_str], _font(60, bold=True), 1180, GRAY)
    draw.line((MARGIN, 1330, W - MARGIN, 1330), fill=ACCENT, width=8)
    _texto_centrado(draw, ["Mirá el ranking del día"], _font(54, bold=True), 1440, GRAY)
    return _save(canvas, "reel_intro")


def compose_reel_slide(photo_path: Path, titular: str, resumen: str, rank: int, views: int = 0) -> Path:
    """Una placa del reel: badge de ranking + foto entera (bien encuadrada) +
    TITULAR grande (autoajustado, centrado) + DESCRIPCIÓN de hasta 3 líneas
    SIN puntos suspensivos + lecturas. Las cajas se reservan de abajo hacia arriba
    para que todo entre completo."""
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)
    _paste_logo(canvas, 70, 560)
    _texto_centrado(draw, [f"N°{rank}  ·  LO MÁS LEÍDO"], _font(52, bold=True), 210, ACCENT)

    x, max_w = MARGIN, W - 2 * MARGIN

    # Lecturas reservadas abajo (solo si hay vistas > 0).
    views_h = 70 if (views and views > 0) else 0
    views_top = (H - 80) - views_h

    photo_top, photo_h = 300, 980
    try:
        canvas.paste(_fit_blur(Image.open(photo_path), W, photo_h), (0, photo_top))
    except Exception as e:
        logger.warning(f"No se pudo abrir la foto del reel: {e}")

    # Descripción: MÁXIMO 3 líneas (pedido del usuario), sin '…'. Se reserva su caja
    # justo encima de las lecturas; el titular ocupa lo que queda entre la foto y ella.
    f_res = _font(40)
    res_lines = _resumen_lineas(draw, resumen, f_res, max_w, max_lines=3)
    res_lh = _line_h(f_res, "Ay") + 10
    res_h = len(res_lines) * res_lh
    res_top = (views_top - (24 if res_h else 0)) - res_h

    titular_box_top = photo_top + photo_h + 30
    titular_box_h = max(220, (res_top - 24) - titular_box_top)
    _draw_titular_fill(draw, titular, x, titular_box_top, max_w, titular_box_h, ACCENT,
                       max_size=92, min_size=38, center=True)

    if res_lines:
        _texto_centrado(draw, res_lines, f_res, res_top, GRAY, gap=10)

    if views and views > 0:
        _texto_centrado(draw, [f"{views:,}".replace(",", ".") + " lecturas"], _font(34, bold=True), views_top, ACCENT)
    return _save(canvas, f"reel_{rank}")


def compose_reel_outro(site_url: str = "") -> Path:
    """Cierre del reel: logo + invitación a la web."""
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)
    _paste_logo(canvas, 560, 780)
    _texto_centrado(draw, _wrap(draw, "Seguí informándote en", _font(66, bold=True), W - 2 * MARGIN),
                    _font(66, bold=True), 900, GRAY, gap=10)
    if site_url:
        _texto_centrado(draw, [site_url], _font(58, bold=True), 1060, ACCENT)
    return _save(canvas, "reel_outro")


# ---------------------------------------------------------------------------
# Miniatura de YouTube 1280x720 — estética de Radio del Centro: foto arriba
#   (full-bleed) + banda NARANJA con el wordmark "RADIO DEL CENTRO" (sacado del
#   banner del canal), el TÍTULO grande con tipografía estilo logo (negro con
#   contorno blanco) y una BAJADA llamativa debajo. Líneas BALANCEADAS.
# ---------------------------------------------------------------------------
YT_TW, YT_TH = 1280, 720
RADIO_ORANGE = (255, 122, 0)    # naranja exacto de la marca (muestreado del banner)
RADIO_BLACK = (0, 0, 0)
RADIO_LOGO_SRC = Path(__file__).parent / "logo_radio_banner.jpg"
_radio_logo_cache = None


def _radio_logo():
    """Extrae el wordmark 'RADIO DEL CENTRO' del banner del canal (zona central) y
    arma una máscara para pegarlo limpio (solo el texto) sobre la banda naranja.
    Cacheado."""
    global _radio_logo_cache
    if _radio_logo_cache is None:
        try:
            from PIL import ImageChops
            im = Image.open(RADIO_LOGO_SRC).convert("RGB")
            w, h = im.size
            cx, cy = w // 2, h // 2
            crop = im.crop((cx - 740, cy - 300, cx + 740, cy + 300))
            diff = ImageChops.difference(crop, Image.new("RGB", crop.size, RADIO_ORANGE)).convert("L")
            mask_full = diff.point(lambda p: 255 if p > 55 else 0)
            bbox = mask_full.getbbox()
            if bbox:
                img = crop.crop(bbox)
                mask = mask_full.crop(bbox).filter(ImageFilter.GaussianBlur(0.6))
            else:
                img, mask = crop, None
            _radio_logo_cache = (img, mask)
        except Exception as e:
            logger.warning(f"No se pudo cargar el logo de la radio ({RADIO_LOGO_SRC}): {e}")
            _radio_logo_cache = False
    return _radio_logo_cache


def _paste_radio_logo(canvas: "Image.Image", top: int, target_h: int, x: int | None = None) -> int:
    """Pega el logo de la radio con la altura pedida. Si x es None va centrado; si
    no, en esa x (para la esquina). Devuelve la y debajo del logo."""
    data = _radio_logo()
    if not data:
        return top
    img, mask = data
    w, h = img.size
    nw = max(1, round(w * target_h / h))
    lg = img.resize((nw, target_h), Image.LANCZOS)
    m = mask.resize((nw, target_h), Image.LANCZOS) if mask is not None else None
    px = (canvas.width - nw) // 2 if x is None else x
    canvas.paste(lg, (px, top), m)
    return top + target_h


def _name_chunks(text: str) -> list[str]:
    """Agrupa en 'bloques' atómicos las palabras que NO se deben partir entre
    renglones: nombres propios (2+ palabras con mayúscula seguidas) y lo que va
    entre paréntesis. El resto queda palabra por palabra."""
    words = (text or "").split()
    n = len(words)

    def cap(w):
        for ch in w:
            if ch.isalpha():
                return ch.isupper()
        return False

    chunks, i = [], 0
    while i < n:
        w = words[i]
        if w.startswith("("):  # grupo entre paréntesis: lo mantenemos junto
            grp, j = [], i
            while j < n:
                grp.append(words[j])
                if ")" in words[j]:
                    j += 1
                    break
                j += 1
            chunks.append(" ".join(grp))
            i = j
            continue
        if cap(w):  # posible nombre propio (corrida de palabras con mayúscula)
            grp, j = [], i
            while j < n and cap(words[j]) and not words[j].startswith("("):
                grp.append(words[j])
                j += 1
            chunks.append(" ".join(grp) if len(grp) >= 2 else grp[0])
            i = j
            continue
        chunks.append(w)
        i += 1
    return chunks


def _balanced_tokens(draw, tokens, font, max_w):
    """Reparte `tokens` (atómicos) en líneas balanceadas (mínima irregularidad).
    Devuelve la lista de líneas, o None si algún token solo no entra en max_w."""
    if not tokens:
        return []
    n = len(tokens)

    def lw(i, j):
        return draw.textlength(" ".join(tokens[i:j]), font=font)

    for t in tokens:  # si un bloque (p.ej. un nombre) no entra, no es viable
        if draw.textlength(t, font=font) > max_w:
            return None

    k, i = 0, 0  # cantidad mínima de líneas (greedy)
    while i < n:
        j = i + 1
        while j <= n and lw(i, j) <= max_w:
            j += 1
        i = max(i + 1, j - 1)
        k += 1

    INF = float("inf")
    memo = {}

    def solve(i, l):
        key = (i, l)
        if key in memo:
            return memo[key]
        if l == 1:
            ww = lw(i, n)
            res = ((max_w - ww) ** 2, [n]) if (i < n and ww <= max_w) else (INF, None)
            memo[key] = res
            return res
        best = (INF, None)
        for j in range(i + 1, n - (l - 1) + 1):
            ww = lw(i, j)
            if ww > max_w:
                break  # sumar más tokens solo agranda la línea
            sub = solve(j, l - 1)
            if sub[1] is None:
                continue
            cost = (max_w - ww) ** 2 + sub[0]
            if cost < best[0]:
                best = (cost, [j] + sub[1])
        memo[key] = best
        return best

    _, cuts = solve(0, k)
    if cuts is None:
        return None
    lines, start = [], 0
    for c in cuts:
        lines.append(" ".join(tokens[start:c]))
        start = c
    return lines


def _draw_title_balanced(draw, text, x, y, w, h, fill, *, max_size=92, min_size=40,
                         stroke=0, stroke_fill=None, top_align=False):
    """Dibuja el texto lo más grande posible, con líneas balanceadas, centrado
    horizontalmente y (por defecto) verticalmente dentro de la caja (w x h).
    `stroke`/`stroke_fill` dibujan un contorno (estilo logo). Devuelve la y final."""
    text = (text or "").strip()
    if not text:
        return y

    def _render(f, lines, yy):
        lh = _line_h(f, "Ay") + max(10, stroke * 2)
        for ln in lines:
            lx = x + (w - draw.textlength(ln, font=f)) / 2
            draw.text((lx, yy), ln, font=f, fill=fill,
                      stroke_width=stroke, stroke_fill=stroke_fill or fill)
            yy += lh
        return yy

    avail = w - 2 * stroke
    chunks = _name_chunks(text)
    for size in range(max_size, min_size - 1, -3):
        f = _font(size, bold=True)
        lines = _balanced_tokens(draw, chunks, f, avail)  # mantiene nombres juntos
        if not lines:
            continue  # algún nombre no entra a este tamaño → achicar
        lh = _line_h(f, "Ay") + max(10, stroke * 2)
        if len(lines) * lh <= h:
            yy = y if top_align else y + max(0, (h - len(lines) * lh) // 2)
            return _render(f, lines, yy)
    # último recurso: al tamaño mínimo, permitir partir palabra por palabra
    f = _font(min_size, bold=True)
    lh = _line_h(f, "Ay") + max(10, stroke * 2)
    lines = (_balanced_tokens(draw, text.split(), f, avail) or _wrap(draw, text, f, avail))[:max(1, h // lh)]
    return _render(f, lines, y)


_rembg_session = None


def _cutout_rgba(src_rgb: "Image.Image"):
    """Recorta SOLO a las personas del frame con rembg (local, gratis). Usa el modelo
    'u2net_human_seg' (especializado en humanos): descarta escritorios, cajitas de
    videollamada, etc. Devuelve RGBA o None."""
    global _rembg_session
    try:
        from rembg import remove, new_session
        if _rembg_session is None:
            _rembg_session = new_session("u2net_human_seg")
        return remove(src_rgb, session=_rembg_session)
    except Exception as e:
        logger.warning(f"rembg no disponible / falló el recorte: {e}")
        return None


def _add_outline(cut_rgba: "Image.Image", grow: int = 7,
                 color=(255, 255, 255, 255)) -> "Image.Image":
    """Agrega un contorno (sticker) alrededor del recorte, dilatando su alpha."""
    alpha = cut_rgba.split()[3]
    k = grow * 2 + 1
    dil = alpha.filter(ImageFilter.MaxFilter(k if k <= 9 else 9))
    if grow > 4:  # más grosor: dilatar de nuevo
        dil = dil.filter(ImageFilter.MaxFilter(9))
    dil = dil.filter(ImageFilter.GaussianBlur(1)).point(lambda p: 255 if p > 60 else 0)
    base = Image.new("RGBA", cut_rgba.size, (0, 0, 0, 0))
    base.paste(Image.new("RGBA", cut_rgba.size, color), (0, 0), dil)
    base.alpha_composite(cut_rgba)
    return base


def _split_two_figures(cut_rgba: "Image.Image") -> list:
    """Separa el recorte en DOS figuras (si hay un hueco vertical en el medio, típico
    de la videollamada con dos personas). Devuelve [fig] o [fig_izq, fig_der], ya
    recortadas a su contenido. Para armar el 'vs'."""
    try:
        import numpy as np
        a = np.asarray(cut_rgba.split()[3], dtype=float)
        cols = a.sum(axis=0)
        if cols.max() <= 0:
            return [cut_rgba]
        present = cols > cols.max() * 0.06
        xs = np.where(present)[0]
        if len(xs) == 0:
            return [cut_rgba]
        x0, x1 = int(xs[0]), int(xs[-1])
        gaps, i = [], x0
        while i <= x1:
            if not present[i]:
                j = i
                while j <= x1 and not present[j]:
                    j += 1
                gaps.append((i, j - 1))
                i = j
            else:
                i += 1
        mid = (x0 + x1) / 2
        best = None
        for g0, g1 in gaps:
            if g1 - g0 < 10:
                continue
            score = (g1 - g0) - abs((g0 + g1) / 2 - mid) * 0.6
            if best is None or score > best[0]:
                best = (score, g0, g1)
        if best is None:
            return [cut_rgba]
        _, g0, g1 = best
        figs = []
        for box in ((x0, 0, g0 + 1, cut_rgba.height), (g1, 0, x1 + 1, cut_rgba.height)):
            f = cut_rgba.crop(box)
            bb = f.split()[3].getbbox()
            if bb:
                figs.append(f.crop(bb))
        return figs if len(figs) == 2 else [cut_rgba]
    except Exception as e:
        logger.warning(f"No se pudieron separar las figuras: {e}")
        return [cut_rgba]


def _orange_fade(canvas_rgba: "Image.Image", frac: float = 0.55, max_alpha: int = 240) -> "Image.Image":
    """Degradado naranja DIFUMINADO desde el borde inferior (transparente arriba →
    naranja abajo), no una caja lineal."""
    h, w = YT_TH, YT_TW
    y0 = int(h * (1 - frac))
    grad = Image.new("L", (1, h), 0)
    gpx = grad.load()
    for y in range(h):
        gpx[0, y] = 0 if y <= y0 else int(((y - y0) / (h - y0)) ** 1.6 * max_alpha)
    grad = grad.resize((w, h))
    orange = Image.new("RGBA", (w, h), RADIO_ORANGE + (255,))
    orange.putalpha(grad)
    canvas_rgba.alpha_composite(orange)
    return canvas_rgba


def _draw_title_left(draw, text, x, bottom, max_w, max_h, *, max_size, min_size,
                     fill, stroke, stroke_fill, max_lines=3):
    """Título grande ALINEADO A LA IZQUIERDA, anclado al borde inferior `bottom`,
    nombres sin cortar. Devuelve la y de la primera línea."""
    text = (text or "").strip()
    if not text:
        return bottom
    chunks = _name_chunks(text)
    for size in range(max_size, min_size - 1, -3):
        f = _font(size, bold=True)
        lines = _balanced_tokens(draw, chunks, f, max_w)
        if not lines or len(lines) > max_lines:
            continue
        lh = _line_h(f, "Ay") + max(12, stroke * 2)
        if len(lines) * lh <= max_h:
            yy = bottom - len(lines) * lh
            top = yy
            for ln in lines:
                draw.text((x, yy), ln, font=f, fill=fill,
                          stroke_width=stroke, stroke_fill=stroke_fill)
                yy += lh
            return top
    f = _font(min_size, bold=True)
    lh = _line_h(f, "Ay") + max(12, stroke * 2)
    lines = (_balanced_tokens(draw, text.split(), f, max_w) or _wrap(draw, text, f, max_w))[:max_lines]
    yy = bottom - len(lines) * lh
    top = yy
    for ln in lines:
        draw.text((x, yy), ln, font=f, fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)
        yy += lh
    return top


def _draw_title_centered(draw, text, cx, bottom, max_w, max_h, *, max_size, min_size,
                         fill, stroke, stroke_fill, max_lines=4):
    """Título CENTRADO, anclado al borde inferior `bottom`. Corta después del primer
    ':' (lo de antes va en un renglón y lo de después abajo) y mantiene nombres juntos.
    Devuelve la y de la primera línea."""
    text = (text or "").strip()
    if not text:
        return bottom
    if ":" in text:
        i = text.index(":")
        segs = [text[:i + 1].strip(), text[i + 1:].strip()]
    else:
        segs = [text]
    segs = [s for s in segs if s]

    def _wrap_all(f):
        out = []
        for s in segs:
            sl = _balanced_tokens(draw, _name_chunks(s), f, max_w)
            if sl is None:
                return None
            out.extend(sl)
        return out

    for size in range(max_size, min_size - 1, -3):
        f = _font(size, bold=True)
        lines = _wrap_all(f)
        if not lines or len(lines) > max_lines:
            continue
        lh = _line_h(f, "Ay") + max(10, stroke * 2)
        if len(lines) * lh <= max_h:
            yy = bottom - len(lines) * lh
            top = yy
            for ln in lines:
                draw.text((cx - draw.textlength(ln, font=f) / 2, yy), ln, font=f, fill=fill,
                          stroke_width=stroke, stroke_fill=stroke_fill)
                yy += lh
            return top
    f = _font(min_size, bold=True)
    lh = _line_h(f, "Ay") + max(10, stroke * 2)
    lines = (_wrap_all(f) or _wrap(draw, text, f, max_w))[:max_lines]
    yy = bottom - len(lines) * lh
    top = yy
    for ln in lines:
        draw.text((cx - draw.textlength(ln, font=f) / 2, yy), ln, font=f, fill=fill,
                  stroke_width=stroke, stroke_fill=stroke_fill)
        yy += lh
    return top


def _bg_naranja(src: "Image.Image") -> "Image.Image":
    """Fondo naranja vibrante: el frame desenfocado + saturado + tinte naranja."""
    bg = _cover(src, YT_TW, YT_TH).filter(ImageFilter.GaussianBlur(24))
    bg = ImageEnhance.Color(bg).enhance(1.35)
    bg = ImageEnhance.Brightness(bg).enhance(0.92).convert("RGBA")
    bg.alpha_composite(Image.new("RGBA", (YT_TW, YT_TH), RADIO_ORANGE + (135,)))
    return bg


def _guardar_thumb(canvas, titulo, out_path) -> Path:
    if out_path is not None:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
    else:
        PREVIEW_DIR.mkdir(exist_ok=True)
        out = PREVIEW_DIR / f"yt_thumb_{_safe_stem(titulo, 'video')}.jpg"
    canvas.save(out, "JPEG", quality=90)
    logger.debug(f"Miniatura YouTube compuesta: {out}")
    return out


def _trim_black_borders(img: "Image.Image") -> "Image.Image":
    """Recorta las barras/bordes negros del frame (pillarbox/letterbox)."""
    try:
        import numpy as np
        a = np.asarray(img.convert("L"))
        mask = a > 18
        cols = np.where(mask.any(axis=0))[0]
        rows = np.where(mask.any(axis=1))[0]
        if len(cols) and len(rows):
            return img.crop((int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1))
    except Exception:
        pass
    return img


def _compose_programa(src, gancho, keyword, out_path) -> Path:
    """Layout LIMPIO para el programa (Mañana del Centro): la card del programa fundida
    arriba (sin marco ni barras negras), y el GANCHO con palabra resaltada abajo."""
    CARD_BOTTOM = 452               # la card no baja de acá; debajo va el texto
    base = _bg_naranja(src)         # fondo naranja vibrante (la card desenfocada + tinte)

    # ZOOM al centro de la card (donde está el texto del logo) para que se vea GRANDE,
    # sin los márgenes naranjas que trae alrededor.
    bc = _trim_black_borders(src)
    bw, bh0 = bc.size
    bc = bc.crop((int(bw * 0.06), int(bh0 * 0.16), int(bw * 0.94), int(bh0 * 0.84)))
    card = _contain(bc, int(YT_TW * 0.99), CARD_BOTTOM - 6).convert("RGBA")
    cw, ch = card.size
    # Difuminamos los bordes para que se FUNDA con el naranja (sin rectángulo).
    inset = max(8, int(min(cw, ch) * 0.10))
    m = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(m).rectangle((inset, inset, cw - inset, ch - inset), fill=255)
    m = m.filter(ImageFilter.GaussianBlur(inset * 0.8))
    card.putalpha(m)
    base.alpha_composite(card, ((YT_TW - cw) // 2, 6 + (CARD_BOTTOM - 6 - ch) // 2))

    _bottom_scrim(base, frac=0.42, max_alpha=205, color=(12, 7, 3))
    canvas = base.convert("RGB")
    draw = ImageDraw.Draw(canvas)

    # GANCHO con palabra resaltada, centrado abajo (no se superpone con la card de arriba).
    _draw_hook(draw, gancho, keyword, YT_TW // 2, YT_TH - 30,
               YT_TW - 2 * MARGIN, YT_TH - CARD_BOTTOM - 44,
               max_size=72, min_size=34)

    return _guardar_thumb(canvas, gancho, out_path)  # SIN logo de Radio del Centro


def _norm_w(w: str) -> str:
    s = "".join(c for c in (w or "").lower() if c.isalnum())
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n")):
        s = s.replace(a, b)
    return s


def _draw_hook(draw, text, keyword, cx, bottom, max_w, max_h, *, max_size=118, min_size=46,
               base=(255, 255, 255), hl=(255, 196, 0), stroke=7):
    """GANCHO centrado, anclado abajo, en MAYÚSCULAS, con UNA palabra resaltada en color
    (estilo growth/CTR). Devuelve la y superior."""
    text = (text or "").strip().upper()
    if not text:
        return bottom
    kwset = {_norm_w(x) for x in (keyword or "").split() if _norm_w(x)}
    words = text.split()

    def wrap(f):
        lines, cur = [], []
        for w in words:
            if not cur or draw.textlength(" ".join(cur + [w]), font=f) <= max_w:
                cur.append(w)
            else:
                lines.append(cur)
                cur = [w]
        if cur:
            lines.append(cur)
        return lines

    def emit(f, lines):
        lh = _line_h(f, "Ay") + max(12, stroke * 2)
        y = bottom - len(lines) * lh
        top = y
        sp = draw.textlength(" ", font=f)
        for ln in lines:
            widths = [draw.textlength(w, font=f) for w in ln]
            total = sum(widths) + sp * (len(ln) - 1)
            x = cx - total / 2
            for w, wd in zip(ln, widths):
                col = hl if _norm_w(w) in kwset else base
                draw.text((x, y), w, font=f, fill=col, stroke_width=stroke, stroke_fill=(6, 6, 6))
                x += wd + sp
            y += lh
        return top

    for size in range(max_size, min_size - 1, -4):
        f = _font(size, bold=True)
        lines = wrap(f)
        lh = _line_h(f, "Ay") + max(12, stroke * 2)
        if len(lines) * lh <= max_h and all(draw.textlength(" ".join(l), font=f) <= max_w for l in lines):
            return emit(f, lines)
    fm = _font(min_size, bold=True)
    return emit(fm, wrap(fm))


def _vignette(canvas_rgba, strength=150):
    """Oscurece las esquinas (look cinematográfico)."""
    w, h = canvas_rgba.size
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).ellipse((int(w * 0.06), int(h * 0.02), int(w * 0.94), int(h * 1.06)), fill=255)
    m = m.filter(ImageFilter.GaussianBlur(170))
    black = Image.new("RGBA", (w, h), (0, 0, 0, 255))
    black.putalpha(m.point(lambda p: int((255 - p) / 255 * strength)))
    canvas_rgba.alpha_composite(black)


def _cinematic_bg(src):
    """Fondo cinematográfico: frame muy desenfocado, oscuro, contrastado, con tinte
    naranja sutil (acento, no lavado) y viñeta."""
    bg = _cover(src, YT_TW, YT_TH).filter(ImageFilter.GaussianBlur(22))
    bg = ImageEnhance.Contrast(bg).enhance(1.18)
    bg = ImageEnhance.Brightness(bg).enhance(0.5)
    bg = ImageEnhance.Color(bg).enhance(1.12).convert("RGBA")
    bg.alpha_composite(Image.new("RGBA", (YT_TW, YT_TH), RADIO_ORANGE + (55,)))
    _vignette(bg, strength=150)
    return bg


def _soft_shadow(cut_rgba, blur=20, alpha=165):
    """Sombra suave de la figura (le da profundidad/separación premium)."""
    sh = Image.new("RGBA", cut_rgba.size, (0, 0, 0, 0))
    sh.paste(Image.new("RGBA", cut_rgba.size, (0, 0, 0, alpha)), (0, 0), cut_rgba.split()[3])
    return sh.filter(ImageFilter.GaussianBlur(blur))


def _bottom_scrim(canvas_rgba, frac=0.55, max_alpha=215, color=(10, 7, 4)):
    """Degradado OSCURO desde abajo para que el gancho se lea con fuerza."""
    h, w = YT_TH, YT_TW
    y0 = int(h * (1 - frac))
    grad = Image.new("L", (1, h), 0)
    gpx = grad.load()
    for y in range(h):
        gpx[0, y] = 0 if y <= y0 else int(((y - y0) / (h - y0)) ** 1.5 * max_alpha)
    layer = Image.new("RGBA", (w, h), color + (255,))
    layer.putalpha(grad.resize((w, h)))
    canvas_rgba.alpha_composite(layer)


def compose_youtube_thumbnail(fondo_path: Path, gancho: str, keyword: str = "",
                              out_path: Path | None = None, programa: bool = False) -> Path:
    """Miniatura 1280x720 SIMPLE de marca (sin recortes ni efectos): el frame del video
    arriba con marco blanco, y abajo una banda naranja con el wordmark 'RADIO DEL CENTRO'
    y el GANCHO (texto con gancho + SEO, en negro con contorno blanco, sin cortar nombres)."""
    try:
        src = Image.open(fondo_path).convert("RGB")
    except Exception as e:
        logger.warning(f"No se pudo abrir el frame de la miniatura: {e}")
        src = Image.new("RGB", (YT_TW, YT_TH), (20, 20, 20))
    src = _trim_black_borders(src)  # saca barras negras (p.ej. la card del programa)

    canvas = Image.new("RGB", (YT_TW, YT_TH), RADIO_ORANGE)
    draw = ImageDraw.Draw(canvas)

    # Foto del video arriba, con marco blanco que la rodea.
    bordo, foto_h = 14, 432
    draw.rectangle((0, 0, YT_TW, foto_h + 2 * bordo), fill=(255, 255, 255))
    canvas.paste(_cover(src, YT_TW - 2 * bordo, foto_h), (bordo, bordo))

    # Banda naranja: wordmark de la radio + gancho.
    y = _paste_radio_logo(canvas, foto_h + 2 * bordo + 10, 56)
    box_y = y + 8
    box_h = YT_TH - box_y - 18
    _draw_title_centered(draw, gancho, YT_TW // 2, YT_TH - 20, YT_TW - 2 * MARGIN, box_h,
                         max_size=68, min_size=28, fill=(12, 12, 12), stroke=5,
                         stroke_fill=(255, 255, 255), max_lines=3)
    return _guardar_thumb(canvas, gancho, out_path)


# 29/12/2026: ningún texto sale con las tildes en código («Moquehu&aacute;»). Va al final, con todo ya definido.
from utils.entidades import limpiar_entradas  # noqa: E402

limpiar_entradas(globals(), "compose_")
