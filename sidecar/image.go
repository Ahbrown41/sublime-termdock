package main

import (
	"bytes"
	"encoding/base64"
	"image"
	_ "image/gif"
	_ "image/jpeg"
	_ "image/png"
	"strings"
)

// inlineImage is a picture a program drew with iTerm2's OSC 1337 File=
// protocol (what imgcat sends).
type inlineImage struct {
	data          string // base64, as sent
	width, height int    // pixels
	args          map[string]string
}

// pendingImage is an image waiting for the next frame, which tells the
// plugin which line it belongs to.
type pendingImage struct {
	id   int
	line int // lines since the last frame: scrolled-off ones, then the row
}

// parseImage reads the payload of OSC 1337 (with its number). It returns
// false for anything but an inline picture the plugin can show.
func parseImage(data []byte) (*inlineImage, bool) {
	_, rest, _ := strings.Cut(string(data), ";")
	rest, ok := strings.CutPrefix(rest, "File=")
	if !ok {
		return nil, false
	}
	head, body, ok := strings.Cut(rest, ":")
	if !ok {
		return nil, false
	}
	args := map[string]string{}
	for _, kv := range strings.Split(head, ";") {
		if k, v, ok := strings.Cut(kv, "="); ok {
			args[strings.ToLower(k)] = v
		}
	}
	if args["inline"] != "1" {
		return nil, false
	}
	body = strings.Map(func(r rune) rune {
		if r == '\n' || r == '\r' || r == ' ' {
			return -1
		}
		return r
	}, body)
	raw, err := base64.StdEncoding.DecodeString(body)
	if err != nil {
		raw, err = base64.RawStdEncoding.DecodeString(strings.TrimRight(body, "="))
		if err != nil {
			return nil, false
		}
	}
	cfg, _, err := image.DecodeConfig(bytes.NewReader(raw))
	if err != nil || cfg.Width <= 0 || cfg.Height <= 0 {
		return nil, false
	}
	return &inlineImage{data: base64.StdEncoding.EncodeToString(raw), width: cfg.Width, height: cfg.Height, args: args}, true
}
