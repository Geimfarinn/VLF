#!/usr/bin/env python3
"""
Chorus watch, for the vlf Pi.

Listens to the full-range lab stream around the clock and keeps the liveliest
stretches of natural radio (chorus and hiss). It ignores the steady hum lines,
the 4 and 5 kHz handshake tones and single lightning clicks.

Each find gets a listening copy (MP3), a waterfall picture and a raw copy
(FLAC). Finds are listed on a summary page served by Icecast:
    http://vlf.YOUR-TAILNET.ts.net:8000/chorus/index.html   (Tailscale only)
and everything is copied to MonsterBluey, which keeps it for good.
The Pi clears its own copies after two weeks.
"""

import datetime as dt
import html
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque

import numpy as np

# ---------------------------------------------------------------- settings
SOURCE = os.environ.get('CHORUS_SOURCE', 'http://127.0.0.1:8000/raw.flac')
FAST = os.environ.get('CHORUS_FAST') == '1'          # testing from a file
WEB = os.environ.get('CHORUS_WEB', '/usr/share/icecast2/web/chorus')
MB = os.environ.get('CHORUS_MB', '/mnt/mb/timbo/vlf/chorus')
MB_HOME = os.environ.get('CHORUS_MB_HOME', '/mnt/mb/timbo')     # if this is there, MonsterBluey is
HOME = os.environ.get('CHORUS_HOME', '/home/timbo')
SPOOL = os.path.join(HOME, 'chorus-spool')
STATE = os.path.join(HOME, 'chorus-state.json')

SR = 32000                  # keeps everything up to 16 kHz, stops short of JXN
N = 4096                    # read in pieces of about an eighth of a second
SUB = 1024                  # looked at in moments of about a thirtieth of a second
FRAMES_PER_BLOCK = 78       # one block is about ten seconds
BLOCK_SEC = FRAMES_PER_BLOCK * N / SR

BANDS = {'low': (500, 2500), 'high': (2500, 7000)}
TONES = [(4000.0, 120.0), (5000.0, 120.0)]         # boss and worker, masked out
CLICK_BAND = (8000, 14000)  # above the chorus: lightning shows here, chorus doesn't
CLICK_DB = 4.0              # moments this far above the quiet ones count as clicks
RIDGE_DB = 10.0             # how far a spot must stand out from its surroundings
STEP_BINS = 4               # how far a sweeping tone may move between moments
LINE_FRAC = 0.2             # a pitch lit this much of the time is a steady line, not chorus
WIDE_FRAC = 0.25            # a moment with this much of a band lit is a jump, not chorus

HISTORY_BLOCKS = 2160       # six hours of "normal" to compare against
WARMUP_BLOCKS = int(os.environ.get('CHORUS_WARMUP', '30'))    # five minutes
THRESH = 2.0                # half a minute averaging this much chorus shape starts a find
END_THRESH = 1.0            # it has to drop below this to count as over
START_BLOCKS = 3            # the half minute that gets averaged
END_BLOCKS = 6              # a minute of quiet to end it
PRE_ROLL = 60               # build-up kept before a find, seconds
MAX_LEN = 600               # longest single find, seconds
MAX_PER_DAY = 12            # the page keeps the strongest of the day
KEEP_DAYS = 14              # days kept on the Pi
REFRESH_SEC = 600           # page and MonsterBluey sync every ten minutes
ACTIVITY = 'shape.json'     # the day strip's readings

NOTCHES = [450, 550, 650, 750, 850, 950, 1050, 1150, 1250, 1350,
           1650, 1750, 1850, 1950]          # same hum notches as the stream


def log(*a):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), *a, flush=True)


def utc(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc)


# ---------------------------------------------------------------- reading
def resampler():
    """Use soxr when ffmpeg has it: its steep filter keeps JXN out."""
    try:
        r = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                            '-i', 'anullsrc=r=192000', '-t', '0.05',
                            '-af', 'aresample=32000:resampler=soxr', '-f', 'null', '-'],
                           capture_output=True, timeout=20)
        if r.returncode == 0:
            return 'aresample=%d:resampler=soxr' % SR
    except Exception:
        pass
    return 'lowpass=f=15000,lowpass=f=15000,lowpass=f=15000,aresample=%d' % SR


