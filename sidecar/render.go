package main

import (
	"encoding/json"
	"fmt"
	"image/color"
	"strings"
	"unicode/utf8"

	uv "github.com/charmbracelet/ultraviolet"
	"github.com/charmbracelet/x/ansi"
)

// Attribute bits sent to the plugin. The low byte mirrors uv.Attr*.
const (
	attrBold      = 1
	attrFaint     = 2
	attrItalic    = 4
	attrBlink     = 8
	attrReverse   = 32
	attrConceal   = 64
	attrStrike    = 128
	attrUnderline = 256
)

// run is a styled span of a row, measured in code points of the row text:
// [start, length, fg, bg, attrs]. Colours are "" (default), "0".."15" (ANSI
// palette, themed by the plugin) or "#rrggbb".
type run struct {
	Start int
	Len   int
	Fg    string
	Bg    string
	Attrs int
}

func (r run) MarshalJSON() ([]byte, error) {
	return []byte(fmt.Sprintf("[%d,%d,%q,%q,%d]", r.Start, r.Len, r.Fg, r.Bg, r.Attrs)), nil
}

// link is a hyperlink (OSC 8) span of a row, in code points of the row
// text: [start, length, url].
type link struct {
	Start int
	Len   int
	URL   string
}

func (l link) MarshalJSON() ([]byte, error) {
	url, err := json.Marshal(l.URL)
	if err != nil {
		return nil, err
	}
	return []byte(fmt.Sprintf("[%d,%d,%s]", l.Start, l.Len, url)), nil
}

// row is one rendered screen line.
type row struct {
	Y     int    `json:"y"`
	Text  string `json:"t"`
	Runs  []run  `json:"r,omitempty"`
	Links []link `json:"l,omitempty"`
}

func (r *row) equal(o *row) bool {
	if r.Text != o.Text || len(r.Runs) != len(o.Runs) || len(r.Links) != len(o.Links) {
		return false
	}
	for i := range r.Runs {
		if r.Runs[i] != o.Runs[i] {
			return false
		}
	}
	for i := range r.Links {
		if r.Links[i] != o.Links[i] {
			return false
		}
	}
	return true
}

func colorString(c color.Color) string {
	switch v := c.(type) {
	case nil:
		return ""
	case ansi.BasicColor:
		return fmt.Sprintf("%d", uint8(v))
	case ansi.IndexedColor:
		if v < 16 {
			return fmt.Sprintf("%d", uint8(v))
		}
	}
	r, g, b, _ := c.RGBA()
	return fmt.Sprintf("#%02x%02x%02x", r>>8, g>>8, b>>8)
}

func styleOf(c *uv.Cell) (fg, bg string, attrs int) {
	if c == nil {
		return "", "", 0
	}
	st := c.Style
	attrs = int(st.Attrs) &^ 16 // drop rapid blink, fold into nothing
	if st.Attrs&uv.AttrRapidBlink != 0 {
		attrs |= attrBlink
	}
	if st.Underline != ansi.UnderlineNone {
		attrs |= attrUnderline
	}
	return colorString(st.Fg), colorString(st.Bg), attrs
}

// buildRow renders one line of cells. cellAt returns the cell at column x, or
// nil. minLen pads the text with spaces to at least that many code points
// (used so the cursor always has a character to sit on). It also returns the
// code point offset of column cursorX (or -1 when cursorX < 0).
func buildRow(y, width int, cellAt func(x int) *uv.Cell, cursorX int) (row, int) {
	var sb strings.Builder
	var runs []run
	var links []link
	n := 0    // code points written
	last := 0 // code points up to the last cell that is not a plain blank
	cursor := -1
	skip := 0 // continuation cells of a wide character still to skip
	prev := 0 // code point offset of the previous character

	for x := 0; x < width; x++ {
		if skip > 0 {
			// second half of a wide character: the cursor sits on that character
			if x == cursorX {
				cursor = prev
			}
			skip--
			continue
		}
		if x == cursorX {
			cursor = n
		}
		c := cellAt(x)
		content := " "
		if c != nil && c.Content != "" {
			content = c.Content
			if c.Width > 1 {
				skip = c.Width - 1
			}
		}
		fg, bg, attrs := styleOf(c)
		if attrs&attrConceal != 0 {
			content = " "
		}
		w := utf8.RuneCountInString(content)
		styled := fg != "" || bg != "" || attrs != 0
		if styled {
			if k := len(runs) - 1; k >= 0 && runs[k].Start+runs[k].Len == n &&
				runs[k].Fg == fg && runs[k].Bg == bg && runs[k].Attrs == attrs {
				runs[k].Len += w
			} else {
				runs = append(runs, run{n, w, fg, bg, attrs})
			}
		}
		if c != nil && c.Link.URL != "" {
			if k := len(links) - 1; k >= 0 && links[k].Start+links[k].Len == n && links[k].URL == c.Link.URL {
				links[k].Len += w
			} else {
				links = append(links, link{n, w, c.Link.URL})
			}
		}
		sb.WriteString(content)
		prev = n
		n += w
		// Trailing cells only matter if they are visible: non-blank, or
		// carrying a background/underline/reverse/strike.
		if content != " " || bg != "" || attrs&(attrReverse|attrUnderline|attrStrike) != 0 {
			last = n
		}
	}
	if cursorX >= width {
		cursor = n
	}

	keep := last
	if cursor >= 0 && cursor+1 > keep {
		keep = cursor + 1
	}
	text := sb.String()
	if keep < n {
		text = truncateRunes(text, keep)
		trimmed := runs[:0]
		for _, r := range runs {
			if r.Start >= keep {
				break
			}
			if r.Start+r.Len > keep {
				r.Len = keep - r.Start
			}
			trimmed = append(trimmed, r)
		}
		runs = trimmed
		keptLinks := links[:0]
		for _, l := range links {
			if l.Start >= keep {
				break
			}
			if l.Start+l.Len > keep {
				l.Len = keep - l.Start
			}
			keptLinks = append(keptLinks, l)
		}
		links = keptLinks
	} else if keep > n {
		text += strings.Repeat(" ", keep-n)
	}
	return row{Y: y, Text: text, Runs: runs, Links: links}, cursor
}

func truncateRunes(s string, n int) string {
	i := 0
	for pos := range s {
		if i == n {
			return s[:pos]
		}
		i++
	}
	return s
}

// plainLine renders a line as text only, right-trimmed.
func plainLine(width int, cellAt func(x int) *uv.Cell) string {
	r, _ := buildRow(0, width, cellAt, -1)
	return strings.TrimRight(r.Text, " ")
}
