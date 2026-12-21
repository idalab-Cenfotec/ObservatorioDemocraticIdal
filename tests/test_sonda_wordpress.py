"""La sonda de WordPress deja el motivo del fallo en el log sin registrar cuerpos ni cookies,
y sin cambiar lo que devuelve ni cuántas peticiones hace."""
import unittest
from unittest import mock

from tests._util import RAIZ  # noqa: F401
import requests
from scrapers.observatorio_democratico import _probe_is_wp_json
from pipeline_runner import _classify_error

MARCADOR = "ZZ-INVENTADO-003"


class Resp:
    def __init__(self, status=200, body=b"[]", headers=None):
        self.status_code = status
        self.content = body
        self.headers = headers or {}

    def json(self):
        import json
        return json.loads(self.content.decode("utf-8"))


class Sesion:
    """Devuelve las respuestas (o lanza las excepciones) en orden; repite la última."""
    def __init__(self, *items):
        self.items = list(items)
        self.llamadas = 0

    def get(self, url, **kw):
        i = min(self.llamadas, len(self.items) - 1)
        self.llamadas += 1
        it = self.items[i]
        if isinstance(it, BaseException):
            raise it
        return it


def sondear(*items):
    ses, logs, sleeps = Sesion(*items), [], []
    motivo = {}
    ok = _probe_is_wp_json(ses, "https://ejemplo.invalid/x", log=logs.append, sleep=sleeps.append, motivo=motivo)
    return ok, ses.llamadas, logs, sleeps, motivo


