#!/usr/bin/env python3
from pathlib import Path
import pandas as pd

BASE = Path(".")
GAMES = BASE / "games.csv"
USAGE = BASE / "pokemon.csv"
STATS = BASE / "pokemon_game_stats.csv"
MOVES = BASE / "moves.csv"
ALIASES = BASE / "aliases.csv"
OUT = BASE / "leaderboards.xlsx"

PIVOT_MOVES = {
    "u-turn","volt switch","flip turn","baton pass",
    "chilly reception","parting shot","teleport"
}

# ----------------------------
# Helpers
# ----------------------------
def mmss(x):
    if pd.isna(x) or x == "":
        return ""
    x = int(float(x))
    return f"{x//60}:{x%60:02d}"

def normalize_species(n):
    if not isinstance(n, str):
        return n
    n = n.lower().strip()
    merges = {
        "zarude-dada": "zarude",
        "sinistcha-masterpiece": "sinistcha",
        "keldeo-resolute": "keldeo",
        "basculegion-m": "basculegion",
        "basculegion-f": "basculegion",
    }
    if n in merges:
        return merges[n]
    if n.startswith("greninja"):
        return "greninja"
    if n.startswith("urshifu-rapid"):
        return "urshifu-rapid-strike"
    if n.startswith("urshifu-single"):
        return "urshifu-single-strike"
    return n

def load(p: Path, req=True):
    if not p.exists():
        if req:
            raise FileNotFoundError(p)
        return pd.DataFrame()
    return pd.read_csv(p)

def top_with_ties(df, col, n, asc=False):
    d = df.sort_values(col, ascending=asc)
    if len(d) <= n:
        return d
    cutoff = d.iloc[n-1][col]
    return d[d[col] <= cutoff] if asc else d[d[col] >= cutoff]

# ----------------------------
# Load
# ----------------------------
games = load(GAMES)
usage = load(USAGE)
stats = load(STATS)
moves = load(MOVES, req=False)

# Aliases
aliases = {}
if ALIASES.exists():
    a = load(ALIASES, req=False)
    if {"username", "real_name"}.issubset(a.columns):
        aliases = dict(zip(a.username, a.real_name))

def alias_df(df: pd.DataFrame) -> pd.DataFrame:
    if "player" in df.columns:
        df["player_real"] = df["player"].map(aliases).fillna(df["player"])
    if "opponent" in df.columns:
        df["opponent_real"] = df["opponent"].map(aliases).fillna(df["opponent"])
    return df

games = alias_df(games)
usage = alias_df(usage)
stats = alias_df(stats)
if not moves.empty:
    moves = alias_df(moves)

# Ensure winner is numeric in games
games["winner"] = pd.to_numeric(games.get("winner", 0), errors="coerce").fillna(0).astype(int)

# ----------------------------
# PLAYER STATS
# ----------------------------
player_stats = (
    games.groupby("player_real", as_index=False)
    .agg(
        games=("game_id", "nunique"),
        wins=("winner", "sum"),
        avg_turns=("turns", "mean"),
        avg_time_sec=("duration_sec", "mean"),
    )
)
player_stats["winrate"] = player_stats["wins"] / player_stats["games"]
player_stats["avg_game_time"] = player_stats["avg_time_sec"].apply(mmss)

# ----------------------------
# WIN / LOSS MARGINS
# ----------------------------
games["deaths"] = pd.to_numeric(games.get("deaths", 0), errors="coerce").fillna(0).astype(int)
games["own_alive"] = 6 - games["deaths"]

opp = games[["game_id", "side", "deaths"]].copy()
opp["side"] = opp["side"].map({"p1": "p2", "p2": "p1"})
opp = opp.rename(columns={"deaths": "enemy_deaths"})

games2 = games.merge(opp, on=["game_id", "side"], how="left")
games2["enemy_deaths"] = pd.to_numeric(games2["enemy_deaths"], errors="coerce").fillna(0).astype(int)
games2["enemy_alive"] = 6 - games2["enemy_deaths"]

win_margins = (
    games2[games2["winner"] == 1]
    .groupby("player_real", as_index=False)
    .agg(avg_mons_alive_in_wins=("own_alive", "mean"))
)

loss_margins = (
    games2[games2["winner"] == 0]
    .groupby("player_real", as_index=False)
    .agg(avg_enemy_mons_alive_in_losses=("enemy_alive", "mean"))
)

