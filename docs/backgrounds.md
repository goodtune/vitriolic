# Backgrounds

`touchtechnology.common` serves an animated background of rising, softly blurred bubbles as an SVG image, for browser displays such as scoreboards and kiosks.
A theme names the seven colours it's drawn in, so a site can use its own colours without copying the artwork.

## The address

The routes live in `touchtechnology.common.urls`, which a project includes at its root:

```python
urlpatterns = [
    # ...
    path("", include("touchtechnology.common.urls")),
]
```

| Address | Name | Answer |
| --- | --- | --- |
| `/_backgrounds/<theme>.<revision>.svg` | `background` | the image, when the revision is current |
| `/_backgrounds/<theme>.svg` | `background-current` | a redirect to the current address |

The revision is the first 8 hex digits of a SHA-256 over the library version and the theme's palette.
A new release of the artwork, or a changed palette, gives a new address.

- The current address answers 200 with `Content-Type: image/svg+xml` and `Cache-Control: public, max-age=31536000, immutable`.
- A stale or missing revision answers 302 to the current address, with `Cache-Control: public, max-age=60`, so a screen whose page names an old address still gets the current picture.
- An unknown theme, or one that failed the system check, answers 404.

The view reads no session, sets no cookie, and touches neither the database nor `request.site`, so any host can serve it and a whole-site cache stores it once for everyone.
The underscore at the start of the prefix keeps a content page from shadowing it, because a slug made from a page title can't start with one.

Look up the current address and the fallback colour in Python:

```python
from touchtechnology.common.backgrounds import background_colour, background_url

background_url("green-gold")     # "/_backgrounds/green-gold.3f9a1c2b.svg"
background_colour("green-gold")  # "#0a3920", the theme's background_mid
```

Both raise `Http404` for an unknown or invalid theme.
All lookups go through `get_background_palette(theme)`, which returns only a validated palette.

## Using it on a page

Give the fallback colour first, so the page has the right colour before the image loads:

```css
body {
    background: #0a3920 url("/_backgrounds/green-gold.3f9a1c2b.svg") center / cover no-repeat;
}
```

The image is drawn on a 1920 by 1080 canvas with `preserveAspectRatio="xMidYMid slice"`, so it covers any screen shape, from 9:16 to 21:9, without stretching.
Every bubble starts below the canvas and leaves above it, glow included, so its restart is never seen.

The motion is CSS animation, not SMIL.
A viewer who asks for reduced motion (`prefers-reduced-motion: reduce`) sees a still picture.
Test this with the browser's own setting, such as Chromium's `--force-prefers-reduced-motion`: Chromium doesn't pass emulated media from its developer tools on to an image.

## Themes

A theme is a palette of seven colours.
`green-gold` is built in:

| Palette key | Custom property | `green-gold` |
| --- | --- | --- |
| `background_dark` | `--background-dark` | `#061b13` |
| `background_mid` | `--background-mid` | `#0a3920` |
| `background_light` | `--background-light` | `#087338` |
| `bubble_primary` | `--bubble-primary` | `#31de4b` |
| `bubble_secondary` | `--bubble-secondary` | `#a8f23c` |
| `bubble_accent` | `--bubble-accent` | `#f1dd2b` |
| `bubble_highlight` | `--bubble-highlight` | `#fff7a0` |

Add themes, or change `green-gold`, with a setting:

```python
TOUCHTECHNOLOGY_BACKGROUND_THEMES = {
    "navy-green": {
        "background_dark": "#001a33",
        "background_mid": "#002b55",
        "background_light": "#0b4f8a",
        "bubble_primary": "#1f9e5a",
        "bubble_secondary": "#5fd38d",
        "bubble_accent": "#e8f1f8",
        "bubble_highlight": "#ffffff",
    },
}
```

- A theme id contains only lowercase letters, digits and hyphens.
- A key a theme leaves out takes the `green-gold` value.
- Every colour must be exactly `#` and six hex digits, such as `#1f9e5a`.

### The system check

The check reports each mistake in the setting as an Error, and that theme answers 404:

| Id | Mistake |
| --- | --- |
| `touchtechnology.common.E002` | the setting isn't a mapping |
| `touchtechnology.common.E003` | a theme id has a character other than a lowercase letter, digit or hyphen |
| `touchtechnology.common.E004` | a palette isn't a mapping, or has a key that isn't one of the seven |
| `touchtechnology.common.E005` | a colour isn't of the form `#rrggbb` |

The check says nothing at all, not even a warning, when the setting is unset or valid.

## The class contract

The template is `touchtechnology/common/backgrounds/bubbles.svg`.
Its internal stylesheet sets the seven custom properties from the palette, and only these classes apply them:

| Class | Meaning |
| --- | --- |
| `.background` | the colour field behind everything, a gradient from dark through mid and light |
| `.background-glow` | a soft glow over the field |
| `.background-shade` | the vignette at the edges |
| `.layer` | a group of bubbles at one depth |
| `.bubble` | a soft bubble, filled with its colour's gradient |
| `.bubble-far`, `.bubble-mid`, `.bubble-near` | a bubble's depth |
| `.particle` | a small sharp sparkle, filled with its flat colour |
| `.background-dark` and the other six colour classes | the colour: on a gradient `stop` it sets `stop-color`, on a `.bubble` it picks the bubble's gradient, on a `.particle` or `.background-glow` it sets the fill |

Classes combine, for example `class="bubble bubble-near bubble-accent"`.
Opacity, size and motion are set apart from the colours, so a theme changes only the colours.
The image has no scripts and no external resources.
