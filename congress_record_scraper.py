import argparse
import csv
import logging
import os
import re
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup

import speaker_scraper


BASE_API_URL = "https://api.govinfo.gov"
PAGE_SIZE = 1000
RETRY_DELAY = 15
MAX_RETRIES = 3
CRECB_CHUNK_YEARS = 2


handler = logging.StreamHandler(sys.stdout)
handler.setLevel(logging.INFO)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
    handlers=[handler],
)


_api_keys: List[str] = []
_key_index = 0
_key_lock = threading.Lock()
_rate_lock = threading.Lock()
_last_call_time = 0.0
RATE_INTERVAL: Optional[float] = None


def get_api_key() -> str:
    global _key_index
    with _key_lock:
        key = _api_keys[_key_index]
        _key_index = (_key_index + 1) % len(_api_keys)
    return key


def rate_limit() -> None:
    global _last_call_time, RATE_INTERVAL
    if RATE_INTERVAL is None:
        return
    with _rate_lock:
        now = time.time()
        to_wait = RATE_INTERVAL - (now - _last_call_time)
        if to_wait > 0:
            time.sleep(to_wait)
        _last_call_time = time.time()


def fetch_json(url: str, params: Dict[str, Any]) -> Dict[str, Any]:
    last_error: Optional[Exception] = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            rate_limit()
            resp = requests.get(url, params=params, timeout=60)
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", RETRY_DELAY))
                logging.warning(f"429 rate-limited, sleeping {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_DELAY)
    if last_error is not None:
        raise last_error
    raise RuntimeError("Unknown JSON fetch failure")


def fetch_text(url: str, params: Dict[str, Any]) -> str:
    last_error: Optional[Exception] = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            rate_limit()
            resp = requests.get(url, params=params, timeout=60)
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", RETRY_DELAY))
                logging.warning(f"429 rate-limited, sleeping {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.text
        except Exception as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_DELAY)
    if last_error is not None:
        raise last_error
    raise RuntimeError("Unknown text fetch failure")


def extract_pre_blocks(html: str) -> List[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [p.get_text() for p in soup.find_all("pre") if p.get_text().strip()]


def parse_mods_cong_members(mods_xml: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    try:
        root = ET.fromstring(mods_xml)
    except ET.ParseError:
        return out
    ns = {"m": "http://www.loc.gov/mods/v3"}
    for cm in root.findall(".//m:congMember", ns):
        if (cm.get("role", "") or "").upper() != "SPEAKING":
            continue
        parsed_elem = cm.find('m:name[@type="parsed"]', ns)
        if parsed_elem is None or not parsed_elem.text:
            continue
        auth_elem = cm.find('m:name[@type="authority-fnf"]', ns)
        out.append(
            {
                "parsed_name": parsed_elem.text.strip(),
                "bioGuideId": (cm.get("bioGuideId", "") or "").strip(),
                "full_name": auth_elem.text.strip() if auth_elem is not None and auth_elem.text else "",
                "party": (cm.get("party", "") or "").strip(),
                "state": (cm.get("state", "") or "").strip(),
                "speaker_chamber": (cm.get("chamber", "") or "").strip(),
            }
        )
    return out


HOUSE_REGEX = re.compile(r"^\s*HOUSE(?: OF REPRESENTATIVES)?\b", re.MULTILINE)
SENATE_REGEX = re.compile(r"^\s*SENATE\b", re.MULTILINE)


def determine_chamber_markers(text: str) -> List[Tuple[int, str]]:
    markers: List[Tuple[int, str]] = []
    for match in HOUSE_REGEX.finditer(text):
        markers.append((match.start(), "H"))
    for match in SENATE_REGEX.finditer(text):
        markers.append((match.start(), "S"))
    markers.sort(key=lambda item: item[0])
    return markers


def chamber_for_offset(offset: int, markers: List[Tuple[int, str]]) -> str:
    chamber = ""
    for marker_offset, marker_chamber in markers:
        if marker_offset <= offset:
            chamber = marker_chamber
        else:
            break
    return chamber


def infer_gender(speaker: str) -> str:
    if speaker.startswith(("Ms.", "Mrs.")):
        return "F"
    if speaker.startswith("Mr."):
        return "M"
    return ""


def sort_numbered_files(files: List[str]) -> List[str]:
    def sort_key(fname: str) -> Any:
        try:
            return int(fname.split("-", 1)[0])
        except Exception:
            return float("inf")

    return sorted(files, key=sort_key)


def get_bool_action() -> argparse.Action:
    try:
        return argparse.BooleanOptionalAction
    except AttributeError:
        class _BoolAction(argparse.Action):
            def __call__(self, parser, namespace, values, option_string=None):
                setattr(namespace, self.dest, option_string.startswith("--parallel"))

        return _BoolAction


def parse_saved_day(day: date, html_dir: str, xml_dir: str, title_map: Dict[str, str]) -> None:
    day_str = day.isoformat()
    day_root = os.path.dirname(html_dir)
    out_csv = os.path.join(day_root, f"parsed_speeches_{day_str}.csv")

    if not (os.path.isdir(html_dir) and os.path.isdir(xml_dir)):
        logging.warning(f"{day_str}: Missing raw_html or raw_xml directory, skipping parse.")
        return

    html_files = sort_numbered_files([f for f in os.listdir(html_dir) if f.endswith(".html")])
    full_text = ""
    source_by_offset: List[Tuple[int, str]] = []
    for fname in html_files:
        with open(os.path.join(html_dir, fname), encoding="utf-8") as handle:
            html = handle.read()
        blocks = extract_pre_blocks(html)
        if not blocks:
            continue
        marker = f"\n===FILE: {fname}===\n"
        source_by_offset.append((len(full_text), fname))
        for block in blocks:
            full_text += marker + block + "\n\n"

    if not full_text.strip():
        logging.info(f"{day_str}: No valid <pre> content found, skipping parse.")
        return

    speaker_meta: Dict[str, Dict[str, str]] = {}
    for xml_file in os.listdir(xml_dir):
        if not xml_file.endswith(".xml"):
            continue
        with open(os.path.join(xml_dir, xml_file), encoding="utf-8") as handle:
            mods_xml = handle.read()
        for member in parse_mods_cong_members(mods_xml):
            speaker_meta[member["parsed_name"]] = member

    speeches = list(speaker_scraper.scrape(full_text))
    if not speeches:
        logging.info(f"{day_str}: No speeches detected, skipping parse.")
        return

    chamber_markers = determine_chamber_markers(full_text)

    def source_file_for_offset(start_idx: int) -> Optional[str]:
        last_file = None
        for offset, fname in source_by_offset:
            if offset > start_idx:
                break
            last_file = fname
        return last_file

    with open(out_csv, "w", newline="", encoding="utf-8") as out:
        fieldnames = [
            "date",
            "granule_id",
            "title",
            "speaker",
            "text",
            "bioGuideId",
            "full_name",
            "party",
            "state",
            "gender",
            "chamber",
            "speaker_chamber",
        ]
        writer = csv.DictWriter(out, fieldnames=fieldnames)
        writer.writeheader()

        cursor = 0
        for speaker, text in speeches:
            start_idx = full_text.find(text, cursor)
            if start_idx == -1:
                start_idx = cursor
            cursor = start_idx + len(text)
            src_file = source_file_for_offset(start_idx)
            granule_id = ""
            if src_file and "-" in src_file:
                granule_id = src_file.split("-", 1)[1].rsplit(".html", 1)[0]
            meta = speaker_meta.get(speaker, {})
            writer.writerow(
                {
                    "date": day_str,
                    "granule_id": granule_id,
                    "title": title_map.get(granule_id, ""),
                    "speaker": speaker,
                    "text": text,
                    "bioGuideId": meta.get("bioGuideId", ""),
                    "full_name": meta.get("full_name", ""),
                    "party": meta.get("party", ""),
                    "state": meta.get("state", ""),
                    "gender": infer_gender(speaker),
                    "chamber": chamber_for_offset(start_idx, chamber_markers),
                    "speaker_chamber": meta.get("speaker_chamber", ""),
                }
            )

    logging.info(f"{day_str}: Saved {len(speeches)} parsed speeches -> {out_csv}")


def configure_api_keys(api_keys: List[str], per_key_hourly_limit: Optional[int]) -> None:
    global _api_keys, _key_index, RATE_INTERVAL
    _api_keys = api_keys
    _key_index = 0
    if not _api_keys:
        raise SystemExit("At least one API key is required.")
    if per_key_hourly_limit and per_key_hourly_limit > 0:
        aggregate = per_key_hourly_limit * len(_api_keys)
        RATE_INTERVAL = 3600.0 / aggregate
        logging.info(
            f"Throttle enabled: ~{aggregate}/hr across {len(_api_keys)} keys -> "
            f"{RATE_INTERVAL:.3f}s between calls."
        )
    else:
        RATE_INTERVAL = None


def get_crecb_packages(start_year: int, end_year: int) -> List[str]:
    pkgs_set = set()
    for year in range(start_year, end_year + 1, CRECB_CHUNK_YEARS):
        chunk_start = date(year, 1, 1)
        chunk_end_year = min(year + CRECB_CHUNK_YEARS - 1, end_year)
        chunk_end = date(chunk_end_year, 12, 31)
        url = f"{BASE_API_URL}/published/{chunk_start.isoformat()}/{chunk_end.isoformat()}"
        params = {
            "api_key": get_api_key(),
            "collection": "CRECB",
            "pageSize": PAGE_SIZE,
            "offsetMark": "*",
        }
        logging.info(f"Fetching CRECB packages from {chunk_start} to {chunk_end}...")
        while True:
            data = fetch_json(url, params)
            for pkg in data.get("packages", []):
                pkg_id = pkg.get("packageId")
                if not pkg_id or not re.match(r"^CRECB-\d{4}-pt\d+$", pkg_id):
                    continue
                pkg_year = int(re.search(r"^CRECB-(\d{4})-", pkg_id).group(1))
                if start_year <= pkg_year <= end_year:
                    pkgs_set.add(pkg_id)
            next_page = data.get("nextPage")
            next_offset = data.get("nextOffsetMark")
            if next_page:
                url = next_page
                params = {"api_key": get_api_key()}
                continue
            if next_offset:
                params["offsetMark"] = next_offset
                continue
            break
    return sorted(pkgs_set, key=crecb_package_sort_key)


def crecb_package_sort_key(pkg: str) -> Tuple[int, int]:
    match = re.search(r"CRECB-(\d{4})-pt(\d+)", pkg)
    if match:
        return int(match.group(1)), int(match.group(2))
    return (9999, 9999)


def get_crecb_granules(package_id: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    url = f"{BASE_API_URL}/packages/{package_id}/granules"
    params = {"api_key": get_api_key(), "pageSize": PAGE_SIZE, "offsetMark": "*"}
    while True:
        data = fetch_json(url, params)
        out.extend(data.get("granules", []))
        next_page = data.get("nextPage")
        next_offset = data.get("nextOffsetMark")
        if next_page:
            url = next_page
            params = {"api_key": get_api_key()}
            continue
        if next_offset:
            url = f"{BASE_API_URL}/packages/{package_id}/granules"
            params = {"api_key": get_api_key(), "pageSize": PAGE_SIZE, "offsetMark": next_offset}
            continue
        break
    return out


def crecb_granule_sort_key(granule_id: str) -> Tuple[int, int, int, str]:
    match = re.search(r"Pg(\d+)(?:-(\d+))?$", granule_id)
    if match:
        page = int(match.group(1))
        suffix = int(match.group(2) or 0)
        return (0, page, suffix, granule_id)
    return (1, 0, 0, granule_id)


def fetch_crecb_granule_texts(pkg: str, granule_id: str) -> Tuple[str, str]:
    html_url = f"{BASE_API_URL}/packages/{pkg}/granules/{granule_id}/htm"
    mods_url = f"{BASE_API_URL}/packages/{pkg}/granules/{granule_id}/mods"
    params = {"api_key": get_api_key()}
    html = fetch_text(html_url, params)
    mods = fetch_text(mods_url, {"api_key": get_api_key()})
    return html, mods


def scrape_crecb_day(
    target_day: date,
    items: List[Dict[str, str]],
    output_dir: str,
    parallel: bool,
    workers: int,
) -> Tuple[str, str, Dict[str, str]]:
    day_str = target_day.isoformat()
    day_dir = os.path.join(output_dir, f"{target_day.year}", f"{target_day.month:02}", f"{target_day.day:02}")
    html_dir = os.path.join(day_dir, f"raw_html_{day_str}")
    xml_dir = os.path.join(day_dir, f"raw_xml_{day_str}")
    os.makedirs(html_dir, exist_ok=True)
    os.makedirs(xml_dir, exist_ok=True)

    results: List[Dict[str, str]] = []

    def fetch_one(item: Dict[str, str]) -> Dict[str, str]:
        html, mods = fetch_crecb_granule_texts(item["package_id"], item["granule_id"])
        return {
            "granule_id": item["granule_id"],
            "title": item["title"],
            "html": html,
            "mods": mods,
        }

    if parallel and workers > 1:
        logging.info(f"{day_str}: Fetching {len(items)} CRECB granules in parallel (workers={workers})...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(fetch_one, item): item for item in items}
            for fut in as_completed(futs):
                try:
                    results.append(fut.result())
                except Exception as exc:
                    item = futs[fut]
                    logging.warning(f"{day_str}: Failed to fetch {item['granule_id']}: {exc}")
    else:
        logging.info(f"{day_str}: Fetching {len(items)} CRECB granules sequentially...")
        for item in items:
            try:
                results.append(fetch_one(item))
            except Exception as exc:
                logging.warning(f"{day_str}: Failed to fetch {item['granule_id']}: {exc}")

    results.sort(key=lambda item: crecb_granule_sort_key(item["granule_id"]))
    title_map: Dict[str, str] = {}

    html_counter = 1
    xml_counter = 1
    for item in results:
        granule_id = item["granule_id"]
        title_map[granule_id] = item["title"] or ""
        if item["html"]:
            html_name = f"{html_counter}-{granule_id}.html"
            with open(os.path.join(html_dir, html_name), "w", encoding="utf-8") as handle:
                handle.write(item["html"])
            html_counter += 1
        if item["mods"]:
            xml_name = f"{xml_counter}-{granule_id}.xml"
            with open(os.path.join(xml_dir, xml_name), "w", encoding="utf-8") as handle:
                handle.write(item["mods"])
            xml_counter += 1

    return html_dir, xml_dir, title_map


def run_crecb_html(
    output_folder: str,
    api_keys: List[str],
    start_year: int,
    end_year: int,
    per_key_hourly_limit: Optional[int],
    parallel: bool,
    workers: int,
) -> None:
    if start_year < 2011:
        raise SystemExit(
            "The CRECB HTML/MODS workflow is intended for 2011+ data. "
            "Use --start-year 2011 or later."
        )
    if end_year < start_year:
        raise SystemExit("--end-year must be >= --start-year.")

    configure_api_keys(api_keys, per_key_hourly_limit)
    os.makedirs(output_folder, exist_ok=True)

    packages = get_crecb_packages(start_year, end_year)
    logging.info(f"Discovered {len(packages)} CRECB packages for {start_year}-{end_year}.")

    for package_id in packages:
        logging.info(f"Enumerating granules for package '{package_id}'...")
        granules = get_crecb_granules(package_id)
        by_day: Dict[str, List[Dict[str, str]]] = defaultdict(list)
        for granule in granules:
            granule_id = granule.get("granuleId")
            date_issued = granule.get("dateIssued")
            if not granule_id or not date_issued:
                continue
            if "issue-" in granule_id:
                continue
            try:
                granule_day = datetime.fromisoformat(date_issued).date()
            except Exception:
                continue
            by_day[granule_day.isoformat()].append(
                {
                    "package_id": package_id,
                    "granule_id": granule_id,
                    "title": granule.get("title", "") or "",
                }
            )

        for day_str in sorted(by_day.keys()):
            target_day = datetime.fromisoformat(day_str).date()
            html_dir, xml_dir, title_map = scrape_crecb_day(
                target_day,
                by_day[day_str],
                output_folder,
                parallel=parallel,
                workers=workers if parallel else 1,
            )
            parse_saved_day(target_day, html_dir, xml_dir, title_map)


def run_crec(args: argparse.Namespace) -> None:
    import CREC_scraper

    keys = [k.strip() for k in args.api_keys.split(",") if k.strip()]
    CREC_scraper.main(
        output_folder=args.output_folder,
        years=args.years,
        api_keys=keys,
        year_start=args.year_start,
        per_key_hourly_limit=args.per_key_hourly_limit,
        parallel=args.parallel,
        workers=args.workers,
    )


def run_crecb(args: argparse.Namespace) -> None:
    keys = [k.strip() for k in args.api_keys.split(",") if k.strip()]
    run_crecb_html(
        output_folder=args.output_folder,
        api_keys=keys,
        start_year=args.start_year,
        end_year=args.end_year,
        per_key_hourly_limit=args.per_key_hourly_limit,
        parallel=args.parallel,
        workers=args.workers,
    )


def build_parser() -> argparse.ArgumentParser:
    bool_action = get_bool_action()
    parser = argparse.ArgumentParser(
        description="Unified GovInfo scraper for CREC (daily) and CRECB (bound, 2011+ HTML/MODS workflow)."
    )
    subparsers = parser.add_subparsers(dest="collection")
    subparsers.required = True

    crec = subparsers.add_parser("CREC", help="Run the existing CREC daily scraper/parser.")
    crec.add_argument("output_folder", help="Top-level output directory")
    crec.add_argument("--years", type=int, default=2, help="How many years back to go")
    crec.add_argument("--year-start", type=int, help="Optional starting year for the end date's year")
    crec.add_argument("--api-keys", required=True, help="Comma-separated list of GovInfo API keys")
    crec.add_argument(
        "--per-key-hourly-limit",
        type=int,
        help="Optional per-key hourly limit to set a global throttle",
    )
    crec.add_argument("--workers", type=int, default=8, help="Worker threads when --parallel is on")
    crec.add_argument("--parallel", action=bool_action, default=True, help="Enable/disable parallel fetch")
    crec.set_defaults(func=run_crec)

    crecb = subparsers.add_parser(
        "CRECB",
        help="Run the modern CRECB granule HTML/MODS scraper/parser for 2011+ bound data.",
    )
    crecb.add_argument("output_folder", help="Top-level output directory")
    crecb.add_argument("--start-year", type=int, default=2011, help="First CRECB year to scrape")
    crecb.add_argument("--end-year", type=int, default=date.today().year, help="Last CRECB year to scrape")
    crecb.add_argument("--api-keys", required=True, help="Comma-separated list of GovInfo API keys")
    crecb.add_argument(
        "--per-key-hourly-limit",
        type=int,
        help="Optional per-key hourly limit to set a global throttle",
    )
    crecb.add_argument("--workers", type=int, default=8, help="Worker threads when --parallel is on")
    crecb.add_argument("--parallel", action=bool_action, default=True, help="Enable/disable parallel fetch")
    crecb.set_defaults(func=run_crecb)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logging.info("Interrupted by user - exiting.")
        sys.exit(0)
    except Exception as exc:
        logging.exception(f"Fatal error: {exc}")
        sys.exit(1)
