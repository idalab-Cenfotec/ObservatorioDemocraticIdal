"""Ingesta complementaria vía Firecrawl: limpieza del markdown, elección de enlaces, fechas, registros
y el comportamiento de scrape() (sin llamadas reales a la API)."""
import os
import tempfile
import unittest
from unittest import mock

from tests._util import RAIZ  # noqa: F401  (deja la raíz del repo en sys.path)
from scrapers import firecrawl_complementario as fc


def _scraper(clase, **env):
    carpeta = tempfile.mkdtemp()
    entorno = {"FIRECRAWL_API_KEY": "clave-de-prueba"}
    entorno.update(env)
    with mock.patch.dict(os.environ, entorno, clear=False),             mock.patch.object(clase, "_cargar_urls_conocidas"):    # sin llamadas de red en las pruebas
        s = clase(output_dir=carpeta, log_dir=carpeta)
    s.api_key = entorno["FIRECRAWL_API_KEY"]
    return s


def _nota(texto="Un párrafo largo de la nota que supera con holgura el mínimo. " * 8, **meta):
    m = {"statusCode": 200, "sourceURL": "https://ncrnoticias.com/salud/a/", "ogTitle": "Titular - NCR Noticias - Noticias Costa Rica",
         "article:published_time": "2026-12-09T08:30:52-06:00", "article:section": "Salud"}
    m.update(meta)
    return {"data": {"markdown": texto, "metadata": m}}


class TestLimpiarMarkdown(unittest.TestCase):
    def test_quita_ruido_de_pie_y_enlaces(self):
        md = ("Primer párrafo de la nota con bastante texto.\n\n## Subtítulo de la sección\n\n"
              "_«Una cita textual larga de alguien», dijo._\n\nEtiquetasfeesUNED\n\n"
              "[Continuar leyendo](https://x.cr/a)\n\n[Continuar leyendo](https://x.cr/b)\n")
        t = fc.limpiar_markdown(md)
        self.assertNotIn("Continuar leyendo", t)
        self.assertNotIn("Etiquetas", t)
        self.assertNotIn("#", t)
        self.assertIn("«Una cita textual larga de alguien», dijo.", t)
        self.assertNotIn("_«", t)

    def test_no_toca_guiones_bajos_dentro_de_palabras(self):
        self.assertIn("snake_case_nombre", fc.limpiar_markdown("Ganó 3_000 colones por snake_case_nombre hoy en el lugar."))

    def test_quita_imagenes_y_deja_texto_de_enlaces(self):
        t = fc.limpiar_markdown("![foto](http://x/a.jpg)\n\nLea el [informe oficial completo](http://x/i) del ministerio hoy.")
        self.assertEqual(t, "Lea el informe oficial completo del ministerio hoy.")

    def test_descarta_lineas_cortas_y_vacio(self):
        self.assertEqual(fc.limpiar_markdown("Menú\n\nCompartir"), "")
        self.assertEqual(fc.limpiar_markdown(None), "")

    def test_conserva_la_cita_destacada_sin_el_marcador(self):
        # Así llega una cita destacada de Acontecer en el markdown de Firecrawl.
        md = ("La mandataria calificó como «vergonzosa y aberrante» una entrevista reciente.\n\n"
              "> «Todos tenemos que regirnos por principios de ética en nuestra función»\n\n"
              "La presidenta sostuvo que el fiscal general ha acosado a su equipo.")
        t = fc.limpiar_markdown(md)
        self.assertIn("«Todos tenemos que regirnos por principios de ética en nuestra función»", t)
        self.assertNotIn(">", t)

    def test_quita_el_bloque_de_video_incrustado(self):
        # "ShortHorizontal" + miniatura + "Ver en YouTube" es el reproductor, no texto de la nota.
        md = ("La presidenta sostuvo que el fiscal general ha acosado a integrantes de su equipo.\n\n"
              "ShortHorizontal\n\n![miniatura](https://x.cr/i.jpg)\n\n[Ver en YouTube](https://youtu.be/x)\n\n"
              "## Críticas por declaraciones sobre compras públicas\n\n"
              "La mandataria vinculó esas declaraciones con la gestión del AyA.")
        t = fc.limpiar_markdown(md)
        self.assertNotIn("ShortHorizontal", t)
        self.assertNotIn("YouTube", t)
        self.assertIn("Críticas por declaraciones sobre compras públicas", t)   # el subtítulo sí se conserva

    def test_no_borra_frases_que_solo_contienen_la_palabra_horizontal(self):
        t = fc.limpiar_markdown("La línea horizontal del gráfico muestra la caída del tipo de cambio en el año.")
        self.assertIn("línea horizontal", t)


