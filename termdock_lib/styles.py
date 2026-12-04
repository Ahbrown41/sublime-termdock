"""Colour handling: palettes, style resolution and colour scheme generation.

No Sublime imports here so this module can be unit tested on its own.
"""

import re

ATTR_BOLD = 1
ATTR_FAINT = 2
ATTR_ITALIC = 4
ATTR_BLINK = 8
ATTR_REVERSE = 32
ATTR_CONCEAL = 64
ATTR_STRIKE = 128
ATTR_UNDERLINE = 256

BACKGROUND_SCOPE = "termdock.background"

_HEX = re.compile(r"^#([0-9a-fA-F]{6})([0-9a-fA-F]{2})?$")
_HEX3 = re.compile(r"^#([0-9a-fA-F])([0-9a-fA-F])([0-9a-fA-F])$")
_RGB = re.compile(r"^rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)")


def parse_color(value, fallback=None):
    """Return (r, g, b) for a CSS-ish colour string, or fallback."""
    if isinstance(value, str):
        value = value.strip()
        m = _HEX.match(value)
        if m:
            h = m.group(1)
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        m = _HEX3.match(value)
        if m:
            return tuple(int(c * 2, 16) for c in m.groups())
        m = _RGB.match(value)
        if m:
            return tuple(min(255, int(c)) for c in m.groups())
    return fallback


def to_hex(rgb):
    return "#%02x%02x%02x" % tuple(rgb)


