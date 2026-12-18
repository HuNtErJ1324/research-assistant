# Theme — based on justin-chae.org

The author's site, [justin-chae.org](https://justin-chae.org), uses the **Rosé Pine** palette with a
terminal aesthetic. The app matches it: dark by default (the site is dark-only), with **Rosé Pine Dawn** as
the light variant behind the theme toggle.

## Tokens
| token | dark (Rosé Pine, = site) | light (Rosé Pine Dawn) | use |
|---|---|---|---|
| `--bg` | `#191724` | `#faf4ed` | page background, `theme-color` |
| `--bg-raised` | `#1f1d2e` | `#fffaf3` | panels, cards, statusline, nav |
| `--bg-inset` | `#26233a` | `#f2e9e1` | inputs, inline code, hovered rows |
| `--text` | `#e0def4` | `#575279` | body text |
| `--subtle` | `#908caa` | `#797593` | secondary text (authors, dates) |
| `--muted` | `#6e6a86` | `#9893a5` | tertiary text, `> ` prompt prefix, underline color |
| `--border` | `#403d52` | `#dfdad9` | hairlines |
| `--border-bright` | `#524f67` | `#cecacd` | button borders, focus-adjacent |
| `--rose` | `#ebbcba` | `#d7827e` | headings, focus ring, selection, primary accent |
| `--iris` | `#c4a7e7` | `#907aa9` | links (hover: inverted — iris background, `--bg` text) |
| `--foam` | `#9ccfd8` | `#56949f` | success, "reading" |
| `--pine` | `#31748f` | `#286983` | block accent border, "to read" |
| `--gold` | `#f6c177` | `#ea9d34` | inline code, warnings, priority |
| `--love` | `#eb6f92` | `#b4637a` | errors, destructive, "down" feedback |

Status colours: inbox `--subtle`, to_read `--pine`, reading `--foam`, done `--iris`, archived `--muted`.

## Type
* Display (`--font-display`): `'Departure Mono', 'Nanum Gothic Coding', monospace` — headings, nav, labels,
  buttons, the statusline. Headings: normal weight, UPPERCASE, `letter-spacing: 0.08em`, colour `--rose`,
  prefixed with `> ` in `--muted` (`h2::before { content: '> ' }`).
* Body (`--font-body`): `'CommitMono Nerd Font', 'Nanum Gothic Coding', monospace`, `line-height: 1.75` for
  prose (abstracts, overviews, notes), tighter (1.4) in dense lists.
* Font files (OFL 1.1, the same files as the site): `frontend/public/fonts/{DepartureMono-Regular,
  CommitMonoNF-Regular,CommitMonoNF-Bold,CommitMonoNF-Italic}.woff2`, served from `/fonts/` with
  `font-display: swap`. Licences and sources: `frontend/public/fonts/README.md` and the `OFL-*.txt` files there.
* KaTeX math keeps its own fonts.

## Details
* `::selection` rose background / `--bg` text; `:focus-visible` 2px solid `--rose`, offset 2px.
* Links: iris, underline in `--muted` with `text-underline-offset: 3px`; hover inverts (iris bg, bg text,
  no underline). Buttons: transparent, 1px `--border-bright`, display font; hover/active rose; primary =
  rose border+text, hover filled rose with `--bg` text; destructive = love.
* `code`: `--bg-inset` bg, 1px `--border`, `--gold` text. `pre`/quoted blocks: `--bg-raised`, 1px border,
  3px left border `--pine`.
* Square corners (no or ≤2px radius), hairline borders instead of shadows, thin custom scrollbars
  (`--border-bright` thumb).
* **Statusline**: a fixed bottom bar (`--bg-raised`, top border) like the site's — on desktop it shows
  sync state, running jobs, next brief time and the signed-in tailnet user; on mobile the bottom tab bar
  takes its place (fold the status into a compact indicator).
