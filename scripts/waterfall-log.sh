#!/bin/bash
# waterfall-log, run by waterfall-log.service on the vlf Pi.
# Draws a picture of what the Pi hears, ten minutes at a time, back to back.
SRC=${SRC:-http://127.0.0.1:8000/raw.flac}
OUT=${OUT:-/usr/share/icecast2/web/waterfalls}
SECS=${SECS:-600}
KEEP_DAYS=3
mkdir -p "$OUT"
while true; do
  STAMP=$(date -u +%Y%m%d-%H%M)
  if /usr/bin/ffmpeg -nostdin -loglevel error -y -t "$SECS" -i "$SRC" -ac 1 \
      -lavfi "aresample=12000:resampler=soxr,highpass=f=100,volume=65dB,showspectrumpic=s=1500x500:legend=1:fscale=lin:drange=60:color=intensity" \
      -frames:v 1 "$OUT/$STAMP.png.tmp.png"; then
    mv "$OUT/$STAMP.png.tmp.png" "$OUT/$STAMP.png"
  else
    rm -f "$OUT/$STAMP.png.tmp.png"; sleep 30
  fi
  find "$OUT" -name '*.png' -mtime +$KEEP_DAYS -delete
  {
    echo '<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><meta name=robots content=noindex><meta http-equiv=refresh content=300>'
    echo '<title>Waterfall log</title><body style="background:#05070d;color:#cfd6e4;font-family:sans-serif;margin:12px">'
    echo '<h2>Waterfall log</h2><p>Ten minutes per picture, 0 to 6 kHz, times are UTC (picture ends ten minutes after the name). Newest first.</p>'
    for f in $(ls -1 "$OUT"/*.png 2>/dev/null | sort -r); do
      b=$(basename "$f" .png)
      echo "<h4>${b:0:4}-${b:4:2}-${b:6:2} ${b:9:2}:${b:11:2} UTC</h4><a href=\"$b.png\"><img src=\"$b.png\" style=\"width:100%;max-width:1000px\" loading=lazy></a>"
    done
  } > "$OUT/index.html.tmp" && mv "$OUT/index.html.tmp" "$OUT/index.html"
done
