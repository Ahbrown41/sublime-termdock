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

// multipartImage collects an image sent in pieces: MultipartFile=args, then
// FilePart=chunk..., then FileEnd (newer iTerm2 imgcat does this).
type multipartImage struct {
	args map[string]string
	body strings.Builder
}

// maxImageBytes caps a multipart upload so a runaway stream cannot eat memory.
const maxImageBytes = 64 << 20

// imageCommand handles one OSC 1337 payload (with its number). It returns
// a picture when one is complete.
func imageCommand(m **multipartImage, data []byte) (*inlineImage, bool) {
	_, rest, _ := strings.Cut(string(data), ";")
	switch {
	case strings.HasPrefix(rest, "File="):
		*m = nil
		head, body, ok := strings.Cut(strings.TrimPrefix(rest, "File="), ":")
		if !ok {
			return nil, false
		}
		return decodeImage(parseImageArgs(head), body)
	case strings.HasPrefix(rest, "MultipartFile="):
		*m = &multipartImage{args: parseImageArgs(strings.TrimPrefix(rest, "MultipartFile="))}
	case strings.HasPrefix(rest, "FilePart="):
		if *m != nil {
			(*m).body.WriteString(strings.TrimPrefix(rest, "FilePart="))
			if (*m).body.Len() > maxImageBytes {
				*m = nil
			}
		}
	case rest == "FileEnd":
		if part := *m; part != nil {
			*m = nil
			return decodeImage(part.args, part.body.String())
		}
	}
	return nil, false
}

// parseImage reads the payload of OSC 1337 File= (with its number). It
// returns false for anything but an inline picture the plugin can show.
func parseImage(data []byte) (*inlineImage, bool) {
	var m *multipartImage
	return imageCommand(&m, data)
}

func parseImageArgs(head string) map[string]string {
	args := map[string]string{}
	for _, kv := range strings.Split(head, ";") {
		if k, v, ok := strings.Cut(kv, "="); ok {
			args[strings.ToLower(strings.TrimSpace(k))] = v
		}
	}
	return args
}

func decodeImage(args map[string]string, body string) (*inlineImage, bool) {
	if args["inline"] != "1" {
		return nil, false
	}
	body = strings.Map(func(r rune) rune {
		if r == '\n' || r == '\r' || r == ' ' || r == '\t' {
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