class TestSelectoresAcontecer(unittest.TestCase):
    def test_conserva_las_citas_destacadas_y_excluye_su_firma(self):
        ex = fc.AcontecerFirecrawlScraper.EXCLUIR
        self.assertNotIn("figure", ex)                          # "figure" a secas borraría las citas
        self.assertIn("figure:not(.nv2-cita-destacada)", ex)    # sigue fuera el resto de figuras (fotos)
        self.assertIn("figcaption", ex)                         # la firma de la cita


class TestSubtitulosEnOrden(unittest.TestCase):
    def test_los_tres_medios_piden_el_contenedor_completo(self):
        # Pedir solo "p" pierde los subtítulos; pedir p + h2 + h3 los manda al final del texto.
        for clase in (fc.NCRFirecrawlScraper, fc.TrivisionFirecrawlScraper, fc.AcontecerFirecrawlScraper):
            with self.subTest(clase.SOURCE_NAME):
                self.assertEqual(len(clase.INCLUIR), 1)
                self.assertFalse(clase.INCLUIR[0].endswith((" p", " h2", " h3")))

    def test_el_subtitulo_queda_donde_viene_en_el_markdown(self):
        md = ("Primer párrafo de la nota con bastante texto para el caso.\n\n"
              "## ¿Por qué la Sala Primera rechazó la demanda?\n\n"
              "Uno de los elementos determinantes para resolver el caso fue otro.")
        self.assertEqual(fc.limpiar_markdown(md).split("\n\n")[1], "¿Por qué la Sala Primera rechazó la demanda?")


class TestFechaCR(unittest.TestCase):
    def test_utc_a_hora_de_costa_rica(self):
        self.assertEqual(fc.fecha_cr("2026-12-09T17:00:00.000Z"), "2026-12-09 11:00:00")

    def test_con_desfase(self):
        self.assertEqual(fc.fecha_cr("2026-12-09T08:30:52-06:00"), "2026-12-09 08:30:52")

    def test_sin_zona_horaria_no_se_adivina(self):
        self.assertIsNone(fc.fecha_cr("2026-12-09T08:30:52"))

    def test_vacia_o_ilegible(self):
        for v in (None, "", "ayer", []):
            self.assertIsNone(fc.fecha_cr(v))

    def test_lista(self):
        self.assertEqual(fc.fecha_cr(["2026-12-09T17:00:00Z"]), "2026-12-09 11:00:00")


class TestElegirUrls(unittest.TestCase):
    def test_ncr(self):
        c = fc.NCRFirecrawlScraper
        links = ["https://ncrnoticias.com/sucesos/nota-a/", "https://ncrnoticias.com/sucesos/nota-a/#comentarios",
                 "https://ncrnoticias.com/category/sucesos/", "https://ncrnoticias.com/sucesos/",
                 "https://ncrnoticias.com/salud/nota-b/", "https://otro.com/salud/x/", "https://ncrnoticias.com/tag/x/y/"]
        self.assertEqual(fc.elegir_urls(links, c.PATRON, c.EXCLUIR_SEG, c.SOLO_SEG),
                         [("https://ncrnoticias.com/sucesos/nota-a/", "sucesos"), ("https://ncrnoticias.com/salud/nota-b/", "salud")])

    def test_trivision_solo_sus_secciones(self):
        c = fc.TrivisionFirecrawlScraper
        links = ["https://trivisioncr.com/noticias-de-politica/x/", "https://trivisioncr.com/sucesos/y/",
                 "https://trivisioncr.com/noticias-de-politica/"]
        self.assertEqual(fc.elegir_urls(links, c.PATRON, c.EXCLUIR_SEG, c.SOLO_SEG),
                         [("https://trivisioncr.com/noticias-de-politica/x/", "noticias-de-politica")])

    def test_acontecer_sin_barra_final_y_solo_sus_secciones(self):
        c = fc.AcontecerFirecrawlScraper
        links = ["https://acontecer.co.cr/nacionales/nota", "https://acontecer.co.cr/nacionales/nota/",
                 "https://acontecer.co.cr/acontecer-matutino/edicion", "https://acontecer.co.cr/categoria/nacionales",
                 "https://acontecer.co.cr/clima"]
        self.assertEqual(fc.elegir_urls(links, c.PATRON, c.EXCLUIR_SEG, c.SOLO_SEG),
                         [("https://acontecer.co.cr/nacionales/nota", "nacionales")])


