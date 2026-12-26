#!/usr/bin/env python3
# Aktualizacja XMLTV
# Pobiera GZIP z epg.ovh, uzupelnia aliasy display-name i zapisuje wynik jako pl.xml.gz.

import gzip
import json
import os
import sys
import urllib.request
import urllib.error
import socket
import time
import xml.etree.ElementTree as ET
import re
import html
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR
SOURCE_URL = "https://epg.ovh/pl.gz"
ALIAS_FILE = BASE_DIR / "epg_ovh_aliasy_display_name.json"
OUTPUT_FILE = OUTPUT_DIR / "pl.xml.gz"
LOG_FILE = OUTPUT_DIR / "aktualizacja_epg.log"
DOWNLOAD_FILE = OUTPUT_DIR / "pl.download.gz"
XML_TEMP_FILE = OUTPUT_DIR / "pl.xml.tmp"
GZ_TEMP_FILE = OUTPUT_DIR / "pl.xml.gz.tmp"


def log(message):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} | {message}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def local_name(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def tag_like(parent, name):
    if parent.tag.startswith("{"):
        namespace = parent.tag.split("}", 1)[0] + "}"
        return namespace + name
    return name



def download_source():
    MAX_ATTEMPTS = 5
    TIMEOUT = 180
    RETRY_DELAYS = [20, 40, 80, 120]

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
        "Accept": "application/gzip, application/octet-stream, */*",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }

    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if DOWNLOAD_FILE.exists():
                DOWNLOAD_FILE.unlink()

            log(
                f"Pobieranie XMLTV z {SOURCE_URL} "
                f"(proba {attempt}/{MAX_ATTEMPTS})..."
            )

            request = urllib.request.Request(
                SOURCE_URL,
                headers=headers,
                method="GET"
            )

            downloaded = 0

            with urllib.request.urlopen(
                request,
                timeout=TIMEOUT
            ) as response:

                status = getattr(response, "status", 200)

                if status != 200:
                    raise RuntimeError(
                        f"Serwer zwrocil HTTP {status}"
                    )

                with DOWNLOAD_FILE.open("wb") as out:
                    while True:
                        chunk = response.read(1024 * 1024)

                        if not chunk:
                            break

                        out.write(chunk)
                        downloaded += len(chunk)

            if downloaded < 10_000:
                raise RuntimeError(
                    f"Plik jest podejrzanie maly: {downloaded} bajtow"
                )

            # Pelna kontrola GZIP, w tym CRC i strumienia.
            with gzip.open(DOWNLOAD_FILE, "rb") as src:
                first_chunk = src.read(4096)

                if not first_chunk.strip():
                    raise RuntimeError("Pusty strumien XMLTV")

                while src.read(4 * 1024 * 1024):
                    pass

            log(
                f"POBRANO OK | {downloaded:,} bajtow | "
                f"proba {attempt}/{MAX_ATTEMPTS}"
            )

            return

        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            socket.timeout,
            TimeoutError,
            OSError,
            EOFError,
            RuntimeError,
        ) as exc:

            last_error = exc

            try:
                if DOWNLOAD_FILE.exists():
                    DOWNLOAD_FILE.unlink()
            except OSError:
                pass

            log(
                f"BLAD POBIERANIA | proba {attempt}/"
                f"{MAX_ATTEMPTS} | {type(exc).__name__}: {exc}"
            )

            if attempt < MAX_ATTEMPTS:
                delay = RETRY_DELAYS[attempt - 1]

                log(
                    f"Ponawiam za {delay} sekund..."
                )

                time.sleep(delay)

    raise RuntimeError(
        f"Nie udalo sie pobrac EPG po "
        f"{MAX_ATTEMPTS} probach. Ostatni blad: {last_error}"
    )




