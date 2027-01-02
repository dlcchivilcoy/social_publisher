"""Instagram contesta «Media ID is not available» (9007) aunque el contenedor ya esté listo: se espera y se reintenta,
sin duplicar. Sin red.   python -m utils.test_instagram_no_listo"""
import sys

from platforms import instagram as IG

fallas = []


def chequear(nombre, ok):
    print(("OK  " if ok else "MAL ") + nombre)
    if not ok:
        fallas.append(nombre)


class R:
    def __init__(self, codigo, cuerpo):
        self.status_code, self._c, self.ok, self.text = codigo, cuerpo, codigo < 400, str(cuerpo)

    def json(self):
        return self._c


NO_LISTO = R(400, {"error": {"message": "Media ID is not available", "code": 9007, "error_subcode": 2207027,
                             "is_transient": False}})
ROTO = R(400, {"error": {"message": "Invalid parameter", "code": 100, "is_transient": False}})


def correr(respuestas, ya=""):
    pedidos = []
    cola = list(respuestas)
    guardado = IG.requests.post, IG._ya_publicado, IG.time.sleep
    IG.requests.post = lambda *a, **k: (pedidos.append(1), cola.pop(0))[1]
    IG._ya_publicado = lambda *a, **k: ya
    IG.time.sleep = lambda s: None
    try:
        return IG._publicar_contenedor("u", "t", "c", "publicar carrusel", caption="x"), len(pedidos)
    except Exception as e:  # noqa: BLE001
        return type(e).__name__, len(pedidos)
    finally:
        IG.requests.post, IG._ya_publicado, IG.time.sleep = guardado


if __name__ == "__main__":
    chequear("no estaba listo: espera, reintenta y sale", correr([NO_LISTO, R(200, {"id": "9"})]) == ("9", 2))
    chequear("si en el medio salió igual, no lo duplica", correr([NO_LISTO], ya="7") == ("7", 1))
    chequear("si nunca queda listo, falla después de 4 intentos", correr([NO_LISTO] * 4) == ("RuntimeError", 4))
    chequear("un error de verdad no se reintenta", correr([ROTO]) == ("RuntimeError", 1))
    print(f"--- {4 - len(fallas)}/4 ---")
    sys.exit(1 if fallas else 0)
