# Self-hosting `outfit web`

This guide runs the browser app on your own machine or server with Docker Compose, puts it on the
internet through a Cloudflare Tunnel, and lets Cloudflare Access decide who signs in. Nothing
listens on a public port: the only way in is `https://app.example.com` through Cloudflare.

```text
browser ──HTTPS──> Cloudflare Access (PIN or MFA sign-in) ──> Cloudflare Tunnel
                                                                  │
          your host, private Compose network                      ▼
          ┌──────────────────────────────────────────────────────────────┐
          │  cloudflared  ──http://app:<APP_PORT>──>  app (outfit web)   │
          │                                             │                │
          │                                    named volume (user data)  │
          └──────────────────────────────────────────────────────────────┘
```

Throughout, `app.example.com` stands for the hostname you choose, `<team>` for your Cloudflare
Zero Trust team name and `<APP_PORT>` for the port in `.env` (default `8000`). Replace them with
your own values; never paste real tokens, secrets or calendar links into files you commit.

Contents:

1. [Build and run the containers](#1-build-and-run-the-containers)
2. [Create the Cloudflare Tunnel](#2-create-the-cloudflare-tunnel)
3. [Put Cloudflare Access in front](#3-put-cloudflare-access-in-front)
4. [Sign-in: email PIN and optional TOTP MFA](#4-sign-in-email-pin-and-optional-totp-mfa)
5. [Read-only calendar OAuth (optional)](#5-read-only-calendar-oauth-optional)
6. [AI profiles (optional)](#6-ai-profiles-optional)
7. [Keep data across container recreation](#7-keep-data-across-container-recreation)
8. [Back up and restore](#8-back-up-and-restore)

## 1. Build and run the containers

You need Docker with the Compose plugin (`docker compose version` should answer) and two
checkouts side by side, because the image build copies the sibling `model-backends` repo for web
AI:

```text
~/dev/outfit-agent      (this repo; C:\dev\outfit-agent on Windows)
~/dev/model-backends
```

### Create `.env` from `.env.example`

Copy the example and fill it in. `.env` is gitignored and kept out of the image build.

```bash
cp .env.example .env              # macOS / Linux
```

```powershell
Copy-Item .env.example .env       # Windows PowerShell
```

The container needs at least these values:

| Variable | What to put there |
| --- | --- |
| `APP_SECRET_KEY` | 32+ random characters: `uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`. It encrypts saved API keys, ICS links and OAuth tokens, so keep a copy (see [backups](#8-back-up-and-restore)). |
| `APP_PORT` | The port the app listens on inside the private network, default `8000`. The tunnel target uses it. |
| `APP_HOST` | `0.0.0.0`, or delete the line so the image default applies. With `127.0.0.1` the app only listens inside its own container and neither the tunnel nor the health check can reach it. |
| `CF_ACCESS_TEAM_DOMAIN` | `https://<team>.cloudflareaccess.com` ([step 3](#3-put-cloudflare-access-in-front)) |
| `CF_ACCESS_AUD` | The Access application's Audience (AUD) tag ([step 3](#3-put-cloudflare-access-in-front)) |
| `ALLOWED_EMAILS` | Comma-separated emails that may use the app, e.g. `you@example.com,partner@example.com` |
| `TUNNEL_TOKEN` | The tunnel's token ([step 2](#2-create-the-cloudflare-tunnel)) |

`APP_ENV=production` is set directly in `compose.yaml`, so the app refuses to start if
`CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `ALLOWED_EMAILS` or `APP_SECRET_KEY` is missing or
blank. `DEV_AUTH_EMAIL` is ignored in production; don't set it on a server. The calendar
variables (`GOOGLE_*`, `MICROSOFT_*`, `APP_BASE_URL`) are optional and covered in
[step 5](#5-read-only-calendar-oauth-optional), and `AI_PROFILE_*` in
[step 6](#6-ai-profiles-optional).

### Build the image locally

```bash
docker compose config --quiet     # checks compose.yaml and .env; prints nothing when fine
docker compose build
docker compose up -d
```

The image is built on your machine from pinned base images; nothing is pulled from a registry
except those bases and the pinned `cloudflared` image. Compose publishes no host ports, so you
won't see the app on `localhost`. That is on purpose: reach it through the tunnel.

### The published image

Every merge to `main` also builds this image and publishes `ghcr.io/grffn9/outfit-agent:main`,
plus `:sha-<commit>` for that commit (`.github/workflows/image.yml`; pull requests build it
without publishing). It takes the provider catalog from the `model-backends` commit set in
`MODEL_BACKENDS_REF` there, so move that forward when outfit-agent needs a newer catalog. The VPS
runs the published image from [grffn9/vps-infra](https://github.com/grffn9/vps-infra), whose
deploy timer pulls `:main` every few minutes. Its service there mirrors the `app` service in
`compose.yaml`: when you change one, change the other. To roll back, pin vps-infra to an earlier
`:sha-` tag.

### Verify container health

```bash
docker compose ps
```

The `app` service should show `Up ... (healthy)` within a minute, and `cloudflared` starts only
after that. To ask Docker directly:

```bash
docker inspect --format "{{.State.Health.Status}}" $(docker compose ps -q app)
```

`healthy` means the app answered HTTP inside the container. The health check accepts any HTTP
response, because `/health` itself sits behind the Access check and answers 403 to a request
without a Cloudflare token. `starting` means wait a little; `unhealthy` means look at the logs:

```bash
docker compose logs app           # startup errors name the missing setting, never its value
docker compose logs cloudflared   # "Registered tunnel connection" means the tunnel is up
```

The most common startup failures are a blank Access variable in `.env`, a short
`APP_SECRET_KEY`, or `APP_HOST=127.0.0.1`.

## 2. Create the Cloudflare Tunnel

In the [Cloudflare Zero Trust dashboard](https://one.dash.cloudflare.com/):

1. Go to **Networks > Tunnels > Create a tunnel**, choose **Cloudflared** and name it, e.g.
   `outfit-agent`.
2. On the install page, copy only the token (the long string after `--token`) into `.env` as
   `TUNNEL_TOKEN=`. You don't need to install anything else; the `cloudflared` container runs
   `tunnel --no-autoupdate run` with that token.
3. Add a **public hostname**: subdomain `app`, domain `example.com` (so `app.example.com`), and
   the service:

   ```text
   Type: HTTP
   URL:  app:<APP_PORT>          (with the default port: http://app:8000)
   ```

   The tunnel target is `http://app:<APP_PORT>`: `app` is the Compose service name on the
   private network, and plain HTTP is fine because the hop never leaves that network.
4. Run `docker compose up -d` again so `cloudflared` picks up the token, and check the tunnel
   shows **Healthy** in the dashboard.

Don't open the hostname yet: until step 3 is done, every request gets the app's 403.

## 3. Put Cloudflare Access in front

1. Find your team domain under **Settings > Custom Pages** (or the team name you picked when you
   set up Zero Trust). Set:

   ```env
   CF_ACCESS_TEAM_DOMAIN=https://<team>.cloudflareaccess.com
   ```

2. Go to **Access > Applications > Add an application > Self-hosted**. Name it, set the
   application domain to `app.example.com` (no path, so every route is covered, including
   `/health`, the stylesheet and `/oauth/.../callback`), and pick the login methods from
   [step 4](#4-sign-in-email-pin-and-optional-totp-mfa).
3. Add the policies from step 4, then save.
4. Open the application again and copy its **Application Audience (AUD) Tag** into `.env`:

   ```env
   CF_ACCESS_AUD=<the AUD tag>
   ALLOWED_EMAILS=you@example.com,partner@example.com
   ```

5. Restart with `docker compose up -d` and open `https://app.example.com`.

The app checks Access's work itself. It reads only the `Cf-Access-Jwt-Assertion` header, verifies
its RS256 signature against `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`, and checks
the issuer, the audience (`CF_ACCESS_AUD`) and the token's times. Then the email must be in
`ALLOWED_EMAILS`. So the Access policy and `ALLOWED_EMAILS` should list the same people: someone
the policy lets through but `ALLOWED_EMAILS` doesn't name gets a plain 403. To remove someone,
take them out of both, and restart the app.

For a monitor or script, create a service token under **Access > Service Auth**, add a
**Service Auth** policy for it, and put its common name in `ALLOWED_SERVICE_TOKENS`.

Signing out ends the Access session at `https://app.example.com/cdn-cgi/access/logout` (the
app's **Sign out** link goes there).

## 4. Sign-in: email PIN and optional TOTP MFA

The app has no passwords, signup or login sessions of its own. Cloudflare Access does all of
the sign-in, and the app never sees a PIN or a TOTP secret. Two ways in are supported:

- **Email one-time PIN** for allowlisted addresses. Access emails a short code; whoever can read
  that inbox can sign in.
- **TOTP MFA**, optional per person, through an identity provider (IdP) that supports
  authenticator-app codes. Cloudflare's own one-time PIN can't do TOTP, so this needs an IdP such
  as Okta, Microsoft Entra ID, Google Workspace, Keycloak or authentik, connected as an OIDC or
  SAML login method.

### Allowlisted email PIN sign-in

1. In Zero Trust, go to **Settings > Authentication > Login methods > Add new > One-time PIN**.
2. On the `app.example.com` application, tick **One-time PIN** under login methods.
3. Add an **Allow** policy named `PIN users`:
   - **Include**: Emails, listing exactly the addresses also in `ALLOWED_EMAILS`.
   - **Require**: Login Methods, `One-time PIN`.
   - **Exclude**: the `MFA enrolled` group (below), once you have one.

A visitor types their email, Access sends a code only if a policy could admit that address, and
the code works once for about 10 minutes. Anyone not on the list never gets a code.

### Optional TOTP MFA at your identity provider

Set up the IdP once:

1. Add it under **Settings > Authentication > Login methods** (OIDC, SAML, or the built-in Okta,
   Entra ID or Google Workspace connectors) and use **Test** to check it signs you in.
2. Tick it as a login method on the `app.example.com` application, next to One-time PIN.
3. In the IdP, turn on TOTP (authenticator app) as an MFA factor and make it return an
   authentication-method claim (`amr` containing `mfa` or `otp`) after a TOTP challenge. Most
   IdPs do this by default; check the token from Access's **Test** button if unsure.

Then, for each person who wants MFA:

- **Enrollment**: the user signs in to the IdP's own account page, adds an authenticator app
  (scans the QR code with Google Authenticator, 1Password, Aegis or similar) and confirms with a
  first code. Admins can instead mark TOTP setup as a required action so it's asked at the next
  IdP sign-in.
- **Recovery codes**: right after enrolling, the user generates the IdP's one-time recovery
  codes and stores them offline (a password manager or paper). Each code replaces one TOTP code
  if the phone is lost. When they run low or may have leaked, generate a new set, which voids the
  old one. If the IdP has no self-service recovery codes, an admin resets the factor after
  checking the person's identity some other way.
- **Requiring the challenge on later sign-ins**: in the IdP, make MFA required (not "remember
  this device forever") for enrolled users of this app. On the Cloudflare side, add the user to
  the `MFA enrolled` group (next section) so Access accepts them only through the IdP with MFA.
  From then on every new Access session for that person asks for a TOTP code; the session
  length set on the Access application decides how often that is.
- **Disablement**: the user (or an admin, e.g. after a lost phone with no recovery codes)
  removes the authenticator from the IdP account page, which also voids its recovery codes. If
  they should keep MFA, they enroll a new authenticator straight away. If they are going back to
  PIN-only, remove them from the `MFA enrolled` group too; until you do, Access keeps refusing
  them, which fails safe.

### Exclude MFA-enrolled users from PIN-only access

If someone enrolled in MFA could still sign in with an emailed PIN, their TOTP would protect
nothing, because anyone with their inbox would get in. So keep two lists in Access:

1. **Access > Access Groups > Add a group** named `MFA enrolled`, including the emails of
   everyone with TOTP set up.
2. Add an **Allow** policy named `MFA users` on the application:
   - **Include**: Access Group `MFA enrolled`.
   - **Require**: Login Methods, your IdP, **and** Authentication Method `mfa`.
3. On the `PIN users` policy, add **Exclude**: Access Group `MFA enrolled`.

| Who | Signs in with | Result |
| --- | --- | --- |
| In `ALLOWED_EMAILS`, not in `MFA enrolled` | One-time PIN | Allowed by `PIN users` |
| In `MFA enrolled` | IdP with TOTP | Allowed by `MFA users` |
| In `MFA enrolled` | One-time PIN | Denied: excluded from `PIN users`, wrong login method for `MFA users` |
| In `MFA enrolled` | IdP without an MFA challenge | Denied: no `mfa` authentication method |
| Not allowlisted | Anything | Denied by Access, and by the app's own `ALLOWED_EMAILS` check |

Use Access's **Test policies** button with an enrolled and a PIN-only email to check the table
holds before telling people the app is ready.

## 5. Read-only calendar OAuth (optional)

Users can always add a private ICS link or upload a `.ics` file. The **Connect Google Calendar**
and **Connect Microsoft Outlook** buttons appear only once you register an OAuth app with that
provider. Both ask for read-only access and nothing else; the app never writes to a calendar.

First set the public address used to build the redirect URIs:

```env
APP_BASE_URL=https://app.example.com
```

The callbacks are `https://app.example.com/oauth/google/callback` and
`https://app.example.com/oauth/microsoft/callback`. They sit behind Cloudflare Access like every
other route, so only a signed-in user's browser can reach them.

### Google (`calendar.readonly`)

1. In [Google Cloud console](https://console.cloud.google.com/), create or pick a project and
   enable the **Google Calendar API**.
2. Under **Google Auth Platform > Branding / Audience** (the OAuth consent screen), choose
   **External**, fill in the app name and support email, and, while the app is in testing, add
   each user's Google address as a test user.
3. Under **Data Access**, add only the scope
   `https://www.googleapis.com/auth/calendar.readonly`.
4. Under **Clients > Create client**, choose **Web application** and add the authorized redirect
   URI `https://app.example.com/oauth/google/callback`.
5. Put the client ID and secret in `.env`:

   ```env
   GOOGLE_CLIENT_ID=<client id>.apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=<client secret>
   ```

> **Connections end after 7 days while the app is in "Testing".** Google expires the refresh
> tokens of an External app in that state, so everyone has to connect again each week. To stop
> that, choose **Publish app** under **Google Auth Platform > Audience** so the status reads
> **In production**, then disconnect and connect each account once more. Until Google verifies the
> app, people see a "Google hasn't verified this app" page when they connect (**Advanced** lets
> them continue) and at most 100 people can connect. The 7-day limit is only for External apps, so
> an **Internal** app, open just to your own Google Workspace organization, doesn't have it. See
> Google's [Manage App Audience](https://support.google.com/cloud/answer/15549945).

### Microsoft Outlook (`Calendars.Read`)

1. In [Microsoft Entra admin center](https://entra.microsoft.com/), go to **App registrations >
   New registration**.
2. Supported account types: **Accounts in any organizational directory and personal Microsoft
   accounts** (or a single tenant, if only your organization's accounts will connect).
3. Redirect URI: platform **Web**, `https://app.example.com/oauth/microsoft/callback`.
4. Under **API permissions > Add a permission > Microsoft Graph > Delegated permissions**, add
   `Calendars.Read` (the app also requests `offline_access` to get a refresh token). Remove
   anything else, such as `Calendars.ReadWrite`.
5. Under **Certificates & secrets > New client secret**, create a secret and copy its **Value**
   once; note when it expires and replace it before then.
6. Put them in `.env`:

   ```env
   MICROSOFT_CLIENT_ID=<application (client) id>
   MICROSOFT_CLIENT_SECRET=<client secret value>
   # MICROSOFT_TENANT=common     (or organizations, consumers, or one tenant's ID)
   ```

Set both halves of a pair or neither: setting only one stops startup. Restart with
`docker compose up -d`. Tokens users connect are encrypted with `APP_SECRET_KEY` in their own
database on the named volume, and **Disconnect** on `/calendars` deletes them (Google's are also
revoked, unless another of the person's connections uses, or may use, the same Google account).

## 6. AI profiles (optional)

Skip this unless you run several apps for the same people. Each person can always save their own
AI keys at `/keys`. If you also host a service that keeps those keys in one place, the app can ask
it for the signed-in person's keys, so they enter them once. The keys are still each person's own;
the app never uses a key of yours for someone else.

```env
AI_PROFILE_URL=http://profiles.example.com:8091
AI_PROFILE_TOKEN=<the token your service gave this app>
AI_PROFILE_PAGE=https://home.example.com/profile
```

Both `AI_PROFILE_URL` and `AI_PROFILE_TOKEN` must be set, or profiles stay off.
`AI_PROFILE_PAGE` is optional: it adds a link on `/keys` to the page where people edit their
profile. The `app` container must be able to reach the address. Plain `http` is fine on a private
network; use `https` anywhere else, because the reply contains keys.

The app sends one request, with an address Cloudflare Access verified:

```text
POST <AI_PROFILE_URL>/v1/ai
Authorization: Bearer <AI_PROFILE_TOKEN>
Content-Type: application/json

{"email": "you@example.com"}
```

and expects a 200 with the person's keys in the order to try them. Provider names are the ones
`/keys` lists: `anthropic`, `openai`, `gemini`, `openrouter`, plus `plans` (below).

```json
{
  "version": 1,
  "connections": [{ "provider": "anthropic", "env": "ANTHROPIC_API_KEY", "key": "<key>" }],
  "preferred": "anthropic"
}
```

Someone with no keys gets a 200 with an empty list. What the app does with the answer:

- Keys saved at `/keys` are tried first, in their order. The profile adds the providers that have
  no key there, each with its default model.
- Answers stay in memory for a minute and are never written to disk or a log.
- Any other status, a bad reply or 3 seconds without an answer counts as an outage. The app then
  uses its last copy if that is at most 10 minutes old, otherwise only the keys saved at `/keys`.
  If those don't give an answer, the page says the profile couldn't be reached. A morning pick with no other key waits up to
  30 minutes before the offline rules make it.

### The owner's plans

On the VPS, `grffn9/vps-infra` also runs `ai-plans`, which serves the owner's own Claude, ChatGPT
and Antigravity plans through an OpenAI-compatible API. For the owner only, the profile adds:

```json
{ "provider": "plans", "env": "AI_PLANS_KEY", "key": "plans.<…>.<64 hex digits>" }
```

The key is a token that works for a few hours. The app uses it like any other profile key, in the
profile's order, as the Bearer key for `POST <AI_PLANS_URL>/chat/completions` with model `plans`
(`AI_PLANS_URL` defaults to `http://ai-plans:8092/v1`). `/keys` lists it as "Your plans"; it can't
be saved there. It is only ever used for the person whose profile gave it, never as the server's
shared AI. ai-plans refuses a photo when no plan can read it, and the app then tries the person's
next key, or asks them to fill in the details.

## 7. Keep data across container recreation

Everything users save (closets, photos, outfits and history, trips, shopping sessions,
preferences, encrypted keys, calendar sources and tokens) lives under `OUTFIT_WEB_DATA` inside the
container, which `compose.yaml` mounts from a named volume. Containers can be thrown away; the
volume stays.

Find the volume's real name (Compose prefixes it with the project, usually the folder name):

```bash
docker compose config --volumes   # the volume key in compose.yaml
docker volume ls                  # the full name, e.g. outfit-agent_<key>
```

These keep the data:

```bash
docker compose up -d --force-recreate   # new containers, same volume
docker compose down && docker compose up -d
git pull && docker compose build && docker compose up -d   # upgrade
```

These delete it, so only run them after a [backup](#8-back-up-and-restore):

```bash
docker compose down -v            # -v removes named volumes
docker volume rm <volume>
docker volume prune -a            # removes every unused volume on the host
```

To check retention yourself, add an item with a photo, run
`docker compose up -d --force-recreate`, wait for `(healthy)`, and open `/closet`: the item and
its photo should still be there.

## 8. Back up and restore

A backup needs two things:

1. **The named volume**, which holds the per-user SQLite databases and files.
2. **`APP_SECRET_KEY` from `.env`.** Saved API keys, ICS links and OAuth tokens are encrypted
   with it. A volume restored with a different key keeps closets, photos and history, but every
   saved secret becomes unreadable and users have to enter them again. Keep `.env` (it also
   holds `TUNNEL_TOKEN` and the OAuth secrets) in a password manager or other encrypted place,
   not next to the volume archive in plain sight.

The commands below work in bash, zsh and PowerShell. Replace `<volume>` with the full name from
`docker volume ls`; `alpine:3.21` is only a throwaway helper with `tar`.

### Back up

Stop the app first so no SQLite write is half done, archive the volume, then start again:

```bash
docker compose stop app
docker run --rm -v <volume>:/data:ro -v "${PWD}/backups:/backup" alpine:3.21 tar czf /backup/outfit-web-2026-12-15.tgz -C /data .
docker compose start app
```

This writes `backups/outfit-web-2026-12-15.tgz` in the current folder (use the day's date). Copy
it somewhere off the host. The archive contains users' private data, so store it like `.env`.
The stop takes a few seconds; `cloudflared` keeps running and visitors see an error until the
app is healthy again.

### Restore

Restore into the same volume (or a fresh one with the same name) while the app is stopped. This
replaces everything in the volume with the archive:

```bash
docker compose stop app
docker run --rm -v <volume>:/data -v "${PWD}/backups:/backup:ro" alpine:3.21 sh -c "find /data -mindepth 1 -delete && tar xzf /backup/outfit-web-2026-12-15.tgz -C /data"
docker compose start app
```

Put the matching `APP_SECRET_KEY` back in `.env` before starting. Running as root, `tar` keeps
the files' original owner, which is the image's non-root user, so the app can write to them
again. If the logs show permission errors (for example after moving to an image with a
different user ID), check the ID with `docker compose run --rm --no-deps --entrypoint id app`
and fix ownership with
`docker run --rm -v <volume>:/data alpine:3.21 chown -R <uid>:<gid> /data`.

To move to a new host, copy the repo, `.env` and the archive over, run `docker compose build`
and `docker compose up -d` once so Compose creates the volume, then follow the restore steps.

### Without Docker

If you run `uv run outfit web` directly, the data is the `OUTFIT_WEB_DATA` folder (default
`data/web`). Stop the server, copy the folder, and keep `.env` with it in the same careful way.
The CLI's own closet in `data/` is separate; back it up the same way if you use the CLI too.