def open_source():
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error']
    if SOURCE.startswith('http'):
        cmd += ['-reconnect', '1', '-reconnect_streamed', '1', '-reconnect_delay_max', '30']
    cmd += ['-i', SOURCE, '-vn', '-ac', '1', '-af', resampler(),
            '-f', 'f32le', '-acodec', 'pcm_f32le', '-']
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)


def read_exact(f, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


# ---------------------------------------------------------------- analysis
class Analyser:
    """Looks for the shape of chorus: tones that rise or fall and keep going for a
    while. A whole band getting louder at once (the cabin supply), steady lines
    (hum, the 5 kHz worker) and single clicks (lightning) don't have that shape."""

    def __init__(self):
        f = np.fft.rfftfreq(SUB, 1.0 / SR)
        self.window = np.hanning(SUB).astype(np.float32)
        self.lo, self.hi = np.searchsorted(f, 500), np.searchsorted(f, 7000)
        fb = f[self.lo:self.hi]
        keep = np.ones_like(fb, dtype=bool)
        for f0, half in TONES:
            keep &= np.abs(fb - f0) > half
        self.cols = {name: keep & (fb >= lo) & (fb < hi) for name, (lo, hi) in BANDS.items()}
        self.click_idx = np.where((f >= CLICK_BAND[0]) & (f < CLICK_BAND[1]))[0]
        self.rows, self.clicks = [], []
        self.history = {name: deque(maxlen=HISTORY_BLOCKS) for name in BANDS}

    def frame(self, x):
        segs = x.reshape(-1, SUB) * self.window
        spec = np.fft.rfft(segs, axis=1)
        p = spec.real ** 2 + spec.imag ** 2 + 1e-20
        self.rows.extend(10 * np.log10(p[:, self.lo:self.hi]))
        self.clicks.extend(10 * np.log10(p[:, self.click_idx].mean(axis=1)))

    def shape(self):
        """How much of each band, in parts per thousand, is taken up by sweeping tones."""
        L = np.array(self.rows)
        c = np.array(self.clicks)
        self.rows, self.clicks = [], []
        quiet = c < np.percentile(c, 20) + CLICK_DB            # moments without lightning
        if quiet.sum() < 20:
            quiet[:] = True
        L = L[quiet]
        R = L - np.median(L, axis=0, keepdims=True)            # steady background and lines out
        R = R - np.median(R, axis=1, keepdims=True)            # whole moments getting louder out
        hot = R > RIDGE_DB
        hot[:, hot.mean(axis=0) > LINE_FRAC] = False           # pitches lit most of the time
        for m in self.cols.values():
            hot[hot[:, m].mean(axis=1) > WIDE_FRAC] = False    # jumps across a whole band
        nxt = hot[1:]
        near = nxt.copy()
        for k in range(1, STEP_BINS + 1):
            near |= np.roll(nxt, k, axis=1) | np.roll(nxt, -k, axis=1)
        ridge = np.zeros_like(hot)
        ridge[:-1] = hot[:-1] & near                           # it carries on into the next moment
        return {name: 1000.0 * float(ridge[:, m].mean()) for name, m in self.cols.items()}

    def block(self):
        """Close a ten-second block. Returns (score, band) or None while learning."""
        now = self.shape()
        result = {}
        for name, val in now.items():
            h = self.history[name]
            if len(h) >= WARMUP_BLOCKS:
                result[name] = val - float(np.median(np.fromiter(h, float)))
            h.append(val)
        if not result:
            return None
        best = max(result, key=result.get)
        return result[best], best

    def save(self):
        return {'kind': 'shape', 'bands': {n: list(h) for n, h in self.history.items()}}

    def load(self, d):
        if not isinstance(d, dict) or d.get('kind') != 'shape':
            return False                                       # an older kind of reading
        for n, vals in d['bands'].items():
            if n in self.history:
                self.history[n].extend(vals[-HISTORY_BLOCKS:])
        return True


# ---------------------------------------------------------------- finishing a find
def ffmpeg(args):
    return subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y'] + args,
                          capture_output=True, timeout=600).returncode == 0


