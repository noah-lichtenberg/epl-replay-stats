#!/usr/bin/env python3
"""
ps_replay_to_csv.py

Reads Pokémon Showdown replay URLs or replay IDs, downloads the .json,
parses the battle log, and writes:

- games.csv                 (player x game summary)
- pokemon.csv               (pokemon x game appearance for winrates)
- pokemon_game_stats.csv    (pokemon x game performance; your requested schema)
- moves.csv                 (move usage events for pivot% + most clicked moves)

NO external dependencies (no requests).
"""

from __future__ import annotations

import csv
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError


# -----------------------------
# Config
# -----------------------------
PIVOT_MOVES = {
    "u-turn", "volt switch", "flip turn", "baton pass",
    "chilly reception", "parting shot", "teleport",
}

OUT_GAMES = Path("games.csv")
OUT_POKEMON = Path("pokemon.csv")
OUT_POKEMON_STATS = Path("pokemon_game_stats.csv")
OUT_MOVES = Path("moves.csv")


# -----------------------------
# Regex helpers
# -----------------------------
RE_TURN = re.compile(r"^\|turn\|(\d+)\s*$")
RE_PLAYER = re.compile(r"^\|player\|(p[12])\|([^|]*)\|")  # p1/p2 -> username
RE_POKE = re.compile(r"^\|poke\|(p[12])\|([^|,]*)(?:,([^|]*))?\|")  # team preview
RE_SWITCH = re.compile(r"^\|switch\|(p[12][a-z]): ([^|]+)\|([^|]+)\|([\d]+)\/([\d]+)")
RE_DRAG = re.compile(r"^\|drag\|(p[12][a-z]): ([^|]+)\|([^|]+)\|([\d]+)\/([\d]+)")
RE_MOVE = re.compile(r"^\|move\|(p[12][a-z]): ([^|]+)\|([^|]+)\|")
RE_DAMAGE = re.compile(r"^\|-damage\|(p[12][a-z]): ([^|]+)\|([^ ]+)\s*(.*)$")
RE_HEAL = re.compile(r"^\|-heal\|(p[12][a-z]): ([^|]+)\|([^ ]+)\s*(.*)$")
RE_FAINT = re.compile(r"^\|faint\|(p[12][a-z]): ([^|]+)\s*$")
RE_WIN = re.compile(r"^\|win\|(.+)$")
RE_TSTAMP = re.compile(r"^\|t:\|\s*(\d+)\s*$")  # unix timestamps
RE_GAMETYPE = re.compile(r"^\|gametype\|(.+)$")
RE_GEN = re.compile(r"^\|gen\|(\d+)$")
RE_TIER = re.compile(r"^\|tier\|(.+)$")

# Mega is not in team preview; it appears as |-mega|p1a: Nick|Base|Mega
RE_MEGA = re.compile(
    r"^\|-mega\|(p[12][a-z]): ([^|]+)\|([^|]+)\|([^|]+)\s*$"
)

# Some lines have [of] p1a: Nick; useful for attributing indirect damage
RE_OF = re.compile(r"\[of\]\s*(p[12][a-z]):\s*([^|\]]+)")
RE_FROM = re.compile(r"\[from\]\s*([^|\]]+)")
RE_ITEM = re.compile(r"item:\s*([^|\]]+)", re.IGNORECASE)


# -----------------------------
# Data structures
# -----------------------------
@dataclass
class ActiveState:
    slot: str               # e.g., p1a
    nick: str               # nickname
    species: str            # canonical species string seen in log
    hp_pct: float           # 0..100

@dataclass
class LastAttack:
    attacker_side: str      # "p1" or "p2"
    attacker_slot: str      # "p1a"
    attacker_species: str   # species as known then
    move: str               # move name
    turn: int               # turn index


# -----------------------------
# URL handling
# -----------------------------
def to_json_url(s: str) -> str:
    s = s.strip()
    if not s:
        return ""
    if "forfeit" in s.lower() or "no replay" in s.lower():
        return ""
    # allow plain replay id like "gen9draft-123..."
    if s.startswith("gen") and "pokemonshowdown.com" not in s:
        return f"https://replay.pokemonshowdown.com/{s}.json"
    if s.endswith(".json"):
        return s
    if s.startswith("https://replay.pokemonshowdown.com/"):
        return s + ".json"
    if s.startswith("http"):
        # some people paste play.pokemonshowdown.com battle links; those aren't replay json
        # we can't reliably fetch stats from those.
        if "replay.pokemonshowdown.com" in s:
            return s.rstrip("/") + ".json"
        return ""
    return ""


