import argparse
import sys
from pathlib import Path

from utils.config import get, load_config, validate_config
from utils.logger import get_logger

logger = get_logger("main")


def _default_folder() -> Path:
    raw = get("POSTS_FOLDER")
    if raw:
        return Path(raw)
    return Path.home() / "Desktop" / "NOTAS AUTOMATICAS"


def _allowed_pages() -> set[int]:
    raw = get("ALLOWED_PAGES") or "2,3,5,7,8,9"
    return {int(p.strip()) for p in raw.split(",") if p.strip().isdigit()}


def cmd_check_config() -> None:
    missing = validate_config()
    if missing:
        print("\n[!] Faltan las siguientes variables en .env:\n")
        for key in missing:
            print(f"    {key}")
        print("\nCopiá .env.example a .env y completá los valores.")
        sys.exit(1)
    else:
        print("\n[OK] Todas las variables de configuración están presentes.\n")


def _aplicar_opciones_tiktok(cadena: str) -> None:
    """Traduce «priv=PUBLIC_TO_EVERYONE,com=1,duo=0,stitch=0,propia=0,terceros=0» a las
    variables de entorno que lee `platforms.tiktok`.

    Viene de la pantalla de confirmación de la web (/api/aprobar-video), que es donde la
    persona elige privacidad, interacciones y divulgación comercial como exige TikTok.
    """
    import os
    mapa = {"priv": "TIKTOK_PRIVACIDAD", "com": "TIKTOK_COMENTARIOS", "duo": "TIKTOK_DUO",
            "stitch": "TIKTOK_STITCH", "propia": "TIKTOK_MARCA_PROPIA",
            "terceros": "TIKTOK_MARCA_TERCEROS"}
    for parte in str(cadena).split(","):
        if "=" not in parte:
            continue
        clave, valor = parte.split("=", 1)
        destino = mapa.get(clave.strip().lower())
        if destino:
            os.environ[destino] = valor.strip()
    os.environ["TIKTOK_CONFIRMADO"] = "1"
    logger.info(f"TikTok: opciones confirmadas por el usuario ({cadena}).")