def finish(raw_path, meta):
    """Turn a raw capture into listening copy, picture and FLAC, then list it."""
    day = meta['day']
    stem = meta['stem']
    ddir = os.path.join(WEB, day)
    os.makedirs(ddir, exist_ok=True)
    inp = ['-f', 'f32le', '-ar', str(SR), '-ac', '1', '-i', raw_path]
    notch = ','.join('bandreject=f=%d:width_type=h:w=12' % f for f in NOTCHES)
    listen = 'highpass=f=300,highpass=f=300,lowpass=f=10000,%s,loudnorm=I=-20:TP=-2:LRA=20' % notch
    ok_mp3 = ffmpeg(inp + ['-af', listen, '-ar', str(SR), '-c:a', 'libmp3lame', '-b:a', '128k',
                           os.path.join(ddir, stem + '.mp3')])
    pic = (listen + ',aresample=%d,volume=14dB,showspectrumpic=s=900x1100:orientation=horizontal'
           ':legend=1:color=intensity:scale=log:drange=60:start=0:stop=8000' % SR)
    ok_png = ffmpeg(inp + ['-lavfi', pic, '-frames:v', '1', os.path.join(ddir, stem + '.png')])
    flac = os.path.join(SPOOL, '%s_%s.flac' % (day, stem))
    ok_flac = ffmpeg(inp + ['-c:a', 'flac', '-sample_fmt', 's32', '-bits_per_raw_sample', '24', flac])
    meta['files'] = {'mp3': ok_mp3, 'png': ok_png, 'flac': ok_flac}
    meta['copied'] = False
    with open(os.path.join(ddir, stem + '.json'), 'w') as f:
        json.dump(meta, f)
    if ok_flac:
        os.remove(raw_path)
    trim_day(day)
    log('kept find', day, stem, 'score %.1f' % meta['peak'], meta['band'])


def finds_for(day):
    ddir = os.path.join(WEB, day)
    out = []
    if os.path.isdir(ddir):
        for name in sorted(os.listdir(ddir)):
            if name.endswith('.json') and name not in ('activity.json', ACTIVITY):
                try:
                    with open(os.path.join(ddir, name)) as f:
                        out.append(json.load(f))
                except Exception:
                    pass
    return out


def trim_day(day):
    """Keep only the strongest finds of the day on the Pi."""
    finds = finds_for(day)
    if len(finds) <= MAX_PER_DAY:
        return
    for m in sorted(finds, key=lambda m: m['peak'])[:len(finds) - MAX_PER_DAY]:
        remove_find(day, m['stem'])
        log('dropped weaker find', day, m['stem'])


# ---------------------------------------------------------------- MonsterBluey and tidying
def remove_find(day, stem):
    """Take a find off the Pi: listening copy, picture, details and raw copy."""
    for p in (os.path.join(WEB, day, stem + ext) for ext in ('.mp3', '.png', '.json')):
        if os.path.exists(p):
            os.remove(p)
    raw = os.path.join(SPOOL, '%s_%s.flac' % (day, stem))
    if os.path.exists(raw):
        os.remove(raw)


def sync_to_mb():
    """Copy each find to MonsterBluey once. A find you've deleted on MonsterBluey
    is deleted here too, and never copied back."""
    if not os.path.isdir(MB_HOME):
        return False                                    # MonsterBluey away, try later
    try:
        os.makedirs(MB, exist_ok=True)
        for day in sorted(os.listdir(WEB)):
            if len(day) != 10 or not os.path.isdir(os.path.join(WEB, day)):
                continue
            mbday = os.path.join(MB, day)
            for m in finds_for(day):
                stem = m['stem']
                raw = os.path.join(SPOOL, '%s_%s.flac' % (day, stem))
                copied = m.get('copied', not os.path.exists(raw))
                if copied:
                    there = os.path.isdir(mbday) and any(
                        n.startswith(stem + '.') for n in os.listdir(mbday))
                    if not there:
                        remove_find(day, stem)
                        log('deleted on MonsterBluey, so dropped here too:', day, stem)
                    continue
                os.makedirs(mbday, exist_ok=True)
                for ext in ('.mp3', '.png', '.json'):
                    src = os.path.join(WEB, day, stem + ext)
                    if os.path.exists(src):
                        shutil.copyfile(src, os.path.join(mbday, stem + ext))
                if os.path.exists(raw):
                    shutil.copyfile(raw, os.path.join(mbday, stem + '.flac'))
                m['copied'] = True
                with open(os.path.join(WEB, day, stem + '.json'), 'w') as f:
                    json.dump(m, f)
                if os.path.exists(raw):
                    os.remove(raw)
        for name in os.listdir(SPOOL):                  # raw copies of finds no longer listed
            if name.endswith('.flac'):
                day, stem = name[:-5].split('_', 1)
                if not os.path.exists(os.path.join(WEB, day, stem + '.json')):
                    os.remove(os.path.join(SPOOL, name))
        return True
    except OSError as e:
        log('MonsterBluey copy failed, will try again:', e)
        return False


