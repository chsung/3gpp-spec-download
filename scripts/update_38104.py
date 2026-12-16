import argparse
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile

from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as http_requests
    USE_CURL_CFFI = True
except ImportError:
    import requests as http_requests
    USE_CURL_CFFI = False

sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC_BANDS_PATH = os.path.join(BASE_DIR, "spec", "spec_bands.json")
SPEC_NRB_PATH = os.path.join(BASE_DIR, "spec", "spec_nrb.json")

ARCHIVE_38104_URL = "https://www.3gpp.org/ftp/Specs/archive/38_series/38.104/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504, 520, 521, 522, 524}
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W_NS}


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


def decode_3gpp_version(code):
    """Convert 3-char 3GPP version code (e.g. 'k10') to ((20, 1, 0), 'v20.1.0')."""
    major = int(code[0], 36)
    minor = int(code[1], 36)
    editorial = int(code[2], 36)
    return (major, minor, editorial), f"v{major}.{minor}.{editorial}"


def find_latest_38104_zip(session):
    response = http_get(session, ARCHIVE_38104_URL, timeout=20, retries=3)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    candidates = []
    for a in soup.find_all("a"):
        href = a.get("href", "")
        filename = href.rstrip("/").split("/")[-1]
        match = re.fullmatch(r"38104-([0-9a-z]{3})\.zip", filename, re.I)
        if match:
            ver_tuple, ver_str = decode_3gpp_version(match.group(1).lower())
            candidates.append((ver_tuple, ver_str, filename))

    if not candidates:
        raise RuntimeError(f"No 38104-*.zip files found at {ARCHIVE_38104_URL}")

    candidates.sort(key=lambda item: item[0])
    _, ver_str, filename = candidates[-1]
    return filename, ver_str


def cell_text(tc, skip_superscript=True):
    """Extract text from a Word table cell, optionally skipping superscript footnote runs."""
    paragraphs = []
    for p in tc.findall(".//w:p", NS):
        parts = []
        for r in p.findall(".//w:r", NS):
            if skip_superscript:
                vert = r.find("./w:rPr/w:vertAlign", NS)
                if vert is not None and vert.get(f"{{{W_NS}}}val") == "superscript":
                    continue
            for t in r.findall(".//w:t", NS):
                if t.text:
                    parts.append(t.text)
        p_txt = "".join(parts).strip()
        if p_txt:
            paragraphs.append(p_txt)
    return " ".join(paragraphs)


def append_step_summary(lines):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def parse_num(val_str, context=""):
    cleaned = re.sub(r"[\[\]\s,]", "", val_str)
    if not cleaned or cleaned.upper() in ("N/A", "NA", "-", "—", "N.A."):
        return "-"
    try:
        return float(cleaned) if "." in cleaned else int(cleaned)
    except ValueError:
        loc = f" ({context})" if context else ""
        print(f"Warning: Could not parse numeric value '{val_str}'{loc}; falling back to '-'.")
        return "-"


def parse_range(range_str, context=""):
    cleaned = re.sub(r"\s*\(?[Nn]ote\s*\d+\)?.*", "", range_str).strip()
    cleaned = re.sub(r"\s*MHz\s*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s*[\-\u2013\u2014\u2212]\s*", "-", cleaned)
    if "-" in cleaned:
        low, high = cleaned.split("-", 1)
        return parse_num(low, context), parse_num(high, context)
    val = parse_num(cleaned, context)
    return val, val


def extract_tables_from_docx_bytes(docx_bytes):
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    return [
        [[cell_text(tc) for tc in tr.findall("./w:tc", NS)] for tr in tbl.findall("./w:tr", NS)]
        for tbl in root.findall(".//w:tbl", NS)
    ]


def parse_bands(tables):
    bands = []
    for rows in tables:
        if not rows:
            continue
        hdr = " ".join(rows[0]).lower()
        if "nr operating band" not in hdr or "duplex mode" not in hdr:
            continue

        is_combined = len(rows[0]) <= 4
        for r in rows[1:]:
            if not r:
                continue
            band_match = re.match(r"^(n\d+)", r[0].strip())
            if not band_match:
                continue
            band_name = band_match.group(1)

            if not is_combined and len(r) >= 4:
                ul_min, ul_max = parse_range(r[1], f"{band_name} UL")
                dl_min, dl_max = parse_range(r[2], f"{band_name} DL")
                duplex = r[3].strip().split()[0]
            elif len(r) >= 3:
                ul_min, ul_max = parse_range(r[1], f"{band_name} UL/DL")
                dl_min, dl_max = ul_min, ul_max
                duplex = r[2].strip().split()[0]
            else:
                print(f"Warning: Skipping {band_name} row with unexpected column count ({len(r)}): {r}")
                continue

            bands.append(
                {
                    "band": band_name,
                    "ulMin": ul_min,
                    "ulMax": ul_max,
                    "dlMin": dl_min,
                    "dlMax": dl_max,
                    "duplex": duplex,
                }
            )
    return bands