def main() -> None:
    load_config()

    parser = argparse.ArgumentParser(
        description="Social Media Auto-Publisher — publica notas (foto+Word) en Wix, Facebook, Instagram y X."
    )
    parser.add_argument(
        "--run-now",
        action="store_true",
        help="Ejecutar una publicación inmediata y salir.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Mostrar qué notas y fotos se emparejarían, SIN publicar nada.",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Verificar que todas las variables de .env estén configuradas y salir.",
    )
    parser.add_argument(
        "--news-stories",
        action="store_true",
        help="Publicar HISTORIAS (stories) de las notas del diario de hoy en IG+FB.",
    )
    parser.add_argument(
        "--yt-live",
        action="store_true",
        help="Publicar la HISTORIA del vivo de YouTube (si el canal está en vivo).",
    )
    parser.add_argument(
        "--yt-notes",
        action="store_true",
        help="Publicar HISTORIAS de las notas de YouTube subidas hoy (excluye el programa completo).",
    )
    parser.add_argument(
        "--tapa",
        action="store_true",
        help="Publicar la TAPA del diario (imagen de la carpeta del PDF) en muro + historia de IG y FB.",
    )
    parser.add_argument(
        "--canal-story",
        action="store_true",
        help="Publicar la HISTORIA promo del Canal de WhatsApp (con QR) en IG+FB.",
    )
    parser.add_argument(
        "--repost",
        action="store_true",
        help="Repostear como historia la publicidad de comercios que mencionen a @dlcchivilcoy.",
    )
    parser.add_argument(
        "--mail",
        action="store_true",
        help="Enviar el PDF del diario por correo a los clientes con MAIL en la planilla.",
    )
    parser.add_argument(
        "--newsletter",
        action="store_true",
        help="Enviar el newsletter de la mañana (titulares + PDF) a los suscriptores de la web (Supabase).",
    )
    parser.add_argument(
        "--sepelios",
        action="store_true",
        help="Publicar los SEPELIOS de Chivilcoy del día (Wix+FB+IG, muro + historia).",
    )
    parser.add_argument(
        "--farmacias",
        action="store_true",
        help="Publicar las FARMACIAS de turno de hoy (Wix+FB+IG, muro + historia).",
    )
    parser.add_argument(
        "--tapa-farmacias",
        action="store_true",
        help="CARRUSEL Tapa+Farmacias en FB/IG (tapa 1°, farmacias 2°) + historia de la tapa.",
    )
    parser.add_argument(
        "--grupo-clasificados",
        action="store_true",
        help="Grupo de clasificados de Facebook: historia de video TODOS LOS DÍAS y, una vez por semana (desde "
             "GRUPO_DIA), el video en el muro con el link del grupo (--forzar saca las dos igual).",
    )
    parser.add_argument(
        "--forzar",
        action="store_true",
        help="Con --grupo-clasificados: sale aunque hoy (historia) o esta semana (muro) ya haya salido.",
    )
    parser.add_argument(
        "--solo-muro",
        action="store_true",
        help="Con --tapa-farmacias: SOLO las publicaciones del muro de Facebook (la corrida de las 06:00); "
             "las historias quedan para la de las 08:00.",
    )
    parser.add_argument(
        "--muro-tapa-farmacias",
        action="store_true",
        help="POSTEO en el muro de Facebook (00:00) con la tapa del día + la foto de farmacias de turno (una sola publicación, solo FB).",
    )
    parser.add_argument(
        "--tiktok-opciones",
        default="",
        help="Opciones que eligió una persona en la pantalla de confirmación de TikTok "
             "(priv=...,com=1,duo=0,stitch=0,propia=0,terceros=0). Sin esto, TikTok va a "
             "borradores: publicar derecho sin confirmación humana viola las reglas de TikTok.",
    )
    parser.add_argument(
        "--yt-facebook",
        action="store_true",
        help="Postea en el muro de Facebook los VIDEOS de hoy del canal de YouTube, como link "
             "con miniatura (lun-vie 18:00-19:00; uno por corrida, sin vivos ni shorts).",
    )
    parser.add_argument(
        "--historia-entrevistados",
        action="store_true",
        help="Historia de las 19:00 (14/11/2026): los entrevistados del día en «La Mañana del Centro», "
             "en pantalla dividida, con el texto tipeado y la flecha al mensaje directo (IG + FB).",
    )
    parser.add_argument(
        "--publicidades-programadas",
        action="store_true",
        help="Publica en FB/IG las publicidades de clientes cuya hora ya llego, y da de baja "
             "las que vencieron. La cola la carga el Editor de notas (pestana Publicidades). "
             "En la WEB no hace falta: cada aviso tiene sus fechas y la web las respeta sola.",
    )
    parser.add_argument(
        "--reels-listos",
        action="store_true",
        help="Publica TAL CUAL los reels terminados que dejo el chat de Codex en la carpeta "
             "«reels listos» de Drive (video + portada + publicacion.json) en las redes que "
             "pida cada uno. Lo dispara el propio Codex al terminar.",
    )
    parser.add_argument(
        "--notes-web",
        action="store_true",
        help="SOLO carga las notas del día a la web (Wix), sin tocar FB/IG (corrida de las 7:00).",
    )
    parser.add_argument(
        "--notes-carousel",
        action="store_true",
        help="CARRUSEL con todas las notas del día en FB/IG + 1 historia 'Noticias de hoy' (cada nota va a Wix).",
    )
    parser.add_argument(
        "--frenar-carrusel",
        type=str,
        default=None,
        metavar="FECHA:BLOQUE",
        help="Frena un carrusel de la mañana de Instagram (botón del mail): 2027-01-04:locales_a, o :todos.",
    )
    parser.add_argument(
        "--reel",
        action="store_true",
        help="Publicar el REEL 'Las 5 más leídas del día' (video 9:16) en FB+IG (feed + historia).",
    )
    parser.add_argument(
        "--transcribe-video",
        action="store_true",
        help="DESGRABAR un video (Drive) a nota en Wix como BORRADOR + reel listo (etapa 1, con --file/--uploader).",
    )
    parser.add_argument(
        "--publish-video",
        action="store_true",
        help="PUBLICAR el borrador del video aprobado: web + reel a FB/IG (etapa 2, con --file).",
    )
    parser.add_argument(
        "--videos-report",
        action="store_true",
        help="Enviar por mail el Excel de contabilidad de videos por colaborador (mes anterior, o --mes YYYY-MM).",
    )
    parser.add_argument(
        "--metricas-videos",
        action="store_true",
        help="Tomar la FOTO de metricas de los reels de corresponsales que ya cumplieron la "
             "ventana (72 h por defecto). Idempotente: no vuelve a medir los que ya tienen foto.",
    )
    parser.add_argument(
        "--corresponsales-ranking",
        action="store_true",
        help="Ranking mensual de Corresponsales (vistas Wix + insights FB/IG → podio 1°/2°/3° + premios). Mail + Excel + borrador Wix. (mes anterior, o --mes YYYY-MM).",
    )
    parser.add_argument(
        "--yt-seo",
        action="store_true",
        help="Generar propuestas SEO (título, descripción, miniatura) de los últimos videos de YouTube. Revisión manual.",
    )
    parser.add_argument(
        "--yt-seo-apply",
        action="store_true",
        help="Aplicar en YouTube las propuestas marcadas con 'aplicar': true en youtube_seo/propuestas.json.",
    )
    parser.add_argument(
        "--yt-seo-auto",
        action="store_true",
        help="AUTOMÁTICO: a los videos subidos HOY les aplica solo título+descripción+miniatura nuevos (con registro anti-repetición).",
    )
    parser.add_argument(
        "--yt-desgrabar",
        action="store_true",
        help="DESGRABAR a texto + miniatura las notas de YouTube de hoy (Radio del Centro) y mandarlas por mail (local, Gemini, 14:30).",
    )
    parser.add_argument(
        "--notas-web",
        action="store_true",
        help="Publicar a la WEB (Wix) + reel a FB/IG las notas nuevas de la carpeta «notas para web» (Word + foto + video por subcarpeta).",
    )
    parser.add_argument(
        "--placa",
        action="store_true",
        help="Foto-nota (etapa 1): subcarpeta de «videos notas actualidad» con Word + foto(s) SIN video → borrador + mail para revisar (con --file).",
    )
    parser.add_argument(
        "--placa-publish",
        action="store_true",
        help="Foto-nota (etapa 2, al aprobar): publica la nota web + la foto a FB/IG con todo el texto en el pie (con --file).",
    )
    parser.add_argument(
        "--placa-web",
        action="store_true",
        help="RESCATE: publica SOLO la nota web de una foto-nota que ya salió a las redes pero "
             "quedó con «web=omitido» (Wix estaba caído al aprobarla). NO vuelve a postear en "
             "ninguna red. Con --file; sin él, agarra la última que le falte la web.",
    )
    parser.add_argument(
        "--watchdog",
        action="store_true",
        help="VIGÍA de la cola: avisa por mail los trabajos del desgrabador que quedaron trabados o fallaron.",
    )
    # ── RADIO DEL CENTRO (solo redes, sin Wix; Drive/Gemini de radiodelcentro) ──
    parser.add_argument(
        "--transcribe-video-radio",
        action="store_true",
        help="RADIO (etapa 1): desgraba video(s) de la carpeta de radiodelcentro y arma el reel + mail. SIN --file = ESCANEA todos los nuevos (cron). Solo redes, sin Wix.",
    )
    parser.add_argument(
        "--publish-video-radio",
        action="store_true",
        help="RADIO (etapa 2, al aprobar): publica el reel a IG/FB @diarioyradio + Short al canal Radio del Centro (con --file).",
    )
    parser.add_argument(
        "--placa-radio",
        action="store_true",
        help="RADIO foto-nota (etapa 1): subcarpeta con foto(s) a reel branded + mail para revisar (con --file). Solo redes.",
    )
    parser.add_argument(
        "--placa-radio-publish",
        action="store_true",
        help="RADIO foto-nota (etapa 2, al aprobar): postea el reel de la foto a IG/FB (con --file).",
    )
    parser.add_argument(
        "--descartar-video-radio",
        action="store_true",
        help="RADIO: DESCARTA un reel antes de publicar (botón «Borrar» del mail): lo marca 'descartado' en el ledger (con --file). No toca posteos online.",
    )
    parser.add_argument(
        "--editar-video-radio",
        action="store_true",
        help="RADIO: CORRIGE el texto de un reel antes de publicar (botón «Editar» del mail): con --file + --titulo-b64/--texto-b64 (base64).",
    )
    parser.add_argument(
        "--y-publicar",
        action="store_true",
        help="Con --editar-video-radio: además de guardar el texto, PUBLICA en la misma corrida (evita la carrera editar/aprobar).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Cantidad de videos a procesar para --yt-seo (por defecto 15).",
    )
    parser.add_argument(
        "--file",
        type=str,
        default=None,
        help="Nombre del archivo de video (para --transcribe-video / --publish-video).",
    )
    parser.add_argument(
        "--uploader",
        type=str,
        default=None,
        help="Email del colaborador que subió el video (para --transcribe-video, lo pasa el Apps Script).",
    )
    parser.add_argument(
        "--titulo-b64",
        type=str,
        default=None,
        help="Título nuevo en base64 (UTF-8) para --editar-video-radio (lo manda el formulario web).",
    )
    parser.add_argument(
        "--texto-b64",
        type=str,
        default=None,
        help="Texto/cuerpo nuevo en base64 (UTF-8) para --editar-video-radio (lo manda el formulario web).",
    )
    parser.add_argument(
        "--mes",
        type=str,
        default=None,
        help="Mes YYYY-MM para --videos-report (por defecto, el mes anterior).",
    )
    parser.add_argument(
        "--folder",
        type=str,
        default=None,
        help="Ruta a la carpeta de posts (por defecto: valor de POSTS_FOLDER en .env).",
    )
    parser.add_argument(
        "--pages",
        type=str,
        default=None,
        help="Override de páginas SOLO para esta corrida (ej: 3,5,7). Si se omite, usa ALLOWED_PAGES.",
    )
    parser.add_argument(
        "--chequeo-reel",
        action="store_true",
        help="Revisa que el armador de reels esté sano (ffmpeg, filtros, tipografías) y arma "
             "un reel de prueba. No publica nada. Sirve para correrlo EN LA NUBE, donde el "
             "ffmpeg no es el mismo que en la PC.",
    )
    parser.add_argument(
        "--hour",
        type=int,
        default=int(get("SCHEDULE_HOUR") or 8),
        help="Hora de publicación diaria (0-23, por defecto 8).",
    )
    parser.add_argument(
        "--minute",
        type=int,
        default=int(get("SCHEDULE_MINUTE") or 0),
        help="Minuto de publicación diaria (0-59, por defecto 0).",
    )

    args = parser.parse_args()

    if args.check_config:
        cmd_check_config()
        return

    if args.chequeo_reel:
        import sys
        from video import autochequeo
        logger.info("Modo --chequeo-reel (no publica nada).")
        sys.exit(0 if autochequeo() else 1)

    folder = Path(args.folder) if args.folder else _default_folder()
    pages = _allowed_pages()
    if args.pages:  # override por corrida (ej: 7am=3,5,7 / 13hs=8,9)
        override = {int(p.strip()) for p in args.pages.split(",") if p.strip().isdigit()}
        if override:
            pages = override
            logger.info(f"Páginas override para esta corrida: {sorted(pages)}")

    # --- Historias (stories) ---
    if args.news_stories:
        from stories import run_news_stories
        logger.info(f"Modo --news-stories (dry_run={args.dry_run}). Carpeta: {folder}")
        run_news_stories(folder, pages, dry_run=args.dry_run)
        return
    if args.yt_live:
        from stories import run_youtube_live_story
        logger.info(f"Modo --yt-live (dry_run={args.dry_run}).")
        run_youtube_live_story(dry_run=args.dry_run)
        return
    if args.yt_notes:
        from stories import run_youtube_notes_stories
        logger.info(f"Modo --yt-notes (dry_run={args.dry_run}).")
        run_youtube_notes_stories(dry_run=args.dry_run)
        return
    if args.tapa:
        from tapa import run_tapa
        logger.info(f"Modo --tapa (dry_run={args.dry_run}).")
        run_tapa(dry_run=args.dry_run)
        return
    if args.grupo_clasificados:
        from stories import run_grupo_clasificados
        logger.info(f"Modo --grupo-clasificados (dry_run={args.dry_run}).")
        run_grupo_clasificados(dry_run=args.dry_run, forzar=args.forzar)
        return

    if args.canal_story:
        from stories import run_canal_story
        logger.info(f"Modo --canal-story (dry_run={args.dry_run}).")
        run_canal_story(dry_run=args.dry_run)
        return
    if args.repost:
        from repost import run_repost
        logger.info(f"Modo --repost (dry_run={args.dry_run}).")
        run_repost(dry_run=args.dry_run)
        return
    if args.mail:
        from mailer import run_mail
        logger.info(f"Modo --mail (dry_run={args.dry_run}).")
        run_mail(dry_run=args.dry_run)
        return
    if args.newsletter:
        from newsletter import run_newsletter
        logger.info(f"Modo --newsletter (dry_run={args.dry_run}).")
        run_newsletter(dry_run=args.dry_run)
        return
    if args.sepelios:
        from sepelios import run_sepelios
        logger.info(f"Modo --sepelios (dry_run={args.dry_run}).")
        run_sepelios(dry_run=args.dry_run)
        return
    if args.farmacias:
        from farmacias import run_farmacias
        logger.info(f"Modo --farmacias (dry_run={args.dry_run}).")
        run_farmacias(dry_run=args.dry_run)
        return
    if args.tapa_farmacias:
        from carrusel_tapa_farmacias import run_tapa_farmacias
        logger.info(f"Modo --tapa-farmacias (dry_run={args.dry_run}).")
        run_tapa_farmacias(dry_run=args.dry_run, solo_muro=args.solo_muro)
        return
    if args.tiktok_opciones:
        # Lo elegido en la pantalla de confirmación viaja como un solo argumento y se vuelca
        # al entorno, que es de donde `platforms.tiktok` lee las opciones de publicación.
        _aplicar_opciones_tiktok(args.tiktok_opciones)

    if args.muro_tapa_farmacias:
        from muro_tapa_farmacias import run_muro_tapa_farmacias
        logger.info(f"Modo --muro-tapa-farmacias (dry_run={args.dry_run}).")
        run_muro_tapa_farmacias(dry_run=args.dry_run)
        return

    if args.yt_facebook:
        from yt_a_facebook import run_yt_a_facebook
        logger.info(f"Modo --yt-facebook (dry_run={args.dry_run}).")
        run_yt_a_facebook(dry_run=args.dry_run)
        return
    if args.historia_entrevistados:
        import historia_entrevistados
        logger.info(f"Modo --historia-entrevistados (dry_run={args.dry_run}).")
        historia_entrevistados.correr(dry=args.dry_run)
        return
    if args.publicidades_programadas:
        import publicidades_programadas
        logger.info(f"Modo --publicidades-programadas (dry_run={args.dry_run}).")
        publicidades_programadas.correr(dry=args.dry_run)
        return
    if args.reels_listos:
        import reels_listos
        logger.info(f"Modo --reels-listos (dry_run={args.dry_run}).")
        reels_listos.correr(dry=args.dry_run)
        return
    if args.frenar_carrusel:
        import carruseles_categoria
        logger.info("Modo --frenar-carrusel.")
        if not carruseles_categoria.frenar(args.frenar_carrusel):
            raise SystemExit(1)
        return
    if args.notes_web:
        from carrusel_notas import run_notes_web
        logger.info(f"Modo --notes-web (dry_run={args.dry_run}). Carpeta: {folder}")
        run_notes_web(folder, pages, dry_run=args.dry_run)
        return
    if args.notes_carousel:
        from carrusel_notas import run_notes_carousel
        logger.info(f"Modo --notes-carousel (dry_run={args.dry_run}). Carpeta: {folder}")
        run_notes_carousel(folder, pages, dry_run=args.dry_run)
        return
    if args.reel:
        from reel import run_reel
        logger.info(f"Modo --reel (dry_run={args.dry_run}).")
        run_reel(dry_run=args.dry_run)
        return
    if args.transcribe_video:
        from transcriber import run_transcribe_video
        logger.info(f"Modo --transcribe-video (dry_run={args.dry_run}). file={args.file}")
        run_transcribe_video(file=args.file or "", uploader=args.uploader or "", dry_run=args.dry_run)
        return
    if args.publish_video:
        from transcriber import run_publish_video
        logger.info(f"Modo --publish-video (dry_run={args.dry_run}). file={args.file}")
        run_publish_video(file=args.file or "", dry_run=args.dry_run)
        return
    # ── RADIO DEL CENTRO (solo redes) ──
    if args.transcribe_video_radio:
        from transcriber_radio import run_transcribe_video_radio
        logger.info(f"Modo --transcribe-video-radio (dry_run={args.dry_run}). file={args.file or '(scan)'}")
        run_transcribe_video_radio(file=args.file or "", uploader=args.uploader or "", dry_run=args.dry_run)
        return
    if args.publish_video_radio:
        from transcriber_radio import run_publish_video_radio
        logger.info(f"Modo --publish-video-radio (dry_run={args.dry_run}). file={args.file}")
        run_publish_video_radio(file=args.file or "", dry_run=args.dry_run)
        return
    if args.placa_radio:
        from transcriber_radio import run_placa_radio
        logger.info(f"Modo --placa-radio (dry_run={args.dry_run}). folder={args.file}")
        run_placa_radio(folder=args.file or "", uploader=args.uploader or "", dry_run=args.dry_run)
        return
    if args.placa_radio_publish:
        from transcriber_radio import run_placa_radio_publish
        logger.info(f"Modo --placa-radio-publish (dry_run={args.dry_run}). folder={args.file}")
        run_placa_radio_publish(folder=args.file or "", dry_run=args.dry_run)
        return
    if args.descartar_video_radio:
        from transcriber_radio import run_descartar_video_radio
        logger.info(f"Modo --descartar-video-radio (dry_run={args.dry_run}). file={args.file}")
        run_descartar_video_radio(file=args.file or "", dry_run=args.dry_run)
        return
    if args.editar_video_radio:
        import base64
        from transcriber_radio import run_editar_video_radio

        def _dec_b64(s):
            if not s:
                return ""
            try:
                return base64.b64decode(s).decode("utf-8", "replace")
            except Exception as e:  # noqa: BLE001
                logger.error(f"--editar-video-radio: no pude decodificar base64 ({e}).")
                return ""
        titulo_nuevo = _dec_b64(args.titulo_b64)
        texto_nuevo = _dec_b64(args.texto_b64)
        logger.info(f"Modo --editar-video-radio (dry_run={args.dry_run}). file={args.file} "
                    f"titulo={len(titulo_nuevo)}c texto={len(texto_nuevo)}c publicar={args.y_publicar}")
        run_editar_video_radio(file=args.file or "", titulo=titulo_nuevo, texto=texto_nuevo,
                               publicar=args.y_publicar, dry_run=args.dry_run)
        return
    if args.videos_report:
        from reporte import run_videos_report
        logger.info(f"Modo --videos-report (dry_run={args.dry_run}). mes={args.mes}")
        run_videos_report(mes=args.mes, dry_run=args.dry_run)
        return

    if args.metricas_videos:
        from metricas import capturar_pendientes
        logger.info(f"Modo --metricas-videos (dry_run={args.dry_run}).")
        capturar_pendientes(dry_run=args.dry_run)

    if args.corresponsales_ranking:
        from ranking import run_corresponsales_ranking
        logger.info(f"Modo --corresponsales-ranking (dry_run={args.dry_run}). mes={args.mes}")
        run_corresponsales_ranking(mes=args.mes, dry_run=args.dry_run)
        return
    if args.yt_seo:
        from youtube_seo import run_generate
        logger.info(f"Modo --yt-seo (limit={args.limit}, dry_run={args.dry_run}).")
        run_generate(limit=args.limit, dry_run=args.dry_run)
        return
    if args.yt_seo_apply:
        from youtube_seo import run_apply
        logger.info(f"Modo --yt-seo-apply (dry_run={args.dry_run}).")
        run_apply(dry_run=args.dry_run)
        return
    if args.yt_seo_auto:
        from youtube_seo import run_auto
        logger.info(f"Modo --yt-seo-auto (dry_run={args.dry_run}).")
        run_auto(dry_run=args.dry_run)
        return
    if args.yt_desgrabar:
        from yt_desgrabador import run_yt_desgrabar
        logger.info(f"Modo --yt-desgrabar (dry_run={args.dry_run}).")
        run_yt_desgrabar(dry_run=args.dry_run)
        return
    if args.notas_web:
        from notas_web import run_notas_web
        logger.info(f"Modo --notas-web (dry_run={args.dry_run}).")
        run_notas_web(dry_run=args.dry_run)
        return
    if args.placa:
        from transcriber import run_placa
        logger.info(f"Modo --placa (dry_run={args.dry_run}). folder={args.file}")
        run_placa(folder=args.file or "", uploader=args.uploader or "", dry_run=args.dry_run)
        return
    if args.placa_publish:
        from transcriber import run_placa_publish
        logger.info(f"Modo --placa-publish (dry_run={args.dry_run}). folder={args.file}")
        run_placa_publish(folder=args.file or "", dry_run=args.dry_run)
        return
    if args.placa_web:
        from transcriber import run_placa_web
        logger.info(f"Modo --placa-web (dry_run={args.dry_run}). folder={args.file}")
        run_placa_web(folder=args.file or "", dry_run=args.dry_run)
        return

    if args.watchdog:
        from transcriber import run_watchdog
        logger.info(f"Modo --watchdog (dry_run={args.dry_run}).")
        run_watchdog(dry_run=args.dry_run)
        return

    if args.dry_run:
        from publisher import run_publish_cycle
        logger.info(f"Modo --dry-run. Carpeta: {folder}")
        run_publish_cycle(folder, pages, dry_run=True)
    elif args.run_now:
        from publisher import run_publish_cycle
        logger.info(f"Modo --run-now. Carpeta: {folder}")
        run_publish_cycle(folder, pages, dry_run=False)
    else:
        from scheduler import start
        start(folder, pages, hour=args.hour, minute=args.minute)


if __name__ == "__main__":
    main()
