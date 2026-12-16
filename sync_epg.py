import gzip
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

LOCAL_SOURCES = [
    ("tvplus", "tvplus.xml"),
]

REMOTE_SOURCES = [
    ("epgshare01", ["https://epgshare01.online/epgshare01/epg_ripper_TR1.xml.gz"]),
]

DVR_PREFIXES = (
    "trt", "atv", "star", "show", "kanald", "tv8", "now", "fox",
    "haberturk", "ntv", "cnnturk", "ahaber", "trthaber", "sozcu",
    "halk", "tele1", "ulke", "24tv", "kanal7", "beyaz", "teve2", "a2"
)

TR_MAP = str.maketrans("İIıŞşĞğÜüÖöÇç", "iiissgguuoocc")
TZ_TR = timezone(timedelta(hours=3))


def extract_numbers(text: str) -> tuple:
    return tuple(re.findall(r"\d+(?:\.\d+)?", text))


def normalize_name(name: str, strip_tv: bool = True) -> str:
    if not name:
        return ""
    s = name.translate(TR_MAP).lower()
    s = re.sub(r"@(sd|hd|fhd|uhd|4k)\b", "", s)
    s = re.sub(r"\.(tr|qa|az|de|uk|us|fr|cy)\b", "", s)
    s = re.sub(r"[\[\(].*?[\]\)]", "", s)
    s = re.sub(r"^(tr\s*[:|\-]\s*)", "", s)
    s = re.sub(r"\b(fhd|uhd|hd|sd|4k|hevc|h265|yedek|backup|turkiye|turkey)\b", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    if strip_tv and len(s) >= 5 and s.endswith("tv"):
        s = s[:-2]
    return s


def expand_compound_names(raw_names: list[str]) -> list[str]:
    expanded = list(raw_names)
    for name in raw_names:
        cleaned = re.sub(r"\.(tr|qa|az|de|uk|us|fr|cy)\b", "", name, flags=re.IGNORECASE)
        parts = [p.strip(" .-_") for p in re.split(r"\.\-+\.|/|\|", cleaned) if p.strip(" .-_")]
        if len(parts) > 1:
            expanded.extend(parts)
            first_word = parts[0].replace(".", " ").split()[0]
            for p in parts[1:]:
                p_clean = p.replace(".", " ").strip()
                if first_word and not p_clean.lower().startswith(first_word.lower()):
                    expanded.append(f"{first_word} {p_clean}")
    return expanded


def clean_tvg_id(raw_id: str, fallback_title: str) -> str:
    base = re.sub(r"@(SD|HD|FHD|UHD|4K)\b", "", (raw_id or "").strip(), flags=re.IGNORECASE)
    if base:
        return base
    norm = normalize_name(fallback_title, strip_tv=False)
    return f"{norm}.tr" if norm else "unknown.tr"


def apply_catchup_tags(line: str, canonical_id: str, title: str, stream_url: str) -> str:
    line = re.sub(r'\s*(?:tvg-rec|catchup|catchup-days|catchup-source)="[^"]*"', "", line)
    norm_id = normalize_name(canonical_id, strip_tv=False)
    norm_title = normalize_name(title, strip_tv=False)
    if any(norm_id.startswith(p) or norm_title.startswith(p) for p in DVR_PREFIXES):
        encoded_u = urllib.parse.quote(stream_url.strip(), safe="")
        src = f"http://127.0.0.1:8787/dvr?u={encoded_u}&utc={{utc}}&utcend={{utcend}}&start={{start}}&end={{end}}"
        line = re.sub(
            r'^#EXTINF:([^\s,]*)',
            rf'#EXTINF:\1 tvg-rec="1" catchup="default" catchup-days="1" catchup-source="{src}"',
            line,
            count=1,
        )
    return line


def load_aliases(path: str = "aliases.json") -> dict:
    p = Path(path)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return {normalize_name(k): normalize_name(v) for k, v in raw.items()}
    except Exception as exc:
        print(f"[UYARI] aliases.json okunamadi: {exc}")
        return {}


def fetch_remote_xml(urls: list[str]) -> ET.Element | None:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    for url in urls:
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read()
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            return ET.fromstring(data)
        except Exception as exc:
            print(f"[UYARI] {url} alinamadi: {exc}")
    return None


def index_root(src_name: str, root: ET.Element, start_limit: str, end_limit: str) -> list[dict]:
    progs_by_cid = {}
    total_progs = 0
    for prog in root.findall("programme"):
        cid = prog.get("channel", "")
        p_start = prog.get("start", "")[:14]
        if cid and p_start and (start_limit <= p_start < end_limit):
            progs_by_cid.setdefault(cid, []).append(prog)
            total_progs += 1

    entries = []
    non_empty = 0
    for ch in root.findall("channel"):
        cid = ch.get("id", "")
        if not cid:
            continue
        progs = progs_by_cid.get(cid, [])
        if not progs:
            continue
        non_empty += 1
        base_names = [cid] + [dn.text.strip() for dn in ch.findall("display-name") if dn.text]
        all_names = expand_compound_names(base_names)
        norms, nums = set(), set()
        for rn in all_names:
            norms.add(normalize_name(rn, strip_tv=False))
            norms.add(normalize_name(rn, strip_tv=True))
            nums.add(extract_numbers(rn))
        norms.discard("")
        entries.append({
            "source": src_name,
            "xml_id": cid,
            "channel_el": ch,
            "progs": progs,
            "norms": norms,
            "nums": nums,
        })
    print(f"[OK] {src_name}: {non_empty} dolu kanal, {total_progs} program indekslendi.")
    return entries


def build_pool() -> list[dict]:
    now_tr = datetime.now(TZ_TR)
    start_limit = (now_tr - timedelta(days=1)).strftime("%Y%m%d000000")
    end_limit = (now_tr + timedelta(days=2)).strftime("%Y%m%d000000")

    pool = []
    for src_name, file_path in LOCAL_SOURCES:
        p = Path(file_path)
        if p.exists():
            try:
                root = ET.parse(p).getroot()
                pool.extend(index_root(src_name, root, start_limit, end_limit))
            except Exception as exc:
                print(f"[UYARI] {file_path} okunamadi: {exc}")

    for src_name, urls in REMOTE_SOURCES:
        root = fetch_remote_xml(urls)
        if root is not None:
            pool.extend(index_root(src_name, root, start_limit, end_limit))
    return pool


def match_channel(m3u_id: str, m3u_title: str, pool: list[dict], aliases: dict):
    target_norms, target_nums = set(), set()
    for item in (m3u_id, m3u_title):
        if not item:
            continue
        n1 = normalize_name(item, strip_tv=False)
        n2 = normalize_name(item, strip_tv=True)
        target_norms.update([n1, n2])
        if n1 in aliases:
            target_norms.add(aliases[n1])
        if n2 in aliases:
            target_norms.add(aliases[n2])
        target_nums.add(extract_numbers(item))
    target_norms.discard("")

    exact_hits = [e for e in pool if target_norms & e["norms"]]
    if exact_hits:
        exact_hits.sort(key=lambda e: len(e["progs"]), reverse=True)
        return exact_hits[0], 1.0, "exact"

    best_entry, best_score = None, 0.0
    for entry in pool:
        if not (target_nums & entry["nums"]):
            continue
        for tn in target_norms:
            for en in entry["norms"]:
                score = SequenceMatcher(None, tn, en).ratio()
                if score > best_score:
                    best_score = score
                    best_entry = entry

    if best_entry and best_score >= 0.86:
        return best_entry, round(best_score, 2), "fuzzy"

    closest = f"{best_entry['source']}:{best_entry['xml_id']}" if best_entry else "yok"
    return None, round(best_score, 2), closest


def main():
    m3u_path = Path("tr.m3u")
    if not m3u_path.exists():
        raise FileNotFoundError("Depo kokunde tr.m3u bulunamadi.")

    aliases = load_aliases()
    pool = build_pool()
    if not pool:
        raise RuntimeError("Hicbir EPG kaynagindan dolu program verisi cekilemedi.")

    lines = m3u_path.read_text(encoding="utf-8").splitlines()
    out_tv = ET.Element("tv", {"generator-info-name": "akrepgeneral-tr-epg"})
    used_ids = set()
    new_m3u = []
    unmatched = []
    stats = {}

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXTINF"):
            id_match = re.search(r'tvg-id="([^"]*)"', line)
            old_id = id_match.group(1) if id_match else ""
            title = line.rsplit(",", 1)[-1].strip()
            canonical_id = clean_tvg_id(old_id, title)
            stream_url = lines[i + 1] if i + 1 < len(lines) else ""

            if id_match:
                line = re.sub(r'tvg-id="[^"]*"', f'tvg-id="{canonical_id}"', line)
            else:
                line = re.sub(r'^#EXTINF:([^\s,]*)', rf'#EXTINF:\1 tvg-id="{canonical_id}"', line, count=1)

            if stream_url:
                line = apply_catchup_tags(line, canonical_id, title, stream_url)

            matched, score, info = match_channel(old_id, title, pool, aliases)
            if matched:
                src = matched["source"]
                stats[src] = stats.get(src, 0) + 1
                if canonical_id not in used_ids:
                    used_ids.add(canonical_id)
                    ch_copy = ET.Element("channel", {"id": canonical_id})
                    for dn in matched["channel_el"].findall("display-name"):
                        if dn.text:
                            dn_el = ET.SubElement(ch_copy, "display-name")
                            dn_el.text = dn.text
                    out_tv.append(ch_copy)

                    for prog in matched["progs"]:
                        p_copy = ET.Element("programme", prog.attrib)
                        p_copy.set("channel", canonical_id)
                        for child in prog:
                            if child.tag in ("icon", "image"):
                                continue
                            c_copy = ET.SubElement(p_copy, child.tag, child.attrib)
                            c_copy.text = child.text
                        out_tv.append(p_copy)
            else:
                unmatched.append((title, canonical_id, score, info))

            new_m3u.append(line)
            if i + 1 < len(lines):
                new_m3u.append(lines[i + 1])
                i += 2
                continue
        else:
            new_m3u.append(line)
        i += 1

    Path("tr.m3u").write_text("\n".join(new_m3u) + "\n", encoding="utf-8")
    ET.indent(out_tv, space="  ")
    ET.ElementTree(out_tv).write("guide.xml", encoding="utf-8", xml_declaration=True)

    print(f"=== OZET: {len(used_ids)} dolu kanal islendi ({stats}) ===")
    if unmatched:
        print("=== ESLESMEYEN KANALLAR ===")
        for title, cid, score, closest in unmatched:
            print(f"- {title} (tvg-id='{cid}') -> En yakin aday: {closest} (Skor: {score})")


if __name__ == "__main__":
    main()
    