def parse_nrb_and_guardbands(tables):
    nrb = {}
    guardbands = {}
    scs_to_fr = {
        (15, 30, 60): "fr1",
        (60, 120): "fr21",
        (120, 480, 960): "fr22",
    }

    for rows in tables:
        if len(rows) < 2 or not rows[0][0].startswith("SCS (kHz)"):
            continue

        bws = [re.sub(r"\s*MHz.*", "", c.replace("\xa0", " "), flags=re.I).strip() for c in rows[0][1:]]
        is_nrb = False
        start_idx = 1

        if len(rows) >= 2 and len(rows[1]) > 1:
            sub_hdr = rows[1][1].strip()
            if sub_hdr == "NRB":
                is_nrb = True
                start_idx = 2
            elif "LP-WUS" in sub_hdr:
                continue

        scs_rows = {}
        for r in rows[start_idx:]:
            scs_str = r[0].strip()
            if not re.fullmatch(r"\d+", scs_str):
                continue
            scs_rows[int(scs_str)] = [
                parse_num(c, f"{'NRB' if is_nrb else 'GB'} SCS={scs_str} BW={bws[idx] if idx < len(bws) else idx}")
                for idx, c in enumerate(r[1:])
            ]

        scs_keys = tuple(sorted(scs_rows.keys()))
        fr_key = scs_to_fr.get(scs_keys)
        if not fr_key:
            continue

        target = nrb if is_nrb else guardbands
        if fr_key in target:
            continue

        val_key = "rbs" if is_nrb else "gbs"
        target[fr_key] = [
            {"bw": bw, val_key: [scs_rows[s][i] for s in scs_keys]}
            for i, bw in enumerate(bws)
        ]

    return nrb, guardbands


def read_existing_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def summarize_bands_diff(old_bands, new_bands):
    old_map = {b["band"]: b for b in old_bands}
    new_map = {b["band"]: b for b in new_bands}
    added = [b for b in new_map if b not in old_map]
    removed = [b for b in old_map if b not in new_map]
    modified = [b for b in new_map if b in old_map and new_map[b] != old_map[b]]
    return added, removed, modified


def summarize_fr_diff(old_section, new_section):
    changes = []
    for fr in ("fr1", "fr21", "fr22"):
        old_bws = {item["bw"]: item for item in old_section.get(fr, [])}
        new_bws = {item["bw"]: item for item in new_section.get(fr, [])}
        if old_bws == new_bws:
            continue
        added = [bw for bw in new_bws if bw not in old_bws]
        removed = [bw for bw in old_bws if bw not in new_bws]
        modified = [bw for bw in new_bws if bw in old_bws and new_bws[bw] != old_bws[bw]]
        parts = []
        if added:
            parts.append(f"+{added}")
        if removed:
            parts.append(f"-{removed}")
        if modified:
            parts.append(f"~{modified}")
        changes.append(f"{fr}({', '.join(parts)})")
    return changes


def infer_version_from_filename(path):
    name = os.path.basename(path)
    match = re.search(r"v\d+\.\d+\.\d+", name, re.I)
    if match:
        return match.group(0).lower()
    code_match = re.search(r"38104-([0-9a-z]{3})", name, re.I)
    if code_match:
        return decode_3gpp_version(code_match.group(1).lower())[1]
    return "unknown"