def blend(a, b, t):
    """Mix colour a towards colour b by t (0..1)."""
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def luminance(rgb):
    return (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255.0


def nudge(rgb):
    """A colour one step away from rgb.

    Sublime draws a region whose background equals the view background as a
    solid block of the foreground colour, so region backgrounds must never
    match the global background exactly.
    """
    r, g, b = rgb
    return (r, g, b + 1 if b < 255 else b - 1)


class Palette(object):
    """Resolved colours for one terminal theme (all (r, g, b) tuples)."""

    def __init__(self, background, foreground, caret, selection, ansi):
        self.background = background
        self.foreground = foreground
        self.caret = caret
        self.selection = selection
        self.ansi = list(ansi)
        assert len(self.ansi) == 16

    def key(self):
        return (self.background, self.foreground, self.caret, self.selection, tuple(self.ansi))


# Used when a theme leaves colours out, and as the base for "auto".
_DARK_ANSI = [
    "#1d1f21", "#cc6666", "#b5bd68", "#f0c674", "#81a2be", "#b294bb", "#8abeb7", "#c5c8c6",
    "#666666", "#d54e53", "#b9ca4a", "#e7c547", "#7aa6da", "#c397d8", "#70c0b1", "#eaeaea",
]
_LIGHT_ANSI = [
    "#000000", "#c82829", "#718c00", "#b58900", "#4271ae", "#8959a8", "#3e999f", "#8e908c",
    "#666666", "#e45649", "#50a14f", "#c18401", "#4078f2", "#a626a4", "#0184bc", "#383a42",
]


def palette_from_theme(theme):
    """Build a Palette from a theme dict in the settings file."""
    bg = parse_color(theme.get("background"), (29, 31, 33))
    fg = parse_color(theme.get("foreground"), (197, 200, 198))
    base = _DARK_ANSI if luminance(bg) < 0.5 else _LIGHT_ANSI
    given = theme.get("ansi") or []
    ansi = []
    for i in range(16):
        value = given[i] if i < len(given) else None
        ansi.append(parse_color(value, parse_color(base[i])))
    return Palette(
        bg,
        fg,
        parse_color(theme.get("caret"), fg),
        parse_color(theme.get("selection"), blend(bg, fg, 0.25)),
        ansi,
    )


def palette_from_style(style):
    """Derive a Palette from Sublime's view.style() for the active colour scheme.

    The scheme's own accent colours (redish, greenish, ...) become the ANSI
    palette, so the terminal matches whatever scheme the editor is using.
    """
    style = style or {}
    bg = parse_color(style.get("background"), (29, 31, 33))
    fg = parse_color(style.get("foreground"), (197, 200, 198))
    dark = luminance(bg) < 0.5
    base = [parse_color(c) for c in (_DARK_ANSI if dark else _LIGHT_ANSI)]

    def accent(name, index, *alternates):
        for key in (name,) + alternates:
            c = parse_color(style.get(key))
            if c:
                return c
        return base[index]

    red = accent("redish", 1)
    green = accent("greenish", 2)
    yellow = accent("yellowish", 3, "orangish")
    blue = accent("bluish", 4)
    magenta = accent("purplish", 5, "pinkish")
    cyan = accent("cyanish", 6)

    # "Bright" variants push each accent towards the foreground.
    def bright(c):
        return blend(c, fg, 0.12)

    if dark:
        black, white = blend(bg, fg, 0.12), blend(fg, bg, 0.15)
        bright_black, bright_white = blend(bg, fg, 0.45), fg
    else:
        black, white = fg, blend(bg, fg, 0.35)
        bright_black, bright_white = blend(fg, bg, 0.35), blend(bg, fg, 0.12)

    ansi = [black, red, green, yellow, blue, magenta, cyan, white,
            bright_black, bright(red), bright(green), bright(yellow),
            bright(blue), bright(magenta), bright(cyan), bright_white]
    return Palette(
        bg,
        fg,
        parse_color(style.get("caret"), fg),
        parse_color(style.get("selection"), blend(bg, fg, 0.25)),
        ansi,
    )


def apply_tint(palette, tint):
    """Mix the UI theme's output-panel tint (color_scheme_tint) into the
    background, since Sublime tints the panel but not the region fills."""
    colour = parse_color(tint)
    if colour:
        match = _HEX.match(tint.strip())
        alpha = int(match.group(2), 16) / 255.0 if match and match.group(2) else 1.0
        palette.background = blend(palette.background, colour, alpha)
    return palette


def apply_overrides(palette, overrides):
    """Apply user colour overrides on top of any palette (including "auto").

    overrides: background / foreground / caret / selection, and "ansi" as
    either a list (null entries are left alone) or a map of index -> colour.
    """
    if not isinstance(overrides, dict):
        return palette
    for name in ("background", "foreground", "caret", "selection"):
        colour = parse_color(overrides.get(name))
        if colour:
            setattr(palette, name, colour)
    ansi = overrides.get("ansi")
    pairs = ansi.items() if isinstance(ansi, dict) else enumerate(ansi or [])
    for index, value in pairs:
        try:
            index = int(index)
        except (TypeError, ValueError):
            continue
        colour = parse_color(value)
        if colour and 0 <= index < 16:
            palette.ansi[index] = colour
    return palette


class Style(object):
    """A resolved run style: concrete colours plus the flags Sublime can draw."""

    __slots__ = ("fg", "bg", "underline", "bold", "italic")

    def __init__(self, fg, bg, underline, bold, italic):
        self.fg = fg
        self.bg = bg
        self.underline = underline
        self.bold = bold
        self.italic = italic

    def scope(self):
        name = "termdock.f%02x%02x%02x.b%02x%02x%02x" % (self.fg + self.bg)
        if self.bold:
            name += ".bold"
        if self.italic:
            name += ".italic"
        return name


def _lookup(value, palette, default, brighten):
    if not value:
        return default
    if value[0] == "#":
        return parse_color(value, default)
    try:
        index = int(value)
    except ValueError:
        return default
    if brighten and index < 8:
        index += 8
    return palette.ansi[index] if 0 <= index < 16 else default


def resolve(fg, bg, attrs, palette, bold_as_bright=True):
    """Turn a sidecar run (fg, bg, attrs) into a Style, or None for plain text."""
    if not fg and not bg and not attrs:
        return None
    bold = bool(attrs & ATTR_BOLD)
    fg_rgb = _lookup(fg, palette, palette.foreground, bold and bold_as_bright)
    bg_rgb = _lookup(bg, palette, palette.background, False)
    if attrs & ATTR_REVERSE:
        fg_rgb, bg_rgb = bg_rgb, fg_rgb
    if attrs & ATTR_FAINT:
        fg_rgb = blend(fg_rgb, bg_rgb, 0.45)
    underline = bool(attrs & ATTR_UNDERLINE)
    italic = bool(attrs & ATTR_ITALIC)
    if (fg_rgb == palette.foreground and bg_rgb == palette.background
            and not underline and not bold and not italic):
        return None
    return Style(fg_rgb, bg_rgb, underline, bold, italic)


def scheme(name, palette, styles):
    """Build the .sublime-color-scheme document for a palette and its styles."""
    bg = palette.background
    rules = [{
        "scope": BACKGROUND_SCOPE,
        "foreground": to_hex(palette.foreground),
        "background": to_hex(nudge(bg)),
    }]
    for st in sorted(styles, key=lambda s: s.scope()):
        rule = {
            "scope": st.scope(),
            "foreground": to_hex(st.fg),
            "background": to_hex(nudge(st.bg) if st.bg == bg else st.bg),
        }
        font = " ".join(n for n, on in (("bold", st.bold), ("italic", st.italic)) if on)
        if font:
            rule["font_style"] = font
        rules.append(rule)
    return {
        "name": name,
        "globals": {
            "background": to_hex(bg),
            "foreground": to_hex(palette.foreground),
            "caret": to_hex(palette.caret),
            "block_caret": to_hex(palette.caret),
            "selection": to_hex(palette.selection),
            "line_highlight": to_hex(bg),
            "gutter": to_hex(bg),
        },
        "rules": rules,
    }
