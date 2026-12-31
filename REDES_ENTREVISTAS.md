# Reels de entrevistas: Instagram y Facebook, uno por hora (31/12/2026)

La PC de la radio (`dlc-video-pipeline`) corta los reels al mediodía y se apaga a las 20. Este
módulo los publica en @diarioyradio **uno por hora desde las 18, hasta vaciar la cola**, aunque sea
de madrugada: reel e historia, en Instagram y en Facebook.

- **Cola:** un archivo por reel en `state/redes_entrevistas/`, que escribe la PC. Los videos están
  en el Release `redes-entrevistas`. Los cerrados se borran solos a los 5 días.
- **Disparo:** `distribuidor.yml` (cada 20 minutos, de 6 a 23:40) mira si hay un turno y dispara
  `redes_entrevistas.yml`. De madrugada no pasa: si queda cola, la corrida espera el turno
  siguiente. Hay un horario propio de GitHub sólo de respaldo.
- **X y TikTok:** al tomar el turno dispara el distribuidor, que suelta el mismo recorte en Buffer.
- **Nunca dos veces:** cada archivo se escribe con el `sha` del que se leyó y se marca «publicando»
  antes de subir. Si algo se corta a la mitad, esa red queda en error y lo decide una persona.
- **Cuenta:** antes de publicar comprueba que las dos sean @diarioyradio; si no, no publica.
- **Registros públicos:** los tokens van sólo en el encabezado, nunca en una dirección.

Comprobar sin publicar: Actions → «Reels de entrevistas» → Run workflow → `--verificar`.
Pruebas: `python -m redes_entrevistas.test_cola`.
Apagar: en `dlc-video-pipeline`, `redes_por_hora.enabled: false` (la PC vuelve a publicar todo junto).