class TestArmarRegistro(unittest.TestCase):
    def setUp(self):
        self.s = _scraper(fc.NCRFirecrawlScraper)

    def test_registro_valido_quita_sufijo_del_titulo(self):
        r = self.s.armar_registro("https://ncrnoticias.com/salud/a/", "salud", _nota())
        self.assertEqual(r["title"], "Titular")
        self.assertEqual(r["publication_date"], "2026-12-09 08:30:52")
        self.assertEqual(r["section"], "Salud")
        self.assertEqual(set(r), {"url", "title", "publication_date", "section", "full_text"})

    def test_destacadas_se_reemplaza_por_el_segmento(self):
        r = self.s.armar_registro("https://ncrnoticias.com/salud/a/", "ciencia-tecnologia", _nota(**{"article:section": "Destacadas"}))
        self.assertEqual(r["section"], "Ciencia tecnologia")

    def test_rechazos_con_motivo(self):
        casos = {
            "HTTP 403": _nota(statusCode=403),
            "la URL devuelta no coincide con la pedida": _nota(sourceURL="https://ncrnoticias.com/salud/otra/"),
            "sin título": _nota(ogTitle="", title="", headline=""),
            "sin fecha con zona horaria": _nota(**{"article:published_time": "2026-12-09T08:30:52"}),
            "sin sección": _nota(**{"article:section": ""}),
        }
        for motivo, resp in casos.items():
            s = _scraper(fc.NCRFirecrawlScraper)
            self.assertIsNone(s.armar_registro("https://ncrnoticias.com/salud/a/", "", resp), motivo)
            self.assertEqual(s.motivos, {motivo: 1})

    def test_texto_corto_se_rechaza(self):
        self.assertIsNone(self.s.armar_registro("https://ncrnoticias.com/salud/a/", "salud", _nota(texto="Muy corto para ser una nota.")))
        self.assertEqual(list(self.s.motivos), ["texto corto (< 300)"])

    def test_trivision_usa_el_mapa_de_secciones(self):
        s = _scraper(fc.TrivisionFirecrawlScraper)
        resp = _nota(sourceURL="https://trivisioncr.com/noticias-de-politica/x/", ogTitle="Titular")
        r = s.armar_registro("https://trivisioncr.com/noticias-de-politica/x/", "noticias-de-politica", resp)
        self.assertEqual(r["section"], "Política")


