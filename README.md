# League odds board

Sportsbook-style championship futures and matchup lines for our ESPN fantasy league, rebuilt from FantasyPros about every 10 minutes by GitHub Actions and published with GitHub Pages.

- `scripts/update_odds.py` pulls FantasyPros title odds and optimal-lineup matchups and writes `site/odds.json`.
- `site/index.html` is the page; it reloads `odds.json` every 2 minutes.
- `.github/workflows/update-odds.yml` runs the script on a schedule and deploys `site/`.

Setup: add the league key as the repository secret `FP_LEAGUE_KEY`, and set Settings > Pages > Source to "GitHub Actions".
Futures use an estimated 25% cut; matchups use -110/-110. Just for fun.
