"""Cuando un script legacy no deja datos, el error debe decir qué imprimió."""
import glob
import io
import logging
import os
import subprocess
import tempfile
import traceback
import unittest
from unittest import mock

import pipeline_runner
from pipeline_runner import _classify_error
from scrapers.legacy_adapter import LegacyScraperAdapter

SIN_CSV = "print('-> No se encontro API WordPress activa. Abortando.')\n"


class SalidaEnErrorTest(unittest.TestCase):

    def adaptador(self, carpeta, codigo):
        script = os.path.join(carpeta, "script.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(codigo)
        return LegacyScraperAdapter("fuente_de_prueba", script, carpeta, carpeta)

    def error_de(self, codigo, env=None):
        with tempfile.TemporaryDirectory() as carpeta, mock.patch.dict(os.environ, env or {}):
            adaptador = self.adaptador(carpeta, codigo)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    adaptador.scrape()
            finally:
                for handler in list(adaptador.logger.handlers):
                    handler.close()
                    adaptador.logger.removeHandler(handler)
            return str(ctx.exception)

    def test_sin_csv_incluye_codigo_y_lineas_de_diagnostico(self):
        error = self.error_de(SIN_CSV + "import sys; print('HTTP 403', file=sys.stderr)\n")
        self.assertIn("No se encontró CSV de salida", error)
        self.assertIn("código de salida: 0", error)
        self.assertIn("No se encontro API WordPress activa", error)
        self.assertIn("HTTP 403", error)

    def test_las_lineas_sin_patron_de_diagnostico_no_se_incluyen(self):
        error = self.error_de("for i in range(100): print(f'linea {i:03}')\nprint('Abortando')\n")
        self.assertIn("Abortando", error)
        self.assertNotIn("linea 099", error)
        self.assertNotIn("linea 050", error)

    def test_solo_las_ultimas_lineas_de_diagnostico(self):
        error = self.error_de("for i in range(100): print(f'HTTP 500 intento {i:03}')\n")
        self.assertIn("intento 099", error)
        self.assertNotIn("intento 050", error)

    def test_las_lineas_se_recortan_a_80_caracteres(self):
        error = self.error_de("print('HTTP 403 ' + 'x' * 500)\n")
        self.assertIn("HTTP 403 xx", error)
        self.assertNotIn("x" * 80, error)

    def test_una_linea_solo_pasa_si_empieza_con_un_prefijo_de_diagnostico(self):
        # Un titular inventado que CONTIENE un patrón en el medio ya no pasa (antes sí pasaba).
        error = self.error_de(
            "print('Titular ZZ-INVENTADO-004: caso resuelto tras HTTP 404 en la sala')\n"
            "print('Pausa por timeout en ZZ-INVENTADO-005')\n"
            "print('HTTP 404 pagina no encontrada')\n"
        )
        self.assertNotIn("ZZ-INVENTADO-004", error)
        self.assertNotIn("ZZ-INVENTADO-005", error)
        self.assertIn("HTTP 404 pagina no encontrada", error)

    def test_el_prefijo_se_reconoce_con_sangria(self):
        error = self.error_de("print('   [probe 2/4] HTTP 403 (server=cloudflare)')\n")
        self.assertIn("[probe 2/4] HTTP 403", error)

    def test_no_expone_el_token(self):
        secreto = "valor-secreto-de-prueba"
        error = self.error_de(
            "import os; print('HTTP 500 fallo con', os.environ['N8N_WEBHOOK_TOKEN'])\n",
            env={"N8N_WEBHOOK_TOKEN": secreto},
        )
        self.assertNotIn(secreto, error)
        self.assertIn("fallo con ***", error)

    def test_timeout_informa_el_tiempo_y_solo_lineas_de_diagnostico(self):
        expirado = subprocess.TimeoutExpired(
            "script", 1, output=b"esperando respuesta\nAbortando por timeout de la sonda")
        with mock.patch("scrapers.legacy_adapter.subprocess.run", side_effect=expirado):
            error = self.error_de("")
        self.assertIn("timeout: el script excedió", error)
        self.assertIn("Abortando por timeout de la sonda", error)
        self.assertNotIn("esperando respuesta", error)

    def test_el_filtro_deja_pasar_las_sondas(self):
        error = self.error_de("print('[probe 1/4] HTTP 403 (server=cloudflare)')\nprint('Sonda: sin respuesta')\n")
        self.assertIn("[probe 1/4] HTTP 403 (server=cloudflare)", error)
        self.assertIn("Sonda: sin respuesta", error)

    def test_la_linea_resumen_de_la_sonda_llega_al_error_y_clasifica_bloqueado(self):
        # Integración con el arreglo de la sonda: la línea que imprime observatorio_democratico.py.
        for linea in ("-> Sonda: moderna=403, legada=403", "-> Sonda: moderna=HTTP 403, legada=HTTP 403"):
            error = self.error_de(f"print({linea!r})\n")
            self.assertIn(linea, error)
            self.assertEqual(_classify_error(error)[0], "BLOQUEADO", linea)

    def test_http_403_sigue_clasificandose_como_bloqueado(self):
        error = self.error_de("print('HTTP 403 (server=cloudflare)')\n")
        self.assertEqual(_classify_error(error)[0], "BLOQUEADO")


class SinTextoDeNotasTest(unittest.TestCase):
    """El repositorio es público: ni el error, ni el reporte, ni los logs pueden llevar texto de notas."""

    SCRIPT = (
        "print('Titular inventado ZZ-INVENTADO-001')\n"
        "print('\U0001F4C4 Cuerpo inventado ZZ-INVENTADO-002')\n"
        "import sys; sys.exit(1)\n"
    )

    def test_el_texto_no_sale_en_error_reporte_ni_logs(self):
        with tempfile.TemporaryDirectory() as carpeta:
            script = os.path.join(carpeta, "script.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write(self.SCRIPT)
            adaptador = LegacyScraperAdapter("fuente_de_prueba", script, carpeta, carpeta)
            capturado = io.StringIO()
            manejador = logging.StreamHandler(capturado)
            manejador.setLevel(logging.DEBUG)
            adaptador.logger.addHandler(manejador)
            previo = adaptador.logger.level
            adaptador.logger.setLevel(logging.DEBUG)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    adaptador.scrape()
                error = str(ctx.exception)
                reporte = {"source": "fuente_de_prueba", "status": "ERROR", "error": error,
                           "traceback": "".join(traceback.format_exception(ctx.exception))}
                with mock.patch.object(pipeline_runner, "_log"):
                    pipeline_runner._save_report([reporte], carpeta)
                archivo = next(glob.iglob(os.path.join(carpeta, "pipeline_report_*.json")))
                with open(archivo, encoding="utf-8") as f:
                    contenido_reporte = f.read()
                with open(os.path.join(carpeta, "fuente_de_prueba.log"), encoding="utf-8") as f:
                    contenido_log = f.read()
            finally:
                adaptador.logger.setLevel(previo)
                for handler in list(adaptador.logger.handlers):
                    handler.close()
                    adaptador.logger.removeHandler(handler)
        self.assertIn("código de salida: 1", error)
        for nombre, texto in (("error", error), ("reporte", contenido_reporte),
                              ("logger", capturado.getvalue()), ("archivo de log", contenido_log)):
            self.assertNotIn("ZZ-INVENTADO", texto, nombre)


if __name__ == "__main__":
    unittest.main()
