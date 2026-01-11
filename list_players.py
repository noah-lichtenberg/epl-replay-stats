import pandas as pd

GAMES_CSV = "games.csv"

df = pd.read_csv(GAMES_CSV)

# Collect usernames from both columns (player + opponent), just in case
names = pd.Series(pd.concat([df["player"], df["opponent"]], ignore_index=True)).dropna()

# Normalize a bit (trim)
names = names.astype(str).str.strip()
names = names[names != ""]

unique_names = sorted(names.unique(), key=str.lower)

print(f"Found {len(unique_names)} unique usernames:\n")
for n in unique_names:
    print(n)
