# ad-library-scout

A [Claude Code](https://claude.com/claude-code) skill that searches the [Meta Ad Library](https://www.facebook.com/ads/library/) for the 5 best products for a keyword, **physical or digital**. It keeps only small and medium stores or creators with a real offer and an ad that has been running for more than 14 days, then writes a brief for building a site and a Stripe checkout.

> The menus are in English. The progress bar, script messages and reports are in Italian.

## How it works

1. **Collection:** the search results are filtered first: ads clearly unrelated to the keyword or its close equivalents ("life planner" → "digital planner", "daily planner") are dropped before being transcribed, opened or photographed one by one. The report only shows how many. Then the script saves up to 15 candidates, one per advertiser, with text and screenshots of the ad and landing page.
2. **Reading:** Claude reads every candidate and rates its relevance to the keyword, store size, product type and offer.
3. **Selection:** the script applies the thresholds and creates a report with the top 5.

No Facebook account is needed.

## Requirements

- Claude Code
- Python 3.9 or later
- Linux or macOS (on Windows, use WSL)

## Installation

```bash
git clone https://github.com/Dexmodzz/ad-library-scout.git
cd ad-library-scout
./install.sh
```

The installer:

1. creates `.venv` and installs Playwright and Chromium;
2. copies the skill to `~/.claude/skills/ad-library-scout/`;
3. creates `~/.config/ad-library-scout/config.json` if it does not exist yet;
4. installs the progress bar as a Claude Code plugin.

Do not move the cloned folder: it holds the `.venv` and the progress bar the skill uses. If you do move it, run `./install.sh` again.

If Chromium does not start on Linux because of missing libraries, run `.venv/bin/python -m playwright install-deps chromium` on Debian and Ubuntu. On other distributions, install the packages named in the error.

## Usage

Open Claude Code in any folder and type:

```text
/ad-library-scout
```

- **First run:** it only asks what you want to be called.
- **Later runs:** it greets you and opens a menu. Choose `SEARCH BY KEYWORD` if you already have a keyword, or `SEARCH BY PROJECT IDEA` to describe your project in one sentence with type, product and niche ("digital, a planner for university students") and get a keyword suggestion.
- **Before each search:** it shows a summary and a menu you control with the arrow keys and Enter: `PROCEED IN BACKGROUND` (hidden browser), `PROCEED WITH LIVE PREVIEW`, `CHANGE KEYWORD`, `CANCEL`. If you started from a project idea, `CHANGE PROJECT IDEA` replaces `CANCEL`, and Esc cancels.
- **Editing:** `CHANGE KEYWORD`, `CHANGE PROJECT IDEA` and `CHANGE BRIEF` open a small window (`zenity` or `kdialog`) already filled with your current text. `Cancella` keeps it as it is; `Invia` only accepts a text you have changed. Without either tool, you edit in the chat.
- **During the search:** a bar fixed above the prompt shows the step, percentage and time (`[1/8] Apro la libreria █░░░░░░   6%  00m20s`). It advances on its own, with no further questions until the final report.

If Claude Code was already open during installation, restart it to load the skill and the bar.

### Progress bar

The bar is the `ad-library-progress` mod (`mod/` folder), which `./install.sh` installs as a Claude Code plugin. It only appears during a search. To install it separately, run this in Claude Code:

```text
/plugin install ad-library-progress --marketplace Dexmodzz/ad-library-scout
```

To remove it: `claude plugin uninstall ad-library-progress@ad-library-scout`.

### Building a site with Base44

After every report, even with no suitable products, a menu with two tabs opens:

- **Idea:** your sentence and the keyword found from it, with `KEEP / RE-RUN`, `CHANGE PROJECT IDEA`, `CHANGE PROMPT / BRIEF` and `BACK TO START`.
- **Product:** the products found and `NONE`, or a "no suitable products" notice with the options to search again or edit your texts.

Then:

- **A product:** the skill asks whether to build a Base44 site for it. If you confirm, it follows `skill/SITE_BUILDER.md`: you add style, price, language or a competitor link in your own words, and Claude, using the advertiser's site as inspiration (never the Facebook ad link), edits an app in your Base44 account through its [MCP server](https://docs.base44.com/developers/backend/overview/mcp-server).
- **`NONE` with `KEEP / RE-RUN`:** the skill searches again with the same keyword and shows only products you have not seen.

To go straight to the site without a search, type `/ad-library-scout --site` and describe what you want to build.

- A Base44 **Builder plan** or higher is required.
- You connect the server once. The skill opens a terminal with this command already typed; you press Enter and sign in from the browser:

  ```bash
  claude mcp add --transport http base44 https://app.base44.com/mcp --scope user; claude mcp login base44
  ```

  Also grant sandbox access (`sandbox:write`) when you sign in. Then choose `MCP CONNECTED`: the skill checks the connection itself.
- The skill saves a checkpoint before and after its changes. It does not publish the app; you turn on Stripe and email in Base44.

## Quick test

`--dry-run` tests collection, classification, filters and export with made-up data and ratings, without opening a browser. It also works before installation:

```bash
python3 skill/scripts/scout_ad_library.py --dry-run --query "digital planner"
```

## Command line

```bash
~/.claude/skills/ad-library-scout/run.sh --query "digital planner"
```

| Option | Effect |
|---|---|
| `--query` | Keyword or niche |
| `--related` | With `--query`: close equivalents of the keyword, separated by commas (`"digital planner, daily planner"`). Ads that match neither are dropped as off topic |
| `--finalize` | Creates the report from a `-raw.json` collection that has already been classified |
| `--ad-details` | `real_browser` only: opens the pages of the most promising ads to find the product site and how many active ads the seller has |
| `--import-ads` | `real_browser` only: creates the candidates from `ads.json` and `details.json` |
| `--dry-run` | Made-up data, no browser |
| `--visual true` (or `--virt true`) | Shows the virtual display in a preview window. Default: `false` |
| `--check-only` | With `--query`: lists the browser, display, tools and missing packages without opening anything. With `playwright`, it instead sends one request to the Ad Library and prints the HTTP status |
| `--config` | Uses another config instead of the default one |
| `--headless` | `playwright` only: browser without a window (automatic on Linux without a display) |
| `--set-name` | Saves the user name in the config |

Exit codes: `0` completed, `1` error, `2` config, dependencies or classification, `3` blocked by Meta, `130` interrupted.

Collection stops at the `-raw.json` file: Claude does the classification through the skill. The report is then created with `--finalize`.

## Updating

```bash
git pull
./install.sh
```

Your existing config, including your name, is not changed. New keys use their default values until you add them.

## Configuration

Edit `~/.config/ad-library-scout/config.json`.

| Key | Default | Meaning |
|---|---|---|
| `user_name` | `""` | Name used in the greeting |
| `country`, `language` | `US`, `en` | Country and language |
| `active_status` | `active` | Active ads only |
| `platforms` | Facebook, Instagram | Platforms |
| `lookback_days` | `90` | Earliest date used in the search |
| `target_ads` | `5` | Products in the final report |
| `max_candidates` | `15` | Raw candidates to collect |
| `min_keyword_relevance` | `65` | Minimum relevance to the keyword (0-100) |
| `min_age_days` | `14` | The oldest ad must be older than this |
| `min_comments` | `10` | Threshold for the manual comment check |
| `delay_*_sec` | 5–14 | Pause between actions |
| `pause_between_ads_*_sec` | 18–35 | Pause between advertisers |
| `output_dir` | `~/.local/share/ad-library-scout/output` | Report folder |
| `browser_mode` | `real_browser` | `real_browser` (see below) or `playwright` (automatic, more likely to be blocked; the only one on macOS) |
| `preferred_browser` | `firefox` | `firefox`, `brave`, `chromium`, `chrome`, `edge` or a command. If it is missing, the first one found in this order is used |
| `auto_install_deps` | `true` | Installs missing packages with `pkexec` |
| `user_data_dir` | `~/.local/share/ad-library-scout/browser-profile` | `playwright` only: dedicated Chromium profile that keeps cookies between searches. `""` = temporary profile. Do not use your personal browser's profile |

## `real_browser` mode

A normal browser with a separate, empty profile runs on a virtual display: you can keep using your computer, and your accounts are not involved.

1. The script scrolls through the results and takes screenshots.
2. Claude transcribes only the ads related to the keyword into `screens/<run>/ads.json`; for the others it notes just the Library ID (`off_topic_ids`).
3. `--ad-details` opens up to 15 ad pages, one at a time. Hovering over the ad button, without clicking, makes the browser show the destination address. Claude reads the screenshots and writes `details.json`.
4. `--import-ads` drops the pages with a single active ad, creates the candidates and takes screenshots of the landing pages.

| | X11 | Wayland |
|---|---|---|
| Hidden (default) | `Xvfb` | `cage` without a screen |
| `--visual true` | `Xephyr` in a window | `cage` in a window |
| Screenshots | `scrot`, `maim` or `import` | `grim` |
| Scrolling | `xdotool` | `wtype` |

- **Missing packages:** the script lists them, explains why they are needed and installs them all at once with `pkexec` (`pacman`, `apt` or `dnf`). If you cancel, it stops and saves its state in the JSON file.
- **Preview:** on X11 it is a panel in the bottom right corner that does not take focus and lets clicks through; it closes by itself at the end. On Wayland it is a normal window: it may take focus when it opens, and you should not click it.
- **Tools left out on Wayland:** `ydotool`, `gnome-screenshot` and `spectacle` would act on your real desktop; `weston` and `kwin_wayland` lack the protocols that `grim` and `wtype` use.
- **Progress:** the script prints every step and a sign of life about every 5 seconds; the state is also in `screens/<run>/progress.json`.
- **Profiles:** they are stored in `~/.local/share/ad-library-scout/<browser>-profile`. The welcome screen is skipped; with Brave Origin, the free Linux version is used.
- **Limits:** the script cannot see the HTTP status or the page text. Dates are only those seen in the search (`solo_ricerca`), and the landing page may be the site's home page if the ad only shows the domain. The snap version of Firefox may not be able to use the separate profile.

## Reports

In `output_dir` you will find:

- `<date>-<keyword>.json` and `.md`: the final report, with a table of suitable products and one of discarded products, each with a reason and two separate links: `Link Ad Library` (the ad) and `Link Sito Prodotto` (the advertiser's own site, or `N/D`). Details and a brief for each product follow;
- `<date>-<keyword>-raw.json`: the raw collection;
- `candidates/<run>/<id>/`: `ad_card.png`, `meta.json`, `landing_top.png`, `landing_text.txt` and `classification.json`.

Pages with only one active ad are never suitable: they are listed among the discarded products. When the product site is `N/D`, `product_site_issue` says why (for example `no_cta_visible`, `meta_destination`, `auth_wall`).

Every search creates new files. Existing ones are never overwritten: if a name is taken, `-2`, `-3` and so on is added.

`verification_scope` tells you where the oldest ad was looked for: `inserzionista` (among the page's active ads) or `solo_ricerca` (only in the search results).

## Always new products

Before choosing, the script reads the previous reports in `output_dir` and excludes ads and product pages you have already been shown. If a seller has appeared before, Claude compares the products and discards identical ones. Repeating a keyword makes it scroll through more results. To start from scratch, move the old `.json` reports elsewhere.

## Limits

- **Comments:** the Ad Library does not show them. The report always says `da_verificare_commenti` (comments to be checked) with a link to the ad: check the `min_comments` threshold by hand.
- **Oldest ad:** it is the oldest of the ads that were loaded. For advertisers with many ads, the real date may be earlier.
- **Selection:** the classification is Claude's judgement of what is visible. Store size is an estimate. The Ad Library does not provide sales or, for most ads, spending data.
- **Age:** it refers to the advertiser, not the individual product, which may be more recent.
- **Landing pages:** only the top part is read. If the site blocks access or shows the price further down, a valid offer may be discarded. Prices and currency may change with the country you connect from.
- **Results:** there may be fewer than 5 if few products pass the checks.
- **Meta's page:** if its structure changes, the script may need an update.

## Pauses and blocks

The script uses a single browser and a single tab, with random pauses. A collection with 15 candidates usually takes 5-12 minutes, or 25-35 with `playwright`. The pauses reduce the load but do not guarantee that you will not be blocked.

If a captcha, a temporary block or a rate limit appears, the script saves the partial results and stops. It does not try to get around it: wait a few hours before trying again, and do not shorten the pauses.

After an HTTP 403, a captcha or a block page, the `-raw.json` file contains `status: "blocked_403"`, the reason in `stop_reason` and the refused page in `attempted_url`. Rate limits (HTTP 429) are reported as `interrotto_blocco`.

Meta's terms restrict automated data collection without permission. Check the [terms](https://www.facebook.com/terms.php) before use, which remains your responsibility. Use the results as market research: do not copy other people's text, images or trademarks.

## Uninstalling

```bash
claude plugin uninstall ad-library-progress@ad-library-scout
rm -rf ~/.claude/skills/ad-library-scout
rm -rf ~/.config/ad-library-scout          # config
rm -rf ~/.local/share/ad-library-scout     # reports and browser profiles
```

## License

[MIT](LICENSE)
