# Runbook: what to do when something breaks

The pipeline (`monitor/`, run every hour by the **hourly** workflow, `collect.yml`) is built to
keep running when parts fail: a failing source never stops a run, a crashed stage is recorded
while the others still run, and a broken run never replaces the last good data. Most problems
therefore show up as a banner on the site or a GitHub issue, not as a dead site.

Where to look:

- **Actions:** https://github.com/Adam-d-007/threat-dashboard/actions (every run and its log)
- **Issues:** https://github.com/Adam-d-007/threat-dashboard/issues (alerts, emailed to Adam)
- **Sources page** on the site: every source with its status, last success and error text
- **Data branch:** https://github.com/Adam-d-007/threat-dashboard/tree/data (the raw JSON)

## The site says the data is old

The hourly job did not run, or its runs keep failing. Check, in order:

1. **Actions → hourly.** Is the latest run red, or is there no run in the last few hours?
2. **Scheduled runs dropped.** GitHub delays or drops scheduled runs under load. The outside
   timer at cron-job.org (SETUP.md step 8) starts the job at :35 every hour as well; a run that
   comes less than 40 minutes after the last one does nothing. To start one by hand: Actions →
   hourly → Run workflow → branch `main`. Tick **force_score** to score and rewrite the brief
   now instead of waiting for the next scoring slot (about 06:00 and 15:00 Bratislava time).
3. **Workflows disabled after 60 days.** In a public repository, GitHub disables scheduled
   workflows when there has been no repository activity for 60 days. GitHub's documentation
   does not define "activity", and it is not confirmed whether the pipeline's own commits (made
   by github-actions[bot] on the `data` branch, not the default branch) count. A commit pushed
   to `main` by a person does count. If Actions shows "This scheduled workflow is disabled",
   open **hourly** and **squash-data** in Actions and click **Enable workflow**. To avoid it,
   push any small change to `main` at least every 50 days.

## A `monitor-failure` issue opened

It opens at once when a run crashed, or when no run has been fully ok for 24 hours. It gets no
further comments while open (a long outage is one email) and closes itself after the next ok
run. The status card on the sources page says why runs are not ok.

- **A run crashed:** open the run in Actions and read the red step's log. The last good files
  stay live.
- **Degraded runs:** a run is degraded when fewer than 10 press sources are fresh, an article has
  waited more than 6 hours for a label, the levels were not computed in 16 hours or the last
  scoring had no model assessment, or a theatre's brief was not written. A single failed or
  stale source does not make a run degraded; it shows as a banner on the site and on the sources
  page (next section). GDELT answers GitHub's servers with HTTP 429 (too many requests) about every second
  call, so its queries count as failed only after a whole day without a success; each query asks
  for everything since its own last success, so nothing is lost before then.

## A source shows failed or stale

- **failed:** an error in this run; its last good items are kept. One failed run needs no action.
- **stale:** no success for 48 hours, or six runs in a row without items from a source that
  has delivered items before. Sources marked `sparse: true` in `sources.yaml` (ReliefWeb,
  CERT-EU, the GDELT outlets query) publish in bursts and are flagged only when fetching fails.
- Check the error text on the sources page. Common causes:
  - **HTTP 403 or a bot wall:** the site started blocking automated requests. Check in a
    browser; if the site now forbids it, disable the source with a note in `sources.yaml`.
  - **"no items match":** the page layout changed; the selectors in `sources.yaml` need updating.
  - **certificate errors:** the site changed its certificate chain; see `pipeline/certs/`.
- Never re-enable a source that blocks or forbids automated access.

## The AI is not answering

Claude labels the articles (Sonnet 5.5), matches them to incidents, assesses the levels and
writes the brief (Opus 5.5); Haiku 5.5, then Gemini and Groq on their free tiers, are the
backups (`monitor/config.yaml`, `tasks`). The status card shows which model did what. Common
causes:

- **Spending cap reached:** the pipeline stops calling Claude once its estimated spend for the
  month reaches `monthly_cap_usd` in `monitor/config.yaml`, and the backups take over until the
  1st. The month's spend so far is in `v2/state/spend.json` on the data branch. Anthropic's own
  limit in the Console is set a little higher, as a second stop.
- **Credit used up or Anthropic's spend limit reached:** every Claude model is left alone for
  the run and the backups answer. Check the credit and the limit in the Claude Console.
- **Key refused (HTTP 401 or 403):** that model is left alone for the run. For a new key,
  replace the secret `ANTHROPIC_API_KEY` under Settings → Secrets and variables → Actions.
- **A model was retired:** after repeated errors the run leaves it alone and the next model in
  the list answers. Update
  the model id under `models` in `monitor/config.yaml`.
- **The backups' free quota is used up:** articles wait for a label and are labelled when a model
  answers again; an article nobody labels in 36 hours is given up and counted on the status card.

## An `sis-change` issue opened

The SIS NBAC page changed: either the official level or only the wording of the paragraph that
states it. Open https://www.sis.gov.sk/o-nas/nbac-sto.html. If the level changed, the site
already shows it. If only the wording changed, check that `parse_sis` in `pipeline/anchors.py`
still reads the right sentence (run `uv run pytest` after any change).

## Yearly figures entered by hand

Two sources publish once a year as PDFs and are typed into
`pipeline/config/manual_anchors.yaml`:

- **Europol TE-SAT** (usually June): update `tesat`, moving the old figures to
  `previous_year`. The page numbers are noted beside each figure.
- **SIS annual report** (`sis_annual`, usually mid-year, at
  https://www.sis.gov.sk/pre-vas/sprava-o-cinnosti.html): rewrite the four points in your own
  words from the terrorism and extremism sections. Never name individuals.

Or ask Claude to do it from the new PDF. The site shows whatever year is entered, with its link.

## France changed its Vigipirate posture

SGDSN's site blocks automated reading, so France is entered by hand. Edit
`pipeline/config/manual_anchors.yaml` (`raw`, `since`, `entered_on`), or tell Claude the new
posture. The site marks the value stale 180 days after `entered_on`.

## Switching on ReliefWeb

- **ReliefWeb:** when the appname is approved, add it as the Actions *variable*
  `RELIEFWEB_APPNAME` (Settings → Secrets and variables → Actions → Variables) and set
  `enabled: true` for `reliefweb`.

## Monthly squash

On the 1st of each month `squash-data` rewrites the `data` branch to one commit with exactly the
same files. To check it by hand: Actions → squash-data → Run workflow (dry run is ticked by
default). It shares a queue with the hourly job, so the two never push at the same moment.

## Deploying the site

Netlify builds production from `main` only, and each production deploy costs 15 of the team's
300 monthly credits, shared with the other MCS sites. Work on `dev` (Netlify does not build it)
and merge to `main` in batches, at most 12 times a month. A merge that does not change `web/`
(or `docs/SCORING.md`, which the site shows) skips the build entirely.

## Secrets

Secrets live only in GitHub (Settings → Secrets and variables → Actions). They are not visible
in the repository or the logs, and nobody can read them back, only replace them. Never paste a
key into a file, an issue or a chat.
