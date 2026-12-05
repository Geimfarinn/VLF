#!/bin/bash
# vlf-stream, run by vlf-stream.service on the vlf Pi.
#
# Captures the loop from the Behringer and makes two Icecast streams:
#   /raw.flac  the untouched full-range lab stream, exactly as before
#   /vlf.mp3   the aurora stream, now cleaned by vlfrx-tools' automatic hum remover
#              (vtfilter -a) instead of the old fixed list of notches
#
# The hum remover takes about eight seconds to learn the hum after each start.
# Lives in /usr/local/bin. The old service file is backed up in ~/vlf-stream.service.before-humfilter

set -o pipefail

/usr/bin/ffmpeg -nostdin -loglevel warning -f alsa -ac 1 -ar 192000 -i plughw:CARD=U192k,DEV=0 \
  -filter_complex '[0:a]pan=mono|c0=c0,asplit=2[raw][x];[x]aresample=48000,highpass=f=300,highpass=f=300,lowpass=f=10000,volume=12dB,alimiter=limit=0.95[pre]' \
  -map '[raw]' -c:a flac -content_type audio/ogg -f ogg icecast://source:CHANGEME@localhost:8000/raw.flac \
  -map '[pre]' -c:a pcm_s16le -f wav pipe:1 \
| /usr/local/bin/vtwavex \
| /usr/local/bin/vtfilter -n 48000 -a th=6 \
| /usr/local/bin/vtraw -ob \
| /usr/bin/ffmpeg -nostdin -loglevel warning -f s16le -ar 48000 -ac 1 -i pipe:0 \
  -af volume=24dB,alimiter=limit=0.9 \
  -c:a libmp3lame -b:a 192k -content_type audio/mpeg -f mp3 icecast://source:CHANGEME@localhost:8000/vlf.mp3
