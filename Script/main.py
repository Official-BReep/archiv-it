#!/usr/bin/env python3
"""
RSS-Archivierung nach GitHub

- Liest RSS- und Atom-Feeds.
- Sammelt Datei- und HTML-Links aus Feed-Einträgen.
- Importiert beim leeren Archiv alle gefundenen Dateien.
- Erkennt bereits archivierte, identische Dateien anhand des Git-Blob-SHA.
- Übernimmt neue und geänderte Dateien.
- Erstellt einen gemeinsamen Commit.
- Unterstützt einen unverbindlichen Testlauf mit --dry-run.

Voraussetzungen:
    py -m pip install requests

GitHub-Token:
    Entweder als Umgebungsvariable GITHUB_TOKEN setzen oder in einer
    .env-Datei als GITHUB_TOKEN=... hinterlegen.
"""

import argparse
import base64
import hashlib
import os
import sys
import time
import xml.etree.ElementTree as ET

from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse

import requests

# ---------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------

FEED_URL = "https://kohnlehome.de/rss.xml"

GITHUB_OWNER = "Official-BReep"
GITHUB_REPO = "archiv-it"
ARCHIVE_PREFIX = "kohnlehome"

GITHUB_API = "https://api.github.com"

USER_AGENT = "RSS-GitHub-Archiver/1.1"

REQUEST_TIMEOUT = 45
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 MB
DOWNLOAD_DELAY = 0.2

session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT})


# ---------------------------------------------------------
# Konfiguration / Token
# ---------------------------------------------------------

def load_github_token():
    """Liest den Token zuerst aus der Umgebung, danach aus .env."""
    token = os.environ.get("GITHUB_TOKEN")

    if token:
        return token.strip()

    env_path = ".env"

    if os.path.isfile(env_path):
        with open(env_path, "r", encoding="utf-8") as file:
            for line in file:
                line = line.strip()

                if not line or line.startswith("#") or "=" not in line:
                    continue

                key, value = line.split("=", 1)

                if key.strip() == "GITHUB_TOKEN":
                    return value.strip().strip('"').strip("'")

    return None


def github_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def github_request(method, url, token, **kwargs):
    response = session.request(
        method,
        url,
        headers=github_headers(token),
        timeout=REQUEST_TIMEOUT,
        **kwargs,
    )

    if response.status_code >= 400:
        raise RuntimeError(
            f"GitHub API Fehler {response.status_code}: "
            f"{response.text[:1000]}"
        )

    return response


# ---------------------------------------------------------
# RSS / Atom einlesen
# ---------------------------------------------------------

def local_name(tag):
    """Entfernt einen XML-Namespace aus einem Elementnamen."""
    return tag.split("}")[-1].lower()


def extract_feed_links(xml_content):
    """Extrahiert Links aus RSS-Items und Atom-Entries."""
    root = ET.fromstring(xml_content)
    entries = []

    for entry in root.iter():
        if local_name(entry.tag) not in ("item", "entry"):
            continue

        title = ""
        links = []

        for child in entry:
            tag = local_name(child.tag)

            if tag == "title":
                title = "".join(child.itertext()).strip()

            elif tag == "link":
                href = child.attrib.get("href", "").strip()

                if href:
                    links.append(href)
                else:
                    link_text = "".join(child.itertext()).strip()
                    if link_text:
                        links.append(link_text)

            elif tag == "enclosure":
                href = child.attrib.get("url", "").strip()
                if href:
                    links.append(href)

        for link in dict.fromkeys(links):
            entries.append({
                "title": title,
                "url": link,
            })

    return entries


# ---------------------------------------------------------
# Archivpfade
# ---------------------------------------------------------

def get_archive_path(url):
    """
    Erzeugt einen sicheren Repository-Pfad.

    Es gibt absichtlich keine feste Dateiendungs-Whitelist:
    Auch unbekannte Dateitypen aus dem Feed werden archiviert.
    Reine Verzeichnislinks werden übersprungen.
    """
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None

    path = unquote(parsed.path)

    if not path or path.endswith("/"):
        return None

    filename = PurePosixPath(path).name

    if not filename or filename in (".", ".."):
        return None

    # Verhindert, dass URL-Pfade aus dem vorgesehenen Archivordner ausbrechen.
    safe_parts = [
        part for part in path.split("/")
        if part and part not in (".", "..")
    ]

    if not safe_parts:
        return None

    safe_path = "/".join(safe_parts)

    return f"{ARCHIVE_PREFIX}/{parsed.hostname}/{safe_path}"


# ---------------------------------------------------------
# Download
# ---------------------------------------------------------

