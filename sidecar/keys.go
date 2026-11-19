package main

import (
	"fmt"
	"strings"
	"unicode/utf8"

	uv "github.com/charmbracelet/ultraviolet"
)

var namedKeys = map[string]rune{
	"enter":     uv.KeyEnter,
	"tab":       uv.KeyTab,
	"backspace": uv.KeyBackspace,
	"escape":    uv.KeyEscape,
	"space":     uv.KeySpace,
	"up":        uv.KeyUp,
	"down":      uv.KeyDown,
	"left":      uv.KeyLeft,
	"right":     uv.KeyRight,
	"home":      uv.KeyHome,
	"end":       uv.KeyEnd,
	"pageup":    uv.KeyPgUp,
	"pagedown":  uv.KeyPgDown,
	"insert":    uv.KeyInsert,
	"delete":    uv.KeyDelete,
	"f1":        uv.KeyF1,
	"f2":        uv.KeyF2,
	"f3":        uv.KeyF3,
	"f4":        uv.KeyF4,
	"f5":        uv.KeyF5,
	"f6":        uv.KeyF6,
	"f7":        uv.KeyF7,
	"f8":        uv.KeyF8,
	"f9":        uv.KeyF9,
	"f10":       uv.KeyF10,
	"f11":       uv.KeyF11,
	"f12":       uv.KeyF12,
}

// xterm "CSI 1 ; mod X" finals for cursor-style keys, and "CSI n ; mod ~"
// numbers for the editing keypad and function keys.
var csiFinal = map[string]byte{
	"up": 'A', "down": 'B', "right": 'C', "left": 'D', "home": 'H', "end": 'F',
	"f1": 'P', "f2": 'Q', "f3": 'R', "f4": 'S',
}

var csiTilde = map[string]int{
	"insert": 2, "delete": 3, "pageup": 5, "pagedown": 6,
	"f5": 15, "f6": 17, "f7": 18, "f8": 19, "f9": 20, "f10": 21, "f11": 23, "f12": 24,
}

func parseMods(mods []string) (m uv.KeyMod) {
	for _, s := range mods {
		switch strings.ToLower(s) {
		case "shift":
			m |= uv.ModShift
		case "alt":
			m |= uv.ModAlt
		case "ctrl":
			m |= uv.ModCtrl
		}
	}
	return m
}

// encodeKey returns the raw bytes for key combinations the emulator's own key
// encoder does not cover (modified navigation keys, shift+tab, ctrl+symbols).
// ok is false when the emulator should encode the key itself.
func encodeKey(key string, mod uv.KeyMod) (seq string, ok bool) {
	key = strings.ToLower(key)
	// xterm modifier parameter: 1 + shift(1) + alt(2) + ctrl(4)
	param := 1
	if mod&uv.ModShift != 0 {
		param += 1
	}
	if mod&uv.ModAlt != 0 {
		param += 2
	}
	if mod&uv.ModCtrl != 0 {
		param += 4
	}
	alt := ""
	if mod&uv.ModAlt != 0 {
		alt = "\x1b"
	}

	if key == "tab" && mod&uv.ModShift != 0 {
		return alt + "\x1b[Z", true
	}
	if key == "backspace" && mod&uv.ModCtrl != 0 {
		return alt + "\x08", true
	}
	if key == "enter" && mod&^uv.ModAlt == 0 {
		return alt + "\r", true
	}
	if param > 1 && (mod&^uv.ModAlt) != 0 {
		if f, found := csiFinal[key]; found {
			return fmt.Sprintf("\x1b[1;%d%c", param, f), true
		}
		if n, found := csiTilde[key]; found {
			return fmt.Sprintf("\x1b[%d;%d~", n, param), true
		}
	}
	// ctrl + symbol keys
	if mod&uv.ModCtrl != 0 && utf8.RuneCountInString(key) == 1 {
		switch key {
		case "@", "2", " ":
			return alt + "\x00", true
		case "[", "3":
			return alt + "\x1b", true
		case "\\", "4":
			return alt + "\x1c", true
		case "]", "5":
			return alt + "\x1d", true
		case "^", "6":
			return alt + "\x1e", true
		case "_", "7", "/", "-":
			return alt + "\x1f", true
		case "8", "?":
			return alt + "\x7f", true
		}
	}
	return "", false
}

// keyEvent builds the emulator key event for a named or single-character key.
func keyEvent(key string, mod uv.KeyMod) (uv.KeyPressEvent, bool) {
	lk := strings.ToLower(key)
	if code, found := namedKeys[lk]; found {
		return uv.KeyPressEvent{Code: code, Mod: mod}, true
	}
	if utf8.RuneCountInString(key) == 1 {
		r, _ := utf8.DecodeRuneInString(lk)
		return uv.KeyPressEvent{Code: r, Mod: mod}, true
	}
	return uv.KeyPressEvent{}, false
}
