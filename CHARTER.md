# Outfit Agent Charter

Add a private, multi-user web app to `outfit-agent`. Invited users can manage their closet from a phone or desktop, connect a calendar, set style and weather preferences, and use their own model provider. They can get a morning outfit, record what they wore, shop within a budget and pack for a trip.

## Non-goals

- Public signup, app-managed passwords or login sessions, public profiles, social feeds or sharing users’ data.
- Host-funded web AI, host LLM keys or CLIs, billing, usage metering, live store inventory, checkout, affiliate links or native mobile apps.
- Spending money, creating accounts or API keys, deploying a tunnel, changing a live dashboard or publishing anything. All acceptance checks run locally.

## Constraints

- Preserve the Python 3.12+ `uv` CLI, local SQLite and files in `data/`, Open-Meteo, `icalendar`/`recurring-ical-events`, CLI backend ordering and offline picks. Keep `today`, `wore`, `skip`, `history`, `add`, `items`, `show`, `note`, `edit`, `status`, `with`, `pack`, `shop`, `check`, `schedule` and private, token-protected `serve` working.
- Reuse `src/outfit_agent/` in a Python web backend with a responsive UI and per-user SQLite records and files on a named volume (assumed). Keep `clean_fields`, `check_answer`, `check_plan`, `check_plan_answer` and `check_verdict` on the corresponding model outputs. Calendar text is untrusted and gets no model tools.
- Use the sibling checkout `../model-backends` for web AI, including in the local image build. Expose its supported key-based providers, model choice and order (assumed). Encrypt user keys, private ICS URLs and calendar OAuth tokens at rest with an environment secret. Mask saved secrets, log at most the ICS host and protect browser writes against CSRF.
- Cloudflare Access owns identity. Document allowlisted email PIN sign-in and optional TOTP with enrollment, recovery codes and disablement at an MFA-capable Access identity provider (assumed). Enrolled users must complete that provider’s challenge on later sign-ins. Document how to exclude them from PIN-only access.
- Use one Access verification module on every web route, including assets, health checks and calendar callbacks. Read `Cf-Access-Jwt-Assertion`. Use a maintained JWT library, RS256 only, the team’s `/cdn-cgi/access/certs` keys, exact issuer, expected audience and time-claim checks with at most 60 seconds’ skew. Cache keys for one hour and refresh once on unknown `kid`, at most once per minute. Downstream code reads verified request identity.
- Ship a pinned, non-root, runtime-only app image listening on `0.0.0.0` inside the container. Default Compose uses a private bridge, no published ports or automatic override, and sets `APP_ENV=production` directly. Pinned `cloudflared` runs `tunnel --no-autoupdate run` with `TUNNEL_TOKEN` from the environment, waits for app health and restarts unless stopped. The internal health check accepts any HTTP response.
- Keep operator secrets in ignored `.env` and placeholders in `.env.example`. Use temporary data, `FakeChain`, fake providers, local RSA keys and mocked JWKS. Tests and CI use no live services, host credentials or user data.

## Done when

- An invitee with a valid Access assertion can open the app, see their verified email and sign out via `/cdn-cgi/access/logout`. `ALLOWED_EMAILS` ignores case and surrounding whitespace. A service assertion without email is accepted only for a `common_name` in `ALLOWED_SERVICE_TOKENS`.
- A visitor gets a generic 403 for a missing assertion, forged signature, disallowed algorithm, wrong issuer or audience, invalid token times or unlisted identity. A cookie or claimed-email header alone also fails. Logs give the failure category without credentials. Mock key rotation succeeds within the refresh limit.
- A self-hoster sees startup fail in production or with unset `APP_ENV` if `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` or `ALLOWED_EMAILS` is empty or missing. Only explicit development mode plus `DEV_AUTH_EMAIL` enables local identity, with a startup warning. Request input cannot enable it.
- Two users can save separate records. Substituting the other user’s ID or file URL on a read or write returns 403 or 404 for closet items, photos, outfits, history, settings, calendars, keys, trips and shopping sessions.
- A user can add, test, reorder, edit and remove provider/model keys. A fake provider receives only that user’s key. Stored keys are encrypted and saved values appear masked.
- A user can connect Google Calendar or Microsoft Outlook (assumed) through read-only OAuth, see recurring events used in picks and disconnect to stop imports. A mocked provider exercises consent, refresh, cancellation and rejection of a callback with mismatched state or user. Private ICS links and `.ics` uploads also work.
- A user can save and change a ZIP or city, style, fit and warmth preferences, colors and notes (assumed), then see those settings after reopening the app.
- A user can add an item manually or review, edit, save or cancel a proposal from JPEG, PNG or WebP item/tag photos. HEIC gets JPEG guidance. Manual entry works when models fail. Saved items support notes, edits and `available`, `laundry`, `away` or `retired` status.
- A user gets a pick at their configured local morning time (assumed), on demand or on re-pick. Clock, weather and event fixtures show that picks use available items, preferences and worn history, avoid repeats when alternatives fit and still work offline.
- A user can pick from named items only, confirm or override worn items, skip a day and see the result in history.
- An in-person shopper can enter a budget and stores, get a closet-gap plan and submit a text or photo find for a buy/skip verdict. An online shopper can enter a budget and wanted items and get style-matched products with checked links.
- A traveler can enter destination, dates, plans and carry-on preference and get a packing list, transit outfit, daily outfits and gaps using forecast weather or historical weather beyond 16 days.
- A self-hoster can build locally, verify container health and retain data after recreation. Setup docs show the tunnel target `http://app:<APP_PORT>` and Access configuration with `app.example.com` and `<team>` placeholders. Offline web acceptance tests pass alongside existing `pytest`, `ruff check` and `ruff format --check` CI on Windows, macOS and Linux.

## Decisions

- **How should #55 Add per-user web trip packing with forecast and climate weather go on? Its build handed the goal back to be refined, and it isn't built again until you answer.** Apply the regex instead of u
- **How should #55 Add per-user web trip packing with forecast and climate weather go on? Its build handed the goal back to be refined, and it isn't built again until you answer.** Builds can't change acceptance/, so take the acceptance-test edit out of #55. The bug is real: in acceptance/test_isolation_and_keys.py the ID regex runs on the full URL and can match part of 127.0.0.1. It should run on the parsed URL's path. That fix is a locked-test repair, not part of this build. Judge #55 on the app code, its offline tests, and the acceptance tests passing. If test_isolation_and_keys fails because of that regex, reply LOCKED TEST naming it instead of working around it.
