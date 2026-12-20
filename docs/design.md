# Design: Swing tag

The web app looks like garment tags and stockroom labels: plain surfaces, ink rules, bold condensed
headlines, and monospaced IDs, dates and temperatures. It leans on data every item has (ID, colors,
fabric), so it works before anyone has added a photo.

References, for their design language only (never their logos, names, photos or copy):

- **Carhartt WIP**: large bold headings over small bold labels; square, unboxed product tiles.
- **Norse Projects**: small utility text and white space instead of boxes.
- **Teenage Engineering**: hairline grids with small catalog numbers.

## Where things live

| What | Where |
| --- | --- |
| Tokens: color, type, spacing, shape, motion | `src/outfit_agent/static/tokens.css` |
| Web app stylesheet | `src/outfit_agent/static/app.css` |
| Fonts and their licenses | `src/outfit_agent/static/fonts/` |
| Item pictures, color names, the 403/404 styles | `src/outfit_agent/theme.py` |
| Page shell and navigation | `Pages.render` in `src/outfit_agent/web.py` |
| `outfit serve` styles (same tokens, system fonts) | `CSS` in `src/outfit_agent/serve.py` |

Fonts are [Archivo](https://github.com/Omnibus-Type/Archivo) (variable weight and width) and
[IBM Plex Mono](https://github.com/IBM/plex), both under the SIL Open Font License 1.1. They are the
Latin files from `@fontsource-variable/archivo` 5.3.1 and `@fontsource/ibm-plex-mono` 5.3.2, and the
app serves them itself because its security policy blocks other origins. Other scripts fall back to
the system font.

## Rules for new pages

- **Tokens only.** No hex colors, font sizes or spacing values outside `tokens.css`, except the
  garment colors in `theme.py`. Change both the light and the dark value.
- **One accent.** Indigo marks the main action, links and the current page. Green, amber and red
  mean success, warning and error, and always come with words.
- **One solid button per section**, for its main action. Others are `.secondary`; destructive ones
  are `.danger`.
- **Rules, not boxes.** Wrap a section in `<section class="card">` with an `<h2>` first. It gets an
  ink rule, and on desktop the heading moves to a side column. Only notices (`.card.ok`, `.note`,
  `.err`) and `.empty` states have a full border. No shadows, gradients, pills or large radii.
- **Lists are ruled rows**: `.item-list` with `.item-row`, `.key-list` with `.key-item`, or `.rows`.
  The closet grid is `.rack`.
- **Items show their tag.** Use `theme.tag(item)`: the first photo, or a tag in the saved colors.
  It is decorative, so always print the name next to it. Unknown color names get a hatched tag;
  add common ones to `COLORS`.
- **Mono is for data**: `.code` for IDs, `.figure` for amounts, `.weather` for forecasts.
- **Forms**: every control has a `<label>`. Pair short fields with `.fields` and `.field`
  (`.field.wide` spans both columns).
- **Outfits are headlines.** On a page about one outfit, the `<h1>` is a `.kicker` and the summary
  is the large text (`.look`).
- **No inline styles or scripts.** The page policy blocks them, and everything must work without
  JavaScript. SVG `fill` attributes are fine.
- **Check** 320px, 375px and 1280px widths in light and dark, keyboard focus, text contrast of at
  least 4.5:1 and 44px tap targets. Motion stays inside `prefers-reduced-motion: no-preference`.
