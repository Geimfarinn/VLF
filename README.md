# VLF

Scripts, services and pages for the VLF natural radio receiver at the Aðaldalshraun Observatory in north-east Iceland. It listens for the sounds of the aurora and the sky, chorus, tweeks, whistlers and lightning sferics, and streams them live.

## The receiver

- Loop antenna out in the lava field, well away from any buildings
- Klark Teknik CM-1 mic booster at the loop
- Behringer UMC202HD audio interface
- Raspberry Pi 3 running Raspberry Pi OS Lite, powered over PoE
- Icecast serves the streams and pages
- vlfrx-tools by Paul Nicholson does the hum removal (not included here, get it from abelian.org/vlfrx-tools)

## What's here

**scripts/**
- `chorus-watch.py` listens all the time for chorus, keeps the best finds and builds a summary page
- `vlf-stream.sh` makes the aurora stream, with the hum remover
- `waterfall-log.sh` saves a waterfall picture every ten minutes (currently switched off)

**services/** holds the systemd services that run everything, plus `vlf-rawloud.service`, the raw stream with gain only

**services/history/** holds earlier versions of the stream service, kept to show how the filtering evolved

**pages/** holds the listening pages served by Icecast: the aurora page, the wide-band lab, the admin page and the station pages

**config/** holds the Icecast settings and the network share mount line

## Before you use any of it

Passwords and addresses have been swapped for placeholders. Put your own in where you see:

- `CHANGEME` for the Icecast passwords
- `YOUR-TAILNET` for the Tailscale network name
- `MONSTERBLUEY-ADDRESS` for the file server address

## About

Part of the Geimfarinn project, netnurds.com
