import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as http_requests
    USE_CURL_CFFI = True
except ImportError:
    import requests as http_requests
    USE_CURL_CFFI = False

sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

SPEC_NAMES_PATH = os.path.join(BASE_DIR, "spec", "spec_names.json")
DIFF_OUTPUT_PATH = os.path.join(SCRIPT_DIR, f"new_specs_{date.today().strftime('%y%m%d')}.txt")

ARCHIVE_BASE_URL = "https://www.3gpp.org/ftp/Specs/archive/"
DYNAREPORT_BASE_URL = "https://www.3gpp.org/DynaReport/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504, 520, 521, 522, 524}


def create_session():
    if USE_CURL_CFFI:
        return http_requests.Session(impersonate="chrome")
    return http_requests.Session()


def http_get(session, url, timeout=20, retries=3):
    last_exc = None
    last_resp = None
    for attempt in range(retries):
        try:
            kwargs = {"timeout": timeout}
            if not USE_CURL_CFFI:
                kwargs["headers"] = HEADERS
            resp = session.get(url, **kwargs)
            last_resp = resp
            if resp.status_code not in RETRYABLE_STATUS_CODES:
                return resp
        except Exception as e:
            last_exc = e
        if attempt < retries - 1:
            time.sleep(1.5 * (2**attempt))
    if last_resp is not None:
        return last_resp
    raise last_exc


def natural_sort_key(s):
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r"(\d+)", s)]


def append_step_summary(lines):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def check_series(session, series_num, since_date):
    series_folder = f"{series_num}_series"
    url = f"{ARCHIVE_BASE_URL}{series_folder}/"
    results = []

    try:
        response = http_get(session, url, timeout=20, retries=3)
        if response.status_code != 200:
            msg = f"HTTP {response.status_code}"
            print(f"Error checking {series_folder}: {msg}")
            return results, (series_folder, msg)

        soup = BeautifulSoup(response.text, "html.parser")
        for a in soup.find_all("a"):
            href = a.get("href", "")
            if not href:
                continue

            folder_name = href.rstrip("/").split("/")[-1]
            if not folder_name.startswith(f"{series_num}."):
                continue

            date_str = None
            parent_tr = a.find_parent("tr")
            if parent_tr:
                for td in parent_tr.find_all("td"):
                    date_match = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", td.get_text().strip())
                    if date_match:
                        date_str = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"
                        break

            if not date_str:
                a_idx = response.text.find(str(a))
                if a_idx != -1:
                    snippet = response.text[a_idx : a_idx + 250]
                    date_match = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", snippet)
                    if date_match:
                        date_str = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"

            if date_str and date_str >= since_date:
                results.append((folder_name, date_str))
    except Exception as e:
        print(f"Error checking {series_folder}: {e}")
        return results, (series_folder, str(e))

    return results, None


def scan_recent_specs(since_date):
    series_list = [str(i) for i in range(21, 39)]
    client_name = "curl_cffi" if USE_CURL_CFFI else "requests"
    print(f"Scanning 3GPP archive (Series 21-38, modified >= {since_date}, client={client_name})...")

    latest_by_spec = {}
    failed_series = []
    session = create_session()
    try:
        for idx, s in enumerate(series_list):
            if idx > 0:
                time.sleep(0.3)
            items, err = check_series(session, s, since_date)
            if err:
                failed_series.append(err)
            for spec_num, mod_date in items:
                prev_date = latest_by_spec.get(spec_num)
                if prev_date is None or mod_date > prev_date:
                    latest_by_spec[spec_num] = mod_date
    finally:
        session.close()

    specs = sorted(latest_by_spec.items(), key=lambda x: (x[1], x[0]), reverse=True)
    print(f"Found {len(specs)} specifications modified on or after {since_date}.")
    if failed_series:
        failed_desc = ", ".join(f"{s} ({reason})" for s, reason in failed_series)
        print(f"Warning: {len(failed_series)}/{len(series_list)} series failed to scan: {failed_desc}")
    return specs, failed_series


def write_diff_file(new_specs, since_date):
    with open(DIFF_OUTPUT_PATH, "w", encoding="utf-8") as out:
        out.write(
            f"Found {len(new_specs)} new specifications not in spec_names.json "
            f"(modified >= {since_date}):\n\n"
        )
        out.write(f"{'Spec Name':<15} | {'Modification Date':<17}\n")
        out.write("-" * 36 + "\n")
        for spec_num, mod_date in new_specs:
            out.write(f"{spec_num:<15} | {mod_date:<17}\n")
    print(f"Diff saved to: {DIFF_OUTPUT_PATH}")


