"""Visita las apps de Streamlit con un navegador real para que no se duerman.

Streamlit Community Cloud duerme las apps sin visitas por 12 horas. Un simple
pedido HTTP no alcanza (devuelve la página de "Zzzz" sin arrancar la app):
hace falta abrirla en un navegador y, si está dormida, apretar el botón para
despertarla. Lo corre GitHub Actions cada 6 horas (.github/workflows/).

Variables de entorno:
  APP_URLS          URLs de las apps separadas por espacio (obligatoria)
  SUPABASE_URL      (opcional) para hacer además una consulta mínima a Supabase
  SUPABASE_KEY      (opcional) y que el proyecto gratuito no se pause por inactividad
"""
import os
import re
import sys
import urllib.request

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

TEXTO_DESPIERTA = re.compile(r"Villa So[ñn]ada", re.I)
BOTON_DORMIDA = re.compile(r"get this app back up", re.I)


def app_cargada(page, espera_ms):
    """La app de Streamlit corre dentro de un iframe: busca el título en todos los frames."""
    limite = espera_ms
    while limite > 0:
        for frame in page.frames:
            try:
                if frame.get_by_text(TEXTO_DESPIERTA).count() > 0:
                    return True
            except Exception:
                pass
        page.wait_for_timeout(2000)
        limite -= 2000
    return False


def visitar(browser, url, nombre):
    """'nombre' es lo que se imprime: el repo es público y los logs de Actions
    también, así que no se muestra la dirección de las apps."""
    page = browser.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=90_000)
    except Exception as e:
        print(f"FALLA {nombre} (no abre: {type(e).__name__})")
        page.close()
        return False
    estado = "despierta"
    try:
        boton = page.get_by_role("button", name=BOTON_DORMIDA)
        boton.wait_for(timeout=10_000)
        boton.click()
        estado = "estaba dormida, la desperté"
    except PWTimeout:
        pass
    ok = app_cargada(page, 180_000 if estado != "despierta" else 60_000)
    page.wait_for_timeout(5_000)   # que la sesión quede registrada como visita
    page.close()
    print(f"{'OK  ' if ok else 'FALLA'} {nombre} ({estado})")
    return ok


def ping_supabase():
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_KEY")
    if not url or not key:
        return True
    req = urllib.request.Request(
        f"{url.rstrip('/')}/rest/v1/configuracion?select=parametro&limit=1",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print(f"OK   Supabase ({r.status})")
            return True
    except Exception as e:
        print(f"FALLA Supabase: {type(e).__name__}")
        return False


def main():
    urls = os.environ.get("APP_URLS", "").split()
    if not urls:
        print("Falta la variable APP_URLS con la dirección de la app.")
        return 1
    with sync_playwright() as p:
        browser = p.chromium.launch()
        resultados = [visitar(browser, u, f"app {i}") for i, u in enumerate(urls, 1)]
        browser.close()
    resultados.append(ping_supabase())
    # Si algo falla, el workflow queda en rojo y GitHub te manda un mail.
    return 0 if all(resultados) else 1


if __name__ == "__main__":
    sys.exit(main())