def main():
    parser = argparse.ArgumentParser(description="Update spec_bands.json and spec_nrb.json from TS 38.104.")
    parser.add_argument("--docx", help="Use a local TS 38.104 .docx file instead of downloading from 3GPP FTP.")
    parser.add_argument("--force", action="store_true", help="Update JSON files even if version matches.")
    parser.add_argument("--dry-run", action="store_true", help="Parse and print summary without writing files.")
    args = parser.parse_args()

    if args.docx:
        if not os.path.exists(args.docx):
            print(f"Error: {args.docx} not found.")
            return
        version = infer_version_from_filename(args.docx)
        print(f"Reading local file: {args.docx} (detected version: {version})")
        with open(args.docx, "rb") as f:
            docx_bytes = f.read()
    else:
        client_name = "curl_cffi" if USE_CURL_CFFI else "requests"
        print(f"Checking latest TS 38.104 on {ARCHIVE_38104_URL} (client={client_name})...")
        session = create_session()
        try:
            zip_name, version = find_latest_38104_zip(session)
            print(f"Latest on 3GPP FTP: {zip_name} ({version})")

            old_bands_json = read_existing_json(SPEC_BANDS_PATH)
            old_nrb_json = read_existing_json(SPEC_NRB_PATH)
            bands_ver = old_bands_json.get("version")
            nrb_ver = old_nrb_json.get("version")
            if not args.force and bands_ver == version and nrb_ver == version:
                print(f"Both spec_bands.json and spec_nrb.json are already at {version}. Use --force to overwrite.")
                append_step_summary([
                    "### TS 38.104 (spec_bands.json / spec_nrb.json)",
                    f"- Already at latest version `{version}` (`{zip_name}`).",
                ])
                return

            zip_url = f"{ARCHIVE_38104_URL}{zip_name}"
            print(f"Downloading {zip_url}...")
            resp = http_get(session, zip_url, timeout=60, retries=3)
            resp.raise_for_status()
        finally:
            session.close()

        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            docx_names = [n for n in zf.namelist() if n.lower().endswith(".docx")]
            if not docx_names:
                raise RuntimeError(f"No .docx file found inside {zip_name}")
            print(f"Extracting {docx_names[0]} in memory...")
            docx_bytes = zf.read(docx_names[0])

    tables = extract_tables_from_docx_bytes(docx_bytes)
    bands = parse_bands(tables)
    nrb, guardbands = parse_nrb_and_guardbands(tables)

    print(
        f"Parsed {len(bands)} bands, "
        f"nrb({list(nrb.keys())}), guardbands({list(guardbands.keys())}) for {version}."
    )

    if not bands or set(nrb.keys()) != {"fr1", "fr21", "fr22"} or set(guardbands.keys()) != {"fr1", "fr21", "fr22"}:
        raise RuntimeError("Parsed data is incomplete; aborting write to prevent corrupting JSON files.")

    old_bands_json = read_existing_json(SPEC_BANDS_PATH)
    old_nrb_json = read_existing_json(SPEC_NRB_PATH)
    old_bands_ver = old_bands_json.get("version", "none")
    old_nrb_ver = old_nrb_json.get("version", "none")
    added_bands, removed_bands, modified_bands = summarize_bands_diff(old_bands_json.get("bands", []), bands)
    nrb_changes = summarize_fr_diff(old_nrb_json.get("nrb", {}), nrb)
    gb_changes = summarize_fr_diff(old_nrb_json.get("guardbands", {}), guardbands)

    print(
        f"Bands diff ({old_bands_ver} -> {version}): "
        f"+{len(added_bands)} {added_bands}, -{len(removed_bands)} {removed_bands}, ~{len(modified_bands)} {modified_bands}"
    )
    print(f"NRB diff ({old_nrb_ver} -> {version}): {', '.join(nrb_changes) if nrb_changes else 'no changes'}")
    print(f"Guardbands diff ({old_nrb_ver} -> {version}): {', '.join(gb_changes) if gb_changes else 'no changes'}")

    if args.dry_run:
        print("Dry-run enabled; skipping file writes.")
        return

    bands_data = {
        "_reference": "TS 38.104 Section 5.2",
        "version": version,
        "bands": bands,
    }
    nrb_data = {
        "_reference": "TS 38.104 Section 5.3",
        "version": version,
        "nrb": nrb,
        "guardbands": guardbands,
    }

    with open(SPEC_BANDS_PATH, "w", encoding="utf-8") as f:
        json.dump(bands_data, f, indent=2, ensure_ascii=False)
    with open(SPEC_NRB_PATH, "w", encoding="utf-8") as f:
        json.dump(nrb_data, f, indent=2, ensure_ascii=False)

    print(f"Updated {SPEC_BANDS_PATH} and {SPEC_NRB_PATH} to {version}.")
    append_step_summary([
        "### TS 38.104 (spec_bands.json / spec_nrb.json)",
        f"- Version: `{old_bands_ver}` -> `{version}`",
        f"- Bands (`{len(bands)}`): added `{added_bands}`, removed `{removed_bands}`, modified `{modified_bands}`",
        f"- NRB changes: {', '.join(f'`{c}`' for c in nrb_changes) if nrb_changes else 'none'}",
        f"- Guardbands changes: {', '.join(f'`{c}`' for c in gb_changes) if gb_changes else 'none'}",
    ])


if __name__ == "__main__":
    main()