class TestScrape(unittest.TestCase):
    PORTADA = {"data": {"links": ["https://ncrnoticias.com/salud/a/", "https://ncrnoticias.com/salud/b/",
                                  "https://ncrnoticias.com/salud/c/", "https://ncrnoticias.com/category/x/"]}}

    def _respuesta(self, url):
        return _nota(sourceURL=url)

    def test_sin_clave_falla(self):
        s = _scraper(fc.NCRFirecrawlScraper)
        s.api_key = ""
        with self.assertRaises(fc.FirecrawlError):
            s.scrape()

    def test_portada_sin_notas_falla_en_vez_de_devolver_cero(self):
        s = _scraper(fc.NCRFirecrawlScraper)
        with mock.patch.object(s, "_llamar", return_value={"data": {"links": ["https://ncrnoticias.com/category/x/"]}}):
            with self.assertRaises(fc.FirecrawlError):
                s.scrape()

    def test_omite_las_notas_ya_en_la_base_y_respeta_el_tope(self):
        s = _scraper(fc.NCRFirecrawlScraper)
        s.incremental = True
        s.known_keys = {"ncrnoticias.com/salud/a"}
        s.max_notas = 1
        llamadas = []

        def falso(payload):
            llamadas.append(payload["url"])
            return self.PORTADA if payload["url"] == s.BASE_URL else self._respuesta(payload["url"])
        with mock.patch.object(s, "_llamar", side_effect=falso), mock.patch.object(fc.time, "sleep"):
            regs = s.scrape()
        self.assertEqual([r["url"] for r in regs], ["https://ncrnoticias.com/salud/b/"])
        self.assertEqual(llamadas, ["https://ncrnoticias.com", "https://ncrnoticias.com/salud/b/"])
        self.assertEqual(s.omitidos_conocidos, 1)

    def test_si_todas_las_notas_son_inservibles_falla(self):
        s = _scraper(fc.NCRFirecrawlScraper)

        def falso(payload):
            return self.PORTADA if payload["url"] == s.BASE_URL else _nota(statusCode=403, sourceURL=payload["url"])
        with mock.patch.object(s, "_llamar", side_effect=falso), mock.patch.object(fc.time, "sleep"):
            with self.assertRaises(fc.FirecrawlError):
                s.scrape()

    def test_sin_creditos_corta_de_inmediato(self):
        s = _scraper(fc.NCRFirecrawlScraper)

        def falso(payload):
            if payload["url"] == s.BASE_URL:
                return self.PORTADA
            raise fc.FirecrawlAccesoError("HTTP 402")
        with mock.patch.object(s, "_llamar", side_effect=falso) as m, mock.patch.object(fc.time, "sleep"):
            with self.assertRaises(fc.FirecrawlAccesoError):
                s.scrape()
        self.assertEqual(m.call_count, 2)    # portada + la primera nota; no insiste con las demás

    def test_todo_acepta_la_prueba_en_modo_test(self):
        carpeta = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"FIRECRAWL_API_KEY": "x"}),                 mock.patch.object(fc.NCRFirecrawlScraper, "_cargar_urls_conocidas"):
            s = fc.NCRFirecrawlScraper(output_dir=carpeta, log_dir=carpeta, test_mode=True)
        self.assertEqual(s.max_notas, fc.MAX_NOTAS_TEST)

    def test_nombres_de_archivo_no_chocan_con_otros_scrapers(self):
        s = _scraper(fc.AcontecerFirecrawlScraper)
        self.assertTrue(os.path.basename(s._get_output_filename()).startswith("firecrawl_acontecer_cr_"))
        self.assertIn("discarded", s._get_log_filename())


class TestLlamar(unittest.TestCase):
    def _resp(self, codigo, cuerpo=None):
        r = mock.Mock(status_code=codigo)
        r.json.return_value = cuerpo or {}
        r.raise_for_status.side_effect = None if codigo < 400 else RuntimeError(codigo)
        return r

    def test_sin_creditos_o_clave_invalida(self):
        for codigo in (401, 402, 403):
            s = _scraper(fc.NCRFirecrawlScraper)
            with mock.patch.object(fc.requests, "post", return_value=self._resp(codigo)):
                with self.assertRaises(fc.FirecrawlAccesoError):
                    s._llamar({"url": "x"})

    def test_reintenta_en_429_y_luego_responde(self):
        s = _scraper(fc.NCRFirecrawlScraper)
        with mock.patch.object(fc.requests, "post", side_effect=[self._resp(429), self._resp(200, {"ok": 1})]), \
                mock.patch.object(fc.time, "sleep"):
            self.assertEqual(s._llamar({"url": "x"}), {"ok": 1})

    def test_se_rinde_tras_los_reintentos(self):
        s = _scraper(fc.NCRFirecrawlScraper)
        with mock.patch.object(fc.requests, "post", return_value=self._resp(503)), mock.patch.object(fc.time, "sleep"):
            with self.assertRaises(fc.FirecrawlError):
                s._llamar({"url": "x"})

    def test_la_clave_no_aparece_en_los_mensajes_de_error(self):
        s = _scraper(fc.NCRFirecrawlScraper)
        with mock.patch.object(fc.requests, "post", return_value=self._resp(402)):
            with self.assertRaises(fc.FirecrawlAccesoError) as cm:
                s._llamar({"url": "x"})
        self.assertNotIn("clave-de-prueba", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
