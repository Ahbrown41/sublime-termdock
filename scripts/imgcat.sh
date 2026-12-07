#!/bin/sh
# Show images in TermDock (and iTerm2, WezTerm) with the OSC 1337 inline-image
# protocol. Usage: imgcat.sh [--width N|Npx|N%] [--height N|Npx|N%] FILE...
width=
height=
while [ $# -gt 0 ]; do
	case "$1" in
	--width) width="width=$2;"; shift 2 ;;
	--height) height="height=$2;"; shift 2 ;;
	-h|--help) sed -n '2,3p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
	*) break ;;
	esac
done
[ $# -gt 0 ] || { echo "usage: imgcat.sh [--width W] [--height H] FILE..." >&2; exit 1; }
for file in "$@"; do
	[ -f "$file" ] || { echo "imgcat.sh: $file: no such file" >&2; continue; }
	data=$(base64 < "$file" | tr -d '\n')
	printf '\033]1337;File=inline=1;%s%s:%s\007\n' "$width" "$height" "$data"
done
