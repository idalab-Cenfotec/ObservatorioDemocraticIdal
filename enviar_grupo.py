#!/usr/bin/env python3
"""Envía a PostgreSQL lo que scrapeó un grupo, sin subir el texto de las notas a GitHub.

El repositorio es público: cualquier artefacto o caché con el texto completo queda
fuera de la capa interna (Ley 6683, Ley 8968). Por eso cada grupo manda sus notas
al webhook de N8N desde su propia máquina y a GitHub solo llega un JSON con conteos.

    python enviar_grupo.py enviar --grupo 1     # en cada job de scraping
    python enviar_grupo.py resumen              # al final: suma los reportes
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

from corpus_updater import CR_TZ, REQUIRED_COLUMNS, SEPARATOR, enviar_a_n8n
from output_cleaner import cargar_exclusiones, url_key
from verificar_escritura_dual import evaluar_envio

INTENTOS = 3
ESPERA_SEGUNDOS = 30
CONTEOS = ("enviados", "recibidos", "insertados", "ya_existian", "rechazados")


def leer_notas(output_dir: Path) -> tuple[pd.DataFrame, list[str]]:
    """(notas del grupo sin URLs repetidas ni excluidas, archivos que no se pudieron leer)."""
    frames, ilegibles = [], []
    for f in sorted(output_dir.glob("*.csv")):
        if "_discarded" in f.name or "_backup" in f.name:
            continue
        try:
            df = pd.read_csv(f, sep=SEPARATOR, dtype=str, on_bad_lines="skip", encoding="utf-8-sig")
        except pd.errors.EmptyDataError:
            continue
        except Exception:
            ilegibles.append(f.name)
            continue
        if not set(REQUIRED_COLUMNS) <= set(df.columns):
            ilegibles.append(f.name)
            continue
        frames.append(df[REQUIRED_COLUMNS])
    if not frames:
        return pd.DataFrame(columns=REQUIRED_COLUMNS), ilegibles

    notas = pd.concat(frames, ignore_index=True).dropna(subset=["url"])
    claves = notas["url"].map(url_key)
    notas = notas[~claves.duplicated() & ~claves.isin(cargar_exclusiones())]
    return notas.reset_index(drop=True), ilegibles


def _motivo(e: Exception) -> str:
    """Motivo publicable: el mensaje original puede traer la URL del webhook o texto de una nota."""
    estado = getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} (HTTP {estado})" if estado else type(e).__name__


def enviar(grupo: str, output_dir: Path, logs_dir: Path, webhook_url: str | None,
           webhook_token: str | None) -> int:
    notas, ilegibles = leer_notas(output_dir)
    reporte = {"grupo": grupo, "ilegibles": ilegibles, "error": None,
               "notas": len(notas), **{k: 0 for k in CONTEOS}}

    if len(notas) and not (webhook_url and webhook_token):
        reporte["error"] = "falta N8N_WEBHOOK_URL o N8N_WEBHOOK_TOKEN"
    elif len(notas):
        # Reenviar un lote ya insertado no duplica: PostgreSQL lo cuenta como "ya existía".
        for intento in range(1, INTENTOS + 1):
            try:
                reporte.update(enviar_a_n8n(notas, webhook_url, webhook_token))
                reporte["error"] = None
                break
            except Exception as e:
                reporte["error"] = _motivo(e)
                print(f"Intento {intento}/{INTENTOS} falló: {reporte['error']}")
                if intento < INTENTOS:
                    time.sleep(ESPERA_SEGUNDOS * intento)

    logs_dir.mkdir(parents=True, exist_ok=True)
    ruta = logs_dir / f"envio_n8n_grupo{grupo}_{datetime.now(CR_TZ):%Y%m%d}.json"
    ruta.write_text(json.dumps(reporte, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(reporte, ensure_ascii=False))
    return 1 if reporte["error"] or ilegibles else 0


def evaluar_reportes(reportes: list[dict]) -> tuple[dict, list[str], list[str]]:
    """(totales, fallas, avisos) de los reportes de todos los grupos."""
    totales = {k: sum(int(r.get(k, 0)) for r in reportes) for k in CONTEOS}
    fallas, avisos = [], []
    if not reportes:
        fallas.append("ningún grupo dejó reporte de envío")
    for r in reportes:
        grupo = f"grupo {r.get('grupo')}"
        if r.get("ilegibles"):
            fallas.append(f"{grupo}: CSV que no se pudieron leer: {', '.join(r['ilegibles'])}")
        if r.get("error"):
            fallas.append(f"{grupo}: {r.get('notas', 0)} notas sin enviar ({r['error']})")
            continue
        f, a = evaluar_envio(r, [])
        fallas += [f"{grupo}: {x}" for x in f]
        avisos += [f"{grupo}: {x}" for x in a]
    return totales, fallas, avisos


def resumen(carpeta: Path) -> int:
    reportes = [json.loads(f.read_text(encoding="utf-8"))
                for f in sorted(carpeta.rglob("envio_n8n_*.json"))]
    t, fallas, avisos = evaluar_reportes(reportes)
    lineas = [f"## Carga a PostgreSQL: {'DESVIACION' if fallas else 'OK'}",
              f"- Grupos con reporte: {len(reportes)}",
              f"- Enviadas: {t['enviados']:,} (nuevas {t['insertados']:,}, "
              f"ya existían {t['ya_existian']:,}, rechazadas {t['rechazados']:,})"]
    lineas += [f"- ❌ {f}" for f in fallas] + [f"- ⚠ {a}" for a in avisos]
    texto = "\n".join(lineas)
    print(texto)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(texto + "\n")
    return 1 if fallas else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="orden", required=True)
    e = sub.add_parser("enviar")
    e.add_argument("--grupo", required=True)
    e.add_argument("--output", default="output")
    e.add_argument("--logs", default="logs")
    r = sub.add_parser("resumen")
    r.add_argument("--carpeta", default="artifacts")
    a = ap.parse_args()
    if a.orden == "resumen":
        return resumen(Path(a.carpeta))
    return enviar(a.grupo, Path(a.output), Path(a.logs),
                  os.environ.get("N8N_WEBHOOK_URL"), os.environ.get("N8N_WEBHOOK_TOKEN"))


if __name__ == "__main__":
    sys.exit(main())
