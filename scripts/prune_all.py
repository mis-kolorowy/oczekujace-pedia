import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

API_URL = os.getenv("WIKI_API_URL", "https://pl.wikipedia.org/w/api.php")
DATA_FILE = Path(os.getenv("DATA_FILE", "dane.json"))
STATS_FILE = Path(os.getenv("STATS_FILE", "stats.json"))

BATCH_SIZE = int(os.getenv("BATCH_SIZE", "50"))
DELAY_SECONDS = float(os.getenv("DELAY_SECONDS", "0.75"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "5"))
USER_AGENT = os.getenv("USER_AGENT", "WikiPendingFullPruner/1.0 (github-actions)")


def chunks(lst: list[Any], size: int):
    for i in range(0, len(lst), size):
        yield lst[i : i + size]


def fetch_flagged_statuses(session: requests.Session, titles: list[str]) -> dict[str, bool]:
    """
    Zwraca {tytul_oryginalny: is_completely_reviewed} dla podanej listy tytułów.
    """
    params = {
        "action": "query",
        "format": "json",
        "formatversion": "2",
        "prop": "flagged",
        "titles": "|".join(titles),
    }

    data = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(API_URL, params=params, timeout=25)
            if resp.status_code in (429, 500, 502, 503, 504):
                sleep_time = DELAY_SECONDS * (2 ** attempt)
                print(
                    f"[Uwaga] HTTP {resp.status_code}, ponawiam za {sleep_time:.1f}s "
                    f"(próba {attempt}/{MAX_RETRIES})..."
                )
                time.sleep(sleep_time)
                continue
            resp.raise_for_status()
            data = resp.json()
            break
        except requests.RequestException as exc:
            sleep_time = DELAY_SECONDS * (2 ** attempt)
            print(
                f"[Błąd sieci] {exc}, ponawiam za {sleep_time:.1f}s "
                f"(próba {attempt}/{MAX_RETRIES})..."
            )
            time.sleep(sleep_time)

    if data is None:
        raise RuntimeError(f"Nie udało się pobrać danych dla paczki zaczynającej się od: {titles[0]!r}")

    query = data.get("query", {})
    title_map: dict[str, str] = {t: t for t in titles}

    for norm in query.get("normalized", []):
        src, dst = norm.get("from"), norm.get("to")
        if src and dst:
            for k, v in list(title_map.items()):
                if v == src:
                    title_map[k] = dst

    for redir in query.get("redirects", []):
        src, dst = redir.get("from"), redir.get("to")
        if src and dst:
            for k, v in list(title_map.items()):
                if v == src:
                    title_map[k] = dst

    page_reviewed_map: dict[str, bool] = {}
    for page in query.get("pages", []):
        page_title = page.get("title")
        if not page_title:
            continue

        if page.get("missing"):
            page_reviewed_map[page_title] = False
            continue

        flagged = page.get("flagged")
        is_reviewed = bool(flagged) and ("pending_since" not in flagged)
        page_reviewed_map[page_title] = is_reviewed

    return {
        orig_title: page_reviewed_map.get(title_map.get(orig_title, orig_title), False)
        for orig_title in titles
    }


def main() -> None:
    if not DATA_FILE.exists():
        raise FileNotFoundError(f"Nie znaleziono pliku danych: {DATA_FILE}")

    with DATA_FILE.open("r", encoding="utf-8") as f:
        items = json.load(f)

    if not isinstance(items, list):
        raise ValueError("Plik JSON powinien zawierać na głównym poziomie listę obiektów ([...]).")

    total_before = len(items)
    checked = 0
    removed_count = 0
    remaining_items: list[dict[str, Any]] = []

    print(f"Rozpoczynam pełne sprawdzanie {total_before} pozycji paczkami po {BATCH_SIZE}...")

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT})

        for batch in chunks(items, BATCH_SIZE):
            valid_entries: list[tuple[int, dict[str, Any], str]] = []
            for idx_in_batch, item in enumerate(batch):
                if isinstance(item, dict) and isinstance(item.get("title"), str) and item["title"].strip():
                    valid_entries.append((idx_in_batch, item, item["title"]))

            batch_titles = [entry[2] for entry in valid_entries]
            statuses = fetch_flagged_statuses(session, batch_titles) if batch_titles else {}

            reviewed_in_batch: set[int] = set()
            for idx_in_batch, _, title in valid_entries:
                if statuses.get(title, False):
                    reviewed_in_batch.add(idx_in_batch)
                    removed_count += 1

            for idx_in_batch, item in enumerate(batch):
                if idx_in_batch not in reviewed_in_batch:
                    remaining_items.append(item)

            checked += len(batch)
            if checked % 1000 == 0 or checked == total_before:
                print(f"Postęp: {checked}/{total_before} | Usunięto dotychczas: {removed_count}")

            if DELAY_SECONDS > 0:
                time.sleep(DELAY_SECONDS)

    total_after = len(remaining_items)

    with DATA_FILE.open("w", encoding="utf-8") as f:
        json.dump(remaining_items, f, ensure_ascii=False, indent=2)

    stats = {
        "Ostatnie_sprawdzanie": datetime.now(timezone.utc).isoformat(),
        "Tryb": "full_scan",
        "Sprawdzono": checked,
        "Usunieto_jako_przejrzane": removed_count,
        "Bylo": total_before,
        "Jest": total_after,
    }
    with STATS_FILE.open("w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

    print(f"Zakończono. Sprawdzono: {checked}, usunięto: {removed_count}, pozostało: {total_after}.")

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as s:
            s.write("### Wynik pełnego czyszczenia\n\n")
            s.write(f"- **Sprawdzono pozycji:** {checked}\n")
            s.write(f"- **Usunięto przejrzanych:** {removed_count}\n")
            s.write(f"- **Pozostało pozycji:** {total_after} (było: {total_before})\n")


if __name__ == "__main__":
    main()