def tidy(now):
    cutoff = (utc(now) - dt.timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')
    for day in os.listdir(WEB):
        if len(day) == 10 and day < cutoff and os.path.isdir(os.path.join(WEB, day)):
            waiting = [n for n in os.listdir(SPOOL) if n.startswith(day + '_')]
            if not waiting:                       # only once MonsterBluey has the raw copies
                shutil.rmtree(os.path.join(WEB, day), ignore_errors=True)


# ---------------------------------------------------------------- the page
def describe(peak):
    if peak >= 20:
        return 'Strong'
    if peak >= 8:
        return 'Lively'
    return 'Worth a listen'


def strip_svg(activity, finds):
    """A day as one strip: how lively each minute was, finds marked."""
    bars = []
    for minute, score in activity.items():
        m = int(minute)
        if score <= 0:
            continue
        h = min(score / (3 * THRESH), 1.0) * 40
        colour = '#f5c542' if score >= THRESH else '#3b5a8a'
        bars.append('<rect x="%d" y="%.1f" width="1" height="%.1f" fill="%s"/>' % (m, 40 - h, h, colour))
    for f in finds:
        m0 = int(f['start_min'])
        w = max(int(round(f['length'] / 60)), 2)
        bars.append('<rect x="%d" y="42" width="%d" height="4" fill="#ff6b6b"/>' % (m0, w))
    line = 40 - 40 / 3
    hours = ''.join('<span>%02d</span>' % h for h in range(0, 25, 3))
    return ('<svg viewBox="0 0 1440 46" preserveAspectRatio="none" class="strip">'
            '<rect x="0" y="0" width="1440" height="40" fill="#0b1220"/>%s'
            '<line x1="0" x2="1440" y1="%.1f" y2="%.1f" stroke="#f5c542" stroke-opacity=".35" stroke-dasharray="6 6"/>'
            '</svg><div class="hours">%s</div>' % (''.join(bars), line, line, hours))


PAGE_HEAD = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta http-equiv="refresh" content="600">
<title>Chorus watch</title>
<style>
 body{margin:0;background:#05080f;color:#dfe6f3;font:16px/1.5 system-ui,sans-serif}
 main{max-width:900px;margin:0 auto;padding:16px}
 h1{font-size:1.4em;margin:.2em 0}
 h2{font-size:1.1em;margin:1.6em 0 .3em;border-top:1px solid #1d2840;padding-top:1em}
 .status{color:#8892a6;font-size:.9em}
 .strip{width:100%;height:46px;display:block}
 .hours{display:flex;justify-content:space-between;color:#8892a6;font-size:.75em}
 .key{color:#8892a6;font-size:.8em;margin:.2em 0 .8em}
 .find{background:#0b1220;border:1px solid #1d2840;border-radius:8px;padding:10px;margin:10px 0}
 .find img{width:100%;border-radius:4px;display:block;margin:8px 0}
 .find audio{width:100%}
 .tag{display:inline-block;padding:0 8px;border-radius:10px;font-size:.85em;margin-left:6px}
 .Strong{background:#f5c542;color:#000}.Lively{background:#3a7bd5}.Worth{background:#2a3550}
 .none{color:#8892a6}
</style></head><body><main>
<h1>Chorus watch</h1>
"""


def build_page(now, listening, activity_today, mb_ok):
    days = sorted([d for d in os.listdir(WEB) if len(d) == 10 and os.path.isdir(os.path.join(WEB, d))],
                  reverse=True)
    today = utc(now).strftime('%Y-%m-%d')
    if today not in days:
        days.insert(0, today)
    waiting = len([n for n in os.listdir(SPOOL) if n.endswith('.flac')])
    out = [PAGE_HEAD]
    out.append('<p class="status">%s Page updated %s UTC. %s</p>' % (
        html.escape(listening), utc(now).strftime('%d %b %H:%M'),
        'Everything is copied to MonsterBluey.' if mb_ok and not waiting else
        '%d raw copies waiting to go to MonsterBluey.' % waiting if waiting else
        'MonsterBluey not reachable just now, copies will follow.'))
    out.append('<p class="status">It listens all the time for the shape of chorus: tones that rise or '
               'fall and keep going. Hum, the 5 kHz worker, lightning clicks and the whole band getting '
               'louder at once are ignored. Steady hiss is not counted. Newest first.</p>')
    for day in days[:KEEP_DAYS + 1]:
        finds = sorted(finds_for(day), key=lambda m: m['start'], reverse=True)
        act = activity_today if day == today else load_activity(day)
        label = utc(dt.datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=dt.timezone.utc).timestamp())
        out.append('<h2>%s</h2>' % label.strftime('%A %d %B'))
        out.append(strip_svg(act, finds))
        out.append('<p class="key">Each sliver is a minute, taller is livelier, yellow means it '
                   'crossed the line. Red marks a find. Hours along the bottom, UTC.</p>')
        if not finds:
            out.append('<p class="none">Nothing kept.</p>')
        for m in finds:
            word = describe(m['peak'])
            t0, t1 = utc(m['start']), utc(m['start'] + m['length'])
            mins = max(1, int(round(m['length'] / 60)))
            out.append('<div class="find"><b>%s to %s</b> UTC, about %d minute%s'
                       '<span class="tag %s">%s</span><br>'
                       '<span class="status">Strongest in the %s pitches. </span>'
                       % (t0.strftime('%H:%M'), t1.strftime('%H:%M'), mins, '' if mins == 1 else 's',
                          word.split()[0], word,
                          'low' if m['band'] == 'low' else 'higher'))
            if m['files'].get('png'):
                out.append('<span class="status">Low pitches on the left, time runs downwards. '
                           'Tap the picture to see it full size.</span>')
                out.append('<a href="%s/%s.png"><img loading="lazy" src="%s/%s.png" alt="waterfall"></a>'
                           % (day, m['stem'], day, m['stem']))
            if m['files'].get('mp3'):
                out.append('<audio controls preload="none" src="%s/%s.mp3"></audio>' % (day, m['stem']))
            out.append('</div>')
    out.append('</main></body></html>\n')
    tmp = os.path.join(WEB, '.index.html.tmp')
    with open(tmp, 'w') as f:
        f.write(''.join(out))
    os.replace(tmp, os.path.join(WEB, 'index.html'))


def load_activity(day):
    try:
        with open(os.path.join(WEB, day, ACTIVITY)) as f:
            return json.load(f)
    except Exception:
        return {}


def save_activity(day, act):
    ddir = os.path.join(WEB, day)
    os.makedirs(ddir, exist_ok=True)
    tmp = os.path.join(ddir, '.activity.tmp')
    with open(tmp, 'w') as f:
        json.dump(act, f)
    os.replace(tmp, os.path.join(ddir, ACTIVITY))


# ---------------------------------------------------------------- main loop
class Watch:
    def __init__(self):
        for d in (WEB, SPOOL):
            os.makedirs(d, exist_ok=True)
        self.an = Analyser()
        self.ring = deque(maxlen=int((PRE_ROLL + START_BLOCKS * BLOCK_SEC + 20) * SR / N))
        self.samples = 0
        self.t0 = time.time()
        self.capture = None          # the find being recorded, if any
        self.recent = deque(maxlen=START_BLOCKS)
        self.below = 0
        self.day = None
        self.activity = {}
        self.last_refresh = 0
        self.busy = threading.Lock()
        self.mb_ok = True          # checked properly at the first refresh
        self.restore()

    def now(self):
        t = self.t0 + self.samples / SR
        if not FAST and abs(time.time() - t) > 5:      # stream stalled or reconnected
            self.t0 = time.time() - self.samples / SR
            t = time.time()
        return t

    def restore(self):
        try:
            with open(STATE) as f:
                st = json.load(f)
            if time.time() - st.get('saved', 0) < 3600 and not FAST and self.an.load(st['history']):
                log('picked up where it left off, no need to relearn')
        except Exception:
            pass

    def save_state(self):
        tmp = STATE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'saved': time.time(), 'history': self.an.save()}, f)
        os.replace(tmp, STATE)

    def listening_text(self):
        n = min(len(h) for h in self.an.history.values())
        if n < WARMUP_BLOCKS:
            left = int((WARMUP_BLOCKS - n) * BLOCK_SEC / 60) + 1
            return 'Learning what normal sounds like, about %d minute%s to go.' % (left, '' if left == 1 else 's')
        if self.capture:
            return 'Recording a find right now.'
        return 'Listening.'

    def start_capture(self, now, score, band):
        lead = list(self.ring)
        start = now - len(lead) * N / SR
        t = utc(start)
        day, stem = t.strftime('%Y-%m-%d'), t.strftime('%H%M%S')
        path = os.path.join(SPOOL, '%s_%s.f32' % (day, stem))
        f = open(path, 'wb')
        for chunk in lead:
            f.write(chunk)
        self.capture = {'f': f, 'path': path, 'day': day, 'stem': stem, 'start': start,
                        'peak': score, 'band': band, 'scores': [score]}
        log('find started', day, stem, 'score %.1f' % score, band)

    def end_capture(self, now, wait=False):
        c, self.capture = self.capture, None
        c['f'].close()
        start_min = (c['start'] - utc(c['start']).replace(hour=0, minute=0, second=0,
                                                          microsecond=0).timestamp()) / 60
        meta = {'day': c['day'], 'stem': c['stem'], 'start': c['start'], 'length': now - c['start'],
                'peak': c['peak'], 'band': c['band'], 'mean': float(np.mean(c['scores'])),
                'start_min': start_min}
        th = threading.Thread(target=self.finish_and_list, args=(c['path'], meta), daemon=not wait)
        th.start()
        if wait:
            th.join()

    def finish_and_list(self, path, meta):
        with self.busy:
            try:
                finish(path, meta)
                self.mb_ok = sync_to_mb()
                build_page(self.now(), self.listening_text(), dict(self.activity), self.mb_ok)
            except Exception as e:
                log('could not finish a find:', e)

    def refresh(self, now):
        if not self.busy.acquire(blocking=False):
            return
        def job():
            try:
                save_activity(self.day, dict(self.activity))
                self.save_state()
                self.mb_ok = sync_to_mb()
                tidy(now)
                build_page(now, self.listening_text(), dict(self.activity), self.mb_ok)
            except Exception as e:
                log('refresh failed:', e)
            finally:
                self.busy.release()
        threading.Thread(target=job, daemon=True).start()

    def on_block(self, now):
        day = utc(now).strftime('%Y-%m-%d')
        if day != self.day:
            if self.day:
                save_activity(self.day, self.activity)
            self.day, self.activity = day, load_activity(day)
        res = self.an.block()
        if res is None:
            return
        score, band = res
        minute = str(int((now - utc(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()) // 60))
        self.activity[minute] = round(max(self.activity.get(minute, 0.0), score), 2)
        self.recent.append(score)
        smooth = float(np.mean(self.recent))
        if self.capture:
            c = self.capture
            c['scores'].append(score)
            if score > c['peak']:
                c['peak'], c['band'] = score, band
            self.below = self.below + 1 if smooth < END_THRESH else 0
            if self.below >= END_BLOCKS or now - c['start'] >= MAX_LEN:
                self.below = 0
                self.end_capture(now)
        else:
            if len(self.recent) == START_BLOCKS and smooth >= THRESH:
                self.start_capture(now, max(self.recent), band)

    def run(self):
        src = open_source()
        log('listening to', SOURCE)
        frames = 0
        try:
            while True:
                raw = read_exact(src.stdout, N * 4)
                if raw is None:
                    log('stream ended')
                    break
                self.samples += N
                self.ring.append(raw)
                if self.capture:
                    self.capture['f'].write(raw)
                self.an.frame(np.frombuffer(raw, dtype=np.float32))
                frames += 1
                if frames % FRAMES_PER_BLOCK == 0:
                    now = self.now()
                    self.on_block(now)
                    if now - self.last_refresh >= REFRESH_SEC:
                        self.last_refresh = now
                        self.refresh(now)
        finally:
            now = self.now()
            if self.capture:
                self.end_capture(now, wait=True)
            with self.busy:
                if self.day:
                    save_activity(self.day, dict(self.activity))
                self.save_state()
                self.mb_ok = sync_to_mb()
                build_page(now, self.listening_text(), self.activity, self.mb_ok)
            src.kill()


def stop(*a):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)      # one is enough, let it finish tidily
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, stop)
    Watch().run()
    sys.exit(1)          # the stream went away: systemd starts it again


if __name__ == '__main__':
    main()