class TestSonda(unittest.TestCase):
    def test_lista_y_lista_vacia(self):
        self.assertEqual(sondear(Resp(body=b'[{"id": 1}]'))[:2], (True, 1))
        self.assertEqual(sondear(Resp(body=b"[]"))[:2], (True, 1))

    def test_dict_no_es_lista(self):
        ok, n, logs, _, motivo = sondear(Resp(body=b'{"a": 1}'))
        self.assertFalse(ok)
        self.assertEqual(n, 1)  # igual que el original: un JSON que no es lista no se reintenta
        self.assertTrue(any("JSON no es lista (tipo dict)" in l for l in logs))
        self.assertIn("JSON no es lista", motivo["ultimo"])

    def test_403_un_intento_con_cabeceras_sin_cuerpo(self):
        cab = {"Server": "nginx", "CF-RAY": "abc123-SJC", "Content-Type": "text/html", "Content-Length": "55",
               "Set-Cookie": "sesion=SECRETO"}
        ok, n, logs, sleeps, _ = sondear(Resp(403, MARCADOR.encode(), cab))
        self.assertEqual((ok, n, sleeps), (False, 1, []))
        texto = "\n".join(logs)
        self.assertIn("HTTP 403", texto)
        for c in ("Server=nginx", "CF-RAY=abc123-SJC", "Content-Type=text/html", "Content-Length=55"):
            self.assertIn(c, texto)
        self.assertNotIn(MARCADOR, texto)
        self.assertNotIn("SECRETO", texto)

    def test_404_y_500(self):
        for codigo in (404, 500):
            ok, n, logs, _, _ = sondear(Resp(codigo, b"x"))
            self.assertEqual((ok, n), (False, 1))
            self.assertTrue(any(f"HTTP {codigo}" in l for l in logs))

    def test_429_y_503_reintentan(self):
        for codigo in (429, 503):
            ok, n, logs, sleeps, _ = sondear(Resp(codigo, b"x", {"Retry-After": "30"}))
            self.assertEqual((ok, n, sleeps), (False, 4, [20] * 4))
            self.assertTrue(all("Retry-After=30" in l and f"HTTP {codigo}" in l for l in logs))

    def test_503_y_luego_200_valido(self):
        ok, n, _, sleeps, _ = sondear(Resp(503, b"x"), Resp(body=b"[]"))
        self.assertEqual((ok, n, sleeps), (True, 2, [20]))

    def test_200_vacio(self):
        ok, n, logs, sleeps, _ = sondear(Resp(200, b""))
        self.assertEqual((ok, n, sleeps), (False, 4, [3] * 4))
        self.assertTrue(any("HTTP 200 cuerpo vacío" in l for l in logs))

    def test_json_invalido_solo_rango_de_tamano(self):
        cuerpo = f"<html>{MARCADOR}</html>".encode()
        ok, n, logs, sleeps, _ = sondear(Resp(200, cuerpo))
        self.assertEqual((ok, n, sleeps), (False, 4, [3] * 4))
        texto = "\n".join(logs)
        self.assertIn("respuesta no es JSON (tamaño <1KB)", texto)
        self.assertNotIn(MARCADOR, texto)
        self.assertNotIn(str(len(cuerpo)), texto)

    def test_rangos_de_tamano(self):
        from scrapers.observatorio_democratico import _rango_tamano
        self.assertEqual([_rango_tamano(n) for n in (0, 1023, 1024, 10240, 10241, 14290)],
                         ["<1KB", "<1KB", "1-10KB", "1-10KB", ">10KB", ">10KB"])

    def test_tamano_14290_no_reclasifica_el_error(self):
        # Antes: "longitud 14290" contiene "429" y _classify_error lo marcaba RATE LIMIT.
        cuerpo = b"<html>" + b"a" * (14290 - len(b"<html>"))
        self.assertEqual(len(cuerpo), 14290)
        ok, n, logs, _, motivo = sondear(Resp(200, cuerpo))
        self.assertFalse(ok)
        texto = "-> Sonda: moderna=%s, legada=HTTP 403\n" % motivo["ultimo"] + "\n".join(logs)
        self.assertIn("tamaño >10KB", texto)
        self.assertNotIn("14290", texto)
        self.assertEqual(_classify_error(texto)[0], "BLOQUEADO")
        # y con la 404 en la otra ruta (el caso "5000 + 404" que daba URL INVÁLIDA)
        cuerpo5 = b"x" * 5000
        _, _, logs5, _, motivo5 = sondear(Resp(200, cuerpo5))
        texto5 = "-> Sonda: moderna=%s, legada=HTTP 403\n" % motivo5["ultimo"] + "\n".join(logs5)
        self.assertEqual(_classify_error(texto5)[0], "BLOQUEADO")

    def test_get_lanza_valueerror_y_no_hay_respuesta(self):
        # Rama `r is None`: el propio get lanza ValueError (p. ej. InvalidURL), así que no existe r.content.
        # Igual que el original: se trata como "no es JSON", se reintenta con espera de 3 s y devuelve False.
        ok, n, logs, sleeps, motivo = sondear(ValueError("url invalida"))
        self.assertEqual((ok, n, sleeps), (False, 4, [3] * 4))
        self.assertTrue(all("respuesta no es JSON (tamaño <1KB)" in l for l in logs))
        self.assertEqual(motivo["ultimo"], "HTTP 200 respuesta no es JSON")

    def test_excepciones_un_intento(self):
        for exc in (requests.exceptions.ConnectionError("x"), requests.exceptions.SSLError("x"),
                    requests.exceptions.Timeout("x")):
            ok, n, logs, sleeps, _ = sondear(exc)
            self.assertEqual((ok, n, sleeps), (False, 1, []))
            self.assertTrue(any(f"excepción {type(exc).__name__}" in l for l in logs))

    def test_marcador_en_cuerpo_nunca_en_el_log(self):
        casos = [Resp(403, MARCADOR.encode()), Resp(429, MARCADOR.encode()), Resp(200, MARCADOR.encode()),
                 Resp(200, ('{"a": "%s"}' % MARCADOR).encode()), Resp(500, MARCADOR.encode())]
        for c in casos:
            self.assertNotIn(MARCADOR, "\n".join(sondear(c)[2]))


class TestClasificacion(unittest.TestCase):
    def _clase(self, *items):
        _, _, logs, _, motivo = sondear(*items)
        linea = f"-> Sonda: moderna={motivo['ultimo']}, legada={motivo['ultimo']}"
        return _classify_error("\n".join(logs + [linea]))[0]

    def test_403_es_bloqueado(self):
        self.assertEqual(self._clase(Resp(403, b"x", {"Server": "nginx"})), "BLOQUEADO")

    def test_ssl_real_es_ssl(self):
        self.assertEqual(self._clase(requests.exceptions.SSLError("x")), "SSL")

    def test_403_con_server_ssl_sigue_bloqueado(self):
        cab = {"Server": "Apache mod_ssl timeout dns 429 certificate", "CF-RAY": "4290403-SJC"}
        self.assertEqual(self._clase(Resp(403, b"x", cab)), "BLOQUEADO")


if __name__ == "__main__":
    unittest.main()