def update_xml():
    if not ALIAS_FILE.is_file():
        raise FileNotFoundError(f"Nie znaleziono pliku aliasow: {ALIAS_FILE}")

    with ALIAS_FILE.open("r", encoding="utf-8-sig") as f:
        aliases = json.load(f)

    if not isinstance(aliases, dict):
        raise RuntimeError("Plik aliasow JSON musi zawierac slownik.")

    download_source()
    log("Odczyt XMLTV i jednoprzebiegowe wyszukiwanie kanalow...")

    with gzip.open(DOWNLOAD_FILE, "rb") as src:
        original_bytes = src.read()

    if original_bytes.startswith(b"\xef\xbb\xbf"):
        bom = b"\xef\xbb\xbf"
        xml_bytes = original_bytes[3:]
    else:
        bom = b""
        xml_bytes = original_bytes

    original_xml = xml_bytes.decode("utf-8")

    # Parsowanie kontrolne oryginalnego XML.
    root = ET.fromstring(original_xml)

    # Wyszukanie wszystkich blokow channel tylko jeden raz.
    channel_pattern = re.compile(
        r'<channel\b([^>]*)>(.*?)</channel\s*>',
        re.DOTALL
    )

    id_pattern = re.compile(
        r'\bid\s*=\s*(["\'])(.*?)\1',
        re.DOTALL
    )

    channel_matches = {}
    
    for match in channel_pattern.finditer(original_xml):
        id_match = id_pattern.search(match.group(1))
    
        if not id_match:
            continue
    
        channel_id = id_match.group(2)
        channel_matches.setdefault(channel_id, []).append(match)

    total_blocks = sum(len(items) for items in channel_matches.values())
    
    log(
        f"Znaleziono blokow channel: {total_blocks}. "
        "Rozpoczynam aktualizacje aliasow..."
    )

    channel_count = 0
    added_count = 0
    replacements = []

    newline = "\r\n" if "\r\n" in original_xml else "\n"

    display_pattern = re.compile(
        r'<display-name\b[^>]*>.*?</display-name\s*>',
        re.DOTALL
    )

    for channel in root:
        if local_name(channel.tag) != "channel":
            continue

        channel_id = channel.attrib.get("id", "")

        if not channel_id:
            continue

        matches_for_id = channel_matches.get(channel_id, [])
        
        if not matches_for_id:
            continue

        match = matches_for_id.pop(0)

        block = match.group(0)

        existing = []

        for child in list(channel):
            if local_name(child.tag) == "display-name":
                value = (child.text or "").strip()

                if value and value not in existing:
                    existing.append(value)

        channel_aliases = aliases.get(channel_id, [])

        # Pomijamy specjalne wpisy JSON, np. _unmatched_aliases.
        if not isinstance(channel_aliases, list):
            channel_aliases = []

        new_aliases = []

        for value in channel_aliases:
            value = str(value).strip()

            if value and value not in existing and value not in new_aliases:
                new_aliases.append(value)

        if new_aliases:
            lines = block.splitlines()

            child_indent = "  "

            for line in lines[1:]:
                if line.strip():
                    child_indent = re.match(r"\s*", line).group(0)
                    break

            display_matches = list(display_pattern.finditer(block))

            extra = ""

            for value in new_aliases:
                escaped = html.escape(value, quote=False)

                extra += (
                    newline + child_indent
                    + '<display-name lang="pl">'
                    + escaped
                    + '</display-name>'
                )

            if display_matches:
                insert_pos = display_matches[-1].end()
            else:
                insert_pos = block.find(">") + 1

            if insert_pos <= 0:
                continue

            block = (
                block[:insert_pos]
                + extra
                + block[insert_pos:]
            )

            added_count += len(new_aliases)

        replacements.append((match.start(), match.end(), block))
        channel_count += 1

    if channel_count == 0:
        raise RuntimeError("Nie znaleziono kanalow XMLTV.")

    # Zabezpieczenie przed nakladaniem sie zakresow.
    replacements.sort(key=lambda item: item[0])

    # Zlozenie dokumentu jednym przebiegiem.
    parts = []
    last_pos = 0

    for start, end, replacement in replacements:
        parts.append(original_xml[last_pos:start])
        parts.append(replacement)
        last_pos = end

    parts.append(original_xml[last_pos:])

    updated_xml = "".join(parts)

    # Walidacja XML przed zapisem.
    check_root = ET.fromstring(updated_xml)

    checked_channels = sum(
        1 for e in check_root.iter()
        if local_name(e.tag) == "channel"
    )

    checked_programmes = sum(
        1 for e in check_root.iter()
        if local_name(e.tag) == "programme"
    )

    if checked_channels == 0 or checked_programmes == 0:
        raise RuntimeError("Walidacja XML nieudana.")

    if checked_channels != channel_count:
        raise RuntimeError(
            f"Niezgodna liczba kanalow: "
            f"{checked_channels} XML / {channel_count} przetworzonych."
        )

    log("Zapisywanie XML z zachowaniem oryginalnej struktury...")

    with open(XML_TEMP_FILE, "wb") as f:
        f.write(bom + updated_xml.encode("utf-8"))

    # Kompresowanie XML.
    with open(XML_TEMP_FILE, "rb") as source, open(GZ_TEMP_FILE, "wb") as raw_out:
        with gzip.GzipFile(
            fileobj=raw_out,
            mode="wb",
            filename="",
            mtime=0,
            compresslevel=6
        ) as gz_out:
            while True:
                chunk = source.read(1024 * 1024)

                if not chunk:
                    break

                gz_out.write(chunk)

    # Kontrola wynikowego GZIP.
    with gzip.open(GZ_TEMP_FILE, "rb") as packed:
        packed_root = ET.parse(packed).getroot()

    gz_channels = sum(
        1 for e in packed_root.iter()
        if local_name(e.tag) == "channel"
    )

    gz_programmes = sum(
        1 for e in packed_root.iter()
        if local_name(e.tag) == "programme"
    )

    if gz_channels != checked_channels or gz_programmes != checked_programmes:
        raise RuntimeError("Walidacja GZIP nieudana.")

    os.replace(str(GZ_TEMP_FILE), str(OUTPUT_FILE))

    log(
        f"OK | zapisano {OUTPUT_FILE} | kanaly: {gz_channels} | "
        f"programy: {gz_programmes} | dodane nazwy: {added_count} | "
        f"rozmiar GZIP: {OUTPUT_FILE.stat().st_size:,} bajtow"
    )



def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        update_xml()
    except Exception as exc:
        log(f"BLAD | {type(exc).__name__}: {exc}")
        sys.exit(1)
    finally:
        for path in (DOWNLOAD_FILE, XML_TEMP_FILE, GZ_TEMP_FILE):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()
