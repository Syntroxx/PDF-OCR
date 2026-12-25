"""Find, download and install a new version. The program only goes online for this when you look for updates in the settings: it asks GitHub
for the latest release and sends nothing but its own name.

Set up with the installer: it downloads the new installer, verifies its checksum, starts it and quits. The installer waits until the program
is closed, installs the new version silently (settings and modules stay) and opens it (installer.iss: WAIT, RESTART).
Portable: the button leads to the download page."""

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

import modules
from language import T, active_language

LATEST = "https://api.github.com/repos/Syntroxx/PDF-OCR/releases/latest"
SETUP = "PDF-OCR_Setup.exe"
SILENT = ["/SILENT", "/NORESTART"]                              # with a progress window, and the installer shows errors itself

Found = namedtuple("Found", "version page text url size sha")        # text: release notes as on GitHub


def folder():
    return Path(tempfile.gettempdir()) / "pdf-ocr-update"


def installed():
    """Set up with the installer (and not portable or run from the source code)?"""
    return getattr(sys, "frozen", False) and (modules.HERE / "unins000.exe").is_file()


def _numbers(version):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip())
    return tuple(map(int, m.groups())) if m else None


def find_newer(current):
    """The latest release if it is newer than the version now, otherwise None"""
    try:
        request = urllib.request.Request(LATEST, headers={"User-Agent": "PDF-OCR", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=20, context=modules._tls_context()) as r:
            d = json.load(r)
        newest, setup = _numbers(d["tag_name"]), next(a for a in d["assets"] if a["name"] == SETUP)
        kind, _, sha = (setup["digest"] or "").partition(":")
        if newest is None or kind != "sha256" or not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError
        return Found(".".join(map(str, newest)), d["html_url"], d["body"] or "", setup["browser_download_url"], int(setup["size"]), sha) if newest > _numbers(current) else None
    except urllib.error.HTTPError as e:                         # too many requests from the same network, for example
        raise modules.Failure(T("GitHub is not responding (error {code}). Please try again later.", code=e.code)) from e
    except (OSError, http.client.HTTPException) as e:
        raise modules.Failure(T("Could not reach GitHub. Please check your internet connection.")) from e
    except (ValueError, KeyError, TypeError, StopIteration) as e:
        raise modules.Failure(T("GitHub sent an unexpected answer. Please check the project page.")) from e


def whats_new(found, at_most=6):
    """The points of the release notes in the language of the program, without markup. They are there in English first, then after a line in German,
    with the checksums at the end."""
    parts = re.split(r"\n-{3,}\n", found.text.replace("\r\n", "\n"))
    text = parts[1] if active_language() == "de" and len(parts) > 1 else parts[0]
    return [re.sub(r"\*\*|`", "", z[2:]).strip() for z in text.split("SHA-256")[0].split("\n") if z.startswith("- ")][:at_most]


def download(found, notify, cancelled):
    """Download the installer and verify it -> its path. notify(text, share)"""
    target = folder() / f"PDF-OCR_Setup_{found.version}.exe"
    modules.fetch(found.url, target, found.size, found.sha, lambda b: notify(modules.of_total(b, found.size), b / found.size), cancelled)
    if modules._checksum(target, cancelled) != found.sha:                 # was already there, but damaged
        target.unlink()
        raise modules.Failure(T("{name} arrives damaged (wrong checksum).", name=SETUP))
    return target


def launch(setup):
    """Start the installer for this program folder; it waits until this process has ended"""
    subprocess.Popen([str(setup), *SILENT, f"/LANG={active_language()}", f"/DIR={modules.HERE}", f"/WARTE={os.getpid()}", "/NEUSTART=1"], cwd=setup.parent, close_fds=True)


def clean_up():
    """Delete the downloaded installer after the update"""
    shutil.rmtree(folder(), ignore_errors=True)