def get_wayback_snapshots(url):
    """Liefert alle erfolgreichen Wayback-Snapshots, neueste zuerst."""
    response = session.get(
        "https://web.archive.org/cdx/search/cdx",
        params={
            "url": url,
            "output": "json",
            "fl": "timestamp,original,statuscode",
            "filter": "statuscode:200",
            "sort": "reverse",
        },
        timeout=60,
    )
    response.raise_for_status()
    data = response.json()

    if not isinstance(data, list) or len(data) < 2:
        return []

    # Die erste Zeile enthält die Spaltennamen. Die Zeitstempel werden
    # zusätzlich lokal sortiert, damit die Reihenfolge eindeutig ist.
    header = data[0]
    try:
        timestamp_index = header.index("timestamp")
        original_index = header.index("original")
        status_index = header.index("statuscode")
    except (AttributeError, ValueError) as error:
        raise RuntimeError("Unerwartetes Antwortformat der Wayback-CDX-API.") from error

    snapshots = []
    seen = set()

    for row in data[1:]:
        try:
            timestamp = row[timestamp_index]
            original = row[original_index]
            status = row[status_index]
        except (IndexError, TypeError):
            continue

        if status != "200" or not timestamp or not original:
            continue

        key = (timestamp, original)
        if key in seen:
            continue
        seen.add(key)

        snapshots.append((timestamp, original))

    snapshots.sort(key=lambda snapshot: snapshot[0], reverse=True)

    return [
        f"https://web.archive.org/web/{timestamp}id_/{original}"
        for timestamp, original in snapshots
    ]


def download_from_wayback(url):
    """Probiert Snapshots neu -> alt und stoppt beim ersten Download-Erfolg."""
    snapshots = get_wayback_snapshots(url)

    if not snapshots:
        raise RuntimeError("Keine erfolgreichen Wayback-Snapshots (HTTP 200) gefunden.")

    print(f"  [WAYBACK] {len(snapshots)} Snapshot(s) gefunden; teste neu -> alt.")
    errors = []

    for number, snapshot_url in enumerate(snapshots, start=1):
        print(f"  [WAYBACK {number}/{len(snapshots)}] {snapshot_url}")
        try:
            content = download_file(snapshot_url)
            print("  [WAYBACK-DOWNLOAD ERFOLGREICH] Ältere Snapshots werden übersprungen.")
            return content, snapshot_url
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            errors.append(message)
            print(f"  [WAYBACK-FEHLER] {message}")

    raise RuntimeError(
        f"Alle {len(snapshots)} Wayback-Snapshots sind fehlgeschlagen. "
        f"Letzter Fehler: {errors[-1] if errors else 'unbekannt'}"
    )


def download_file(url):
    response = session.get(
        url,
        timeout=REQUEST_TIMEOUT,
        stream=True,
        allow_redirects=True,
    )

    response.raise_for_status()

    content_length = response.headers.get("Content-Length")

    if content_length:
        try:
            if int(content_length) > MAX_FILE_SIZE:
                raise ValueError(
                    f"Datei überschreitet das Größenlimit "
                    f"({content_length} Bytes)."
                )
        except ValueError as error:
            if "überschreitet" in str(error):
                raise

    chunks = []
    total_size = 0

    for chunk in response.iter_content(chunk_size=256 * 1024):
        if not chunk:
            continue

        total_size += len(chunk)

        if total_size > MAX_FILE_SIZE:
            raise ValueError(
                f"Datei überschreitet das Größenlimit "
                f"({MAX_FILE_SIZE} Bytes)."
            )

        chunks.append(chunk)

    content = b"".join(chunks)

    if not content:
        raise ValueError("Der Download enthält keine Daten.")

    return content


# ---------------------------------------------------------
# Git-Blob-SHA
# ---------------------------------------------------------

def calculate_git_blob_sha(content):
    header = f"blob {len(content)}\0".encode("utf-8")
    return hashlib.sha1(header + content).hexdigest()


# ---------------------------------------------------------
# GitHub Repository
# ---------------------------------------------------------

def get_repository(token):
    url = f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
    return github_request("GET", url, token).json()


def get_branch_state(token, branch):
    url = (
        f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/git/ref/heads/{branch}"
    )

    response = session.get(
        url,
        headers=github_headers(token),
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code == 404:
        return None

    if response.status_code >= 400:
        raise RuntimeError(
            f"GitHub API Fehler {response.status_code}: {response.text[:1000]}"
        )

    return response.json()


def get_existing_files(token, commit_sha):
    if not commit_sha:
        return {}

    url = (
        f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/git/trees/{commit_sha}?recursive=1"
    )

    data = github_request("GET", url, token).json()

    if data.get("truncated"):
        raise RuntimeError(
            "GitHub hat den Repository-Dateibaum abgeschnitten. "
            "Aus Sicherheitsgründen wird der Import abgebrochen."
        )

    return {
        item["path"]: item["sha"]
        for item in data.get("tree", [])
        if item.get("type") == "blob"
    }


def get_commit_tree_sha(token, commit_sha):
    url = (
        f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
        f"/git/commits/{commit_sha}"
    )

    data = github_request("GET", url, token).json()
    return data["tree"]["sha"]


# ---------------------------------------------------------
# GitHub Git-Datenbank
# ---------------------------------------------------------

def create_blob(token, content):
    url = f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}/git/blobs"

    encoded = base64.b64encode(content).decode("ascii")

    data = github_request(
        "POST",
        url,
        token,
        json={
            "content": encoded,
            "encoding": "base64",
        },
    ).json()

    return data["sha"]


