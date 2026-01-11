import re
import csv
from pathlib import Path

IN_CSV = "replays.csv"   # change if your filename differs
OUT_TXT = "links.txt"

URL_RE = re.compile(r"https?://replay\.pokemonshowdown\.com/[a-z0-9-]+(?:\.json)?", re.I)

def iter_cells(rows):
    for row in rows:
        for cell in row:
            if cell is None:
                continue
            yield str(cell)

def main():
    p = Path(IN_CSV)
    if not p.exists():
        raise SystemExit(f"Could not find {IN_CSV} in this folder.")

    seen = set()
    links = []

    with p.open(newline="", encoding="utf-8", errors="ignore") as f:
        reader = csv.reader(f)
        for row in reader:
            for cell in iter_cells([row]):
                # Ignore common non-links early
                low = cell.strip().lower()
                if low in {"forfeit", "no replay", "n/a", "na", "none", ""}:
                    continue

                for m in URL_RE.findall(cell):
                    u = m.strip().rstrip(").,>]}\"'")
                    u = re.sub(r"\.json$", "", u, flags=re.I)  # normalize
                    if u not in seen:
                        seen.add(u)
                        links.append(u)

    Path(OUT_TXT).write_text("\n".join(links) + ("\n" if links else ""), encoding="utf-8")
    print(f"Extracted {len(links)} replay links -> {OUT_TXT}")

if __name__ == "__main__":
    main()