# ----------------------------
# PLAYER HEAL PER GAME
# ----------------------------
stats["hp_restored_pct"] = pd.to_numeric(stats.get("hp_restored_pct", 0), errors="coerce").fillna(0)

player_heal = (
    stats.groupby("player_real", as_index=False)
    .agg(total_heal_pct=("hp_restored_pct", "sum"))
    .merge(player_stats[["player_real", "games"]], on="player_real", how="left")
)
player_heal["heal_per_game_pct"] = player_heal["total_heal_pct"] / player_heal["games"]

# ----------------------------
# PIVOT STATS
# ----------------------------
pivot_stats = pd.DataFrame()
if not moves.empty and "move" in moves.columns:
    moves["move_norm_lower"] = moves["move"].astype(str).str.lower().str.strip()
    moves["is_pivot"] = moves["move_norm_lower"].isin(PIVOT_MOVES)
    pivot_stats = (
        moves.groupby("player_real", as_index=False)
        .agg(pivot_moves=("is_pivot", "sum"), total_moves=("move_norm_lower", "count"))
    )
    pivot_stats["pivot_pct"] = pivot_stats["pivot_moves"] / pivot_stats["total_moves"]

# ----------------------------
# MOST CLICKED MOVES (per player)
# ----------------------------
top_moves_by_player = pd.DataFrame()
all_moves_by_player = pd.DataFrame()

if not moves.empty and {"player_real", "move"}.issubset(moves.columns):
    moves["move_norm"] = moves["move"].astype(str).str.strip()

    all_moves_by_player = (
        moves.groupby(["player_real", "move_norm"], as_index=False)
        .size()
        .rename(columns={"size": "times_clicked"})
        .sort_values(["player_real", "times_clicked", "move_norm"], ascending=[True, False, True])
    )

    top_n = 10
    top_moves_by_player = (
        all_moves_by_player.assign(
            rank=all_moves_by_player.groupby("player_real")["times_clicked"]
            .rank(method="min", ascending=False)
        )
        .query("rank <= @top_n")
        .drop(columns=["rank"])
        .sort_values(["player_real", "times_clicked", "move_norm"], ascending=[True, False, True])
    )

# ----------------------------
# LONGEST / SHORTEST GAMES (Top 5 with ties)
# ----------------------------
game_level = games.drop_duplicates("game_id")
longest_turns = top_with_ties(game_level, "turns", 5, asc=False)
shortest_turns = top_with_ties(game_level, "turns", 5, asc=True)
longest_time = top_with_ties(game_level, "duration_sec", 5, asc=False)
shortest_time = top_with_ties(game_level, "duration_sec", 5, asc=True)

# ----------------------------
# MATCHUPS + H2H
# ----------------------------
games["matchup"] = games.apply(
    lambda r: " vs ".join(sorted([r["player_real"], r["opponent_real"]])),
    axis=1
)

most_common_matchups = (
    games.groupby("matchup", as_index=False)
    .agg(games=("game_id", "nunique"))
    .sort_values("games", ascending=False)
)

h2h = (
    games.groupby(["player_real", "opponent_real"], as_index=False)
    .agg(games=("game_id", "nunique"), wins=("winner", "sum"))
)
h2h["winrate"] = h2h["wins"] / h2h["games"]

# ----------------------------
# POKÉMON WINRATES (robust; join from games)
# ----------------------------
usage["pokemon_norm"] = usage["pokemon"].apply(normalize_species)

usage = usage.merge(
    games[["game_id", "player", "winner"]],
    on=["game_id", "player"],
    how="left",
    suffixes=("", "_from_games"),
)

# Pick the correct winner column after merge (handles collisions)
if "winner" in usage.columns:
    winner_col = "winner"
elif "winner_from_games" in usage.columns:
    winner_col = "winner_from_games"
else:
    raise KeyError(f"No winner column found after merge. Columns: {list(usage.columns)}")

usage["winner"] = pd.to_numeric(usage[winner_col], errors="coerce").fillna(0).astype(int)

pokemon_winrates = (
    usage.groupby("pokemon_norm", as_index=False)
    .agg(games=("game_id", "nunique"), wins=("winner", "sum"))
)
pokemon_winrates["winrate"] = pokemon_winrates["wins"] / pokemon_winrates["games"]

