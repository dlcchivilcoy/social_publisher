# -*- coding: utf-8 -*-
"""La pregunta final de los videos propios y las notas (utils/pregunta_final.py), sin red.

    venv\\Scripts\\python -m utils.test_pregunta_final
"""
import sys

sys.stdout.reconfigure(encoding="utf-8")

from utils import pregunta_final as PF  # noqa: E402

fallas, total = [], 0


def chequear(nombre, condicion):
    global total
    total += 1
    print(("OK  " if condicion else "MAL ") + nombre)
    if not condicion:
        fallas.append(nombre)


f = lambda t, x: "¿Cómo está la calle de tu barrio?"  # noqa: E731
chequear("NADA (nota triste), sin «?», con cifras o genérica sin cierre → sin pregunta",
         [PF.limpia(x) for x in ("NADA", "Hay 3 casos?", "¿Qué opinás", "")] == ["", "", "", ""])
chequear("una buena pasa y se le pone el «¿» si falta",
         PF.limpia("¿Fuiste a la fiesta?") == "¿Fuiste a la fiesta?" and PF.limpia("Fuiste a la fiesta?") == "¿Fuiste a la fiesta?")
con_tags = "Arreglan la calle\n\nComenzó el bacheo.\n\n🌐 www.diariolacampaña.com.ar\n\n#Chivilcoy #Noticias #Diario #Obras #Calles #Extra"
r = PF.agregar(con_tags, "t", "", pregunta_fn=f)
chequear("va ANTES de los hashtags (Instagram recorta lo que sigue al 5.º)",
         r.index("💬 ¿Cómo está") < r.index("#Chivilcoy") and r.endswith("#Extra"))
chequear("sin hashtags, al final; el titular y el link siguen arriba",
         PF.agregar("Titular\nhttps://x.com/n/a", "t", "", pregunta_fn=f) == "Titular\nhttps://x.com/n/a\n\n💬 ¿Cómo está la calle de tu barrio?")
chequear("sin pregunta (nota triste), el texto no cambia",
         PF.agregar(con_tags, "t", "", pregunta_fn=lambda t, x: "") == con_tags)
chequear("no se pone dos veces", PF.agregar(r, "t", "", pregunta_fn=f) == r)
import os  # noqa: E402

os.environ["PREGUNTA_FINAL"] = "0"
chequear("PREGUNTA_FINAL=0 la apaga", PF.pregunta("Un titular", "texto") == "")
os.environ.pop("PREGUNTA_FINAL")

print(f"\n{total - len(fallas)}/{total} bien")
sys.exit(1 if fallas else 0)
