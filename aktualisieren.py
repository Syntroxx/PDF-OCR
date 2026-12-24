"""Neue Version suchen, laden und einspielen. Ins Internet geht das Programm dafür nur, wenn man in den Einstellungen danach sucht: Es fragt GitHub
nach der letzten Veröffentlichung und schickt dabei nur seinen Namen mit.

Mit dem Installer eingerichtet: Es lädt den neuen Installer, prüft seine Prüfsumme, startet ihn und beendet sich. Der Installer wartet, bis das
Programm zu ist, spielt die neue Fassung still ein (Einstellungen und Module bleiben) und öffnet sie (installer.iss: WARTE, NEUSTART).
Portabel: Der Knopf führt zur Seite mit dem Download."""

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections import namedtuple
from pathlib import Path

import teile
from sprache import T, aktiv

LETZTE = "https://api.github.com/repos/Syntroxx/PDF-OCR/releases/latest"
SETUP = "PDF-OCR_Setup.exe"
STILL = ["/SILENT", "/NORESTART"]                              # mit Fortschrittsfenster, und Fehler zeigt der Installer selbst

Fund = namedtuple("Fund", "version seite text url groesse sha")        # text: Versionshinweise wie auf GitHub


def ordner():
    return Path(tempfile.gettempdir()) / "pdf-ocr-update"


def eingerichtet():
    """Mit dem Installer eingerichtet (und nicht portabel oder aus dem Quellcode)?"""
    return getattr(sys, "frozen", False) and (teile.HERE / "unins000.exe").is_file()


def _zahlen(version):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip())
    return tuple(map(int, m.groups())) if m else None


def suche(jetzt):
    """Die letzte Veröffentlichung, wenn sie neuer ist als die Version jetzt, sonst None"""
    try:
        anfrage = urllib.request.Request(LETZTE, headers={"User-Agent": "PDF-OCR", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(anfrage, timeout=20, context=teile._kontext()) as r:
            d = json.load(r)
        neu, setup = _zahlen(d["tag_name"]), next(a for a in d["assets"] if a["name"] == SETUP)
        art, _, sha = (setup["digest"] or "").partition(":")
        if neu is None or art != "sha256" or not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError
        return Fund(".".join(map(str, neu)), d["html_url"], d["body"] or "", setup["browser_download_url"], int(setup["size"]), sha) if neu > _zahlen(jetzt) else None
    except urllib.error.HTTPError as e:                         # etwa zu viele Anfragen aus demselben Netz
        raise teile.Fehler(T("GitHub antwortet gerade nicht (Fehler {code}). Bitte später noch einmal versuchen.", code=e.code)) from e
    except (OSError, http.client.HTTPException) as e:
        raise teile.Fehler(T("Keine Verbindung zu GitHub. Bitte die Internetverbindung prüfen.")) from e
    except (ValueError, KeyError, TypeError, StopIteration) as e:
        raise teile.Fehler(T("Die Antwort von GitHub ist unverständlich. Bitte auf der Projektseite nachsehen.")) from e


def neues(fund, hoechstens=6):
    """Die Punkte der Versionshinweise in der Sprache des Programms, ohne Auszeichnung. Sie stehen dort erst auf Englisch, dann nach einem Strich
    auf Deutsch, am Ende die Prüfsummen."""
    teile_ = re.split(r"\n-{3,}\n", fund.text.replace("\r\n", "\n"))
    text = teile_[1] if aktiv() == "de" and len(teile_) > 1 else teile_[0]
    return [re.sub(r"\*\*|`", "", z[2:]).strip() for z in text.split("SHA-256")[0].split("\n") if z.startswith("- ")][:hoechstens]


def lade(fund, melde, abbruch):
    """Den Installer laden und prüfen -> sein Pfad. melde(Text, Anteil)"""
    ziel = ordner() / f"PDF-OCR_Setup_{fund.version}.exe"
    teile.hole(fund.url, ziel, fund.groesse, fund.sha, lambda b: melde(teile.von(b, fund.groesse), b / fund.groesse), abbruch)
    if teile._summe(ziel, abbruch) != fund.sha:                 # lag schon da, aber nicht heil
        ziel.unlink()
        raise teile.Fehler(T("{name} kommt beschädigt an (falsche Prüfsumme).", name=SETUP))
    return ziel


def starte(setup):
    """Den Installer für diesen Programmordner starten; er wartet, bis dieser Prozess zu Ende ist"""
    subprocess.Popen([str(setup), *STILL, f"/LANG={aktiv()}", f"/DIR={teile.HERE}", f"/WARTE={os.getpid()}", "/NEUSTART=1"], cwd=setup.parent, close_fds=True)


def raeume_auf():
    """Den geladenen Installer nach dem Einspielen löschen"""
    shutil.rmtree(ordner(), ignore_errors=True)