def min_games(df, n):
    return df[df["games"] >= n].sort_values("winrate", ascending=False)

# ----------------------------
# POKÉMON PERFORMANCE
# ----------------------------
stats["pokemon_norm"] = stats["pokemon"].apply(normalize_species)
for c in ["kills", "damage_dealt_pct", "damage_taken_pct", "hp_restored_pct"]:
    stats[c] = pd.to_numeric(stats.get(c, 0), errors="coerce").fillna(0)

pokemon_perf = (
    stats.groupby("pokemon_norm", as_index=False)
    .agg(
        games=("game_id", "nunique"),
        kills=("kills", "sum"),
        damage_dealt_pct=("damage_dealt_pct", "sum"),
        damage_taken_pct=("damage_taken_pct", "sum"),
        hp_restored_pct=("hp_restored_pct", "sum"),
    )
)
pokemon_perf["kills_per_game"] = pokemon_perf["kills"] / pokemon_perf["games"]
pokemon_perf["dmg_dealt_pg"] = pokemon_perf["damage_dealt_pct"] / pokemon_perf["games"]
pokemon_perf["dmg_taken_pg"] = pokemon_perf["damage_taken_pct"] / pokemon_perf["games"]
pokemon_perf["heal_pg"] = pokemon_perf["hp_restored_pct"] / pokemon_perf["games"]

# ----------------------------
# Write Excel
# ----------------------------
with pd.ExcelWriter(OUT, engine="xlsxwriter") as xw:
    player_stats.to_excel(xw, "player_stats", index=False)
    win_margins.to_excel(xw, "win_margins", index=False)
    loss_margins.to_excel(xw, "loss_margins", index=False)
    player_heal.sort_values("heal_per_game_pct", ascending=False).to_excel(xw, "player_heal_per_game", index=False)

    if not pivot_stats.empty:
        pivot_stats.to_excel(xw, "pivot_stats", index=False)

    if not all_moves_by_player.empty:
        all_moves_by_player.to_excel(xw, "moves_by_player_all", index=False)

    if not top_moves_by_player.empty:
        top_moves_by_player.to_excel(xw, "top_moves_by_player", index=False)

    longest_turns.to_excel(xw, "longest_games_turns", index=False)
    shortest_turns.to_excel(xw, "shortest_games_turns", index=False)
    longest_time.to_excel(xw, "longest_games_time", index=False)
    shortest_time.to_excel(xw, "shortest_games_time", index=False)

    most_common_matchups.to_excel(xw, "most_common_matchups", index=False)
    h2h.to_excel(xw, "h2h", index=False)

    pokemon_winrates.to_excel(xw, "pokemon_winrates", index=False)
    min_games(pokemon_winrates, 10).to_excel(xw, "pokemon_winrates_min10", index=False)
    min_games(pokemon_winrates, 30).to_excel(xw, "pokemon_winrates_min30", index=False)
    min_games(pokemon_winrates, 50).to_excel(xw, "pokemon_winrates_min50", index=False)

    pokemon_perf.to_excel(xw, "pokemon_performance", index=False)
    pokemon_perf.sort_values("kills", ascending=False).to_excel(xw, "pokemon_most_kills", index=False)
    pokemon_perf.sort_values("kills_per_game", ascending=False).to_excel(xw, "pokemon_kills_per_game", index=False)
    pokemon_perf.sort_values("damage_dealt_pct", ascending=False).to_excel(xw, "pokemon_damage_dealt_total", index=False)
    pokemon_perf.sort_values("dmg_dealt_pg", ascending=False).to_excel(xw, "pokemon_damage_dealt_per_game", index=False)
    pokemon_perf.sort_values("damage_taken_pct", ascending=False).to_excel(xw, "pokemon_damage_taken_total", index=False)
    pokemon_perf.sort_values("dmg_taken_pg", ascending=False).to_excel(xw, "pokemon_damage_taken_per_game", index=False)
    pokemon_perf.sort_values("hp_restored_pct", ascending=False).to_excel(xw, "pokemon_heal_total", index=False)
    pokemon_perf.sort_values("heal_pg", ascending=False).to_excel(xw, "pokemon_heal_per_game", index=False)

print(f"\n✅ ALL stats written to {OUT.resolve()}")