def fetch_json(url: str) -> Optional[dict]:
    try:
        req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8", errors="replace")
        return json.loads(raw)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return None


# -----------------------------
# Parsing utilities
# -----------------------------
def side_of_slot(slot: str) -> str:
    return slot[:2]  # "p1" or "p2"


def parse_hp_token(tok: str) -> Optional[float]:
    """
    HP token can be:
      - "84/100" (percentage style)
      - "0 fnt"
      - "100/100"
    We return pct as float 0..100, or None if unknown.
    """
    tok = tok.strip()
    if tok.endswith("fnt"):
        return 0.0
    if "/" in tok:
        try:
            num, den = tok.split("/", 1)
            return 100.0 * float(num) / float(den)
        except ValueError:
            return None
    return None


def normalize_move(m: str) -> str:
    return m.strip().lower()


def normalize_species_name(p: str) -> str:
    """
    Normalize Pokémon species names so that:
    - gender is ignored
    - shiny is ignored
    - tera state is ignored
    - nicknames are already handled elsewhere
    - meaningful forms (Mega, regional, Urshifu, Ogerpon, etc.) are preserved
    """
    if not isinstance(p, str):
        return p

    p = p.strip()

    # Split off comma metadata: ", F", ", M", ", shiny", etc.
    # Showdown format: "Primarina, F, shiny"
    if "," in p:
        p = p.split(",", 1)[0].strip()

    return p


