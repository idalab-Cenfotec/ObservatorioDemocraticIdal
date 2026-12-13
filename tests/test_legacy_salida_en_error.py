"""Cuando un script legacy no deja datos, el error debe decir qué imprimió."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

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

    def test_sin_csv_incluye_stdout_y_stderr(self):
        error = self.error_de(SIN_CSV + "import sys; print('HTTP 403', file=sys.stderr)\n")
        self.assertIn("No se encontró CSV de salida", error)
        self.assertIn("No se encontro API WordPress activa", error)
        self.assertIn("HTTP 403", error)

    def test_solo_las_ultimas_lineas(self):
        error = self.error_de("for i in range(100): print(f'linea {i:03}')\n")
        self.assertIn("linea 099", error)
        self.assertNotIn("linea 050", error)

    def test_no_expone_el_token(self):
        secreto = "valor-secreto-de-prueba"
        error = self.error_de(
            "import os; print('fallo con', os.environ['N8N_WEBHOOK_TOKEN'])\n",
            env={"N8N_WEBHOOK_TOKEN": secreto},
        )
        self.assertNotIn(secreto, error)
        self.assertIn("fallo con ***", error)

    def test_timeout_con_salida_en_bytes(self):
        expirado = subprocess.TimeoutExpired("script", 1, output=b"esperando respuesta")
        with mock.patch("scrapers.legacy_adapter.subprocess.run", side_effect=expirado):
            error = self.error_de("")
        self.assertIn("esperando respuesta", error)


if __name__ == "__main__":
    unittest.main()
