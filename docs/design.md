# Design

The web app should look like a mature consumer product: neutral surfaces, near-black type and
buttons, white panels with generous space, and the clothes as the only strong color. Its own mark
is the garment tag, which stands in for every item, so it works before anyone has added a photo.

## Where things live

| What | Where |
| --- | --- |
| Tokens: color, type, spacing, shape, depth, motion | `src/outfit_agent/static/tokens.css` |
| Web app stylesheet | `src/outfit_agent/static/app.css` |
| Fonts and their licenses, favicon | `src/outfit_agent/static/fonts/`, `static/icon.svg` |
| Mark, item pictures and tiles, item facts, dates, the 403/404 styles | `src/outfit_agent/theme.py` |
| Page shell, navigation and its icons | `Pages.render` and `ICONS` in `src/outfit_agent/web.py` |
| Home page | `src/outfit_agent/web_home.py` |
| `outfit serve` styles (same tokens, system fonts) | `CSS` in `src/outfit_agent/serve.py` |

Fonts are [Archivo](https://github.com/Omnibus-Type/Archivo) (variable weight and width) and
[IBM Plex Mono](https://github.com/IBM/plex), both under the SIL Open Font License 1.1. They are the
Latin files from `@fontsource-variable/archivo` 5.3.1 and `@fontsource/ibm-plex-mono` 5.3.2, and the
app serves them itself because its security policy blocks other origins. Other scripts fall back to
the system font.

## Rules for new pages

- **Tokens only.** No hex colors, font sizes or spacing values outside `tokens.css`, except the
  garment colors in `theme.py` and the favicon. Change both the light and the dark value.
- **Color has a job.** Buttons are `--action` (ink). Indigo (`--accent`) marks links, focus and
  selection. Green, amber and red mean success, warning and error, and always come with words.
- **Start with a page head.** `.page-head` holds the `<h1>`, one line of context and at most one
  main action. A page below another starts with a `.crumb` link back.
- **One solid button per section**, for its main action. Others are `.secondary`; destructive ones
  are `.danger`.
- **Sections are panels.** Use `<section class="card">` with an `<h2>` first, or a `.card-head`
  with the `<h2>` and one line of help. On desktop the heading moves to a side column.
- **Fold away what is rarely needed.** `<details class="card">` with an `<h2>` and a `.muted` line
  in its `<summary>`, and the content in `.fold`. Deleting a whole trip or session goes in one, so
  it takes two steps. Open it when it has an error to show.
- **Lists are ruled rows** inside a panel: `.item-list` with `.item-row`, `.key-list` with
  `.key-item`, or `.rows`. The closet grid is `.rack`, grouped by category.
- **Items show their tag.** Use `theme.tag(item)`, `item_tiles` for an outfit or `thumbs` for a
  small row. Tags are decorative, so always print the names too. Unknown color names get a hatched
  tag; add common ones to `COLORS`.
- **Say it in words.** Describe items with `theme.facts` and dates with `theme.day_text`, not
  `items.describe` (that is for prompts) or a bare ISO date.
- **Choosing items** uses the checkbox `.picker`, never a multiple `<select>`.
- **Badges** (`.badge`) are for a state worth noticing, not for the normal one.
- **Forms**: every control has a `<label>`. Pair short fields with `.fields` and `.field`
  (`.field.wide` spans both columns).
- **No inline styles or scripts.** The page policy blocks them, and everything must work without
  JavaScript. SVG attributes are fine.
- **Check** 320px, 375px and 1280px widths in light and dark, keyboard focus, text contrast of at
  least 4.5:1 and 44px tap targets. Motion stays inside `prefers-reduced-motion: no-preference`.
