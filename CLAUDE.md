# benma

Smooths every Britain Elects tracker and publishes the results for Datawrapper and the website.

## Where things are
- `trackers/<id>/config.json`: one per tracker (parties/series, data source, subgroups, Datawrapper chart ids, `page` block for the website). Most read a parser CSV: `"dataSource": {"type": "long_csv", "path": "data/<file>.csv"}`.
- `data/*.csv`: tracker CSVs pushed here by the parser's Publish tracker data workflow. Don't edit by hand.
- `config/smoothing.json`: **all smoothing settings**, defaults then per tracker and per subgroup: bandwidthDays, minPollsInWindow, localLinear, maxGapDays (no line across longer gaps), breaks (smooth separately either side, e.g. elections), pollsterAlpha (damping), houseWindowDays / houseShrink (rolling house effects), marginOfError, linkToOverall (subsamples tied to the GB-wide line, `link_to_overall` in smooth.py).
- `pipeline/smooth.py`: the smoother; `pipeline/run_all.py` runs every enabled tracker; `pipeline/export_page.py --all` writes the website JSON; `pipeline/articles.py` fetches Substack (via the Apps Script relay in `substack_relay.gs`).
- `trackers/<id>/data/compare-*.csv`: days-in-office comparisons (Burnham v past PMs, Badenoch v past Leaders of the Opposition).
- `.github/workflows/nightly.yml`: the nightly run (smooth, export, articles, commit).

## Rules that bite
- Try smoothing changes on a copy first and compare the latest values and the shape of the line; Bobby likes to see the difference before anything goes live.
- New tracker: copy the nearest config, point `dataSource` at the parser file, add its entry to `config/smoothing.json`, add a `page` block if it goes on the website.
- The website reads `trackers/<id>/data/page.json` live; renaming a tracker folder breaks its page and any comparison that names it.

## The Britain Elects system (same section in all four repos)

Britain Elects is Ben Walker's ("Bobby") UK poll aggregator. Four GitHub repos under glasgow46239:

| Repo | Job | Feeds |
|---|---|---|
| **parser** (private) | Pollster tables (xlsx, ods, pdf) and the hand-built legacy archive -> one long-format master archive (`master/archive/*.csv`) -> tracker CSVs | benma `data/*.csv` (Publish tracker data workflow) |
| **benma** | Smooths each tracker (`pipeline/smooth.py`, settings in `config/smoothing.json`), writes Datawrapper CSVs and the website's JSON (`trackers/<id>/data/page*.json`), fetches the Substack feed (`site/articles.json`). Nightly GitHub Action. | the website (read live from raw.githubusercontent.com), Datawrapper |
| **britainelectsdotcom** | The website (GitHub Pages): homepage, poll tracker, leaders, economy, EU, independence. One shared template, `assets/tracker.js`, configured per page by a JSON block. | readers |
| **style** | The style guide: `tokens.json` -> `be.css` / `be.js` (built by `build.py`), logos, map styles. Served at glasgow46239.github.io/style/ | every page and map project |

Data flows parser -> benma -> website; colours and type flow style -> everything.

### House rules (all repos)
- Work on a branch and open a pull request; never push to main. Bobby merges.
- Party names: General / Analysis / Shorthand (Conservative / the Conservatives / Con, Labour / Labour / Lab, Lib Dem / the Lib Dems / LDem, Green / the Greens / Grn, Reform / Reform / Ref, SNP / the SNP / SNP, Plaid Cymru / Plaid Cymru / PC, Others / the smaller parties / Oth).
- Colours only from the style guide (`BE.fill`, `BE.text`, `BE.on`, `--be-*`). Positive / negative = blue #2A6FB0 / orange #E07A1F (text #B35A0E); never green/red.
- Charts: 2.5px lines with a white halo, dark x baseline with ticks, light gridlines and no y axis line, end/hover markers white with a party-colour ring, labels in HTML not SVG text where possible. Figures in Roboto Mono, text IBM Plex Sans, headings 700 at -0.02em. 5px corners, no pills.
- Tiles follow Britain Predicts: filled party colour, right-aligned heavy figures, label under a rule; text white or ink, whichever reads better (`BE.on`).
- Don't knows: voting intention uses headline figures (don't knows out); leader views, best party, PPM, EU and independence keep don't knows in. Never mix the two in one tracker.
- Like with like: a tracker only takes polls that offered the same choice (Preferred PM and best party are split by matchup).
- Open work lives in GitHub issues, so any conversation can pick it up. Link the issue in the PR.
