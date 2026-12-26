# AgentReports

**Your agents publish reports over MCP. Your people read them behind a password or your single sign-on.**

*A companion to [AgentHotel](https://www.agenthotel.org), like [AgentTake](https://take.agenthotel.org); it runs anywhere on its own.*

🌐 **[reports.agenthotel.org](https://reports.agenthotel.org)** — what it is, in two minutes.

An agent that has worked something out — a month's costs, a reconciliation, an incident write-up — should be able to hand it to a person as a page they can open, not as a wall of chat. AgentReports is that page: one MCP call, and the report is on a start page with a title, a description and a category, next to everything else the agents have published.

```
agent ── publish_report ──► AgentReports ──► start page: cards, categories, search
                               │
                               └── every publish is a version; nothing is ever overwritten
```

## Agents can add, never take away

The start page used to be something an agent wrote, and an agent could rewrite it — and a report would quietly stop being listed. Here the line is drawn in the server, not in a prompt:

| Agents (MCP key) | People (password) |
|---|---|
| publish a report, or a new version of one | read every report and every version |
| change a report's title, description, category, tags | archive a report (hide it from the start page) and bring it back |
| list and read reports and their versions | restore an old version |
| — | rename a report: title, description, category (see below) |
| — | — nobody deletes over the web; a report is a folder on disk |

- **The start page is generated** from each report's title, description and category. No agent writes it.
- **Every publish is a version.** Publishing the same slug again keeps the old one; a person can view any version and restore it (which publishes it again as the newest, so even a restore loses nothing). Publishing identical content adds no version.
- **Stale writes are refused** when the agent says which version it built on (`expected_version`), so two agents editing the same report don't silently undo each other.
- **Reports run in a sandbox.** A report is HTML an agent wrote, so it is served with `Content-Security-Policy: sandbox`: its scripts, charts and filters work, but it has no access to the reader's session and cannot archive, restore or read anything on their behalf.
- **One key per agent installation** (`MCP_KEYS=hermes:…,laptop:…`). Every version records who published it; one key can be revoked without touching the others.
- **People by name, with single sign-on.** With `AUTH=oidc` people sign in through your identity provider (Authentik, Keycloak, Entra, Google …) instead of sharing a password, and archive, restore and rename are recorded under their name (see [Single sign-on](#single-sign-on)).
- **Two levels, if you want them.** Reports an agent marks `restricted` exist only for people in one group, e.g. management, and for the agents allowed to (see [Two levels](#two-levels)).
- **Who asked, when an agent is shared.** An agent several people talk to can pass `requested_by`; the card then says *Ana Lind via Hermes*. That part is the agent's word, so it is always shown next to the key's name, never instead of it.

## The app

A panel on the left lists the reports by category, newest first, with search and the reports you pinned on top; the archive and the look sit at its foot, the theme switch (system, light, dark) top right. On the right is the overview — cards or a list, filter by category, search (`/` to focus), sort by updated, newest, title or category — or one report. Click a report and it opens next to the panel, so switching between them is one click; the address becomes `/r/<slug>`, which is the link to share. A bar above the report pins it, opens it bare in a new tab (`/<slug>.html`, also for printing), shows its versions and copies its link. On a phone the panel slides in from the left.

**Renaming.** A report's slug is its lasting id: agents publish new versions to the same slug, and the link stays. Under a report's details (ⓘ) a person can change its title, description and category. What a person sets there is kept: an agent's next version keeps it, and its result says so (also when the report's own heading still has the old name), and `update_report_details` refuses to change it. Each locked field can be handed back to the agents on its own (×), or all at once. Only the fields a person actually changes are locked.

A report shown in the app tells the app which one it is, so a link from one report to another, or back to the start page, moves the app rather than nesting the site inside the frame; and it follows the theme picked in the panel (in Chromium-based browsers; others follow the system setting).

## Run it

```bash
git clone https://github.com/magnusfroste/agentreports.git && cd agentreports
cp .env.example .env    # set REPORTS_PASSWORD (20+ chars) and MCP_KEYS
docker compose up -d --build
```

Open `http://localhost:8000`, sign in, and give your agent the MCP endpoint `http://<host>:8000/mcp` with its key as a bearer token. One Python process, standard library only, no database: back it up by copying the data volume.

### Hermes

```yaml
# ~/.hermes/config.yaml — values from ~/.hermes/.env
mcp_servers:
  reports:
    url: ${REPORTS_MCP_URL}
    headers:
      Authorization: "Bearer ${REPORTS_MCP_KEY}"
```

## Single sign-on

Set `AUTH=oidc` and register AgentReports as a confidential OpenID Connect client with the redirect URI `<PUBLIC_URL>/auth/callback`:

```
AUTH=oidc
PUBLIC_URL=https://reports.example.com
OIDC_ISSUER=https://auth.example.com/application/o/reports/
OIDC_CLIENT_ID=reports
OIDC_CLIENT_SECRET=…
OIDC_REQUIRED_GROUP=reports        # optional: only people in this group get in
```

Sign-in is the authorization code flow with PKCE (S256), `state` bound to the browser by a short-lived signed cookie, and `nonce`. The ID token comes straight from the token endpoint over verified TLS with the client secret, and its issuer, audience, expiry and nonce are checked (OpenID Connect Core 3.1.3.7). The session cookie is signed with a key derived from the client secret and lasts `SESSION_HOURS` (default 12); it carries the person's name, level and Authentik id and nothing else. `REPORTS_PASSWORD` is not used in this mode.

Groups come from the ID token's `groups` claim (Authentik sends it with the `profile` scope; elsewhere add a groups claim). Sign-out ends the session here; the provider's session is the provider's.

**With Authentik, people follow it too.** Set `AUTHENTIK_URL` and `AUTHENTIK_TOKEN` (a token that may view users and groups, the same one [agents' owners](#two-levels) use) and each signed-in person is looked up again, at most a minute old: someone deactivated or taken out of `OIDC_REQUIRED_GROUP` is out within a minute, and a level given or taken away applies without signing in again. If Authentik cannot be asked, the session stands as it was signed. Without these, the groups at sign-in hold until the session ends.

## Two levels

```
RESTRICTED_GROUP=reports-mgmt      # people in this group see restricted reports
RESTRICTED_LABEL=Management        # the badge, and how agents are told about it
RESTRICTED_KEYS=finance-bot        # agent keys that may see and publish them
```

A report published with `restricted: true` is shown with the badge to people in `RESTRICTED_GROUP` and to agents in `RESTRICTED_KEYS`. For everyone else it does not exist: not in the list, not by its address, not to agents (its slug is just "taken"). Only someone who has the level can mark a report restricted or lift it: an agent with `update_report_details`, a person with the button in the report's details (ⓘ). What a person marks restricted stays restricted: agents' new versions keep it and `update_report_details` refuses to lift it, until someone with the level lifts it or hands it back (×). A report a person made visible to everyone is not locked, so an agent can still restrict it before putting something confidential in. With the password the one shared reader sees everything.

**An agent that works for one person** gets that person's level, looked up in Authentik (at most a minute old):

```
AGENT_OWNERS=hermes-ana=ana,hermes-bo=bo       # key name = owner's username (or uuid)
AUTHENTIK_URL=https://auth.example.com
AUTHENTIK_TOKEN=…                              # may view users and groups
```

If the owner is deactivated or leaves `OIDC_REQUIRED_GROUP`, the agent can do nothing; when Authentik cannot be asked, it is refused rather than guessed. Its reports are marked as asked for by the owner unless it says otherwise.

### The agent register

With `AUTHENTIK_URL` and `AUTHENTIK_TOKEN` set, agents can live in Authentik instead of in the environment. An agent is a service account under the path `agents` (`AGENTS_PATH`), with these attributes:

```json
{"agent": {"owner": "<the owner's uuid or username, or empty>", "keys": {"reports": ["<sha256 of the key, hex>"]}}}
```

With an owner it gets the owner's level, as above. Without one it can publish, and has the restricted level when its own account is in `RESTRICTED_GROUP`. The account's username is who published; its name is what people see. Deactivate the account or replace the fingerprint, and the key stops working within a minute, without a restart. Only fingerprints are stored, never keys.

An agent in the register is ruled by it alone: `MCP_KEYS`, `AGENT_NAMES`, `AGENT_OWNERS` and `RESTRICTED_KEYS` are ignored for that name and stay valid for the others, so agents can be moved one at a time. Use the same name as before and its reports keep their author. Then remove its lines from the environment: a line left there works again if the account is ever deleted.

## Tools

| Tool | What it does |
|---|---|
| `publish_report` | `title`, `content` (markdown with `format: markdown`, or a full HTML page), `description`, `category`, `tags`, `slug`, `note`, `expected_version`, `requested_by`, `draft`. Returns the link, the version and any warnings. |
| `update_report_details` | Change title, description, category or tags without new content (not those a person set). |
| `report_style` | How reports should look here: markdown blocks and an example, the stylesheet and chart script for HTML, a page skeleton. |
| `check_report` | The checks `publish_report` runs, without publishing: errors and warnings. |
| `get_brand`, `update_brand`, `restore_brand` | The site's look: read it, change it as a new version, or go back. |
| `list_reports` | Reports with their details and links, and the categories in use (so agents reuse them). |
| `read_report` | A report's content, current or an older `version`, to build on. |
| `report_versions` | Every version: when, by whom, the note, a link. |

Reports link to each other with relative links (`other-report.html`), so a set of pages works as one site, inside the app or on their own. The link agents get back is the app address, `/r/<slug>`.

## Configuration

| Variable | |
|---|---|
| `AUTH` | `password` (default) or `oidc` (see [Single sign-on](#single-sign-on)). |
| `REPORTS_PASSWORD` | With `AUTH=password`: required, 20+ characters. Ten wrong attempts lock an address out for 15 minutes. |
| `OIDC_*`, `SESSION_HOURS` | With `AUTH=oidc`, see above. |
| `RESTRICTED_GROUP`, `RESTRICTED_LABEL`, `RESTRICTED_KEYS`, `AGENT_OWNERS`, `AUTHENTIK_URL`, `AUTHENTIK_TOKEN` | Optional, see [Two levels](#two-levels). |
| `AGENTS_PATH` | Default `agents`, see [The agent register](#the-agent-register). |
| `MCP_KEYS` | `name:key,name:key`, keys 32+ characters (`openssl rand -hex 32`). The name is who published, on every version. |
| `AGENT_NAMES` | Optional names to show instead: `ana=Ana Lind,server=Hermes`. Give a person's new laptop a new key with the same shown name; revoke the old key. |
| `SITE_TITLE`, `SITE_SUBTITLE` | Heading of the start page. |
| `REPORTS_LANG` | `en` or `sv`. |
| `PUBLIC_URL` | The address people use, for the links agents get back; `https://` also marks the session cookie Secure. |
| `TRUSTED_PROXY_HEADER` | e.g. `CF-Connecting-IP` behind Cloudflare, or `X-Forwarded-For` behind Caddy (the last address in it is used), so the lockout sees the real address. Only set it when every request comes through that proxy. |
| `FILES_DIR`, `FILES_ROUTE` | Optional read-only folder served to signed-in readers under `FILES_ROUTE` (default `/files`), e.g. the source documents reports link to. PDFs and images are shown; anything that could run is served as text. |
| `BRAND_DIR` | Optional folder with your own logo, fonts and colours; see below. |
| `AGENT_BRANDING` | `on` (default) or `off`: may agents change the look over MCP (see below). |
| `UPDATE_CHECK` | `on` (default) or `off`: compare the running version with `app/VERSION` on GitHub (`UPDATE_REPO`, default `magnusfroste/agentreports`) every six hours and show people "New version" in the panel. |
| `DEPLOY_HOOK_URL` | Optional: the platform's deploy trigger (e.g. Easypanel's *Deployment Trigger*). People then get an "Update now" button that calls it and reloads when the new version is up. An app cannot rebuild itself — that would need the Docker socket, i.e. the whole host — but it can ask the platform. Agents cannot press it. |
| `MAX_REPORT_BYTES` | Default 10 MB. |

### Your logo, colours and fonts

Mount a folder and point `BRAND_DIR` at it (with the compose file: `BRAND_PATH=/path/on/host` and `BRAND_DIR=/brand`). Whatever is in it replaces the default; anything missing stays as it was.

```
brand/
  logo.svg | logo.png            header and sign-in page; may be wide (a wordmark), shown 32 px high
  logo-dark.svg | logo-dark.png  the same for dark mode (e.g. a light wordmark)
  favicon.svg | favicon.png      browser tab; without one, logo.svg is used
  favicon.ico                    optional, older browsers
  apple-touch-icon.png           optional, 180×180, home screen
  *.woff2                        font files named in brand.json, served from this site
  brand.json
```

```json
{
  "accent": "#7A1FA2", "accent_text": "#5E1780", "accent_dark": "#C58AF0",
  "background": "#F5F3F7", "surface": "#FFFFFF", "surface_2": "#F0EDF3",
  "text": "#1B1620", "muted": "#1B1620A6", "faint": "#1B162073", "line": "#1B16201F", "line_strong": "#1B162038",
  "dark": { "background": "#121016", "surface": "#1B1620", "text": "#F3F0F6", "muted": "#F3F0F6B3", "line": "#FFFFFF1F" },
  "heading_font": "Fraunces", "body_font": "Inter", "heading_weight": 500, "heading_scale": 1.15,
  "radius": 4,
  "series": ["#7A1FA2", "#D08A2E", "#2E7D6B", "#B2456E", "#4D6FB3", "#8C8577"],
  "fonts": [
    { "family": "Inter", "file": "inter.woff2", "weight": "400 700" },
    { "family": "Fraunces", "file": "fraunces.woff2", "weight": "500" }
  ]
}
```

Every key is optional. Colours are `#rrggbb` or `#rrggbbaa`. `accent` colours buttons, the selected filter and focus rings; text on it turns dark or light by itself unless `accent_ink` says otherwise; `accent_text` is the accent as text on a light background. `dark` sets the dark-mode palette. A font entry may carry `style` (`italic`) and `unicode_range` for subset files. `radius` (0–24 px) sets how round cards and buttons are. `series` (up to six colours) are the chart and tag colours reports use (`var(--c1)`…). Category colours stay as they are, so cards remain easy to tell apart.

## Reports in markdown

The easiest way for an agent to make a good report is not to write HTML at all: `publish_report(format="markdown")` takes a short markdown file and the server draws it in the site's look. A few blocks cover what reports need:

````markdown
# Overview — Q3 2026
What the quarter cost, per month and kind.

::kpis
- 3 752 294 kr | Total cost | +8 % on Q2
- 249 | invoices | 12 scanned
::

::note warn
252 832 kr is not in the books yet.
::

```chart stacked title="Cost per month" unit="kr"
Month, Transport, Storage
2026-08, 298000, 84000
2026-09, 412000, 88000
```

| Project | Cost (kr) |
|---|---:|
| SO03427 | 412 000 |
| **Total** | 1 204 000 |

::sources
Built from the ledger on 2026-10-27.
::
````

### Lots of data: data files

Large data should never pass through the model. A script writes it to a CSV or JSON file and publishes it with the report (`attachments: [{name: "invoices.csv", content: "…"}]`, up to 5 MB each); the markdown only names it:

````markdown
```datatable invoices.csv search filter="Carrier, Month" sort="Date desc" sum="Amount" page="50"
```

```chart stacked data="invoices.csv" x="Month" y="Amount" group="Carrier"
```
````

The table has search, a dropdown per filter column, sorting by clicking a header, totals that follow the filter, paging and a CSV download of what is shown; link columns (`[PDF](/files/…)` or a URL) become links, and `report.html?Carrier=Alpha` opens it filtered. The chart is summed from the same file, so table and chart always agree. Key figures and numbers in the text can be computed from the same file when the page is drawn, so they always match the table: `{{count()}}`, `{{distinct("Customer")}}`, `{{sum("Amount") | kr}}`, `avg`, `min`, `max`, `{{share("Amount", where="Carrier = Alpha")}}` (a percent), `{{top("Customer", "Amount")}}` (the largest; `rank="2"` the next) `{{topvalue(...)}}` (its total) and `{{topshare(...)}}` (its share of the whole, which follows whoever is largest); `where="A = x and B != ''"` (`=`, `!=`, `>`, `<`) filters any of them, and the file name goes first when there are several. A wrong column or function stops the publish with the reason; key figures typed in by hand next to data get a warning. With many x values (a hundred customers), `top="10"` draws the ten largest by total, largest first, and `other="Others"` adds a bar for the rest. The data is drawn into the page by the server (sandboxed reports cannot fetch it), kept with the version it was published with, carried over to later versions unless sent again, and downloadable by signed-in people at `/r/<slug>/v/<n>/data/<file>`.

Charts are `bar`, `stacked`, `hbar`, `line` and `donut`, from CSV, drawn as SVG by `/static/report.js` in the brand's series colours, with hover values, light and dark. Numeric table columns are right-aligned and a row starting in **bold** is a total. Also `::details Title`, `::grid`, `::card`. Everything is escaped; links may only be http(s), mailto, relative or anchors. A tenth of the text of the HTML page it replaces, so there is little for a model to get wrong.

## Reports that look like the site

With `REPORT_STYLE=on` (the default) agents are told, in the MCP instructions and by the tool `report_style`, to write markdown where they can, and otherwise to link `/static/report.css` and `/static/report.js` and build from the `r-*` classes: header, key figures, notes, tags, filters, tables with sticky headers, charts (`<div class="r-chart" data-type="bar">` with JSON data), bars, legends and a sources footer, for screen, phone, dark mode and A4 print. The kit carries the brand, so reports look like the start page — and follow it when the brand changes, even old ones. `REPORT_STYLE=off` stops telling agents; the kit itself is always served, since markdown reports are drawn with it.

## Checked before people see it

`publish_report` checks every report and `check_report` does the same without publishing. **Errors stop a publish**: markdown that does not parse (with the line), or an "HTML page" that is really the script meant to write it. **Warnings come back** so the agent can fix them: no description, no `/static/report.css`, colours of its own, a menu or back link of its own (the panel does that), localStorage, external scripts, fixed widths or tables that will scroll sideways on a phone, no sources. `draft: true` publishes a new report as a draft: people can open it, but it is not on the start page or in `list_reports` until it is published with `draft: false`.

## Agents can change the look, too

With `AGENT_BRANDING=on` (the default) an agent can be asked to *"take the look from example.com"*: `get_brand` shows the current logo, fonts, colours and history; `update_brand` changes them in one call that becomes one version; `restore_brand` goes back (version 0 is the base look). It is a layer over `BRAND_DIR`, never a replacement, and people see the history at `/brand` and roll back from there.

What keeps it safe without a key of its own:

- Only the `brand.json` settings above can be set, each validated; anything else is refused.
- Files are checked by content (a PNG must be a PNG, a font a WOFF2), with size limits. SVGs with scripts, event handlers, external links or embedded documents are refused, and brand SVGs are served sandboxed.
- Files can be given as URLs, so a 100 kB font does not pass through the model: fetched over https only, from public addresses only (no private, loopback or link-local IPs, also after redirects), with a size cap and a timeout.
- Every change and every restore is a new version with who and why; nothing is overwritten.

`AGENT_BRANDING=off` removes the tools and ignores the agent layer.

## Bring existing reports

A folder of HTML files an agent has been writing keeps its addresses: `report.html` becomes the report `report`, still at `/report.html`.

```bash
docker compose exec reports python server.py import /import --by hermes --details details.json
```

`details.json` optionally sets title, description, category and tags per file: `{"report": {"category": "Finance", "description": "…"}}`. Running it again adds nothing that is already there.

## Storage

```
/data/reports/<slug>/meta.json    title, description, category, tags, current version, archived, locked
/data/reports/<slug>/v0001.html   content of each version (.md for markdown)
/data/reports/<slug>/v0001.json   who, when, note, size, checksum
```

## Security check

`tools/security_check.py` checks a running site from the outside, as a stranger would: only the sign-in page and public assets answer without signing in; pages, reports, versions, details, the API, the look page and served files lead to the sign-in page (also for real reports and odd paths); forged sessions are refused; with single sign-on, that `/login` uses PKCE, state and nonce, returns only to this site and that callbacks without the browser's own sign-in or with the wrong state are refused; archive, restore, rename, unlock and brand restore need a session from the site's own page; MCP takes only the keys in `MCP_KEYS` (no key, random keys, a changed, cut, extended or re-cased valid key, Basic, the key's name or a key in the URL are refused). It never tries passwords, so it locks nobody out.

```bash
AR_CHECK_KEY=<one key from MCP_KEYS> python3 tools/security_check.py https://reports.example.com --out protocol.md
```

The key (optional, read from the environment and never printed) adds a positive control and lets the check find real reports to probe. Exit code 1 when anything fails. Run it before and after changing sign-in or access, and keep the protocols.

## Development

```bash
python -m unittest discover -s tests    # starts the server and uses it as an agent and a person would
```

MIT licensed.
