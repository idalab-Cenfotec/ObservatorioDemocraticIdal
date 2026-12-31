"""Ningún texto de nota debe subirse a GitHub (repositorio público)."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import enviar_grupo

FLUJOS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
FLUJO = FLUJOS / "pipeline.yml"
CABECERA = "source|url|title|publication_date|scraping_date|section|full_text|language\n"
TEXTO = "Cuerpo de la nota que nunca debe salir en un reporte. " * 10


def fila(url):
    return f"fuente|{url}|Un título|2026-12-13|2026-12-13|Nacional|{TEXTO}|es\n"


class FlujoTest(unittest.TestCase):

    def setUp(self):
        self.flujo = FLUJO.read_text(encoding="utf-8")

    def test_solo_se_suben_reportes_json(self):
        pasos = self.flujo.split("actions/upload-artifact@")[1:]
        self.assertEqual(len(pasos), 9)   # conteo exacto: borrar o agregar una subida obliga a revisar
        for paso in pasos:
            self.assertIn("path: logs/*.json", paso.split("retention-days")[0])

    def test_la_cache_no_guarda_notas(self):
        for paso in self.flujo.split("actions/cache@")[1:]:
            self.assertIn("path: ~/.cache/ms-playwright", paso.split("key:")[0])

    def test_cada_grupo_envia_salvo_en_modo_prueba(self):
        for n in range(1, 9):
            self.assertIn(f"enviar_grupo.py enviar --grupo {n}\n", self.flujo)
        self.assertEqual(self.flujo.count("- name: Enviar a PostgreSQL\n"
                                          "        if: ${{ always() && github.event.inputs.test_mode != 'true' }}"), 8)


class TodosLosFlujosTest(unittest.TestCase):
    """Ningún workflow (pipeline, rescate, los que se agreguen) puede subir texto de notas."""

    def setUp(self):
        self.archivos = sorted(FLUJOS.glob("*.yml")) + sorted(FLUJOS.glob("*.yaml"))
        self.assertIn("rescue.yml", [a.name for a in self.archivos])

    def pasos(self, uso):
        for archivo in self.archivos:
            for paso in archivo.read_text(encoding="utf-8").split(uso)[1:]:
                yield archivo.name, paso

    def test_todo_upload_artifact_sube_solo_reportes_json(self):
        subidas = {}
        for nombre, paso in self.pasos("actions/upload-artifact@"):
            subidas[nombre] = subidas.get(nombre, 0) + 1
            bloque = paso.split("retention-days")[0]
            rutas = re.findall(r"^\s*path:\s*(.*)$", bloque, re.MULTILINE)
            self.assertEqual(rutas, ["logs/*.json"], nombre)
            self.assertNotIn("output/", bloque, nombre)
        # Conteos exactos por workflow: un paso borrado o agregado hace fallar la prueba.
        self.assertEqual(subidas, {"pipeline.yml": 9, "rescue.yml": 1})

    def test_el_rescate_avisa_que_sin_carga_no_se_conserva(self):
        texto = (FLUJOS / "rescue.yml").read_text(encoding="utf-8")
        self.assertIn("cargar_a_postgres != 'true'", texto)
        self.assertIn("NO se conserva", texto)
        self.assertIn("con false lo recolectado no se conserva", texto)

    def test_toda_cache_guarda_solo_el_navegador(self):
        for nombre, paso in self.pasos("actions/cache@"):
            rutas = re.findall(r"^\s*path:\s*(.*)$", paso.split("key:")[0], re.MULTILINE)
            self.assertEqual(rutas, ["~/.cache/ms-playwright"], nombre)

    def test_ningun_path_menciona_output(self):
        for archivo in self.archivos:
            for linea in archivo.read_text(encoding="utf-8").splitlines():
                if linea.strip().startswith(("path:", "- output")):
                    self.assertNotIn("output/", linea, archivo.name)

    def test_el_rescate_carga_desde_output_en_el_mismo_job(self):
        texto = (FLUJOS / "rescue.yml").read_text(encoding="utf-8")
        self.assertIn('python cargar_csv_a_postgres.py "output/*.csv"', texto)


class EnvioTest(unittest.TestCase):

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.output, self.logs = Path(d.name) / "output", Path(d.name) / "logs"
        self.output.mkdir()
        (self.output / "a_20261213.csv").write_text(
            CABECERA + fila("https://x.cr/1") + fila("https://www.x.cr/1/") + fila("https://x.cr/2"),
            encoding="utf-8")
        mock.patch.object(enviar_grupo.time, "sleep").start()
        self.addCleanup(mock.patch.stopall)

    def reporte(self):
        texto = next(self.logs.glob("envio_n8n_grupo1_*.json")).read_text(encoding="utf-8")
        self.assertNotIn("Cuerpo de la nota", texto)
        self.assertNotIn("secreto.example", texto)
        return json.loads(texto)

    def correr(self, respuesta):
        with mock.patch("corpus_updater.requests.post", side_effect=respuesta) as post:
            codigo = enviar_grupo.enviar("1", self.output, self.logs, "https://secreto.example/w", "t")
        return codigo, post

    def test_envia_sin_urls_repetidas_y_deja_solo_conteos(self):
        ok = mock.Mock(**{"json.return_value": {"recibidos": 2, "insertados": 2}})
        codigo, post = self.correr([ok])
        self.assertEqual(codigo, 0)
        self.assertEqual(len(post.call_args.kwargs["json"]["articulos"]), 2)
        self.assertEqual(self.reporte()["insertados"], 2)
        self.assertEqual(enviar_grupo.resumen(self.logs), 0)

    def test_un_envio_que_falla_queda_en_rojo(self):
        fallo = enviar_grupo.requests.ConnectionError("https://secreto.example/w no responde")
        codigo, post = self.correr([fallo] * 3)
        self.assertEqual(codigo, 1)
        self.assertEqual(post.call_count, 3)
        self.assertEqual(self.reporte()["error"], "ConnectionError")
        self.assertEqual(enviar_grupo.resumen(self.logs), 1)

    def test_csv_sin_las_columnas_no_se_ignora(self):
        (self.output / "roto_20261213.csv").write_text("url\nhttps://x.cr/3\n", encoding="utf-8")
        _, ilegibles = enviar_grupo.leer_notas(self.output)
        self.assertEqual(ilegibles, ["roto_20261213.csv"])

    def test_sin_ningun_reporte_es_falla(self):
        _, fallas, _ = enviar_grupo.evaluar_reportes([])
        self.assertTrue(fallas)


if __name__ == "__main__":
    unittest.main()