# -----------------------------
# Core replay parser
# -----------------------------
def parse_replay(replay: dict) -> Tuple[List[dict], List[dict], List[dict], List[dict]]:
    """
    Returns:
      games_rows: list of per-player summary rows
      pokemon_rows: list of pokemon usage rows
      pokemon_stats_rows: list of pokemon x game stats rows (your schema)
      moves_rows: list of move events rows
    """

    game_id = replay.get("id", "")
    tier = replay.get("format", replay.get("tier", ""))
    gen = replay.get("gen", None)
    uploadtime = replay.get("uploadtime", None)
    log = replay.get("log", "")

    # Defaults
    game_type = "singles"
    generation = int(gen) if isinstance(gen, int) else 0
    start_ts = None
    end_ts = None
    turns = 0

    # Player mapping
    players: Dict[str, str] = {}  # p1/p2 -> username

    # Team preview rosters by side (species only)
    roster: Dict[str, List[str]] = {"p1": [], "p2": []}

    # Active mons by side
    active: Dict[str, Optional[ActiveState]] = {"p1": None, "p2": None}

    # Nick -> species mapping (changes with Mega)
    nick_to_species: Dict[Tuple[str, str], str] = {}  # (side, nick) -> species

    # Per-pokemon game stats accumulators: key (side, species)
    # Note: species strings can change mid-game due to Mega; we update keys when mega happens.
    pk: Dict[Tuple[str, str], dict] = {}

    # For deaths/kills attribution, keep last known damage source
    last_attack: Optional[LastAttack] = None

    # Track winner
    winner_name: Optional[str] = None

    # Track move events
    moves_rows: List[dict] = []

    # Parse line by line
    lines = log.split("\n")
    current_turn = 0

    # We'll treat first seen |t:| as start, last seen as end
    for line in lines:
        line = line.rstrip("\r")

        m = RE_TSTAMP.match(line)
        if m:
            ts = int(m.group(1))
            if start_ts is None:
                start_ts = ts
            end_ts = ts
            continue

        m = RE_GAMETYPE.match(line)
        if m:
            game_type = m.group(1).strip()
            continue

        m = RE_GEN.match(line)
        if m:
            try:
                generation = int(m.group(1))
            except ValueError:
                generation = 0
            continue

        m = RE_TIER.match(line)
        if m:
            tier = m.group(1).strip()
            continue

        m = RE_PLAYER.match(line)
        if m:
            side, name = m.group(1), m.group(2).strip()
            players[side] = name
            continue

        m = RE_POKE.match(line)
        if m:
            side = m.group(1)
            species = normalize_species_name(m.group(2))
            if species:
                roster.setdefault(side, []).append(species)
            continue

        m = RE_TURN.match(line)
        if m:
            current_turn = int(m.group(1))
            turns = max(turns, current_turn)
            continue

        # Switch / drag updates the active Pokémon
        m = RE_SWITCH.match(line) or RE_DRAG.match(line)
        if m:
            slot = m.group(1)          # p1a
            nick = m.group(2).strip()
            species = normalize_species_name(m.group(3))
            hp_tok = f"{m.group(4)}/{m.group(5)}"
            hp = parse_hp_token(hp_tok)
            if hp is None:
                hp = 100.0

            side = side_of_slot(slot)
            active[side] = ActiveState(slot=slot, nick=nick, species=species, hp_pct=hp)
            nick_to_species[(side, nick)] = species

            # Ensure per-pokemon bucket exists
            key = (side, species)
            if key not in pk:
                pk[key] = {
                    "kills": 0.0,
                    "deaths": 0.0,
                    "damage_dealt_pct": 0.0,
                    "damage_taken_pct": 0.0,
                    "hp_restored_pct": 0.0,
                    "moves_used": [],  # list of moves (strings)
                }
            continue

        # Mega evolution: update active species, nick mapping, roster (replace base with mega)
        m = RE_MEGA.match(line)
        if m:
            slot = m.group(1)      # p1a
            nick = m.group(2).strip()
            base = normalize_species_name(m.group(3))
            mega = normalize_species_name(m.group(4))
            side = side_of_slot(slot)

            # Update nick mapping
            nick_to_species[(side, nick)] = mega

            # If active is that nick, update active species
            if active.get(side) and active[side].nick == nick:
                active[side].species = mega

            # Move any accumulated stats key from base->mega if needed
            old_key = (side, base)
            new_key = (side, mega)

            if old_key in pk and new_key not in pk:
                pk[new_key] = pk.pop(old_key)
            elif new_key not in pk:
                pk[new_key] = {
                    "kills": 0.0,
                    "deaths": 0.0,
                    "damage_dealt_pct": 0.0,
                    "damage_taken_pct": 0.0,
                    "hp_restored_pct": 0.0,
                    "moves_used": [],
                }

            # Update roster: replace base with mega if base exists; else append mega
            if side in roster:
                replaced = False
                for i, s in enumerate(roster[side]):
                    if s.lower() == base.lower():
                        roster[side][i] = mega
                        replaced = True
                        break
                if not replaced:
                    roster[side].append(mega)
            continue

        # Move usage
        m = RE_MOVE.match(line)
        if m:
            slot = m.group(1)
            nick = m.group(2).strip()
            move = m.group(3).strip()
            side = side_of_slot(slot)

            # Identify attacker species (use active if matches nick, else nick map)
            species = None
            if active.get(side) and active[side] and active[side].nick == nick:
                species = active[side].species
            else:
                species = nick_to_species.get((side, nick), "")

            if species:
                key = (side, species)
                if key not in pk:
                    pk[key] = {
                        "kills": 0.0,
                        "deaths": 0.0,
                        "damage_dealt_pct": 0.0,
                        "damage_taken_pct": 0.0,
                        "hp_restored_pct": 0.0,
                        "moves_used": [],
                    }
                pk[key]["moves_used"].append(move)

            moves_rows.append({
                "game_id": game_id,
                "player": players.get(side, side),
                "side": side,
                "turn": current_turn,
                "pokemon": species if species else "",
                "move": move,
            })

            last_attack = LastAttack(
                attacker_side=side,
                attacker_slot=slot,
                attacker_species=species if species else "",
                move=move,
                turn=current_turn,
            )
            continue

        # Damage event
        m = RE_DAMAGE.match(line)
        if m:
            slot = m.group(1)
            nick = m.group(2).strip()
            hp_tok = m.group(3)
            tail = m.group(4) or ""
            side = side_of_slot(slot)

            new_hp = parse_hp_token(hp_tok)
            if new_hp is None:
                new_hp = 0.0 if "fnt" in hp_tok else None

            # We need previous HP to compute delta
            prev_hp = active[side].hp_pct if active.get(side) else None
            if prev_hp is None or new_hp is None:
                # can't compute
                continue

            delta = max(0.0, prev_hp - new_hp)
            # update hp
            if active.get(side):
                active[side].hp_pct = new_hp

            # Attribute damage TAKEN to victim pokemon (current active species)
            victim_species = active[side].species if active.get(side) else ""
            if victim_species:
                pk[(side, victim_species)]["damage_taken_pct"] += delta

            # Attribute damage DEALT
            # Prefer [of] attribution (e.g., Rocky Helmet [of] p1a: Moltres)
            ofm = RE_OF.search(tail)
            fromm = RE_FROM.search(tail)
            fromtxt = fromm.group(1).strip() if fromm else ""

            # Ignore self-inflicted recoil like Life Orb
            if "life orb" in fromtxt.lower():
                continue
            if "recoil" in fromtxt.lower():
                continue

            if ofm:
                src_slot = ofm.group(1)
                src_nick = ofm.group(2).strip()
                src_side = side_of_slot(src_slot)

                src_species = ""
                if active.get(src_side) and active[src_side] and active[src_side].nick == src_nick:
                    src_species = active[src_side].species
                else:
                    src_species = nick_to_species.get((src_side, src_nick), "")

                if src_species:
                    pk[(src_side, src_species)]["damage_dealt_pct"] += delta
            else:
                # If it looks like direct move damage, attribute to last_attack if opposite side
                if last_attack and last_attack.attacker_side != side:
                    src_side = last_attack.attacker_side
                    src_species = last_attack.attacker_species
                    if src_species:
                        pk[(src_side, src_species)]["damage_dealt_pct"] += delta
                else:
                    # Otherwise, unknown indirect source; do not attribute to "damage dealt"
                    pass

            continue

        # Heal event
        m = RE_HEAL.match(line)
        if m:
            slot = m.group(1)
            nick = m.group(2).strip()
            hp_tok = m.group(3)
            tail = m.group(4) or ""
            side = side_of_slot(slot)

            new_hp = parse_hp_token(hp_tok)
            if new_hp is None:
                continue

            prev_hp = active[side].hp_pct if active.get(side) else None
            if prev_hp is None:
                continue

            healed = max(0.0, new_hp - prev_hp)
            if active.get(side):
                active[side].hp_pct = new_hp

            # Attribute healing to the Pokémon being healed
            mon_species = active[side].species if active.get(side) else ""
            if mon_species:
                pk[(side, mon_species)]["hp_restored_pct"] += healed

            continue

        # Faint event
        m = RE_FAINT.match(line)
        if m:
            slot = m.group(1)
            nick = m.group(2).strip()
            side = side_of_slot(slot)

            victim_species = active[side].species if active.get(side) else nick_to_species.get((side, nick), "")
            if victim_species:
                pk[(side, victim_species)]["deaths"] += 1.0

            # Attribute kill to last attacker if plausible
            if last_attack and last_attack.attacker_side != side and last_attack.attacker_species:
                pk[(last_attack.attacker_side, last_attack.attacker_species)]["kills"] += 1.0

            continue

        # Winner
        m = RE_WIN.match(line)
        if m:
            winner_name = m.group(1).strip()
            continue

    # Duration
    if start_ts is None:
        start_ts = uploadtime
    if end_ts is None:
        end_ts = uploadtime
    duration_sec = (end_ts - start_ts) if (start_ts is not None and end_ts is not None) else None

    # Zoroark flag: if zoroark appears in preview species; otherwise mark false
    def has_zoroark(species_list: List[str]) -> Tuple[int, str]:
        for s in species_list:
            sl = s.lower()
            if sl == "zoroark" or sl == "zoroark-hisui" or sl == "hisui-zoroark" or "zoroark" in sl:
                # prefer canonical labels used on PS
                if "hisui" in sl:
                    return 1, "zoroark-hisui"
                return 1, "zoroark"
        return 0, "none"

    z1, zform1 = has_zoroark(roster.get("p1", []))
    z2, zform2 = has_zoroark(roster.get("p2", []))

    # Build pokemon usage rows (for winrates)
    # We include roster species (with Mega substitutions)
    pokemon_rows: List[dict] = []
    for side in ("p1", "p2"):
        pname = players.get(side, side)
        won = 1 if (winner_name is not None and pname == winner_name) else 0
        for s in roster.get(side, []):
            pokemon_rows.append({
                "game_id": game_id,
                "player": pname,
                "side": side,
                "pokemon": s,
                "winner": won,
            })

    # Build pokemon_game_stats rows (your exact schema)
    pokemon_stats_rows: List[dict] = []
    for (side, species), acc in pk.items():
        pname = players.get(side, side)
        pokemon_stats_rows.append({
            "game_id": game_id,
            "player": pname,
            "side": side,
            "pokemon": species,
            "kills": int(acc["kills"]),
            "deaths": int(acc["deaths"]),
            "damage_dealt_pct": round(float(acc["damage_dealt_pct"]), 3),
            "damage_taken_pct": round(float(acc["damage_taken_pct"]), 3),
            "hp_restored_pct": round(float(acc["hp_restored_pct"]), 3),
            "moves_used": " | ".join(acc["moves_used"]),
        })

    # Player-level summary rows from pokemon_game_stats and deaths/kills
    # deaths at player-level = total deaths across pk for that side
    games_rows: List[dict] = []
    for side in ("p1", "p2"):
        pname = players.get(side, side)
        opp_side = "p2" if side == "p1" else "p1"
        opp = players.get(opp_side, opp_side)
        won = 1 if (winner_name is not None and pname == winner_name) else 0

        # totals from pk on this side
        total_kills = 0
        total_deaths = 0
        dmg_dealt = 0.0
        dmg_taken = 0.0
        heal = 0.0
        move_ct = 0
        pivot_ct = 0
        switches = 0

        # count switches by how many times that side appeared as switch/drag
        for line in lines:
            if line.startswith("|switch|") or line.startswith("|drag|"):
                if line.startswith(f"|switch|{side}") or line.startswith(f"|drag|{side}"):
                    switches += 1

        for (s, species), acc in pk.items():
            if s != side:
                continue
            total_kills += int(acc["kills"])
            total_deaths += int(acc["deaths"])
            dmg_dealt += float(acc["damage_dealt_pct"])
            dmg_taken += float(acc["damage_taken_pct"])
            heal += float(acc["hp_restored_pct"])

        # pivot% from moves rows (if available)
        for mr in moves_rows:
            if mr["side"] != side:
                continue
            mv = normalize_move(mr["move"])
            move_ct += 1
            if mv in PIVOT_MOVES:
                pivot_ct += 1

        pivot_pct = (100.0 * pivot_ct / move_ct) if move_ct else 0.0

        games_rows.append({
            "game_id": game_id,
            "format": tier,
            "generation": generation,
            "game_type": game_type,
            "turns": turns,
            "start_ts": start_ts if start_ts is not None else "",
            "end_ts": end_ts if end_ts is not None else "",
            "duration_sec": duration_sec if duration_sec is not None else "",
            "player": pname,
            "side": side,
            "opponent": opp,
            "winner": won,
            "kills": total_kills,
            "deaths": total_deaths,
            "damage_dealt_pct": round(dmg_dealt, 3),
            "damage_taken_pct": round(dmg_taken, 3),
            "hp_restored_pct": round(heal, 3),
            "pivot_moves_pct": round(pivot_pct, 3),
            "pivot_moves_num": pivot_ct,
            "pivot_moves_den": move_ct,
            "switches": switches,
            "zoroark_on_p1": z1,
            "zoroark_on_p2": z2,
            "zoroark_on_either": 1 if (z1 or z2) else 0,
            "zoroark_form_p1": zform1,
            "zoroark_form_p2": zform2,
        })

    return games_rows, pokemon_rows, pokemon_stats_rows, moves_rows


