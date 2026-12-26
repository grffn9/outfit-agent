# outfit-agent

[![CI](https://github.com/grffn9/outfit-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/grffn9/outfit-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

Picks what to wear each morning from **your own closet**, using today's weather for your ZIP
code, what's on your calendar (classes vs. a free Saturday, and where you're going), and what
you wore recently so it doesn't repeat itself.

It also:

- **adds clothes from photos** of the item and/or its tags: a model reads brand, size,
  material and care, proposes the entry, and saves it only when you accept (or edit) it;
- **makes the best of what you have**: `outfit with ...` picks only from the items you name;
- **packs for trips** from your closet, using the destination's forecast (or past years'
  weather for dates beyond the 16-day forecast) and your plans;
- **goes shopping with you**: give it a budget, and it plans what to buy in the stores you name
  and judges what you find, or finds products online with links.

Each item gets a short ID like `TOP-003` or `SHO-001`, plus notes such as "runs a bit large"
that every pick takes into account.

It's a Python CLI with a local SQLite database, plus an early multi-user web app
([In a browser](#in-a-browser-early)) for running it for a few invited people. LLM calls go
through CLIs you're already logged in to (GitHub Copilot first, then Gemini through Antigravity
`agy`, Claude last) or directly to a model API with your own key. If none answers, offline rules
still pick a sensible outfit, so the morning run never comes back empty. Every model answer is
checked against your actual closet before it's saved, so a pick can't name clothes you don't own.

## Install

Needs [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```bash
git clone https://github.com/grffn9/outfit-agent.git && cd outfit-agent
uv sync
cp .env.example .env    # then fill in OUTFIT_ZIP and OUTFIT_CALENDARS
uv run outfit check     # tests the ZIP, each calendar feed and which LLM backends are ready
```

For photo intake and smarter picks, have at least one of these logged in: `copilot`
([GitHub Copilot CLI](https://github.com/features/copilot/cli)), `agy` (Antigravity, for
Gemini) or `claude` (Claude Code). No CLI? Use an API key instead.

`agy` runs with no tools because prompts include calendar text other people can write. It can't
see photos that way, so photo intake needs `copilot`, `claude` or an API key.

### API keys

Add a key to `.env` and name the provider in `OUTFIT_LLM`. API and CLI backends mix in any
order, and a missing key or failed call moves on to the next one:

```bash
OUTFIT_LLM=anthropic,copilot,google:gemini-3.6-flash
ANTHROPIC_API_KEY=your-key
GEMINI_API_KEY=your-key
```

| `OUTFIT_LLM` name | Key in `.env` | Get a key | Default model |
| --- | --- | --- | --- |
| `anthropic` | `ANTHROPIC_API_KEY` | [Claude Console](https://platform.claude.com/settings/keys) | `claude-opus-5-5` |
| `openai` | `OPENAI_API_KEY` | [OpenAI API keys](https://platform.openai.com/api-keys) | `gpt-6.2-sol` |
| `google` | `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/apikey) | `gemini-3.8-flash` |

Use `name:model` to pick another model, such as `anthropic:claude-haiku-5-5`. Each call is billed
to your provider account. `outfit check` shows `key set` or `key missing` without making a call.

Photos go to the provider as base64. Anthropic takes up to 10 MB per encoded image, Gemini up to
20 MB per request and no GIFs; a photo over the limit skips that backend. Keys in `.env` are not
passed to the CLIs, so `claude` keeps using your login. A key exported in your shell still is.
The app's own secrets (calendar links, tokens, OAuth client secrets and the ntfy topic) never are.

### Calendars

`OUTFIT_CALENDARS` takes one or more private ICS links (or local `.ics` files). They are
secrets, so they live only in `.env`. A relative file path starts at the folder `.env` is in.

- **Outlook.com / Microsoft 365**: Settings > Calendar > Shared calendars > Publish a calendar
  > pick "Can view all details" > copy the ICS link. (Some school tenants turn publishing off.)
- **Google Calendar**: Settings > your calendar > Integrate calendar > "Secret address in iCal
  format".
- **Canvas**: Calendar > Calendar Feed. It mostly has assignment due dates, which are ignored;
  class meeting times usually aren't in it, so add your class schedule as recurring events in
  Google or Outlook.
- **iCloud**: only public calendar links are available (anyone with the link can read it).

## Use

### Every morning

```bash
uv run outfit today
```

```text
# Outfit for Tue Nov 24
Springfield, MA: 38-41°F (feels 30-33°F), rain, 80% chance of precipitation, 0.30 in
Today: 10:00-10:50 CS 2102 Lecture @ Science Hall 120 · 17:00-18:00 Gym @ Rec Center

Casual outfit for a cold, wet class day

Wear:
- TOP-001 White oxford shirt
- BTM-001 Dark jeans
- LYR-001 Green merino sweater (note: runs a bit large)
- OUT-002 Black puffer
- SHO-002 Leather boots
- ACC-001 Wool beanie

Bring:
- TOP-004 Black running tee
- BTM-003 Running shorts

Tips:
- Rain likely (80%): take an umbrella.
- Gym at 17:00-18:00: bring workout clothes.

Picked by gemini.
```

The pick is saved (and written to `data/outfits/YYYY-MM-DD.md`); running `today` again shows
it instead of picking again (`--new` re-picks). A pick counts as worn unless you say otherwise:

```bash
uv run outfit wore                         # confirm today's pick
uv run outfit wore TOP-002 jeans sneakers  # what you actually wore (IDs or name fragments)
uv run outfit skip                         # stayed in; don't count it
uv run outfit history
```

Run it automatically: `uv run outfit schedule --time 06:30` prints the one command to add a
daily task for your OS (Windows Task Scheduler, macOS launchd, or cron). Nothing is installed
for you. The macOS and cron versions carry your current `PATH`, so the job can find the LLM CLIs;
run `schedule` from the shell where `copilot`/`agy`/`claude` work. They also log to `schedule.log`
in your data folder. Add `--notify` (already
in the printed command) and set `OUTFIT_NTFY_TOPIC` to get the outfit on your phone through the
free [ntfy](https://ntfy.sh) app. The push leaves out calendar details and the tips, which can
quote them, because anyone who knows the topic name can read it.

### Add clothes

```bash
uv run outfit add photos/jeans.jpg photos/jeans-tag.jpg --text "runs a bit large"
```

```text
Proposed item (from gemini):
  name       Black Levi's 511 jeans
  category   bottom (new ID BTM-004)
  material   99% cotton, 1% elastane
  brand      Levi's
  size       32x32
  ...
  guessed: size
[a]dd, [e]dit, or [c]ancel?
```

`e` lets you fix fields (`size=33x32`, `notes=runs a bit large`). If the photos look like an
item you already have (say, a later photo of its tag), it offers to update that item instead.
Fields you set yourself (with `e` or `--set`) then replace the item's own, even with `no` or
nothing (`size=`); new notes are added after the old ones, and `notes=` clears them.
Without photos, describe it: `--text "grey Uniqlo hoodie, size M"`. Without any LLM:
`--no-llm --set name="Grey hoodie" --set category=layer --set warmth=3`. HEIC photos (from
iPhones and some Android phones) need exporting as JPEG first.

#### From your phone

Set `OUTFIT_SERVE_TOKEN` in `.env` (`.env.example` has a command that makes one), then:

```bash
uv run outfit serve
```

Open the printed address on a phone on the same network and sign in with the token. Send photos
of the item or its tags and/or a description, wait for the model (usually 30-40 seconds, with a
progress page), then add it, fix any field first, update the existing item it matched, or cancel.
On an update, fields you change replace the item's own, even when you untick or empty them; notes
are added after the old ones, and emptying the note just adds nothing.
If no model answers, you can type the item in and keep the photos.

The page listens only on a private address (use `--host` to pick one, such as a Tailscale address,
and `--port` to change 8787). It refuses `0.0.0.0` and public addresses. Without a certificate,
traffic is plain HTTP: anyone watching the network could read the token, the sign-in cookie and
your photos, so only do that on a network you trust (or set up HTTPS, below). HEIC photos are
rejected with directions for switching to JPEG.

On Windows, the firewall blocks the phone unless both of these hold:

- The network is Private: Settings > Network & internet > Wi-Fi (or Ethernet) > your network >
  Network profile type > Private. Windows often sets home networks to Public, and
  `Get-NetConnectionProfile` shows which one yours is. `outfit serve` warns at startup when it
  finds yours is Public.
- Python is allowed in on Private networks. The first run asks for this; tick Private networks
  and choose Allow. The program it names is the Python that uv's `.venv\pyvenv.cfg` points to
  (`home =`), not `.venv\Scripts\python.exe`. If you cancelled that prompt, Windows saved a
  block rule and won't ask again. You can instead allow just the port from an admin PowerShell
  (change 8787 if you use `--port`):

  ```powershell
  New-NetFirewallRule -DisplayName "outfit serve" -Direction Inbound -Protocol TCP -LocalPort 8787 -Action Allow -Profile Private
  ```

  A block rule wins over an allow rule, so if a `python.exe` block rule covers Private networks,
  delete it under Windows Defender Firewall with Advanced Security (`wf.msc`) > Inbound Rules.

##### HTTPS

Set `OUTFIT_SERVE_CERT` and `OUTFIT_SERVE_KEY` in `.env` to a PEM certificate and its key (without
a passphrase) and the page uses HTTPS, with a sign-in cookie that is only ever sent over it.
Paths are relative to this folder; `data/` is gitignored, so keep them in `data/tls/`. Leave both
empty for plain HTTP.

With [Tailscale](https://tailscale.com) (same steps on Windows, macOS and Linux) the certificate
is one the phone already trusts:

1. Install Tailscale on this computer and the phone, signed in to the same tailnet.
2. In the Tailscale admin console under DNS, turn on MagicDNS and HTTPS Certificates.
3. Get a certificate for this computer's tailnet name (`tailscale status` shows the machine
   name; the full name looks like `laptop.tail1234.ts.net`):

   ```bash
   tailscale cert --cert-file data/tls/cert.pem --key-file data/tls/key.pem laptop.tail1234.ts.net
   ```

   If it reports a permissions error, run it as administrator (Windows) or with `sudo` (Linux,
   then `sudo chown $USER data/tls/*.pem`).
4. Add to `.env`:

   ```bash
   OUTFIT_SERVE_CERT=data/tls/cert.pem
   OUTFIT_SERVE_KEY=data/tls/key.pem
   ```

5. Run `uv run outfit serve --host <this computer's address from tailscale ip -4>` and open
   `https://laptop.tail1234.ts.net:8787` on the phone.

Tailscale certificates last 90 days: run step 3 again and restart `outfit serve` before then.
`outfit check` shows whether the page uses HTTPS and whether the certificate and key load, and
both it and `outfit serve` warn from 14 days before the certificate expires, with the date and,
for a Tailscale certificate (a `*.ts.net` name), the command that renews it. The machine name is
published in public certificate logs, so don't put anything private in it.

Without Tailscale, any certificate the phone trusts works. For example,
[mkcert](https://github.com/FiloSottile/mkcert) makes one for this computer's network address:
`mkcert -cert-file data/tls/cert.pem -key-file data/tls/key.pem 192.168.1.20`. Then install
mkcert's root certificate (in the folder `mkcert -CAROOT` prints) on the phone and mark it trusted
(iOS: Settings > General > About > Certificate Trust Settings). The phone then trusts anything
that certificate signs, so keep `rootCA-key.pem` private.

Manage the closet:

```bash
uv run outfit items                       # everything (add --category top, --status laundry)
uv run outfit show LYR-001
uv run outfit note LYR-001 shrinks in the dryer
uv run outfit edit LYR-001 size=L warmth=4
uv run outfit status laundry TOP-001 TOP-003
uv run outfit status available --from laundry   # laundry's done
uv run outfit status away BTM-002               # at home for the semester, lent out...
```

Items marked `laundry`, `away` or `retired` are left out of daily picks.

### Only what you have with you

```bash
uv run outfit with TOP-002 BTM-001 "grey hoodie" sneakers --occasion "dinner out"
```

Picks the best outfit from just those items for today's weather and calendar, and says what's
missing (e.g. nothing warm enough). Add `--wear` to log it as today's outfit.

### Trips

```bash
uv run outfit pack "Burlington, VT" --from 2026-12-18 --to 2026-12-21 --plans "skiing Saturday, nice dinner Sunday"
```

Lists what to pack (re-wearing bottoms, shoes and layers), what to wear on the way, an outfit
per day, and anything the plans need that your closet doesn't have. Add `--carry-on` to pack
light. Saved to `data/trips/`.

### Going shopping

`uv run outfit shop` asks for what it needs. Or pass it up front:

```bash
uv run outfit shop in-person --budget 150 --stores "Uniqlo, Target"
uv run outfit shop online --budget 200 --want "jeans, rain jacket"
```

**In person**, it suggests pieces those stores usually carry (it can't see live stock), based on
your style and what your closet lacks. Then type what you find with its price, like
`navy chore coat $68`. You get a buy, maybe or skip with the reason, and it keeps a running total
of what's left. Anything over what's left is always a skip.

**Online**, it picks the stores that give the best quality for your budget. Say what kinds of
clothes you want (or leave it blank to fill your closet's gaps). With suggestions on, a model
searches for real product pages. Each link must be on that store's own site and is labeled:

- `page checked`: the page opened and its title matches the item.
- `couldn't confirm this page`: the store blocked the check, so look before buying.
- `store search`: no direct page was found, so this searches the store for the item.

Add `--no-suggest` to only choose stores and get search links, and `--style "preppy"` to shop
for a look. Prices are estimates before tax and shipping. Each session is saved to
`data/shopping/`.

Finding products needs a backend that can search the web without running anything else:

| Backend | Web search |
| --- | --- |
| `claude` CLI | Its WebSearch and WebFetch tools, limited to the store sites |
| `anthropic` | Anthropic's web search and fetch, limited to the store sites |
| `openai` | OpenAI's web search, limited to the store sites |
| `google` | Grounding with Google Search (Gemini can't limit it to the stores) |
| `copilot` | Not used: its web flags couldn't be tested (no quota, November 2026) |
| `gemini` (agy) | Not used: agy runs with all tools disabled |

Each search is billed by the provider on top of the tokens (`outfit shop` allows 10 per call).
Anthropic's web search must be turned on for your organization in the Claude Console. Without a
backend that can search, you get store searches.

**Stores and currency** follow `OUTFIT_COUNTRY`: the US, Canada, the UK, Australia, New Zealand,
the euro area, Switzerland, Sweden, Norway, Denmark, Japan, India and Mexico each have their own
store list and currency. Typical prices are converted roughly from US prices. Elsewhere it warns
and uses the US stores and dollars. Most stores link to their own search page, opened in a browser
to check it shows results (December 2026). Where that couldn't be confirmed, and in the euro area,
where each country has its own page, the search link is a web search of just that store's site.

You can type prices the way local tags write them: `€49,90`, `49,90 €`, `CHF 1'299.90`, `1 299,90 kr`,
`299:-`, `4,990円`, `₹1,29,990` or `$899 MXN`. Amounts are shown with a comma between thousands
and a point before cents everywhere. If a size sits next to the price (`jeans size 38 kr 299` or
`jeans size 32 £40`), it asks for the price rather than guess.

To shop in any other country, or in stores of your choice, set them in `.env`:

```env
OUTFIT_STORES=Reserved=reserved.com budget, Uniqlo
OUTFIT_CURRENCY=PLN 3.8
```

`OUTFIT_STORES` takes the names of stores it knows, or `Name=website` with `budget`, `mid` (the
default) or `premium` after it. `OUTFIT_CURRENCY` is a currency code and about how many of it make
a US dollar, which you can leave out for the currencies of the countries above. Type prices as
`49,90`, `49.90` or with the code (`1 299,90 PLN`); local signs such as `zł` aren't read. Either
setting works alone and replaces that half of the country's market. A wrong value stops
`outfit shop` with a message saying how to write it. The browser version ignores both and uses the
country in each person's settings.

### In a browser (early)

`outfit web` starts the browser version. It reads its list of AI providers and models from a
[model-backends](https://github.com/grffn9/model-backends) checkout next to this one when there
is one (and `node` is installed), and falls back on a built-in list otherwise. It's meant to run
behind
[Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/policies/access/). So far it
has a signed-in home page, a `/settings` page where each user saves their own location (ZIP or
city), country, units, clock format, timezone, morning time and style preferences, `/keys` for
personal AI provider keys, `/closet` for each user's own clothes, `/calendars` for each user's
own calendars, daily outfits at `/today`, `/with` and `/history`, shopping at `/shop` and trip
packing at `/trips`.

Daily outfits use the same picker as `outfit today`: your available items, the weather at your
saved location in your units, your style, fit, warmth, color and notes preferences, and what you
wore recently: a model answer that repeats a top or dress from the last few days, or a whole
recent outfit, is sent back when the offline rules find another outfit that fits. Your own
saved keys are tried in your fallback order, every answer is checked against your closet, and
with no key, or when every provider fails, the offline rules pick and the page says so. If the
server's owner runs the AI gateway from `grffn9/vps-infra` (`SHARED_AI_URL`) and gave you access,
their AI is tried after your own keys; you never see its keys. While your AI profile can't be
reached, the owner's AI isn't used in its place.

If you host a service that keeps each person's own AI keys for several apps, set `AI_PROFILE_URL`
and `AI_PROFILE_TOKEN` and the app also uses the signed-in person's keys from there. Keys saved at
`/keys` are tried first and win for the same provider. `/keys` shows which providers come from the
profile. When the service can't be reached, the app uses a copy up to 10 minutes old, then only the
keys saved here; if those don't give an answer, the page says your profile couldn't be reached. On
the VPS the owner's profile can also give the app their own Claude, ChatGPT and Antigravity plans
(`ai-plans`, at `AI_PLANS_URL`), listed as "Your plans" and used only for them. See
[AI profiles](docs/self-hosting.md#6-ai-profiles-optional).

- `/today` shows the day's outfit. Once you have saved your settings, a pick is made at or after
  your morning time in your timezone, by a background job while the server runs or when you
  open the page, whichever comes first; a day that already has an outfit never gets a second
  one. If the server stops in the middle of a morning pick, it tries again about 15 minutes
  later; if nothing in your closet suits the morning, it tries again an hour later or as soon
  as your available items change. If your only keys are in an AI profile that can't be reached, it
  waits up to 30 minutes for it before the offline rules pick. Morning picks are only made for emails still in
  `ALLOWED_EMAILS` (or the `DEV_AUTH_EMAIL` user in development). **Pick today's outfit** picks
  on demand, **Re-pick** swaps it for a different one (keeping the occasion you gave unless you
  change it), and **Pick for a day** picks for up to 15 days ahead.
- **Wore this** confirms the outfit (from its day on) and **Undo worn** takes that back,
  **Skip this day** keeps it from counting as worn (also for a day with no outfit), and
  **Wore something else?** logs what you actually had on instead (up to 60 days back). A day
  logged as worn is never replaced by a pick; change it with **Wore something else?**.
  **Undo skip** puts a skipped pick back to picked, and an outfit you logged yourself back to worn.
- A pick is only saved if the day and the items it chose are unchanged when it finishes: if you
  skip the day, log it or move a chosen item to the laundry while your provider is answering,
  nothing is overwritten and the page asks you to pick again.
- `/with` picks from only the items you choose or type (like `outfit with`), and can save the
  result as the day's outfit.
- `/history` lists your picks, worn outfits and skipped days, 50 to a page, with totals for your
  whole history. Each outfit has a random URL, so another user's link answers 404.

In `/closet` you can:

- add an item by hand (name, category, warmth, formality, colors, waterproof, notes and the tag
  details). This never needs an AI key.
- add from a photo: upload up to 3 JPEG, PNG or WebP photos of the item and its tags. Your saved
  keys are tried in your fallback order (Anthropic, OpenAI, Gemini and OpenRouter keys can read
  photos; GitHub Copilot keys are skipped), and the answer goes through the same field checks as
  `outfit add`. You see the proposal as an editable form and nothing is saved until you press
  **Save to closet**; **Discard** deletes the upload. With no usable key, or when every provider
  fails, you get the same form empty, with the photo still attached. HEIC photos are refused with
  how to get a JPEG instead.
- open an item to edit its details, add notes, and set its status to `available`, `laundry`,
  `away` or `retired`, and mark everything in the laundry clean in one go.

In `/shop` (also `/shopping`) each user shops with their own closet, preferences and keys, using
the same code as `outfit shop`:

- **Shop in person**: give a budget and the stores you're going to (and, if you like, what you
  want and the style you're going for). You get a plan for what your closet is missing at those
  stores, checked like the CLI's (only the stores you named, only closet IDs, within the budget),
  with the offline rules taking over when no key answers. A pick whose pairings make one outfit
  with it is shown as **Wear it with**.
- **Found something?** In the session, describe a find with its price, add a JPEG, PNG or WebP
  photo of it or its tag, or both. You get a buy, maybe or skip verdict, checked against your
  closet, that weighs what you have left; anything over that is a skip. **I bought it** takes the
  price off the budget, and **Not bought after all** puts it back.
- **Shop online**: give a budget and what you want. Picks come from the stores for your saved
  country, through your keys' web search (Anthropic, OpenAI and Gemini keys can search). Every
  product link is checked before it is shown: a link off the store's own site is dropped, a dead
  page (404, 410 or a "not found" page) is replaced with a search on the store's site, and a live
  page on the store's site is kept. Untick **Find specific products** to get store searches only.
- Sessions, verdicts and find photos are kept per user, at random URLs, so another user's link
  answers 404. **Delete this shopping session** removes it and its photos.

In `/trips` (also `/pack`) each user plans trips with their own closet, preferences and keys,
using the same code as `outfit pack`:

- give where you're going, the first and last day (up to 31 days), your
  plans and, if you like, a style, and tick **Carry-on only** to pack light;
- the weather is the destination's forecast for days within Open-Meteo's 16-day horizon, and the
  median of the same dates over the last 5 years (from the Open-Meteo archive) for days beyond it,
  so a trip more than 16 days out is planned on typical weather, and the page says which it used;
- you get what to pack, what to wear on the way, an outfit for each day with its weather, and
  what your closet is missing for your plans. The model's answer is checked like the CLI's (only
  closet IDs, only trip days, everything worn is packed or worn on the way), with the offline
  rules taking over when no key answers;
- trips are kept per user at random URLs, so another user's trip link answers 404. Open a saved
  trip from the list to see it again, or **Delete this trip**.

In `/calendars` each user adds their own calendars, and every pick (on demand, re-pick, from
items with you, and the morning pick) reads that day's events from all of them, recurring ones
included. The outfit page lists the events it was picked for under **On your calendar**.

- **Connect Google Calendar** and **Connect Microsoft Outlook** send you to the provider's own
  sign-in page and ask only for read-only access: the `https://www.googleapis.com/auth/calendar.readonly`
  scope from Google, and `Calendars.Read` (plus `offline_access`, for a refresh token) from
  Microsoft. The flow uses PKCE and a one-time `state` that is stored for your account only and
  expires after 10 minutes, so a callback that was forged, reused, started by someone else or
  cancelled saves nothing. Access tokens are refreshed when they expire, and **Disconnect**
  deletes the saved tokens, so nothing more is imported. Google's are also revoked, unless another
  of your connections uses the same Google account (or the app can't tell), because Google would
  end that one too.
- A connected account starts with its main calendar only. **Choose calendars** lists every calendar
  in that account; tick up to 20, such as Classes or a team calendar, and picks read just those.
  If one of them later can't be read, or only partly, the pick says so and still uses the rest.
- Events you declined in a connected account are left out. An ICS link or file can't say which
  guest is you, so its events all count.
- Each connection is named after its account, such as "Google Calendar (me@example.com)", here,
  under **Choose calendars** and in pick notes. The address comes with the calendar list, so no
  further permission is asked for. A connection whose address isn't known shows when it was
  connected instead; earlier connections get theirs the next time you open this page or a pick
  reads them.
- **Add a private ICS link** takes the secret address your calendar publishes (`https://` or
  `webcal://`). **Upload a calendar file** takes an exported `.ics` file of up to 1 MB. Both are
  read with `icalendar` and `recurring-ical-events`; **Remove** stops imports.
- Links, uploaded files, OAuth tokens, account addresses and pick notes are encrypted at rest with `APP_SECRET_KEY`, bound to
  their owner. Pages show a link as its host followed by `••••••••` and tokens masked, and logs
  name at most the host.
- Event titles and places are written by whoever sent the invite, so they are cut to one short
  line each, shown escaped, and given to the model as untrusted data with no tools; the answer is
  still checked against your closet before it is saved.

To turn on the Connect buttons, register an OAuth app with each provider and set its client ID
and secret in `.env`:

- **Google**: in Google Cloud console, enable the Google Calendar API, configure the consent
  screen with the `calendar.readonly` scope, and create an OAuth client of type "Web
  application" with the redirect URI `https://app.example.com/oauth/google/callback`. Set
  `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. While the consent screen is in "Testing", Google
  ends each connection after 7 days; publish it to "In production" to keep them.
- **Microsoft**: in Microsoft Entra admin center, register an app for "Accounts in any
  organizational directory and personal Microsoft accounts", add the Web redirect URI
  `https://app.example.com/oauth/microsoft/callback`, add the delegated Microsoft Graph
  permission `Calendars.Read`, and create a client secret. Set `MICROSOFT_CLIENT_ID` and
  `MICROSOFT_CLIENT_SECRET` (and `MICROSOFT_TENANT` to limit sign-ins to one tenant).
- Set `APP_BASE_URL=https://app.example.com` so the redirect URIs use your public address. The
  callbacks sit behind Cloudflare Access like every other route.

Each user's closet and photos live in their own folder under `OUTFIT_WEB_DATA` (default
`data/web`), separate from the CLI's `data/`. Item pages and photos use random URLs and are only
served to their owner after the Access check, so another user's link answers 404.

```bash
uv run outfit web                      # APP_HOST/APP_PORT, default 127.0.0.1:8000
uv run outfit web --host 0.0.0.0 --port 8080
```

It refuses to start unless `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `ALLOWED_EMAILS` and
`APP_SECRET_KEY` are set (see `.env.example`). Every request, including the stylesheet and
`/health`, must carry a valid `Cf-Access-Jwt-Assertion` from your Access team for an allowed email
(or, for a service token, an allowed `common_name` in `ALLOWED_SERVICE_TOKENS`); anything else gets
a plain 403. Forms carry a CSRF token and must be posted from the same site. To try it locally
without Access, set `APP_ENV=development` and `DEV_AUTH_EMAIL=you@example.com`: every request is
then signed in as that address, with a warning at startup. Never do that on a reachable server.

#### Self-hosting

[docs/self-hosting.md](docs/self-hosting.md) walks through running `outfit web` for real:

- building the image locally with Docker Compose, creating `.env` from `.env.example`, and
  checking that `docker compose ps` shows the `app` service `(healthy)`;
- a Cloudflare Tunnel whose public hostname `app.example.com` points at `http://app:<APP_PORT>`,
  and a Cloudflare Access application with `CF_ACCESS_TEAM_DOMAIN=https://<team>.cloudflareaccess.com`,
  `CF_ACCESS_AUD`, `ALLOWED_EMAILS` and `TUNNEL_TOKEN`;
- allowlisted email one-time PIN sign-in, and optional TOTP MFA at an MFA-capable Access identity
  provider (enrollment, recovery codes, disablement, the MFA challenge on later sign-ins, and
  keeping MFA-enrolled users out of PIN-only access);
- the read-only Google (`calendar.readonly`) and Microsoft Outlook (`Calendars.Read`) OAuth apps;
- optional AI profiles, so each person's own AI keys can come from a service you host;
- keeping user data on the named volume across container recreation, and backing it up and
  restoring it together with `APP_SECRET_KEY`.

### Options

- `--date 2026-11-24` / `--date tomorrow` on `today`, `with`, `wore` and `skip`
- `--zip 10001` to use another postal code's or place's weather for one run
- `--style "dark academia"` on `today`, `with`, `pack` and `shop` to aim for a look. Weather, formal
  events and item notes still come first. On `today` it picks again, unless the day is already
  logged as worn (add `--new` to replace it). For a style you always want, use `OUTFIT_PROFILE`.
- `--no-llm` to use only the offline rules

## How it decides

The model gets the day's weather (feels-like range, rain chance, wind and UV over the hours
you're out, stretched to cover your first and last events), each event with the weather at its
start, your recent outfits, and your available items with warmth (1-5), formality (1-5),
waterproofing, notes and when each was last worn. It must answer with IDs from that list and a
complete outfit; an invalid answer is sent back once with the reason, then the rules take over.

The offline rules match warmth to the feels-like temperature (erring warm when it's cold),
formality to the day (interview > work > class > free day), prefer waterproof outerwear and
shoes in rain or snow, add a layer below 62°F and outerwear below 50°F or in rain, skip any top
worn in the last 3 days and any top-and-bottom pair from the last 2 weeks, and pack gym clothes
when the calendar has a workout. For `--style` they know common styles (preppy, streetwear,
minimalist...) and match your words against item names, colors and materials; if nothing
matches, they say so and pick without it.

## Configuration

All settings are in `.env` (see `.env.example`): `OUTFIT_ZIP`, `OUTFIT_COUNTRY`, `OUTFIT_UNITS`,
`OUTFIT_CLOCK` (`12` or `24`, default `12`), `OUTFIT_STORES` and `OUTFIT_CURRENCY` (your own
stores and currency for `outfit shop`),
`OUTFIT_CALENDARS` (comma-separated), `OUTFIT_LLM` (backend order, optional `name:model`),
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `OUTFIT_PROFILE` (a line about your
style), `OUTFIT_DAY` (hours you're out, default `7-22`), `OUTFIT_TZ` (set it on a server that runs
in UTC), `OUTFIT_NTFY_TOPIC`, `OUTFIT_NTFY_SERVER`, `OUTFIT_SERVE_TOKEN` (signs in to
`outfit serve`), `OUTFIT_SERVE_CERT` and `OUTFIT_SERVE_KEY` (HTTPS for `outfit serve`) and
`OUTFIT_DATA` (default `data/`). To keep `.env` and `data/` somewhere other than this folder, set
`OUTFIT_HOME` or pass `outfit --home <folder> ...`; `outfit schedule` includes it in the job.
`outfit web` reads `APP_ENV`, `APP_HOST`, `APP_PORT`, `APP_SECRET_KEY`, `CF_ACCESS_TEAM_DOMAIN`,
`CF_ACCESS_AUD`, `ALLOWED_EMAILS`, `ALLOWED_SERVICE_TOKENS`, `DEV_AUTH_EMAIL` and the optional
`AI_PROFILE_URL`, `AI_PROFILE_TOKEN`, `AI_PROFILE_PAGE` and `AI_PLANS_URL` (see
[In a browser](#in-a-browser-early)).

### Outside the US

```env
OUTFIT_ZIP=10115
OUTFIT_COUNTRY=DE
OUTFIT_UNITS=metric
OUTFIT_CLOCK=24
```

`OUTFIT_UNITS=metric` shows °C, km/h, mm and cm in `today`, `with`, `pack`, `check` and phone
notifications, and tells the model which units it's reading. The offline rules work in one
internal unit, so the same real temperature gets the same pick either way. `OUTFIT_CLOCK=24`
labels the weather's hours `08:00` instead of `8am`; it's separate from `OUTFIT_UNITS` because not
everyone who uses metric uses a 24-hour clock. Calendar times are always 24-hour.

`OUTFIT_COUNTRY` is a two-letter code (`UK` also works for `GB`). It also picks the shopping
stores and currency (see [Going shopping](#going-shopping)). Postal codes go to
[Zippopotam.us](https://zippopotam.us) (about 60 countries), then the Open-Meteo place search,
then OpenStreetMap's [Nominatim](https://nominatim.org), which knows codes the other two don't,
such as Irish Eircodes (`D02 X285`) and Singapore codes (`018956`). None needs a key, and the
answer is cached, so each code is looked up once. Zippopotam has only the first part of codes
for the UK, Canada and the Netherlands, so `SW1A 1AA` gives the weather for the `SW1A` area. If
no source knows a code, use a town name such as `Dublin, Ireland` instead, which works from any
country.

## How it was built

Most of this code was written by AI coding agents (Claude Code, and agents dispatched by
[model-switchboard](https://github.com/grffn9/model-switchboard)) working from GitHub issues.
Each issue states the change and its acceptance criteria, and each change landed as a pull
request that CI tested on Windows, macOS and Linux. The rules every agent follows are in
[AGENTS.md](AGENTS.md).

The web app started from [CHARTER.md](CHARTER.md), a one-page spec of what to build and what not
to. The end-to-end checks in `acceptance/` were written from it before any web code, and every
web feature had to pass them.

## Develop

```bash
uv run pytest
uv run pytest acceptance/   # end-to-end checks from CHARTER.md
uv run ruff check . && uv run ruff format --check .
```

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the tests on
Windows, macOS and Linux and the lint and format checks on every pull request and every push to
`main`. It needs no secrets and makes no network calls beyond installing dependencies.

Weather data by [Open-Meteo.com](https://open-meteo.com) (CC BY 4.0, free for non-commercial
use); postal code lookup by [Zippopotam.us](https://zippopotam.us) and
[Nominatim](https://nominatim.org) (data © [OpenStreetMap](https://www.openstreetmap.org/copyright)
contributors, ODbL); place search by GeoNames.

## License

[MIT](LICENSE). Weather and place data come from the services credited above, under their own terms.
