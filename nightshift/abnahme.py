"""Browser-Abnahme für die Werkstatt (Zander docs/WERKSTATT.md). Ohne Sprachmodell, mit Playwright und Chromium.

- Im Daemon: fragt Zander nach offenen Abnahmen, öffnet jede Vorschau am Rechner und am Handy, meldet Befunde und
  ein Vorschaubild zurück.
- Für den Agenten: `werkstatt-pruefen --url http://127.0.0.1:3000/` vor jeder Abgabe.

Geprüft wird, was ohne Fachwissen sicher ein Fehler ist: Seite nicht erreichbar, Skriptfehler, fehlende eigene
Dateien, praktisch kein sichtbarer Inhalt, falsch gebautes DOM (Texte oder Elemente als Attribute), waagerechtes
Überlaufen am Handy. Der Browser bekommt keine Geheimnisse in die Umgebung und lädt nur vom geprüften Host.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import os
import sys
from urllib.parse import urlsplit

TAKT_S = 30
MIN_TEXT = 40

DOM_PRUEFUNG = """() => {
  const alle = [...document.querySelectorAll('body *')];
  const zahlAttr = alle.filter((e) => [...e.attributes].some((a) => /^\\d+$/.test(a.name)));
  const objekt = alle.filter((e) => [...e.attributes].some((a) => a.value.includes('[object ')));
  const text = (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim();
  const bedienbar = [...document.querySelectorAll('a[href], button, input, select, textarea, canvas')]
    .filter((e) => e.getClientRects().length).length;
  return { text: text.length, zahlAttr: zahlAttr.length, objekt: objekt.length,
    objektText: text.includes('[object '), bedienbar, bilder: [...document.images].filter((i) => i.getClientRects().length).length,
    canvas: document.querySelectorAll('canvas, svg').length, breite: document.documentElement.scrollWidth, fenster: innerWidth };
}"""


def bewerten(status: int | None, fehler: list[str], fehlend: list[str], dom: dict, mobil: dict | None) -> list[str]:
    """Befunde aus den Messwerten; leer = bestanden."""
    out: list[str] = []
    if status is None or status >= 400:
        out.append(f"Seite nicht erreichbar (Status {status or 'keiner'})")
        return out
    out += [f"Skriptfehler: {f}" for f in fehler[:4]]
    out += [f"Datei oder Anfrage fehlgeschlagen: {f}" for f in fehlend[:4]]
    if dom.get("zahlAttr"):
        out.append(f"DOM falsch gebaut: {dom['zahlAttr']} Elemente tragen Zeichen oder Kinder als Attribute (\"0\", \"1\" …). "
                   "Der DOM-Baustein h() wird falsch aufgerufen; nimm /app/vorlagen/baukasten/dom.js.")
    if dom.get("objekt") or dom.get("objektText"):
        out.append("DOM falsch gebaut: „[object …]“ steht in Text oder Attributen")
    if dom.get("text", 0) < MIN_TEXT and not dom.get("canvas"):
        out.append(f"Praktisch kein sichtbarer Inhalt ({dom.get('text', 0)} Zeichen Text)")
    if mobil and mobil.get("breite", 0) > mobil.get("fenster", 0) + 12:
        out.append(f"Am Handy läuft die Seite seitlich über ({mobil['breite']} px bei {mobil['fenster']} px Breite)")
    return out


async def pruefen(url: str, zugang: dict | None = None) -> dict:
    """-> {ok, probleme, bild (JPEG-Bytes)}. Wirft, wenn kein Browser startet (dann bleibt die Abnahme offen)."""
    from playwright.async_api import async_playwright

    ziel = urlsplit(url)
    fehler: list[str] = []
    fehlend: list[str] = []
    async with async_playwright() as p:
        kanal = os.environ.get("ABNAHME_KANAL") or None
        browser = await p.chromium.launch(channel=kanal, env={"PATH": os.environ.get("PATH", ""),
                                                             "HOME": os.environ.get("HOME", "/tmp")})
        try:
            auth = {"username": zugang["user"], "password": zugang["passwort"]} if zugang else None

            async def nur_ziel(route):
                teil = urlsplit(route.request.url)
                if teil.scheme in ("data", "blob", "file") or teil.netloc == ziel.netloc:
                    await route.continue_()
                else:
                    await route.abort()

            async def oeffnen(breite: int, hoehe: int, mitschreiben: bool):
                context = await browser.new_context(viewport={"width": breite, "height": hoehe}, http_credentials=auth,
                                                    is_mobile=breite < 500, has_touch=breite < 500)
                await context.route("**/*", nur_ziel)
                page = await context.new_page()
                if mitschreiben:
                    page.on("pageerror", lambda exc: fehler.append(str(exc)[:200]))
                    page.on("response", lambda r: fehlend.append(f"{r.status} {urlsplit(r.url).path}")
                            if r.status >= 400 and r.status not in (401, 403) and urlsplit(r.url).netloc == ziel.netloc
                            and not urlsplit(r.url).path.endswith(("favicon.ico", "vite.svg")) else None)
                try:
                    antwort = await page.goto(url, wait_until="load", timeout=30000)
                    status = antwort.status if antwort else 200
                except Exception as exc:  # noqa: BLE001 – nicht erreichbar ist ein Befund
                    fehler.append(str(exc).split("\n")[0][:200])
                    return context, page, None
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:  # noqa: BLE001 – dauernde Anfragen sind kein Fehler
                    pass
                await page.wait_for_timeout(800)
                return context, page, status

            context, page, status = await oeffnen(1280, 800, True)
            dom, bild, mobil = {}, None, None
            if status is not None:
                dom = await page.evaluate(DOM_PRUEFUNG)
                bild = await page.screenshot(type="jpeg", quality=70)
            await context.close()
            if status is not None and status < 400:
                context, page, m_status = await oeffnen(390, 844, False)
                if m_status is not None:
                    mobil = await page.evaluate(DOM_PRUEFUNG)
                await context.close()
        finally:
            await browser.close()
    probleme = bewerten(status, fehler, fehlend, dom, mobil)
    return {"ok": not probleme, "probleme": probleme, "bild": bild}


async def abarbeiten(zander) -> int:
    """Alle offenen Abnahmen aus Zander prüfen. -> Anzahl gemeldeter Ergebnisse."""
    offen = await asyncio.to_thread(zander.abnahmen)
    n = 0
    for a in offen:
        url = str(a.get("url") or "")
        if not url.startswith("https://"):
            continue
        try:
            res = await asyncio.wait_for(pruefen(url, a.get("zugang")), timeout=150)
        except Exception as exc:  # noqa: BLE001 – ohne Browser bleibt die Abnahme offen, Zanders Frist greift
            print(f"[warn] Abnahme {a.get('id')}: {type(exc).__name__}: {exc}"[:400])
            continue
        print(f"[abnahme] {url}: {'bestanden' if res['ok'] else '; '.join(res['probleme'])}"[:400])
        await asyncio.to_thread(zander.abnahme_ergebnis, a["id"], a["fassung"], res["ok"], res["probleme"],
                                base64.b64encode(res["bild"]).decode() if res.get("bild") else "")
        n += 1
    return n


async def schleife(zander) -> None:
    """Neben dem Daemon (auch während eines Laufs)."""
    while True:
        try:
            await abarbeiten(zander)
        except Exception as exc:  # noqa: BLE001 – die Schleife darf nie sterben
            print(f"[warn] Abnahme: {exc}")
        await asyncio.sleep(TAKT_S)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="werkstatt-pruefen", description="Eine Seite im Browser prüfen")
    ap.add_argument("--url", required=True)
    ap.add_argument("--bild", default="", help="Vorschaubild hierhin speichern (JPEG)")
    ap.add_argument("--passwort", default="", help="Basic-Auth-Passwort (Benutzer alex)")
    a = ap.parse_args(argv)
    if not a.url.startswith(("http://", "https://", "file://")):
        print("url: http(s):// oder file://", file=sys.stderr)
        return 2
    res = asyncio.run(pruefen(a.url, {"user": "alex", "passwort": a.passwort} if a.passwort else None))
    if a.bild and res.get("bild"):
        with open(a.bild, "wb") as f:
            f.write(res["bild"])
    print("BESTANDEN" if res["ok"] else "DURCHGEFALLEN\n" + "\n".join(f"- {p}" for p in res["probleme"]))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