def fetch_title(spec_num):
    clean_num = spec_num.replace(".", "")
    url = f"{DYNAREPORT_BASE_URL}{clean_num}.htm"
    session = create_session()

    try:
        response = http_get(session, url, timeout=15, retries=3)
        if response.status_code == 200:
            soup = BeautifulSoup(response.text, "html.parser")
            title_element = soup.find(id="titleVal") or soup.find(attrs={"name": "titleVal"})

            if not title_element:
                title_label = soup.find(
                    lambda tag: tag.name in ["td", "th", "span", "div"]
                    and tag.get_text()
                    and re.search(r"^title\s*:?\s*$", tag.get_text().strip(), re.I)
                )
                if title_label:
                    next_el = title_label.find_next_sibling()
                    if next_el:
                        title_text = re.sub(r"\s+", " ", next_el.get_text().strip())
                        if title_text:
                            return spec_num, title_text

            if title_element:
                title_text = title_element.get_text().strip()
                if not title_text and title_element.get("value"):
                    title_text = title_element.get("value").strip()
                if title_text:
                    title_text = re.sub(r"\s+", " ", title_text)
                    return spec_num, title_text

        print(f"Failed to find title for {spec_num} (Status: {response.status_code})")
    except Exception as e:
        print(f"Error fetching {spec_num}: {e}")
    finally:
        session.close()

    return spec_num, None


def resolve_since_date(spec_db, explicit_since, lookback_days=7):
    """Use explicit --since if given; otherwise _updated minus lookback_days."""
    if explicit_since:
        return explicit_since

    updated_str = spec_db.get("_updated")
    if isinstance(updated_str, str):
        try:
            updated_date = date.fromisoformat(updated_str.strip())
            return (updated_date - timedelta(days=lookback_days)).isoformat()
        except ValueError:
            pass

    return "2026-12-01"


def main():
    parser = argparse.ArgumentParser(description="Scan 3GPP specs and update spec_names.json.")
    parser.add_argument(
        "--since",
        default=None,
        help="Minimum modification date (YYYY-MM-DD) to scan. Default: _updated - 7 days (fallback: 2026-12-01)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Only scan and write the diff file without updating spec_names.json.",
    )
    args = parser.parse_args()

    if not os.path.exists(SPEC_NAMES_PATH):
        print(f"Error: {SPEC_NAMES_PATH} not found.")
        sys.exit(1)

    with open(SPEC_NAMES_PATH, "r", encoding="utf-8") as f:
        spec_db = json.load(f)

    specs_dict = spec_db.get("specs", {})
    prev_count = len(specs_dict)
    prev_updated = spec_db.get("_updated", "unknown")
    existing_specs = set(specs_dict.keys())

    since_date = resolve_since_date(spec_db, args.since)
    recent_specs, failed_series = scan_recent_specs(since_date)
    new_specs = [(spec, mod_date) for spec, mod_date in recent_specs if spec not in existing_specs]

    write_diff_file(new_specs, since_date)

    if failed_series:
        print("Error: Aborting due to series scan failures.")
        append_step_summary([
            "### spec_names.json",
            f"- **Error**: Failed to scan {len(failed_series)} series (since `{since_date}`).",
        ])
        sys.exit(1)

    if not new_specs:
        print(f"No new specifications to add. spec_names.json is up to date ({prev_count} specs, _updated={prev_updated}).")
        append_step_summary([
            "### spec_names.json",
            f"- No new specs found (since `{since_date}`). Total: `{prev_count}` (`_updated`: `{prev_updated}`).",
        ])
        return

    if args.dry_run:
        print("Dry-run enabled; skipping title fetch and spec_names.json update.")
        return

    print(f"\nFetching titles for {len(new_specs)} new specifications...")
    fetched = {}
    failed = []

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(fetch_title, spec) for spec, _ in new_specs]
        for future in futures:
            spec_num, title = future.result()
            if title:
                fetched[spec_num] = title
                print(f"Fetched: {spec_num} -> {title[:60]}")
            else:
                failed.append(spec_num)

    if not fetched:
        print("\nError: All title fetches failed. spec_names.json was not modified.")
        append_step_summary([
            "### spec_names.json",
            f"- **Error**: Found {len(new_specs)} new specs, but all title fetches failed.",
        ])
        sys.exit(1)

    specs_dict.update(fetched)
    sorted_specs = dict(sorted(specs_dict.items(), key=lambda x: natural_sort_key(x[0])))
    today_str = date.today().isoformat()

    output_data = {
        "_updated": today_str,
        "specs": sorted_specs,
    }

    with open(SPEC_NAMES_PATH, "w", encoding="utf-8") as out:
        json.dump(output_data, out, indent=2, ensure_ascii=False)

    new_count = len(sorted_specs)
    print(
        f"\nUpdated {SPEC_NAMES_PATH}: {prev_count} -> {new_count} (+{len(fetched)}), "
        f"_updated: {prev_updated} -> {today_str}."
    )
    if failed:
        print(f"Skipped {len(failed)} specs without titles: {', '.join(failed)}")

    summary_lines = [
        "### spec_names.json",
        f"- Updated: `{prev_count}` -> `{new_count}` (**+{len(fetched)}**), `_updated`: `{prev_updated}` -> `{today_str}` (since `{since_date}`)",
    ]
    for spec_num, title in sorted(fetched.items(), key=lambda x: natural_sort_key(x[0])):
        summary_lines.append(f"  - `{spec_num}`: {title}")
    if failed:
        summary_lines.append(f"- Skipped (no title): {', '.join(f'`{s}`' for s in failed)}")
    append_step_summary(summary_lines)


if __name__ == "__main__":
    main()