def create_tree(token, entries, base_tree=None):
    url = f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}/git/trees"

    payload = {"tree": entries}

    if base_tree:
        payload["base_tree"] = base_tree

    data = github_request("POST", url, token, json=payload).json()
    return data["sha"]


def create_commit(token, tree_sha, parent_sha=None):
    url = f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}/git/commits"

    payload = {
        "message": "RSS-Archiv aktualisiert",
        "tree": tree_sha,
    }

    if parent_sha:
        payload["parents"] = [parent_sha]

    data = github_request("POST", url, token, json=payload).json()
    return data["sha"]


def update_branch(token, branch, commit_sha, branch_exists):
    if branch_exists:
        url = (
            f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}"
            f"/git/refs/heads/{branch}"
        )

        github_request(
            "PATCH",
            url,
            token,
            json={
                "sha": commit_sha,
                "force": False,
            },
        )
    else:
        url = f"{GITHUB_API}/repos/{GITHUB_OWNER}/{GITHUB_REPO}/git/refs"

        github_request(
            "POST",
            url,
            token,
            json={
                "ref": f"refs/heads/{branch}",
                "sha": commit_sha,
            },
        )


# ---------------------------------------------------------
# Hauptprogramm
# ---------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="RSS-Dateien nach GitHub archivieren."
    )

    parser.add_argument(
        "--dry-run",
        "-dr",
        action="store_true",
        help="Nur Feed und Dateien prüfen, nichts auf GitHub ändern.",
    )

    parser.add_argument(
        "--feed",
        default=FEED_URL,
        help="RSS-Feed-URL.",
    )

    parser.add_argument(
        "--branch",
        default=None,
        help="GitHub-Branch überschreiben.",
    )

    parser.add_argument(
        "--debug",
        "-d",
        action="store_true",
        help="Debug-Modus aktivieren.",
    )

    args = parser.parse_args()

    token = load_github_token()

    if not token and not args.dry_run:
        print("FEHLER: GITHUB_TOKEN fehlt.")
        print(
            "Setzen Sie die Umgebungsvariable oder hinterlegen Sie "
            "GITHUB_TOKEN=... in einer .env-Datei."
        )
        sys.exit(1)

    # Feed abrufen
    print("RSS-Feed wird geladen ...")

    response = session.get(
        args.feed,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    entries = extract_feed_links(response.content)
    print(f"Feed-Einträge gefunden: {len(entries)}")

    # Datei-URLs sammeln
    files_by_path = {}

    for entry in entries:
        path = get_archive_path(entry["url"])

        if not path:
            print(f"[KEINE DATEI / VERZEICHNIS] {entry['url']}")
            continue

        # Gleicher Zielpfad wird nur einmal verarbeitet.
        files_by_path[path] = {
            "title": entry["title"],
            "url": entry["url"],
            "path": path,
        }

    files = list(files_by_path.values())
    print(f"Archivierungsfähige Links: {len(files)}")

    if not files:
        print("Keine geeigneten Datei-Links im Feed gefunden.")
        return

    if args.dry_run:
        for item in files:
            print(f"[DRY-RUN] {item['path']} <- {item['url']}")

        print("\nTestlauf beendet. Es wurden keine Änderungen vorgenommen.")
        return

    # Repository und Branch prüfen
    print("\nGitHub-Repository wird geprüft ...")

    repository = get_repository(token)
    branch = args.branch or repository["default_branch"]

    branch_state = get_branch_state(token, branch)

    parent_sha = (
        branch_state["object"]["sha"]
        if branch_state else None
    )

    all_existing_files = get_existing_files(token, parent_sha)

    # Nur der eigentliche Archivordner entscheidet darüber,
    # ob es ein Erstimport ist. Andere Repository-Dateien zählen nicht.
    archive_existing_files = {
        path: sha
        for path, sha in all_existing_files.items()
        if path.startswith(f"{ARCHIVE_PREFIX}/")
    }

    archive_is_empty = not archive_existing_files

    if archive_is_empty:
        print(
            "\n[ERSTIMPORT] Das Archiv ist leer. "
            "Alle gefundenen Feed-Dateien werden importiert."
        )
    else:
        print(
            f"\n[UPDATE] Bereits archivierte Dateien: "
            f"{len(archive_existing_files)}"
        )

    base_tree = (
        get_commit_tree_sha(token, parent_sha)
        if parent_sha else None
    )

    # Dateien herunterladen und Änderungen vorbereiten
    changes = []

    stats = {
        "downloaded": [],
        "recovered": [],
        "wayback_downloads": [],
        "unchanged": [],
        "failed": [],
    }

    print("\nDateien werden verarbeitet ...")

    for index, item in enumerate(files, start=1):
        print(
            f"\n[{index}/{len(files)}] "
            f"{item['title'] or item['path']}"
        )
        print(f"  URL: {item['url']}")

        recovered_from_wayback = False

        try:
            # Erst immer die Original-URL versuchen.
            try:
                content = download_file(item["url"])
            except Exception as original_error:
                print(f"  [DOWNLOAD FEHLGESCHLAGEN] {original_error}")
                print("  Wayback-Snapshot wird gesucht ...")

                try:
                    content, snapshot_url = download_from_wayback(item["url"])
                except Exception as wayback_error:
                    raise RuntimeError(
                        f"Original-Download und Wayback-Wiederherstellung fehlgeschlagen. "
                        f"Original: {original_error}; Wayback: {wayback_error}"
                    ) from wayback_error

                recovered_from_wayback = True
                stats["wayback_downloads"].append(item["path"])
                print(f"  [WAYBACK-QUELLE] {snapshot_url}")

            local_sha = calculate_git_blob_sha(content)

            # Beim Erstimport wird nichts aufgrund eines vermeintlich
            # vorhandenen Archivbestands übersprungen.
            if (
                not archive_is_empty
                and archive_existing_files.get(item["path"]) == local_sha
            ):
                print("  [UNVERÄNDERT] Bereits aktuell.")
                stats["unchanged"].append(item["path"])
                continue

            print(f"  Größe: {len(content):,} Bytes")

            # Auch ein Wayback-Fallback wird als normaler GitHub-Blob
            # unter dem ursprünglichen Archivpfad gespeichert.
            blob_sha = create_blob(token, content)

            changes.append({
                "path": item["path"],
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
            })

            if recovered_from_wayback:
                stats["recovered"].append(item["path"])
                print("  [ARCHIVIERT AUS WAYBACK]")
            else:
                stats["downloaded"].append(item["path"])
                print("  [NEU/AKTUALISIERT]")

            time.sleep(DOWNLOAD_DELAY)

        except Exception as error:
            stats["failed"].append(item["path"])
            print(f"  [FEHLER] {error}")

    # Ergebnis
    print("\n" + "-" * 40)
    print("ERGEBNIS")
    print("-" * 40)
    print(f"Neu/aktualisiert:       {len(stats['downloaded'])}")
    print(f"Wayback erfolgreich:    {len(stats['wayback_downloads'])}")
    print(f"Davon nach GitHub:      {len(stats['recovered'])}")
    print(f"Unverändert:            {len(stats['unchanged'])}")
    print(f"Fehlgeschlagen:   {len(stats['failed'])}")

    if args.debug:
        urls = (
            stats["downloaded"]
            + stats["wayback_downloads"]
            + stats["failed"]
            + stats["unchanged"]
        )

        url_width = max((len(url) for url in urls), default=3)

        print(
            f"{'URL':<{url_width}}  "
            f"{'Neu':<12}"
            f"{'Wayback':<12}"
            f"{'Unverändert':<15}"
            f"{'Fehlgeschlagen':<15}"
        )

        print("-" * (url_width + 68))

        for url in sorted(set(urls)):
            print(
                f"{url:<{url_width}}  "
                f"{'✓' if url in stats['downloaded'] else '':<12}"
                f"{'✓' if url in stats['wayback_downloads'] else '':<12}"
                f"{'✓' if url in stats['unchanged'] else '':<15}"
                f"{'✓' if url in stats['failed'] else '':<15}"
            )
        
    if not changes:
        print("\nKeine Änderungen für GitHub vorhanden.")
        return

    # Ein gemeinsamer Commit
    print("\nGit Tree wird erstellt ...")

    tree_sha = create_tree(
        token,
        changes,
        base_tree,
    )

    print("Commit wird erstellt ...")

    commit_sha = create_commit(
        token,
        tree_sha,
        parent_sha,
    )

    print("Branch wird aktualisiert ...")

    update_branch(
        token,
        branch,
        commit_sha,
        branch_state is not None,
    )

    print("\nIMPORT ERFOLGREICH")
    print(
        f"https://github.com/{GITHUB_OWNER}/"
        f"{GITHUB_REPO}/tree/{branch}"
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        sys.exit(130)
    except Exception as error:
        print(f"\nFATALER FEHLER: {error}")
        sys.exit(1)
