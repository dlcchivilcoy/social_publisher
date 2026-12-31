"""python -m redes_entrevistas.test_cola   (GitHub y Meta falsos: no publica nada)"""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

from . import __main__ as principal
from . import cola

LUNES = datetime(2027, 1, 4, tzinfo=cola.ZONA)


def a_las(h, m=0, dias=0):
    return LUNES + timedelta(days=dias, hours=h, minutes=m)


class Reloj(datetime):
    actual = LUNES

    @classmethod
    def now(cls, tz=None):
        return cls.actual


class Noche(unittest.TestCase):
    def setUp(self):
        self.avisos = []
        self.repo, self.version, self.salio, self.falla, self.muerta = {}, 0, [], {}, set()
        for donde, nombre, valor in (
                (cola, "leer", self.leer), (cola, "guardar", self.guardar),
                (cola, "_se_baja", lambda u: u not in self.muerta),
                (cola, "_publicar_en", self.publicar),
                (cola.meta, "verificar_cuentas", lambda: None),
                (cola, "disparar", lambda w: self.avisos.append(w)),
                (cola.time, "sleep", self.dormir)):
            p = mock.patch.object(donde, nombre, valor)
            p.start()
            self.addCleanup(p.stop)

    def leer(self):
        return {k: (json.loads(t), s) for k, (t, s) in self.repo.items()}

    def guardar(self, doc, sha):
        if self.repo[doc["id"]][1] != sha:
            raise cola.Cambio(doc["id"])
        self.version += 1
        self.repo[doc["id"]] = (json.dumps(doc), f"v{self.version}")
        return f"v{self.version}"

    def publicar(self, red, doc, tmp):
        if red in self.falla:
            raise self.falla[red]
        self.salio.append((Reloj.actual.strftime("%H:%M"), doc["job"], red))
        return {"id": "1", "url": "u"}

    def dormir(self, s):
        Reloj.actual += timedelta(seconds=s)

    def poner(self, job, pieza=1, desde=None):
        i = f"e{job:05d}-p{pieza}"
        self.repo[i] = (json.dumps({
            "id": i, "job": job, "pieza": pieza, "estado": "pendiente", "tomada": None,
            "desde": (desde or a_las(18)).isoformat(), "video": f"v{job}", "video_historia": "h",
            "portada": "", "textos": {}, "redes": {r: {"pedido": "x", "estado": "pendiente"}
                                                   for r in cola.REDES}}), "v0")
        return i

    def doc(self, i):
        return json.loads(self.repo[i][0])

    def test_noche_larga_con_el_disparador_real(self):
        """Diez reels: el distribuidor pasa cada 20 minutos de 6 a 23:40, y de madrugada sigue
        sola la corrida que quedó esperando."""
        for n in range(1, 11):
            self.poner(n)
        relevos = []
        with mock.patch.object(principal, "datetime", Reloj), \
                mock.patch.object(cola, "datetime", Reloj), \
                mock.patch.object(cola, "limpiar", lambda: None), \
                mock.patch.object(principal, "_relevo", lambda: relevos.append(1)), \
                mock.patch.object(principal.time, "sleep", self.dormir), \
                mock.patch("utils.config.load_config", lambda: None):
            Reloj.actual = a_las(14)
            while Reloj.actual < a_las(12, dias=1):
                marca = Reloj.actual
                if 6 <= marca.hour <= 23 or relevos:
                    relevos.clear()
                    if cola.situacion([d for d, _ in self.leer().values()], marca)["listos"]:
                        self.assertEqual(principal.main([]), 0)
                Reloj.actual = max(Reloj.actual, marca + timedelta(minutes=20))
        horas = [h for h, _, red in self.salio if red == "instagram"]
        self.assertEqual([h[:2] for h in horas],
                         ["18", "19", "20", "21", "22", "23", "00", "01", "02", "03"])
        self.assertEqual([j for _, j, red in self.salio if red == "instagram"],
                         list(range(1, 11)))
        self.assertEqual(len(self.salio), 40)
        self.assertEqual(self.avisos, ["distribuidor.yml"] * 10)     # X y TikTok, a la par
        self.assertTrue(all(self.doc(i)["estado"] == "terminada" for i in self.repo))

    def test_uno_solo_por_hora(self):
        self.poner(1), self.poner(2)
        self.assertEqual(cola.pasada(a_las(17, 59))["accion"], "nada")
        self.assertEqual(cola.pasada(a_las(18, 1))["id"], "e00001-p1")
        self.assertEqual(cola.pasada(a_las(18, 41))["accion"], "nada")
        self.assertEqual(cola.pasada(a_las(19, 0))["id"], "e00002-p1")

    def test_si_el_disparador_se_atrasa_no_salen_pegados(self):
        self.poner(1), self.poner(2)
        cola.pasada(a_las(18, 50))
        self.assertEqual(cola.pasada(a_las(19, 5))["accion"], "nada")
        self.assertEqual(cola.pasada(a_las(19, 21))["accion"], "publicada")

    def test_una_red_que_falla_no_frena_a_las_otras_ni_se_repite(self):
        i = self.poner(1)
        self.falla["facebook"] = RuntimeError("500 https://x/y?access_token=SECRETO")
        self.assertEqual(cola.pasada(a_las(18))["errores"], ["facebook"])
        self.assertEqual(len(self.salio), 3)
        self.assertNotIn("SECRETO", self.repo[i][0])
        self.falla.clear()
        self.assertEqual(cola.pasada(a_las(19))["accion"], "nada")

    def test_un_corte_a_la_mitad_no_repite_lo_que_quedo_en_duda(self):
        i = self.poner(1)
        d = self.doc(i)
        d.update(estado="publicando", tomada=a_las(18).isoformat())
        d["redes"]["instagram"]["estado"] = "publicada"
        d["redes"]["facebook"]["estado"] = "publicando"
        self.repo[i] = (json.dumps(d), "v0")
        self.assertEqual(cola.pasada(a_las(18, 30))["accion"], "nada")
        cola.pasada(a_las(19, 20))
        self.assertEqual([r for _, _, r in self.salio], ["instagram_story", "facebook_story"])
        self.assertIn("puede haber salido igual", self.doc(i)["redes"]["facebook"]["error"])

    def test_la_pc_lo_cambio_justo_antes(self):
        i = self.poner(1)
        real = self.leer

        def leer_viejo():
            docs = real()
            self.repo[i] = (self.repo[i][0], "otro")
            return docs
        with mock.patch.object(cola, "leer", leer_viejo):
            self.assertEqual(cola.pasada(a_las(18))["accion"], "cambio")
        self.assertEqual(self.salio, [])

    def test_si_un_video_no_se_puede_bajar_sale_el_que_sigue(self):
        self.poner(1), self.poner(2)
        self.muerta.add("v1")
        self.assertEqual(cola.pasada(a_las(18))["id"], "e00002-p1")
        self.muerta.clear()
        self.assertEqual(cola.pasada(a_las(19))["id"], "e00001-p1")

    def test_cuenta_equivocada_no_publica(self):
        from . import meta
        respuesta = mock.Mock(status_code=200, json=lambda: {"username": "otra"})
        with mock.patch.object(meta, "get", lambda k: "x"), \
                mock.patch.object(meta.requests, "get", lambda *a, **k: respuesta):
            with self.assertRaises(meta.MetaError):
                VERIFICAR()


from .meta import verificar_cuentas as VERIFICAR  # noqa: E402 - la de verdad, sin el parche

if __name__ == "__main__":
    unittest.main()