# -----------------------------
# Input handling
# -----------------------------
def extract_urls_from_text(text: str) -> List[str]:
    # extract replay links from pasted discord dumps
    urls = re.findall(r"https?://replay\.pokemonshowdown\.com/[A-Za-z0-9\-]+(?:-[A-Za-z0-9]+)?(?:\.json)?", text)
    return list(dict.fromkeys(urls))  # unique, preserve order


def read_urls_from_csv(csv_path: Path) -> List[str]:
    # scan every cell for a replay link
    urls: List[str] = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            for cell in row:
                cell = (cell or "").strip()
                if "replay.pokemonshowdown.com" in cell or cell.startswith("gen"):
                    urls.append(cell)
    # dedupe
    out: List[str] = []
    seen = set()
    for u in urls:
        ju = to_json_url(u)
        if not ju:
            continue
        if ju not in seen:
            out.append(ju)
            seen.add(ju)
    return out


# -----------------------------
# CSV writing
# -----------------------------
def write_csv(path: Path, rows: List[dict], fieldnames: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            w.writeheader()
        for r in rows:
            # only keep known fields
            w.writerow({k: r.get(k, "") for k in fieldnames})


def main(argv: List[str]) -> int:
    if len(argv) < 2:
        print(
            "Usage:\n"
            "  python ps_replay_to_csv.py replays.csv\n"
            "  python ps_replay_to_csv.py https://replay.pokemonshowdown.com/....\n"
            "  python ps_replay_to_csv.py paste.txt\n"
        )
        return 2

    arg = argv[1]
    urls: List[str] = []

    p = Path(arg)
    if p.exists() and p.is_file():
        if p.suffix.lower() == ".csv":
            urls = read_urls_from_csv(p)
        else:
            text = p.read_text(encoding="utf-8", errors="replace")
            urls = [to_json_url(u) for u in extract_urls_from_text(text)]
            urls = [u for u in urls if u]
    else:
        # treat as direct URL/id or pasted text blob
        if "replay.pokemonshowdown.com" in arg or arg.strip().startswith("gen"):
            ju = to_json_url(arg)
            if ju:
                urls = [ju]
        else:
            urls = [to_json_url(u) for u in extract_urls_from_text(arg)]
            urls = [u for u in urls if u]

    # filter duplicates
    seen = set()
    deduped = []
    for u in urls:
        if u not in seen:
            deduped.append(u)
            seen.add(u)
    urls = deduped

    if not urls:
        print("No valid replay URLs found.")
        return 1

    # Start fresh output files each run
    for out in (OUT_GAMES, OUT_POKEMON, OUT_POKEMON_STATS, OUT_MOVES):
        if out.exists():
            out.unlink()

    games_fields = [
        "game_id","format","generation","game_type","turns",
        "start_ts","end_ts","duration_sec",
        "player","side","opponent","winner",
        "kills","deaths",
        "damage_dealt_pct","damage_taken_pct","hp_restored_pct",
        "pivot_moves_pct","pivot_moves_num","pivot_moves_den",
        "switches",
        "zoroark_on_p1","zoroark_on_p2","zoroark_on_either",
        "zoroark_form_p1","zoroark_form_p2",
    ]
    pokemon_fields = ["game_id","player","side","pokemon","winner"]
    pokemon_stats_fields = [
        "game_id","player","side","pokemon",
        "kills","deaths",
        "damage_dealt_pct","damage_taken_pct","hp_restored_pct",
        "moves_used",
    ]
    moves_fields = ["game_id","player","side","turn","pokemon","move"]

    ok = 0
    fail = 0

    for u in urls:
        replay = fetch_json(u)
        if replay is None:
            print(f"FAILED {u}")
            fail += 1
            continue

        g_rows, p_rows, ps_rows, m_rows = parse_replay(replay)

        write_csv(OUT_GAMES, g_rows, games_fields)
        write_csv(OUT_POKEMON, p_rows, pokemon_fields)
        write_csv(OUT_POKEMON_STATS, ps_rows, pokemon_stats_fields)
        write_csv(OUT_MOVES, m_rows, moves_fields)

        ok += 1
        if ok % 25 == 0:
            print(f"Processed {ok} replays...")

    print("\nDone.")
    print(f"  OK:   {ok}")
    print(f"  FAIL: {fail}")
    print(f"\nWrote:")
    print(f"  {OUT_GAMES.resolve()}")
    print(f"  {OUT_POKEMON.resolve()}")
    print(f"  {OUT_POKEMON_STATS.resolve()}")
    print(f"  {OUT_MOVES.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
