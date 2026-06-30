"""
BOREALIS — Streaming Audio OS v4
Pi Zero 2W + Pirate Audio HAT (ST7789 240x240, 4 GPIO buttons, PCM5100A DAC)
"""

import time, json, os, random, threading, subprocess, re, io, sqlite3, signal, sys, argparse
from datetime import datetime
import urllib.request
import vlc, yt_dlp
try:
    import st7789 as ST7789
    _ST7789_OK = True
except ImportError:
    ST7789 = None
    _ST7789_OK = False
from PIL import Image, ImageDraw, ImageFont, ImageEnhance
from flask import Flask, jsonify, request

try:
    import gpiod
    _GPIO_OK = True
except ImportError:
    _GPIO_OK = False

# DISPLAY

def _init_borealis_display(retries=3):
    if not _ST7789_OK:
        raise OSError("st7789 not installed — use --headless")
    import time as _t
    for attempt in range(retries):
        try:
            d = ST7789.ST7789(port=0, cs=ST7789.BG_SPI_CS_FRONT, dc=9, backlight=13,
                              spi_speed_hz=80_000_000, offset_left=0, offset_top=0)
            d.begin(); return d
        except OSError as e:
            if "Errno 16" in str(e) and attempt < retries-1:
                print(f"[display] GPIO busy, retrying ({attempt+1}/{retries})")
                _t.sleep(2)
            else: raise

class _DummyDisp:
    def display(self, _img): pass

if '--headless' in sys.argv:
    disp = _DummyDisp(); print("[BOREALIS] Headless mode")
else:
    try: disp = _init_borealis_display()
    except OSError as e: print(f"[display] {e}"); disp = _DummyDisp()

W, H = 240, 240
canvas = Image.new("RGB", (W, H), (0, 0, 0))
draw   = ImageDraw.Draw(canvas)

_brightness = 100

def set_brightness(level):
    global _brightness
    _brightness = max(0, min(100, int(level)))
    import glob
    bl = glob.glob("/sys/class/backlight/*/brightness")
    if bl:
        try:
            mx = int(open(bl[0].replace("brightness","max_brightness")).read().strip())
            open(bl[0],"w").write(str(int(mx * _brightness / 100)))
            return
        except Exception: pass

def _font(name, size):
    for d in ["/usr/share/fonts/truetype/dejavu/",
              "/usr/share/fonts/truetype/freefont/"]:
        p = d + name
        if os.path.exists(p):
            try: return ImageFont.truetype(p, size)
            except: pass
    return ImageFont.load_default()

FXL  = _font("DejaVuSans-Bold.ttf", 22)
FLG  = _font("DejaVuSans-Bold.ttf", 18)
FMD  = _font("DejaVuSans.ttf",      15)
FSM  = _font("DejaVuSans.ttf",      13)
FXS  = _font("DejaVuSans.ttf",      11)

BG   = (6,  8, 14);  S1 = (12,16,24);   S2 = (20,26,38)
BDR  = (32,42,60);   FG = (220,225,235); DIM = (75,85,105)
TEAL = (0,200,170);  PURP= (140,80,220); AMBR= (255,175,0)
GRN  = (0,210,90);   RED = (210,50,50);  WHT = (255,255,255)

def dc():    draw.rectangle((0,0,W,H), fill=BG)
def dline(y, col=BDR, x0=0, x1=None): draw.line([(x0,y),(x1 or W,y)], fill=col)
def drefresh(): disp.display(canvas)

def tw(text, font):
    """Pixel width of text."""
    bb = draw.textbbox((0,0), text, font=font)
    return bb[2] - bb[0]

def trunc(text, font, max_px):
    """Truncate text to fit max_px pixels, adding … if needed."""
    if not text: return ""
    if tw(text, font) <= max_px: return text
    while text and tw(text + "…", font) > max_px:
        text = text[:-1]
    return text + "…" if text else "…"

def dt(x, y, msg, col=FG, font=None, cx=False, rx=False, max_px=None):
    if not msg: return
    font = font or FMD
    s    = str(msg)
    if max_px: s = trunc(s, font, max_px)
    if not s: return
    bb   = draw.textbbox((0,0), s, font=font)
    _tw  = bb[2] - bb[0]
    if cx: x = (W - _tw) // 2
    if rx: x = x - _tw
    draw.text((x, y), s, font=font, fill=col)

def dbar(x, y, w, h, pct, fg=TEAL, bg=S2, r=3):
    draw.rounded_rectangle([x,y,x+w,y+h], radius=r, fill=bg)
    fw = max(0, int(max(0,min(1,pct)) * (w-2)))
    if fw: draw.rounded_rectangle([x+1,y+1,x+1+fw,y+h-1], radius=max(1,r-1), fill=fg)

def dpill(x, y, text, col=TEAL, tcol=BG, font=None):
    font = font or FXS
    bb   = draw.textbbox((0,0), text, font=font)
    _tw  = bb[2] - bb[0]
    draw.rounded_rectangle([x,y,x+_tw+10,y+14], radius=7, fill=col)
    draw.text((x+5,y+1), text, font=font, fill=tcol)

def fmt_time(s):
    s = int(s or 0)
    return f"{s//60}:{s%60:02d}"

# BUTTONS

# Pirate Audio physical buttons: A=5 B=6 X=16 Y=24
# X scrolls up, Y scrolls down, A selects, B cancels
BTN_UP=16; BTN_DOWN=24; BTN_BACK=6; BTN_ENTER=5
_BTNS=[BTN_UP,BTN_DOWN,BTN_BACK,BTN_ENTER]
_chip=None; _lines=None

def _setup_gpio():
    global _chip, _lines
    if not _GPIO_OK: return
    try:
        chip_path = next(
            (p for p in ["/dev/gpiochip0","/dev/gpiochip1","/dev/gpiochip2"]
             if os.path.exists(p)), "/dev/gpiochip0")
        _chip  = gpiod.Chip(chip_path)
        _lines = _chip.request_lines(
            config={tuple(_BTNS): gpiod.LineSettings(
                direction=gpiod.line.Direction.INPUT,
                bias=gpiod.line.Bias.PULL_UP,
                active_low=True)},
            consumer="borealis")
        print("[gpio] OK")
    except Exception as e: print(f"[gpio] {e}")

# ── Button state machine ─────────────────────────────────────────────────
# Simple, reliable: track previous level per pin, fire events on transitions.
# All timing in seconds using time.time().

_B = {}   # pin -> {"prev":bool, "press_t":float, "long_fired":bool, "ff_t":float, "consumed":bool}

LONG   = 0.75
FF_INT = 0.25

def _active(pin):
    if _lines is None: return False
    try: return _lines.get_value(pin) == gpiod.line.Value.ACTIVE
    except: return False

def _poll():
    """
    Called once per loop BEFORE any btn() calls.
    Tracks rising edge (press start) per pin.
    Sets "rose" flag True for exactly one frame on new press.
    """
    now = time.time()
    for pin in [BTN_UP, BTN_DOWN, BTN_BACK, BTN_ENTER]:
        active = _active(pin)
        s = _B.setdefault(pin, {
            "prev": False, "press_t": 0.0,
            "long_fired": False, "ff_t": 0.0, "rose": False
        })
        rose = active and not s["prev"]   # rising edge this frame
        if rose:
            s["press_t"]    = now
            s["long_fired"] = False
            s["ff_t"]       = 0.0
        if not active:
            s["long_fired"] = False
        s["rose"] = rose
        s["prev"] = active

def btn(pin):
    """
    True on the rising edge of a press — exactly one frame.
    Will NOT fire if the button is still held from last press.
    """
    s = _B.get(pin, {})
    if not s.get("rose"): return False
    # Mark consumed so btn_long can't also fire
    s["rose"] = False
    return True

def btn_long(pin):
    """True once when held >= LONG seconds."""
    s = _B.get(pin, {})
    if not s.get("prev"): return False
    if s.get("long_fired"): return False
    if time.time() - s.get("press_t", time.time()) >= LONG:
        s["long_fired"] = True
        # Suppress any pending rose event
        s["rose"] = False
        return True
    return False

def btn_ff(pin):
    """True repeatedly while held past LONG threshold, every FF_INT seconds."""
    s = _B.get(pin, {})
    if not s.get("prev") or not s.get("long_fired"): return False
    now = time.time()
    if now - s.get("ff_t", 0) >= FF_INT:
        s["ff_t"] = now; return True
    return False

# SCREENSAVER

_last_btn_t   = time.time()
_saver_active = False
SAVER_TIMEOUT = 120

def poke():
    global _last_btn_t, _saver_active
    _last_btn_t = time.time(); _saver_active = False

def check_saver():
    global _saver_active
    if time.time() - _last_btn_t > SAVER_TIMEOUT:
        _saver_active = True

def draw_saver():
    dc()
    dt(0, 85,  time.strftime("%H:%M"), DIM, FXL, cx=True)
    dt(0, 115, time.strftime("%a %b %d"), DIM, FSM, cx=True)
    if is_playing and src_title:
        dt(0, 145, trunc(src_title, FXS, W-20), DIM, FXS, cx=True)
    drefresh()

# THUMBNAIL CACHE

_thumb_cache   = {}
_thumb_current = None
_thumb_url_cur = ""
_thumb_lock    = threading.Lock()

def _fetch_thumb(url):
    global _thumb_current
    if not url: return
    with _thumb_lock:
        if url in _thumb_cache: _thumb_current = _thumb_cache[url]; return
    try:
        req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r: data = r.read()
        img = Image.open(io.BytesIO(data)).convert("RGB")
        iw, ih = img.size; s = min(iw, ih)
        img = img.crop(((iw-s)//2,(ih-s)//2,(iw+s)//2,(ih+s)//2))
        img = img.resize((W,H), Image.LANCZOS)
        img = ImageEnhance.Brightness(img).enhance(0.28)
        with _thumb_lock:
            # Keep cache small — max 10 thumbs
            if len(_thumb_cache) >= 10:
                oldest = next(iter(_thumb_cache)); del _thumb_cache[oldest]
            _thumb_cache[url] = img; _thumb_current = img
    except Exception as e: print(f"[thumb] {e}")

def fetch_thumb_async(url):
    global _thumb_url_cur
    _thumb_url_cur = url
    threading.Thread(target=_fetch_thumb, args=(url,), daemon=True).start()

def get_thumb():
    with _thumb_lock: return _thumb_current

def clear_thumb():
    global _thumb_current, _thumb_url_cur
    with _thumb_lock: _thumb_current = None
    _thumb_url_cur = ""

# SQLITE HISTORY / CACHE

BASE     = os.path.dirname(os.path.abspath(__file__))
DB_FILE  = os.path.join(BASE, "borealis.db")

def _resolve_user_home():
    """Return the real user's home directory even when running under sudo."""
    for env in ("SUDO_USER", "LOGNAME", "USER"):
        user = os.environ.get(env)
        if user and user != "root":
            import pwd
            try: return pwd.getpwnam(user).pw_dir
            except KeyError: pass
    return os.path.expanduser("~")

USER_HOME  = _resolve_user_home()
MUSIC_DIR  = os.path.join(USER_HOME, "music")
VIDEOS_DIR = os.path.join(USER_HOME, "Videos")

_parser = argparse.ArgumentParser(description="BOREALIS Streaming Audio OS")
_parser.add_argument("--host",     default="0.0.0.0", help="Web UI bind address")
_parser.add_argument("--port",     default=7777, type=int, help="Web UI port (default: 7777)")
_parser.add_argument("--headless", action="store_true", help="Skip display and GPIO")
_args, _ = _parser.parse_known_args()
_db_lock = threading.Lock()

def _db():
    return sqlite3.connect(DB_FILE, timeout=5)

def init_db():
    with _db_lock:
        con = _db()
        con.executescript("""
        CREATE TABLE IF NOT EXISTS history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            url         TEXT NOT NULL,
            title       TEXT,
            src_type    TEXT,
            played_at   TEXT,
            duration_played INTEGER DEFAULT 0,
            play_count  INTEGER DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_url ON history(url);
        CREATE INDEX IF NOT EXISTS idx_played ON history(played_at DESC);
        CREATE TABLE IF NOT EXISTS resume (
            url         TEXT PRIMARY KEY,
            position    INTEGER DEFAULT 0,
            updated_at  TEXT
        );
        """)
        con.commit(); con.close()

def db_record_play(url, title, src_type):
    """Insert or increment play count."""
    if not url: return
    def _w():
        with _db_lock:
            try:
                con = _db()
                now = datetime.now().isoformat()
                # Check if same URL played recently (within 60s) — avoid duplicates
                row = con.execute(
                    "SELECT id,play_count FROM history WHERE url=? ORDER BY played_at DESC LIMIT 1",
                    (url,)).fetchone()
                if row:
                    con.execute(
                        "UPDATE history SET play_count=play_count+1, played_at=?, title=? WHERE id=?",
                        (now, title, row[0]))
                else:
                    con.execute(
                        "INSERT INTO history (url,title,src_type,played_at) VALUES (?,?,?,?)",
                        (url, title, src_type, now))
                # Prune to 500 entries
                con.execute(
                    "DELETE FROM history WHERE id NOT IN "
                    "(SELECT id FROM history ORDER BY played_at DESC LIMIT 500)")
                con.commit(); con.close()
            except Exception as e: print(f"[db] record_play: {e}")
    threading.Thread(target=_w, daemon=True).start()

def db_update_duration(url, secs):
    if not url or secs < 5: return
    def _w():
        with _db_lock:
            try:
                con = _db()
                con.execute(
                    "UPDATE history SET duration_played=duration_played+? "
                    "WHERE url=? AND id=(SELECT id FROM history WHERE url=? "
                    "ORDER BY played_at DESC LIMIT 1)",
                    (secs, url, url))
                con.commit(); con.close()
            except: pass
    threading.Thread(target=_w, daemon=True).start()

def db_save_resume(url, position):
    if not url or position < 5: return
    with _db_lock:
        try:
            con = _db()
            con.execute(
                "INSERT OR REPLACE INTO resume (url,position,updated_at) VALUES (?,?,?)",
                (url, int(position), datetime.now().isoformat()))
            con.commit(); con.close()
        except: pass

def db_get_resume(url):
    with _db_lock:
        try:
            con = _db()
            row = con.execute("SELECT position FROM resume WHERE url=?", (url,)).fetchone()
            con.close()
            return row[0] if row else 0
        except: return 0

def db_recent(limit=30):
    with _db_lock:
        try:
            con = _db()
            rows = con.execute(
                "SELECT url,title,src_type,played_at,play_count FROM history "
                "ORDER BY played_at DESC LIMIT ?", (limit,)).fetchall()
            con.close()
            return [{"url":r[0],"title":r[1],"type":r[2],"ts":r[3],"plays":r[4]} for r in rows]
        except: return []

def db_most_played(limit=20):
    with _db_lock:
        try:
            con = _db()
            rows = con.execute(
                "SELECT url,title,src_type,play_count FROM history "
                "GROUP BY url ORDER BY SUM(play_count) DESC LIMIT ?", (limit,)).fetchall()
            con.close()
            return [{"url":r[0],"title":r[1],"type":r[2],"plays":r[3]} for r in rows]
        except: return []

def db_smart_suggestions(limit=5):
    """Stations played at similar hour of day, ranked by frequency."""
    hour = datetime.now().hour
    with _db_lock:
        try:
            con = _db()
            rows = con.execute(
                "SELECT url,title,src_type,COUNT(*) as cnt FROM history "
                "WHERE src_type='radio' AND "
                "CAST(strftime('%H',played_at) AS INTEGER) BETWEEN ? AND ? "
                "GROUP BY url ORDER BY cnt DESC LIMIT ?",
                (max(0,hour-2), min(23,hour+2), limit)).fetchall()
            con.close()
            return [{"url":r[0],"title":r[1],"type":r[2],"plays":r[3]} for r in rows]
        except: return []

# PLAYBACK ENGINE

_vlc_aout = "alsa"
try:
    _pactl = subprocess.run(["pactl","info"],capture_output=True,timeout=2)
    if _pactl.returncode == 0: _vlc_aout = "pulse"
except Exception: pass

vlci   = vlc.Instance(f"--aout={_vlc_aout}","--quiet","--network-caching=1500","--live-caching=1500","--file-caching=1000")
player = vlci.media_player_new()

volume=70; is_playing=False; _paused=False; muted=False; _mute_vol=70
now_playing=""; src_type=""; src_title=""; src_duration=0
_last_url=""; _meta_t=0.0; _recon_t=0.0
_play_start=0.0  # wall time when playback started (for duration tracking)

shuffle=False; repeat=False

def _play(url, title="", stype="", duration=0, thumb_url="", resume=False):
    global is_playing,now_playing,src_type,src_title,src_duration
    global _last_url,_play_start
    if not url: return
    # Stop and release current media before starting new one
    try:
        player.stop()
        old_media = player.get_media()
        if old_media: old_media.release()
    except Exception: pass
    # Save duration played for previous track
    if _last_url and _play_start:
        db_update_duration(_last_url, int(time.time()-_play_start))
    _last_url=url; src_type=stype; src_title=title
    src_duration=duration; now_playing=""; clear_thumb()
    if thumb_url: fetch_thumb_async(thumb_url)
    media = vlci.media_new(url)
    player.set_media(media)
    player.audio_set_volume(volume if not muted else 0)
    player.play()
    is_playing=True; _paused=False; _play_start=time.time()
    if stype=='local' and url.startswith('file://'):
        threading.Thread(target=apply_replaygain,args=(url[7:],),daemon=True).start()
    db_record_play(url, title, stype)
    # Resume position for podcasts/youtube
    if resume and stype in ("podcast","youtube"):
        pos = db_get_resume(url)
        if pos > 10:
            def _seek_after_start():
                time.sleep(1.5)
                try: player.set_time(pos*1000)
                except: pass
            threading.Thread(target=_seek_after_start, daemon=True).start()

def pause():
    """Pause playback — keeps stream URL so it can resume."""
    global is_playing, _paused
    player.pause()
    is_playing = False
    _paused    = True

def resume():
    """Resume a paused stream."""
    global is_playing, _paused, _play_start
    player.play()
    is_playing  = True
    _paused     = False
    _play_start = time.time()

def stop():
    """Stop playback entirely and clear state."""
    global is_playing, _paused, now_playing, _last_url, _play_start
    if _last_url and _play_start:
        db_update_duration(_last_url, int(time.time()-_play_start))
        pos, _ = get_position()
        db_save_resume(_last_url, pos)
    player.stop()
    is_playing  = False
    _paused     = False
    now_playing = ""
    _last_url   = ""
    _play_start = 0.0
    clear_thumb()

def toggle():
    """Pause if playing, resume if paused. Does NOT stop."""
    if is_playing:
        pause()
    elif _paused and _last_url:
        resume()
    elif _last_url:
        # Was stopped but has URL — restart
        _play(_last_url, src_title, src_type, src_duration)

def set_vol(v):
    global volume
    volume = max(0, min(100, v))
    if not muted: player.audio_set_volume(volume)

def adj_vol(d): set_vol(volume+d)

def toggle_mute():
    global muted
    if muted: muted=False; player.audio_set_volume(volume)
    else: muted=True; player.audio_set_volume(0)

def _is_seekable():
    try: d=player.get_length(); return d is not None and d > 0
    except: return False

def seek_rel(secs):
    if not _is_seekable(): return
    try:
        t = player.get_time()
        if t >= 0: player.set_time(max(0, t + secs*1000))
    except: pass

def seek_abs(secs):
    if not _is_seekable(): return
    try: player.set_time(max(0, int(secs*1000)))
    except: pass

def seek_pct(pct):
    _, dur = get_position()
    if dur > 0: seek_abs(pct * dur)

def get_position():
    try:
        t = player.get_time(); d = player.get_length()
        if t > 0 and d > 0: return t//1000, d//1000
    except: pass
    return 0, 0

def poll_meta():
    global now_playing, _meta_t
    if not is_playing: return
    if time.time()-_meta_t < 4: return
    try:
        media = player.get_media()
        if media:
            m = media.get_meta(vlc.Meta.NowPlaying)
            if m: now_playing = m
    except: pass
    _meta_t = time.time()

def check_reconnect():
    global _recon_t
    if not is_playing or _paused or not _last_url or src_type in ("youtube","podcast","local"): return
    if time.time()-_recon_t < 12: return
    state = player.get_state()
    if state in (vlc.State.Ended, vlc.State.Error, vlc.State.Stopped):
        _recon_t=time.time(); print("[player] reconnecting...")
        _play(_last_url, src_title, src_type)

def check_repeat():
    if not is_playing or _paused: return
    state = player.get_state()
    if state not in (vlc.State.Ended, vlc.State.Stopped): return
    if repeat and _last_url: _play(_last_url, src_title, src_type, src_duration)
    elif queue: q_next()

# VISUALIZER

_vb=[0.0]*10; _vp=[0.0]*10; _vt_=[0.0]*10

def tick_viz():
    now=time.time()
    if not is_playing or volume==0 or muted:
        for i in range(10): _vb[i]=max(0,_vb[i]*.87); _vp[i]=max(0,_vp[i]-1.2)
        return
    v=volume/100.0
    for i in range(10):
        if   i<3: t=random.uniform(55,115) if random.random()>.75 else random.uniform(8,30);  sm=0.22
        elif i<7: t=random.uniform(20,80); sm=0.38
        else:     t=random.uniform(8,46);  sm=0.58
        t*=v; _vb[i]=_vb[i]*(1-sm)+t*sm
        if _vb[i]>_vp[i]: _vp[i]=_vb[i]; _vt_[i]=now
        elif now-_vt_[i]>.55: _vp[i]=max(0,_vp[i]-1.4)

def draw_viz(x0=8, yf=168, bw=19, gap=3, mh=78):
    for i in range(10):
        h  = max(2, min(int(_vb[i]), mh))
        pk = max(2, min(int(_vp[i]), mh))
        x  = x0 + i*(bw+gap)
        c  = TEAL if i<3 else AMBR if i<7 else PURP
        draw.rectangle([x,yf-h, x+bw,yf],      fill=c)
        draw.rectangle([x,yf-pk,x+bw,yf-pk+2], fill=WHT)

# RADIO

ST_FILE  = os.path.join(BASE, "radio_stations.json")
stations = []; st_idx = 0

def load_stations():
    global stations
    if os.path.exists(ST_FILE):
        with open(ST_FILE) as f: stations = json.load(f).get("stations",[])

def save_stations():
    with open(ST_FILE,"w") as f: json.dump({"stations":stations},f,indent=2)

def stations_to_m3u():
    lines = ["#EXTM3U"]
    for s in stations:
        lines.append(f"#EXTINF:-1,{s['name']}")
        lines.append(s['url'])
    return "\n".join(lines)

def stations_from_m3u(text):
    imported = []
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    i = 0
    while i < len(lines):
        if lines[i].startswith("#EXTINF") and "," in lines[i]:
            name = lines[i].split(",",1)[1].strip()
            if i+1 < len(lines) and not lines[i+1].startswith("#"):
                imported.append({"name":name,"url":lines[i+1].strip(),"group":""}); i+=2; continue
        elif lines[i] and not lines[i].startswith("#"):
            imported.append({"name":lines[i].strip(),"url":lines[i].strip(),"group":""})
        i += 1
    return imported

def play_station(idx=None):
    global st_idx
    if not stations: return
    if idx is not None: st_idx = idx % len(stations)
    s = stations[st_idx]; _play(s["url"], s["name"], "radio")

def next_station():
    global st_idx
    if not stations: return
    if shuffle: st_idx = random.randint(0, len(stations)-1)
    else: st_idx = (st_idx+1) % len(stations)
    play_station()

def prev_station():
    global st_idx
    if not stations: return
    st_idx = (st_idx-1) % len(stations); play_station()

# QUEUE

queue=[]; q_active=False

def q_add(title, url, stype="url", thumb=""):
    queue.append({"title":title,"url":url,"type":stype,"thumb":thumb})

def q_insert_next(title, url, stype="url", thumb=""):
    queue.insert(0, {"title":title,"url":url,"type":stype,"thumb":thumb})

def q_next():
    global q_active
    if not queue: q_active=False; return
    if shuffle: item=queue.pop(random.randint(0,len(queue)-1))
    else: item=queue.pop(0)
    _play(item["url"],item["title"],item["type"],thumb_url=item.get("thumb",""))
    q_active=True

def check_queue():
    if not q_active or not queue: return
    state = player.get_state()
    if state in (vlc.State.Ended,vlc.State.Stopped): q_next()

# YT-DLP

_yt_status=""
YDL_OPTS={
    "format": "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio[ext=aac]/bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "nocheckcertificate": True,
    "socket_timeout": 15,
}

def _resolve(url):
    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info=ydl.extract_info(url,download=False)
        if "entries" in info: info=info["entries"][0]
        return {"url":info.get("url") or info.get("webpage_url",url),
                "title":info.get("title",url),
                "duration":info.get("duration",0) or 0,
                "thumb":info.get("thumbnail","")}

_resolve_lock = threading.Lock()

def play_url_async(url, add_to_queue=False):
    global _yt_status
    if _resolve_lock.locked() and not add_to_queue:
        _yt_status = "Already resolving — please wait"
        return
    _yt_status = "Resolving..."
    def _w():
        global _yt_status
        with _resolve_lock:
            try:
                r = _resolve(url); _yt_status = ""
                if add_to_queue: q_add(r["title"],r["url"],"url",r["thumb"])
                else: _play(r["url"],r["title"],"youtube",r["duration"],r["thumb"],resume=True)
            except Exception as e: _yt_status = f"Error: {str(e)[:60]}"
    threading.Thread(target=_w, daemon=True).start()

def search_youtube(query):
    opts=dict(YDL_OPTS); opts["extract_flat"]="in_playlist"
    with yt_dlp.YoutubeDL(opts) as ydl:
        info=ydl.extract_info(f"ytsearch8:{query}",download=False)
        return [{"title":e.get("title","?"),
                 "url":f"https://youtube.com/watch?v={e.get('id','')}",
                 "duration":e.get("duration",0),
                 "thumb":e.get("thumbnail","")}
                for e in (info.get("entries") or [])]

# SETTINGS

SETTINGS_FILE = os.path.join(BASE, "settings.json")

DEFAULTS = {
    "volume":           70,
    "screensaver_secs": 120,
    "default_sink":     "",
    "startup_station":  -1,   # -1 = don't auto-play
    "crossfade_secs":   0,    # 0 = disabled
    "replaygain":       False,
    "repeat_mode":      "all",  # "off" | "one" | "all"
}

_cfg = dict(DEFAULTS)

def load_settings():
    global _cfg, SAVER_TIMEOUT, repeat
    if os.path.exists(SETTINGS_FILE):
        try:
            saved = json.load(open(SETTINGS_FILE))
            _cfg.update(saved)
        except: pass
    SAVER_TIMEOUT = _cfg["screensaver_secs"]

def save_settings():
    with open(SETTINGS_FILE,"w") as f:
        json.dump(_cfg, f, indent=2)

def cfg(key, val=None):
    """Get or set a setting."""
    if val is None:
        return _cfg.get(key, DEFAULTS.get(key))
    _cfg[key] = val
    save_settings()

# GAPLESS / CROSSFADE / REPEAT-ONE

_crossfade_thread = None
_cf_active        = False
repeat_mode       = "all"  # "off" | "one" | "all"

def _do_crossfade(next_url, next_title, next_stype, next_dur, next_thumb):
    """Fade out current, start next, fade in. Runs in thread."""
    global _cf_active
    _cf_active = True
    secs = int(cfg("crossfade_secs") or 0)
    if secs < 1: secs = 1
    steps = 20
    step_t = secs / steps
    # Fade out
    orig_vol = volume
    for i in range(steps):
        if not is_playing: break
        player.audio_set_volume(max(0, int(orig_vol * (1 - i/steps))))
        time.sleep(step_t)
    # Start next track at 0 volume
    _play(next_url, next_title, next_stype, next_dur, next_thumb)
    player.audio_set_volume(0)
    # Fade in
    for i in range(steps+1):
        player.audio_set_volume(int(orig_vol * i/steps))
        time.sleep(step_t)
    set_vol(orig_vol)
    _cf_active = False

def advance_queue():
    """Called when current track ends. Handles repeat-one, crossfade, gapless."""
    global repeat_mode
    rm = cfg("repeat_mode") or "all"

    if rm == "one" and _last_url:
        # Repeat current track
        _play(_last_url, src_title, src_type, src_duration)
        return

    if not queue: return

    next_item = queue[0] if not shuffle else queue[random.randint(0,len(queue)-1)]

    if int(cfg("crossfade_secs") or 0) > 0:
        t = threading.Thread(
            target=_do_crossfade,
            args=(next_item["url"], next_item["title"],
                  next_item.get("type","url"), 0,
                  next_item.get("thumb","")),
            daemon=True)
        t.start()
        if not shuffle: queue.pop(0)
        else: queue.remove(next_item)
    else:
        q_next()

def check_track_end():
    """Unified end-of-track handler called every main loop tick."""
    if not is_playing or _paused: return
    state = player.get_state()
    if state not in (vlc.State.Ended, vlc.State.Stopped): return
    rm = cfg("repeat_mode") or "off"
    if rm == "one" and _last_url:
        _play(_last_url, src_title, src_type, src_duration)
    elif queue:
        advance_queue()
    elif rm == "all" and _last_url and src_type not in ("radio",):
        _play(_last_url, src_title, src_type, src_duration)

# REPLAYGAIN

def apply_replaygain(path):
    """Read ReplayGain tags from file and apply as VLC audio gain."""
    if not cfg("replaygain"): return
    try:
        from tinytag import TinyTag
        tag = TinyTag.get(path)
        # Try track gain first, then album gain
        gain_str = (getattr(tag,"extra",{}) or {}).get("replaygain_track_gain") or                    (getattr(tag,"extra",{}) or {}).get("replaygain_album_gain")
        if gain_str:
            gain_db = float(re.search(r"[-+]?\d+\.?\d*", str(gain_str)).group())
            # VLC volume is 0-200 (100=normal). Gain is in dB.
            linear  = 10 ** (gain_db / 20.0)
            adjusted = int(volume * linear)
            adjusted = max(0, min(200, adjusted))
            player.audio_set_volume(adjusted)
    except: pass

# A-B LOOP

_ab_a    = None   # seconds
_ab_b    = None   # seconds
_ab_active = False

def ab_set_a():
    global _ab_a
    pos, _ = get_position()
    _ab_a  = pos
    return pos

def ab_set_b():
    global _ab_b, _ab_active
    pos, _ = get_position()
    _ab_b  = pos
    _ab_active = (_ab_a is not None and _ab_b is not None and _ab_b > _ab_a)
    return pos

def ab_clear():
    global _ab_a, _ab_b, _ab_active
    _ab_a = _ab_b = None
    _ab_active = False

def check_ab_loop():
    """Call every frame. Loops back to A when B is reached."""
    if not _ab_active or not is_playing: return
    pos, _ = get_position()
    if pos >= _ab_b:
        seek_abs(_ab_a)

# BOOKMARKS

BM_FILE    = os.path.join(BASE, "bookmarks.json")
_bookmarks = []

def load_bookmarks():
    global _bookmarks
    if os.path.exists(BM_FILE):
        try:
            with open(BM_FILE) as f: _bookmarks = json.load(f)
        except: _bookmarks = []

def save_bookmarks_file():
    with open(BM_FILE,"w") as f: json.dump(_bookmarks,f,indent=2)

def bookmark_add(name=None):
    pos, dur = get_position()
    if not _last_url: return None
    bm = {
        "name":     name or f"{src_title[:30]} @ {fmt_time(pos)}",
        "url":      _last_url,
        "title":    src_title,
        "type":     src_type,
        "position": pos,
        "duration": dur,
        "created":  datetime.now().isoformat(),
    }
    _bookmarks.insert(0, bm)
    if len(_bookmarks) > 100: _bookmarks.pop()
    save_bookmarks_file()
    return bm

def bookmark_play(idx):
    if 0 <= idx < len(_bookmarks):
        bm = _bookmarks[idx]
        _play(bm["url"], bm["title"], bm["type"])
        def _seek_after():
            time.sleep(1.5)
            seek_abs(bm["position"])
        threading.Thread(target=_seek_after, daemon=True).start()

def bookmark_delete(idx):
    if 0 <= idx < len(_bookmarks):
        _bookmarks.pop(idx)
        save_bookmarks_file()

# NAMED PLAYLISTS (fully implemented)

def playlist_save(name):
    if not name or not queue: return False
    _playlists[name] = [
        {"title":i["title"],"url":i["url"],"type":i.get("type","url")}
        for i in queue
    ]
    save_playlists()
    return True

def playlist_load(name):
    if name not in _playlists: return False
    queue.clear()
    for item in _playlists[name]:
        q_add(item["title"], item["url"], item.get("type","url"))
    return True

def playlist_delete(name):
    if name in _playlists:
        del _playlists[name]
        save_playlists()
        return True
    return False

def playlist_list():
    return [{"name":k,"count":len(v)} for k,v in _playlists.items()]

# STREAM RECORDING

_recording      = False
_rec_process    = None
_rec_path       = ""
REC_DIR         = os.path.join(BASE, "recordings")

def record_start():
    global _recording, _rec_process, _rec_path
    if _recording or not _last_url: return False
    os.makedirs(REC_DIR, exist_ok=True)
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = re.sub(r"[^\w\-]","_", src_title or "stream")[:40]
    _rec_path = os.path.join(REC_DIR, f"{ts}_{safe}.mp3")
    # Use ffmpeg to capture stream
    try:
        _rec_process = subprocess.Popen([
            "ffmpeg", "-y",
            "-i", _last_url,
            "-acodec", "libmp3lame",
            "-ab", "192k",
            "-t", "7200",   # max 2 hours
            _rec_path
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _recording = True
        return True
    except Exception as e:
        print(f"[rec] {e}")
        return False

def record_stop():
    global _recording, _rec_process
    if _rec_process:
        _rec_process.terminate()
        _rec_process = None
    _recording = False
    return _rec_path

def record_status():
    return {"recording": _recording, "path": _rec_path}

# FILE UPLOAD

UPLOAD_DIR = MUSIC_DIR
ALLOWED_EXTS = {".mp3",".flac",".ogg",".m4a",".wav",".aac",".opus"}

def handle_upload(file_storage, subdir=""):
    """Save an uploaded file to the music library. Returns path or None."""
    from werkzeug.utils import secure_filename
    fname = secure_filename(file_storage.filename)
    if not fname: return None
    ext = os.path.splitext(fname)[1].lower()
    if ext not in ALLOWED_EXTS: return None
    dest_dir = os.path.join(UPLOAD_DIR, subdir) if subdir else UPLOAD_DIR
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, fname)
    file_storage.save(dest)
    # Trigger library rescan in background
    lib_scan()
    return dest


# YT-DLP DOWNLOAD ENGINE
# Downloads go to ~/music so the library scanner picks them up.

DOWNLOAD_DIR = MUSIC_DIR  # ~/music — resolves correctly under sudo

# Download presets — each is a complete yt-dlp options dict
DOWNLOAD_PRESETS = {
    "mp3": {
        "label":       "MP3 — Best quality (recommended)",
        "format":      "bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR, "%(uploader)s/%(album)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "writethumbnail":   True,
        "embedthumbnail":   True,
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "flac": {
        "label":       "FLAC — Lossless (largest files)",
        "format":      "bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR, "%(uploader)s/%(album)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "flac", "preferredquality": "0"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "m4a": {
        "label":       "M4A/AAC — Smallest size, good quality",
        "format":      "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR, "%(uploader)s/%(album)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "0"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "writethumbnail":   True,
        "embedthumbnail":   True,
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "opus": {
        "label":       "Opus — Best quality/size ratio",
        "format":      "bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR, "%(uploader)s/%(album)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "opus", "preferredquality": "0"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "original": {
        "label":       "Original format — no conversion",
        "format":      "bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR, "%(uploader)s/%(album)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "playlist_mp3": {
        "label":       "Playlist → MP3 (organised by artist/album)",
        "format":      "bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR,
                           "%(uploader)s/%(album|playlist_title)s/%(playlist_index)02d - %(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "writethumbnail":   True,
        "embedthumbnail":   True,
        "yes_playlist":     True,
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "playlist_flac": {
        "label":       "Playlist → FLAC (organised by artist/album)",
        "format":      "bestaudio/best",
        "outtmpl":     os.path.join(DOWNLOAD_DIR,
                           "%(uploader)s/%(album|playlist_title)s/%(playlist_index)02d - %(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "flac", "preferredquality": "0"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "yes_playlist":     True,
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    # ── VIDEO PRESETS ─────────────────────────────────────────
    "video_best": {
        "label":       "Video — Best quality (MP4, 4K if available)",
        "format":      "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
        "outtmpl":     os.path.join(VIDEOS_DIR,
                           "%(uploader)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail"},
        ],
        "writethumbnail":   True,
        "embedthumbnail":   True,
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "video_1080": {
        "label":       "Video — 1080p HD (MP4)",
        "format":      "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]",
        "merge_output_format": "mp4",
        "outtmpl":     os.path.join(VIDEOS_DIR,
                           "%(uploader)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "video_720": {
        "label":       "Video — 720p (MP4, smaller file)",
        "format":      "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]",
        "merge_output_format": "mp4",
        "outtmpl":     os.path.join(VIDEOS_DIR,
                           "%(uploader)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "video_480": {
        "label":       "Video — 480p (MP4, smallest file)",
        "format":      "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480]",
        "merge_output_format": "mp4",
        "outtmpl":     os.path.join(VIDEOS_DIR,
                           "%(uploader)s/%(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
    "playlist_video": {
        "label":       "Playlist → Video 1080p (MP4, all episodes)",
        "format":      "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080]",
        "merge_output_format": "mp4",
        "outtmpl":     os.path.join(VIDEOS_DIR,
                           "%(playlist_title)s/%(playlist_index)02d - %(title)s.%(ext)s"),
        "postprocessors": [
            {"key": "FFmpegMetadata", "add_metadata": True},
        ],
        "yes_playlist":     True,
        "quiet":            True,
        "no_warnings":      True,
        "nocheckcertificate": True,
    },
}

# Preset categories for UI grouping
PRESET_CATEGORIES = {
    "🎵 Audio": ["mp3","flac","m4a","opus","original"],
    "📋 Playlist Audio": ["playlist_mp3","playlist_flac"],
    "🎬 Video": ["video_best","video_1080","video_720","video_480"],
    "📋 Playlist Video": ["playlist_video"],
}

# Active download queue and status
_dl_queue   = []   # [{id, url, preset, title, status, progress, error}]
_dl_lock    = threading.Lock()
_dl_counter = 0

def _make_dl_id():
    global _dl_counter
    _dl_counter += 1
    return _dl_counter

def _progress_hook(job_id):
    """Returns a yt-dlp progress hook that updates the job entry."""
    def hook(d):
        with _dl_lock:
            job = next((j for j in _dl_queue if j["id"] == job_id), None)
            if not job: return
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                pct = int((downloaded / total * 100) if total > 0 else 0)
                speed = d.get("_speed_str", "").strip()
                eta   = d.get("_eta_str", "").strip()
                job["status"]   = "downloading"
                job["progress"] = pct
                job["speed"]    = speed
                job["eta"]      = eta
            elif d["status"] == "finished":
                job["status"]   = "processing"
                job["progress"] = 100
            elif d["status"] == "error":
                job["status"]   = "error"
                job["error"]    = str(d.get("error", "Unknown error"))
    return hook

def dl_start(url, preset_key="mp3"):
    """Queue and start a download. Returns job id."""
    global _dl_queue
    preset = dict(DOWNLOAD_PRESETS.get(preset_key, DOWNLOAD_PRESETS["mp3"]))

    job_id = _make_dl_id()
    job    = {
        "id":       job_id,
        "url":      url,
        "preset":   preset_key,
        "title":    url,
        "status":   "queued",
        "progress": 0,
        "speed":    "",
        "eta":      "",
        "error":    "",
        "started":  datetime.now().isoformat(),
    }
    with _dl_lock:
        _dl_queue.append(job)

    def _worker():
        opts = dict(preset)
        opts["progress_hooks"] = [_progress_hook(job_id)]
        opts.pop("label", None)

        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        os.makedirs(VIDEOS_DIR, exist_ok=True)

        # First resolve title
        try:
            info_opts = {"quiet": True, "no_warnings": True,
                         "nocheckcertificate": True, "extract_flat": False}
            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info and "entries" not in info:
                    with _dl_lock:
                        j = next((j for j in _dl_queue if j["id"]==job_id), None)
                        if j: j["title"] = info.get("title", url)
        except: pass

        with _dl_lock:
            j = next((j for j in _dl_queue if j["id"]==job_id), None)
            if j: j["status"] = "downloading"

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            with _dl_lock:
                j = next((j for j in _dl_queue if j["id"]==job_id), None)
                if j:
                    j["status"]   = "done"
                    j["progress"] = 100
            # Trigger library rescan in background
            lib_scan()
        except Exception as e:
            with _dl_lock:
                j = next((j for j in _dl_queue if j["id"]==job_id), None)
                if j:
                    j["status"] = "error"
                    j["error"]  = str(e)[:120]

    threading.Thread(target=_worker, daemon=True).start()
    return job_id

def dl_cancel(job_id):
    """Remove a queued or done job."""
    with _dl_lock:
        for i, j in enumerate(_dl_queue):
            if j["id"] == job_id and j["status"] in ("queued", "done", "error"):
                _dl_queue.pop(i)
                return True
    return False

def dl_clear_done():
    """Remove all finished/errored jobs."""
    with _dl_lock:
        _dl_queue[:] = [j for j in _dl_queue if j["status"] not in ("done", "error")]

def dl_status():
    with _dl_lock:
        return list(_dl_queue)

def dl_search_then_download(query, preset_key="mp3", limit=8):
    """Search YouTube and return results — user picks which to download."""
    opts = {"quiet": True, "no_warnings": True,
            "nocheckcertificate": True, "extract_flat": "in_playlist"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        return [{"title": e.get("title","?"),
                 "url":   f"https://youtube.com/watch?v={e.get('id','')}",
                 "duration": e.get("duration", 0),
                 "thumb":    e.get("thumbnail", "")}
                for e in (info.get("entries") or [])]

# PODCASTS

POD_FILE=os.path.join(BASE,"podcasts.json"); podcasts=[]

def load_podcasts():
    global podcasts
    if os.path.exists(POD_FILE):
        with open(POD_FILE) as f: podcasts=json.load(f)

def save_podcasts():
    with open(POD_FILE,"w") as f: json.dump(podcasts,f,indent=2)

def add_podcast(feed_url):
    def _w():
        import feedparser
        try:
            d=feedparser.parse(feed_url); eps=[]
            for e in d.entries[:30]:
                enc=e.get("enclosures",[]); au=enc[0].href if enc else ""
                if au: eps.append({"title":e.get("title","Episode"),"url":au,"date":e.get("published","")})
            podcasts.append({"name":d.feed.get("title",feed_url),"url":feed_url,"episodes":eps})
            save_podcasts()
        except Exception as e: print(f"[podcast] {e}")
    threading.Thread(target=_w,daemon=True).start()

# BLUETOOTH

bt_devs=[]; bt_scanning=False; bt_status="Ready"

def _btcmd(cmds, timeout=15):
    """Run individual bluetoothctl subcommands — reliable on DietPi Trixie."""
    output = ""
    for cmd in cmds:
        try:
            r = subprocess.run(
                f"bluetoothctl {cmd}",
                shell=True, capture_output=True, text=True, timeout=timeout
            )
            output += r.stdout + r.stderr
        except Exception as e:
            output += str(e) + "\n"
    return output

def _bt_power_on():
    subprocess.run("bluetoothctl power on",      shell=True, timeout=5, capture_output=True)
    subprocess.run("bluetoothctl agent on",      shell=True, timeout=5, capture_output=True)
    subprocess.run("bluetoothctl default-agent", shell=True, timeout=5, capture_output=True)

def bt_scan():
    global bt_scanning,bt_status,bt_devs
    if bt_scanning: return
    bt_scanning=True; bt_status="Scanning..."
    def _w():
        global bt_scanning,bt_status,bt_devs
        try:
            _bt_power_on()
            subprocess.run("bluetoothctl scan on",  shell=True, timeout=3, capture_output=True)
            time.sleep(8)
            subprocess.run("bluetoothctl scan off", shell=True, timeout=3, capture_output=True)
            out = _btcmd(["devices"])
            devs=[]
            for l in out.splitlines():
                m=re.search(r"Device\s+([0-9A-F:]{17})\s+(.+)",l)
                if m: devs.append({"mac":m.group(1),"name":m.group(2).strip(),"connected":False})
            bt_devs=devs; bt_status=f"Found {len(devs)}"
        except Exception as e: bt_status=f"Error: {e}"
        finally: bt_scanning=False
    threading.Thread(target=_w,daemon=True).start()

def bt_connect(mac):
    global bt_status; bt_status="Connecting..."
    def _w():
        global bt_status
        _bt_power_on()
        # Pair (may already be paired — ignore error)
        subprocess.run(f"bluetoothctl pair {mac}",    shell=True, timeout=15, capture_output=True)
        # Trust so it auto-reconnects in future
        subprocess.run(f"bluetoothctl trust {mac}",   shell=True, timeout=5,  capture_output=True)
        # Connect
        r = subprocess.run(f"bluetoothctl connect {mac}", shell=True, timeout=20,
                           capture_output=True, text=True)
        out = r.stdout + r.stderr
        connected = "Connected" in out or "Connection successful" in out
        bt_status  = "Connected ✓" if connected else f"Failed: check device is in pairing mode"
        for d in bt_devs:
            if d["mac"] == mac: d["connected"] = connected
        if connected:
            # Route audio to Bluetooth sink via PipeWire/PulseAudio
            time.sleep(1.5)  # Give PipeWire time to register the new sink
            try:
                sinks = subprocess.run("pactl list sinks short",
                                       shell=True, capture_output=True, text=True, timeout=5).stdout
                for line in sinks.splitlines():
                    if "bluez" in line.lower():
                        sink_name = line.split()[1]
                        subprocess.run(f"pactl set-default-sink {sink_name}",
                                       shell=True, timeout=5, capture_output=True)
                        bt_status = f"Connected ✓ → {sink_name[:20]}"
                        break
            except Exception as e:
                print(f"[bt] audio routing: {e}")
    threading.Thread(target=_w, daemon=True).start()

def bt_disconnect(mac):
    global bt_status
    subprocess.run(f"bluetoothctl disconnect {mac}", shell=True, timeout=10, capture_output=True)
    bt_status = "Disconnected"
    for d in bt_devs:
        if d["mac"] == mac: d["connected"] = False
    try:
        subprocess.run("pactl set-default-sink @DEFAULT_SINK@",
                       shell=True, timeout=5, capture_output=True)
    except: pass

def bt_connected_list():
    try:
        r = subprocess.run("bluetoothctl devices Connected",
                           shell=True, capture_output=True, text=True, timeout=5)
        devs = []
        for l in (r.stdout + r.stderr).splitlines():
            m = re.search(r"Device\s+([0-9A-F:]{17})\s+(.+)", l)
            if m: devs.append({"mac":m.group(1),"name":m.group(2).strip()})
        return devs
    except: return []

def get_audio_sinks():
    try:
        out = subprocess.run(["pactl","list","sinks","short"],
                             capture_output=True,text=True,timeout=5).stdout
        # Get default sink name
        try:
            default = subprocess.run(["pactl","get-default-sink"],
                                     capture_output=True,text=True,timeout=3).stdout.strip()
        except:
            default = ""
        sinks = []
        for l in out.splitlines():
            parts = l.split()
            if len(parts) < 2: continue
            name = parts[1]
            sinks.append({
                "index":  parts[0],
                "name":   name,
                "type":   "bluetooth" if "bluez" in name else "default",
                "active": (name == default),
            })
        return sinks
    except: return []

def bt_set_sink(sink):
    try: subprocess.run(["pactl","set-default-sink",sink],timeout=5)
    except: pass

# STATUS BAR

def draw_statusbar(label):
    draw.rectangle([0,0,W,20], fill=S1)
    c = GRN if is_playing else RED
    draw.ellipse([5,5,13,13], fill=c)
    status = "MUTE" if muted else ("LIVE" if is_playing else ("PAUSED" if _paused else "IDLE"))
    dt(17, 3, status, DIM, FXS)
    bb = draw.textbbox((0,0),label,font=FXS); lw=bb[2]-bb[0]
    draw.text((W-lw-4,3), label, font=FXS, fill=DIM)
    dbar(68, 7, 76, 5, volume/100, fg=TEAL if not muted else DIM, bg=S2, r=2)
    dt(147, 3, f"{volume}%", DIM, FXS)
    dline(20)

# NOW PLAYING SCREEN
#
# Four buttons — one job each, everywhere, always:
#   UP   = scroll menu up
#   DOWN = scroll menu down
#   A    = execute / confirm selected item
#   B    = back to station list  (music keeps playing)
#
# The menu is a scrollable list of every control for what is
# currently playing.  Nothing is hidden.  Nothing requires a
# hold or a gesture.  Scroll to it, press A.
#
# Expandable items (progress scrub, volume, speed) expand in-place:
#   UP/DOWN adjust the value   A/B confirm and collapse
#
# New features in this version:
#   Playback speed  (0.5x – 2.0x, VLC set_rate)
#   Sleep timer     (stops playback after N minutes)
#   Jump to %       (0 / 25 / 50 / 75 / 100)
#   Restart track   (jump to 00:00)
#   Equalizer preset (VLC built-in EQ)
#   Favourites      (star current station, saved to top of list)
#   Audio output    (switch between available PipeWire sinks)

# ── Extended playback state ───────────────────────────────────
_pb_speed       = 1.0          # current playback rate
_sleep_mins     = 0            # 0 = disabled
_sleep_start    = 0.0          # wall time when timer was set
_eq_preset      = 0            # index into EQ_PRESETS
_favourites     = []           # list of {name, url} starred stations

EQ_PRESETS = [
    ("Flat",         None),                                         # VLC default
    ("Bass Boost",   [6, 4, 2, 0, 0, 0, 0, 0, 0, 0]),
    ("Treble Boost", [0, 0, 0, 0, 0, 0, 2, 4, 6, 6]),
    ("Spoken Word",  [-2,-2, 0, 3, 4, 4, 3, 1, 0, 0]),
    ("Rock",         [4, 3, 1, 0,-1, 0, 1, 3, 4, 4]),
    ("Classical",    [4, 3, 2, 2, 0, 0,-1,-1,-1,-2]),
    ("Deep Bass",    [8, 6, 4, 2, 0, 0, 0,-1,-2,-3]),
]

SPEED_OPTIONS = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0]

FAV_FILE = os.path.join(BASE, "favourites.json")

def load_favourites():
    global _favourites
    if os.path.exists(FAV_FILE):
        try:
            with open(FAV_FILE) as f: _favourites = json.load(f)
        except: _favourites = []

def save_favourites():
    with open(FAV_FILE, "w") as f: json.dump(_favourites, f, indent=2)

def toggle_favourite():
    """Star / unstar the currently playing station."""
    if not _last_url: return
    exists = any(f["url"] == _last_url for f in _favourites)
    if exists:
        _favourites[:] = [f for f in _favourites if f["url"] != _last_url]
    else:
        _favourites.insert(0, {"name": src_title, "url": _last_url,
                                "type": src_type})
    save_favourites()

def is_favourite():
    return any(f["url"] == _last_url for f in _favourites)

def set_speed(speed):
    global _pb_speed
    _pb_speed = speed
    try: player.set_rate(speed)
    except: pass

_eq_custom_bands = [0.0] * 10
_eq_preamp       = 0.0
_eq_enabled      = False

def set_eq(preset_idx):
    global _eq_preset, _eq_custom_bands
    _eq_preset = preset_idx % len(EQ_PRESETS)
    name, bands = EQ_PRESETS[_eq_preset]
    _eq_custom_bands = [float(v) for v in bands] if bands else [0.0]*10
    _apply_eq()

def set_eq_band(band, db):
    global _eq_custom_bands, _eq_preset
    if 0 <= band < 10:
        _eq_custom_bands[band] = max(-20.0, min(20.0, float(db)))
        _eq_preset = len(EQ_PRESETS)
    _apply_eq()

def set_eq_preamp(db):
    global _eq_preamp
    _eq_preamp = max(-20.0, min(20.0, float(db)))
    _apply_eq()

def _apply_eq():
    global _eq_enabled
    try:
        eq = vlc.AudioEqualizer()
        for i,v in enumerate(_eq_custom_bands): eq.set_amp_at_index(v, i)
        eq.set_preamp(_eq_preamp)
        player.set_equalizer(eq); _eq_enabled = True
    except Exception as e: print(f"[eq] {e}")

def eq_off():
    global _eq_enabled
    try: player.set_equalizer(None); _eq_enabled = False
    except Exception as e: print(f"[eq_off] {e}")

def get_eq_state():
    name = EQ_PRESETS[_eq_preset][0] if _eq_preset < len(EQ_PRESETS) else "Custom"
    freqs = []
    try:
        for i in range(10): freqs.append(round(vlc.libvlc_audio_equalizer_get_band_frequency(i)))
    except: freqs = [31,62,125,250,500,1000,2000,4000,8000,16000]
    return {"enabled":_eq_enabled,"preset":_eq_preset,"preset_name":name,
            "preamp":_eq_preamp,"bands":_eq_custom_bands,"freqs":freqs,
            "presets":[p[0] for p in EQ_PRESETS]}

_stereo_mode = "stereo"

def set_stereo_mode(mode):
    global _stereo_mode
    m = {"stereo":vlc.AudioOutputChannel.Stereo,"mono":vlc.AudioOutputChannel.Dolbys,
         "left":vlc.AudioOutputChannel.Left,"right":vlc.AudioOutputChannel.Right,
         "reverse":vlc.AudioOutputChannel.RStereo}
    if mode in m:
        try: player.audio_set_channel(m[mode]); _stereo_mode = mode
        except Exception as e: print(f"[stereo] {e}")

_audio_delay_ms = 0

def set_audio_delay(ms):
    global _audio_delay_ms
    _audio_delay_ms = int(ms)
    try: player.audio_set_delay(_audio_delay_ms * 1000)
    except Exception as e: print(f"[audio_delay] {e}")

def set_sleep(minutes):
    global _sleep_mins, _sleep_start
    _sleep_mins = minutes
    _sleep_start = time.time() if minutes > 0 else 0.0

def check_sleep():
    """Call every loop. Stops playback when timer expires."""
    if _sleep_mins <= 0 or not is_playing: return
    elapsed = (time.time() - _sleep_start) / 60
    if elapsed >= _sleep_mins:
        set_sleep(0); stop()

def sleep_remaining():
    """Returns remaining sleep minutes as string, or ''."""
    if _sleep_mins <= 0: return ""
    rem = max(0, _sleep_mins - (time.time() - _sleep_start) / 60)
    return f"💤{int(rem)}m"

# ── Menu / draw state ─────────────────────────────────────────
_title_scroll_pos = 0
_title_scroll_t   = 0.0
_is_live          = True
_menu_cursor      = 0
_expanded         = None   # None | "seek" | "volume" | "speed" | "eq" | "sleep" | "output"
_show_remaining   = False  # toggle elapsed vs remaining time display

# Action flash feedback
_flash_msg        = ""
_flash_col        = (0,200,170)
_flash_t          = 0.0
FLASH_DUR         = 0.6

# Playlist management
PLAYLIST_FILE = os.path.join(BASE, "playlists.json")
_playlists    = {}   # name -> [{title,url,type}]

def load_playlists():
    global _playlists
    if os.path.exists(PLAYLIST_FILE):
        try:
            with open(PLAYLIST_FILE) as f: _playlists = json.load(f)
        except: _playlists = {}

def save_playlists():
    with open(PLAYLIST_FILE,"w") as f: json.dump(_playlists,f,indent=2)

def save_queue_as_playlist(name):
    if queue:
        _playlists[name] = list(queue)
        save_playlists()

def load_playlist_to_queue(name):
    if name in _playlists:
        queue.clear()
        queue.extend(_playlists[name])

def _flash(msg, col=None):
    global _flash_msg, _flash_col, _flash_t
    _flash_msg = msg
    _flash_col = col or TEAL
    _flash_t   = time.time()

NON_SEL = {"div","bar_prog","bar_vol","info_txt","hint_txt"}

def _selectable(action):
    for ns in NON_SEL:
        if action.startswith(ns): return False
    return True

def _get_menu():
    pos, dur = get_position()
    items = []

    items.append(("TRANSPORT",                                        "div"))
    items.append(("⏸  Pause"   if is_playing else
                  "⏯  Resume"  if _paused    else
                  "▶  Play",                                          "playpause"))
    fav = is_favourite()
    items.append((("★  Unfavourite" if fav else "☆  Add to Favourites"), "favourite"))

    # ── PROGRESS (finite tracks only) ─────────────────────
    if dur > 0:
        items.append(("PROGRESS",                                     "div"))
        pct      = pos / max(1, dur)
        remaining= dur - pos
        if _show_remaining:
            time_lbl = f"-{fmt_time(remaining)}  /  {fmt_time(dur)}"
        else:
            time_lbl = f"{fmt_time(pos)}  /  {fmt_time(dur)}"

        if _expanded == "seek":
            items.append(("▲ back  ▼ fwd  A confirm  B cancel",      "hint_txt"))
            items.append(("__SEEK_BAR__",                             "bar_prog"))
            items.append((time_lbl + "  [SCRUBBING]",                "info_txt"))
            items.append(("✓  Confirm position",                      "seek_close"))
        else:
            items.append(("__SEEK_BAR__",                             "seek_open"))
            items.append((time_lbl + "  (A to scrub)",               "info_txt"))

        items.append(("⏮  Restart track",                            "restart"))
        items.append(("⏪  Seek back  60s",                           "seek-60"))
        items.append(("⏪  Seek back  30s",                           "seek-30"))
        items.append(("⏪  Seek back  10s",                           "seek-10"))
        items.append(("⏩  Seek fwd   10s",                           "seek+10"))
        items.append(("⏩  Seek fwd   30s",                           "seek+30"))
        items.append(("⏩  Seek fwd   60s",                           "seek+60"))
        items.append(("↳  Jump to 25%",                              "jump25"))
        items.append(("↳  Jump to 50%",                              "jump50"))
        items.append(("↳  Jump to 75%",                              "jump75"))
        items.append(("🕐  Toggle elapsed / remaining",               "time_toggle"))

    # ── VOLUME ────────────────────────────────────────────
    items.append(("VOLUME",                                           "div"))
    if _expanded == "volume":
        items.append(("▲ louder  ▼ quieter  A confirm  B cancel",    "hint_txt"))
        items.append(("__VOL_BAR__",                                  "bar_vol"))
        items.append((f"{volume}%{'  MUTED' if muted else ''}  [ADJUSTING]", "info_txt"))
        items.append(("✓  Confirm volume",                            "vol_close"))
    else:
        items.append(("__VOL_BAR__",                                  "vol_open"))
        items.append((f"{volume}%{'  MUTED' if muted else ''}  (A to adjust)", "info_txt"))

    items.append(("🔊  Volume +10",                                   "vol+10"))
    items.append(("🔊  Volume +5",                                    "vol+5"))
    items.append(("🔉  Volume -5",                                    "vol-5"))
    items.append(("🔉  Volume -10",                                   "vol-10"))
    items.append((f"🔇  {'Unmute' if muted else 'Mute'}",             "mute"))

    if not _is_live:
        items.append(("SPEED",                                        "div"))
        spd_s = f"{_pb_speed:.2f}x".rstrip("0x").rstrip(".") + "x"
        if _expanded == "speed":
            items.append(("▲ faster  ▼ slower  A confirm",           "hint_txt"))
            for sp in SPEED_OPTIONS:
                sel_mark = "  ◄" if sp == _pb_speed else ""
                items.append((f"{'►' if sp==_pb_speed else ' '} {sp:.2f}x{sel_mark}", f"speed_{sp}"))
            items.append(("✓  Confirm speed",                         "speed_close"))
        else:
            items.append((f"  Speed: {spd_s}  (A to change)",        "speed_open"))

    # ── EQUALIZER ─────────────────────────────────────────
    items.append(("EQUALIZER",                                        "div"))
    eq_name = EQ_PRESETS[_eq_preset][0]
    if _expanded == "eq":
        items.append(("▲▼ cycle  A apply",                           "hint_txt"))
        for i,(name,_) in enumerate(EQ_PRESETS):
            items.append((f"{'►' if i==_eq_preset else ' '} {name}", f"eq_{i}"))
        items.append(("✓  Done",                                      "eq_close"))
    else:
        items.append((f"  EQ: {eq_name}  (A to change)",             "eq_open"))

    # ── SLEEP TIMER ───────────────────────────────────────
    items.append(("SLEEP TIMER",                                      "div"))
    slp     = sleep_remaining()
    slp_lbl = f"Active: {slp}" if slp else "Off"
    if _expanded == "sleep":
        items.append(("▲▼ select  A set",                            "hint_txt"))
        for m in [0,15,30,45,60,90,120]:
            lbl = "Off" if m==0 else f"{m} min"
            items.append((f"{'►' if m==_sleep_mins else ' '} {lbl}", f"sleep_{m}"))
        items.append(("✓  Done",                                      "sleep_close"))
    else:
        items.append((f"  Sleep: {slp_lbl}  (A to set)",             "sleep_open"))

    items.append(("AUDIO OUTPUT",                                     "div"))
    sinks = get_audio_sinks()
    if sinks:
        if _expanded == "output":
            items.append(("▲▼ select  A switch",                     "hint_txt"))
            for s in sinks:
                nm  = trunc(s["name"],FSM,W-30)
                act = "►" if s.get("active") else " "
                items.append((f"{act} {nm}",                          f"out_{s['name']}"))
            items.append(("✓  Done",                                  "out_close"))
        else:
            cur = next((s["name"][:18] for s in sinks if s.get("active")),"default")
            items.append((f"  Output: {cur}  (A to switch)",          "out_open"))
    else:
        items.append(("  No extra outputs found",                     "info_txt"))

    # ── QUEUE / PLAYLISTS ─────────────────────────────────
    items.append(("QUEUE",                                            "div"))
    items.append((f"  {len(queue)} item(s) in queue",                "info_txt"))
    if queue:
        items.append(("▶  Play next in queue",                       "queue_next"))
        items.append(("💾  Save queue as playlist",                   "playlist_save"))
    if _playlists:
        items.append(("📂  Load a playlist",                          "playlist_load"))

    # ── SETTINGS ──────────────────────────────────────────
    items.append(("SETTINGS",                                         "div"))
    items.append((f"⇄   Shuffle: {'ON  ✓' if shuffle else 'OFF'}",   "shuffle"))
    items.append((f"↺   Repeat:  {'ON  ✓' if repeat  else 'OFF'}",   "repeat"))

    items
    # Bitrate from VLC
    try:
        brate = player.get_media().get_meta(vlc.Meta.EncodedBy) or ""
        stype_info = src_type.upper() if src_type else "—"
        items.append((f"  Source: {stype_info}",                     "info_txt"))
        if brate: items.append((f"  {brate}",                        "info_txt"))
    except:
        items.append((f"  Source: {src_type.upper() if src_type else '—'}", "info_txt"))

    # ── STOP ──────────────────────────────────────────────
    items.append(("",                                                  "div"))
    items.append(("■   Stop Playback",                                "stop"))

    return items


def _exec_item(action):
    """Execute selected item. Returns screen name or None."""
    global shuffle, repeat, _expanded, _show_remaining
    global _menu_cursor

    if not _selectable(action): return None

    # ── Progress bar row — clicking it opens scrub ─────────
    if action == "seek_open":
        _expanded = "seek"
        _flash("Scrubbing — ▲▼ to seek", PURP)
        return None

    # ── Volume bar row — clicking opens volume adjust ──────
    if action == "vol_open":
        _expanded = "volume"
        _flash("Volume — ▲▼ to adjust", AMBR)
        return None

    if action == "playpause":
        toggle()
        _flash("⏸ Paused" if not is_playing else "▶ Playing",
               DIM if not is_playing else GRN)
        return None
    if action == "favourite":
        toggle_favourite()
        _flash("★ Saved to Favourites" if is_favourite() else "☆ Removed", AMBR)
        return None
    if action == "stop":
        stop(); return "radio"
    if action == "restart":
        seek_abs(0); _flash("⏮ Restarted", TEAL); return None
    if action == "time_toggle":
        _show_remaining = not _show_remaining
        _flash("-remaining" if _show_remaining else "elapsed", DIM)
        return None

    # ── Seek immediates ────────────────────────────────────
    seek_map = {"seek-60":-60,"seek-30":-30,"seek-10":-10,
                "seek+10":+10,"seek+30":+30,"seek+60":+60}
    if action in seek_map:
        seek_rel(seek_map[action])
        sign = "+" if seek_map[action]>0 else ""
        _flash(f"⏩ {sign}{seek_map[action]}s", TEAL)
        return None
    if action == "jump25":  seek_pct(0.25); _flash("↳ 25%", TEAL);   return None
    if action == "jump50":  seek_pct(0.50); _flash("↳ 50%", TEAL);   return None
    if action == "jump75":  seek_pct(0.75); _flash("↳ 75%", TEAL);   return None
    if action == "seek_close": _expanded=None; _flash("✓ Position set",TEAL); return None

    # ── Volume immediates ──────────────────────────────────
    vol_map = {"vol+10":+10,"vol+5":+5,"vol-5":-5,"vol-10":-10}
    if action in vol_map:
        adj_vol(vol_map[action])
        _flash(f"🔊 {volume}%", AMBR)
        return None
    if action == "mute":
        toggle_mute()
        _flash("🔇 Muted" if muted else "🔊 Unmuted", AMBR)
        return None
    if action == "vol_close": _expanded=None; _flash(f"✓ Volume {volume}%",AMBR); return None

    if action == "speed_open":  _expanded="speed"; _flash("Speed — ▲▼ to change",PURP); return None
    if action == "speed_close": _expanded=None;    return None
    if action.startswith("speed_") and action!="speed_open" and action!="speed_close":
        try:
            spd = float(action[6:])
            set_speed(spd); _expanded=None
            _flash(f"⚡ {spd:.2f}x", PURP)
        except: pass
        return None

    # ── EQ ─────────────────────────────────────────────────
    if action == "eq_open":  _expanded="eq"; return None
    if action == "eq_close": _expanded=None; return None
    if action.startswith("eq_") and action not in ("eq_open","eq_close"):
        try:
            idx=int(action[3:]); set_eq(idx); _expanded=None
            _flash(f"EQ: {EQ_PRESETS[idx][0]}", PURP)
        except: pass
        return None

    # ── Sleep ──────────────────────────────────────────────
    if action == "sleep_open":  _expanded="sleep"; return None
    if action == "sleep_close": _expanded=None;    return None
    if action.startswith("sleep_") and action not in ("sleep_open","sleep_close"):
        try:
            m=int(action[6:]); set_sleep(m); _expanded=None
            _flash(f"💤 {m}min" if m else "💤 Off", AMBR)
        except: pass
        return None

    if action == "out_open":  _expanded="output"; return None
    if action == "out_close": _expanded=None;     return None
    if action.startswith("out_") and action not in ("out_open","out_close"):
        sink=action[4:]
        bt_set_sink(sink); _expanded=None
        _flash(f"Output: {sink[:16]}", GRN)
        return None

    # ── Queue / Playlists ──────────────────────────────────
    if action == "queue_next":
        q_next(); _flash("▶ Next queued track", PURP); return None
    if action == "playlist_save":
        name = f"Playlist {len(_playlists)+1}"
        save_queue_as_playlist(name)
        _flash(f"💾 Saved: {name}", GRN)
        return None
    if action == "playlist_load":
        if _playlists:
            name = list(_playlists.keys())[0]
            load_playlist_to_queue(name)
            _flash(f"📂 Loaded: {name}", GRN)
        return None

    # ── Settings ───────────────────────────────────────────
    if action == "shuffle":
        shuffle=not shuffle
        _flash(f"⇄ Shuffle {'ON' if shuffle else 'OFF'}", TEAL)
        return None
    if action == "repeat":
        repeat=not repeat
        _flash(f"↺ Repeat {'ON' if repeat else 'OFF'}", TEAL)
        return None

    return None


def _draw_player_bar(iy, row_h, is_seek, pos, dur):
    """Draw a graphical interactive bar for seek or volume."""
    if is_seek:
        pct    = pos / max(1, dur)
        fg_col = PURP if _expanded=="seek" else TEAL
        label  = fmt_time(pos)
    else:
        pct    = volume / 100
        fg_col = RED if muted else (PURP if _expanded=="volume" else AMBR)
        label  = f"{volume}%"

    bx  = 8
    bw  = W - 50
    bh  = row_h - 8
    by  = iy + 4

    # Track
    draw.rounded_rectangle([bx, by, bx+bw, by+bh], radius=4, fill=S2)
    # Fill
    fw = max(4, int(pct * bw))
    draw.rounded_rectangle([bx, by, bx+fw, by+bh], radius=4, fill=fg_col)
    # Scrub handle — larger and white when expanded
    hx = bx + fw
    hr = 6 if (_expanded in ("seek","volume")) else 4
    draw.ellipse([hx-hr, by-2, hx+hr, by+bh+2], fill=WHT)
    # Label
    dt(bx+bw+6, iy+4, label, fg_col, FXS)
    # If expanded, draw indicator tick marks
    if _expanded in ("seek","volume"):
        for tick_pct in [0.25,0.5,0.75]:
            tx = bx + int(tick_pct*bw)
            draw.line([(tx,by+bh+1),(tx,by+bh+3)], fill=DIM)


def _skip_ns(cursor, items, direction):
    """Advance cursor past non-selectable rows."""
    n = len(items)
    for _ in range(n):
        cursor = (cursor + direction) % n
        if _selectable(items[cursor][1]): break
    return cursor


def screen_player():
    global _title_scroll_pos, _title_scroll_t, _is_live, _menu_cursor

    thumb = get_thumb()
    if thumb: canvas.paste(thumb, (0,0))
    else:     dc()

    draw_statusbar("NOW PLAYING")

    pos, dur = get_position()
    _is_live  = (dur == 0)

    # ── Sleep timer badge ──────────────────────────────────
    slp = sleep_remaining()
    if slp: dt(0, 3, slp, AMBR, FXS, rx=True)

    stype_col = PURP if src_type=="youtube" else \
                TEAL if src_type=="radio"   else AMBR
    stype_lbl = {"radio":"RADIO","youtube":"YOUTUBE",
                 "url":"STREAM","podcast":"PODCAST"}.get(src_type,"—")
    dpill(6,25,stype_lbl,col=stype_col)
    if is_favourite():
        dt(6+tw(stype_lbl,FXS)+16, 26, "★", AMBR, FXS)
    if _pb_speed != 1.0:
        spd_s = f"{_pb_speed:.2f}x".rstrip("0x").rstrip(".")+"x"
        dpill(W-tw(spd_s,FXS)-16, 25, spd_s, PURP)
    dt(0,26,time.strftime("%H:%M"),DIM,FXS,rx=True)
    if not _is_live:
        dt(0,38,f"{fmt_time(pos)}/{fmt_time(dur)}",DIM,FXS,rx=True)

    # ── Scrolling title ────────────────────────────────────
    title = src_title or "Nothing playing"
    now   = time.time()
    if tw(title,FLG) > W-12:
        padded    = title+"   ·   "
        display_t = (padded*3)[_title_scroll_pos:_title_scroll_pos+22]
        if now-_title_scroll_t>0.3:
            _title_scroll_pos=(_title_scroll_pos+1)%len(padded)
            _title_scroll_t=now
    else:
        display_t=title
    dt(0,40,display_t,FG,FLG,cx=True)

    # ── Thumbnail inset (48x48 top-right if available) ────
    thumb2=get_thumb()
    if thumb2:
        # Paste a brightened small version as inset
        inset=thumb2.copy()
        inset=ImageEnhance.Brightness(inset).enhance(2.5)
        inset=inset.resize((44,44),Image.LANCZOS)
        # Draw border
        draw.rounded_rectangle([W-50,21,W-4,67],radius=5,fill=S1,outline=BDR)
        canvas.paste(inset,(W-49,22))

    # ── Metadata ───────────────────────────────────────────
    info_y=62
    if now_playing and now_playing.upper()!=title.upper():
        dt(6,info_y,now_playing,DIM,FSM,max_px=W-(60 if thumb2 else 12))
        info_y+=14

    # ── Visualizer ─────────────────────────────────────────
    viz_h=36
    draw_viz(x0=8,yf=info_y+viz_h,bw=19,gap=3,mh=viz_h)
    menu_top=info_y+viz_h+4

    # ── Action flash overlay ───────────────────────────────
    if _flash_msg and now-_flash_t<FLASH_DUR:
        alpha_frac=1-(now-_flash_t)/FLASH_DUR
        # Draw flash bar
        draw.rounded_rectangle([4,menu_top,W-4,menu_top+16],
                                radius=5,fill=S1,outline=_flash_col)
        dt(0,menu_top+2,_flash_msg,_flash_col,FXS,cx=True)
        menu_top+=19

    dline(menu_top,TEAL)
    menu_top+=2

    # ── Scrollable menu ────────────────────────────────────
    items=_get_menu()
    n    =len(items)
    _menu_cursor=max(0,min(_menu_cursor,n-1))

    row_h    = 21
    avail_px = H-menu_top-2
    vis      = avail_px//row_h

    # Keep cursor visible with context above and below
    scroll=max(0,_menu_cursor-vis+2)
    scroll=min(scroll,max(0,n-vis))
    scroll=max(0,scroll)

    for i in range(vis):
        idx=scroll+i
        if idx>=n: break
        label,action=items[idx]
        iy =menu_top+i*row_h
        sel=(idx==_menu_cursor)

        # Section divider
        if action=="div":
            if label:
                dt(8,iy+3,label,DIM,FXS)
            draw.line([(6,iy+row_h-2),(W-6,iy+row_h-2)],fill=BDR)
            continue

        if action in ("bar_prog","seek_open"):
            _draw_player_bar(iy,row_h,True,pos,dur)
            # If seek_open is selectable, show cursor
            if sel and action=="seek_open":
                draw.rounded_rectangle([4,iy,W-8,iy+row_h-1],
                                        radius=4,outline=TEAL,fill=(0,0,0,0))
            continue

        if action in ("bar_vol","vol_open"):
            _draw_player_bar(iy,row_h,False,pos,dur)
            if sel and action=="vol_open":
                draw.rounded_rectangle([4,iy,W-8,iy+row_h-1],
                                        radius=4,outline=AMBR,fill=(0,0,0,0))
            continue

        # Info / hint display rows
        if action.startswith("info_txt") or action.startswith("hint_txt"):
            col=DIM if action.startswith("info") else (150,150,180)
            dt(8,iy+4,trunc(label,FXS,W-16),col,FXS)
            continue

        # Normal selectable row
        if sel:
            draw.rounded_rectangle([4,iy+1,W-8,iy+row_h-1],radius=5,fill=S1)
            draw.rounded_rectangle([4,iy+1,8,  iy+row_h-1],radius=3,fill=TEAL)

        # Colour by category
        if action=="stop":                          col=RED if sel else (160,55,55)
        elif action=="playpause":                   col=GRN if sel else (0,130,60)
        elif action=="favourite":                   col=AMBR if is_favourite() else (FG if sel else DIM)
        elif action.startswith("vol") or action=="mute": col=AMBR if sel else (130,90,0)
        elif "seek" in action or action.startswith("jump") or action=="restart": col=TEAL if sel else (0,120,100)
        elif action in ("speed_open","speed_close") or action.startswith("speed_"): col=PURP if sel else (90,55,140)
        elif action.startswith("eq_"):              col=PURP if sel else (90,55,140)
        elif action.startswith("sleep_") or action=="sleep_open": col=AMBR if sel else (130,90,0)
        elif action.startswith("out_") or action=="out_open": col=GRN if sel else (0,120,60)
        elif action in ("shuffle","repeat"):        col=TEAL if sel else DIM
        elif action.startswith("playlist") or action=="queue_next": col=PURP if sel else (90,55,140)
        elif action=="time_toggle":                 col=DIM
        else:                                       col=FG if sel else DIM

        dt(10,iy+4,trunc(label,FMD,W-22),col,FMD)

    # ── Scrollbar ──────────────────────────────────────────
    if n>vis:
        sb_h=max(10,int((vis/n)*avail_px))
        sb_y=menu_top+int((scroll/max(1,n-vis))*(avail_px-sb_h))
        draw.rectangle([W-4,menu_top,W-2,H],fill=S2)
        draw.rectangle([W-4,sb_y,W-2,sb_y+sb_h],fill=TEAL)


def handle_player_btns():
    global _menu_cursor, _expanded

    items = _get_menu()
    n     = len(items)

    # ── Inside an expanded control ─────────────────────────
    if _expanded in ("seek","volume","speed","eq","sleep","output"):

        if btn(BTN_BACK):
            poke(); _expanded=None; return None

        if btn(BTN_UP):
            poke()
            if _expanded=="seek":    seek_rel(-10); _flash("⏪ -10s",TEAL)
            elif _expanded=="volume": adj_vol(+5);  _flash(f"🔊 {volume}%",AMBR)
            elif _expanded=="speed":
                idx=SPEED_OPTIONS.index(_pb_speed) if _pb_speed in SPEED_OPTIONS else 2
                set_speed(SPEED_OPTIONS[max(0,idx-1)])
                _flash(f"⚡ {_pb_speed:.2f}x",PURP)
            elif _expanded=="eq":
                set_eq((_eq_preset-1)%len(EQ_PRESETS))
                _flash(f"EQ: {EQ_PRESETS[_eq_preset][0]}",PURP)
            elif _expanded=="sleep":
                opts=[0,15,30,45,60,90,120]
                i=opts.index(_sleep_mins) if _sleep_mins in opts else 0
                set_sleep(opts[max(0,i-1)])
                _flash(f"💤 {_sleep_mins}min" if _sleep_mins else "💤 Off",AMBR)

        if btn(BTN_DOWN):
            poke()
            if _expanded=="seek":    seek_rel(+10); _flash("⏩ +10s",TEAL)
            elif _expanded=="volume": adj_vol(-5);  _flash(f"🔊 {volume}%",AMBR)
            elif _expanded=="speed":
                idx=SPEED_OPTIONS.index(_pb_speed) if _pb_speed in SPEED_OPTIONS else 2
                set_speed(SPEED_OPTIONS[min(len(SPEED_OPTIONS)-1,idx+1)])
                _flash(f"⚡ {_pb_speed:.2f}x",PURP)
            elif _expanded=="eq":
                set_eq((_eq_preset+1)%len(EQ_PRESETS))
                _flash(f"EQ: {EQ_PRESETS[_eq_preset][0]}",PURP)
            elif _expanded=="sleep":
                opts=[0,15,30,45,60,90,120]
                i=opts.index(_sleep_mins) if _sleep_mins in opts else 0
                set_sleep(opts[min(len(opts)-1,i+1)])
                _flash(f"💤 {_sleep_mins}min" if _sleep_mins else "💤 Off",AMBR)

        if btn(BTN_ENTER):
            poke(); _expanded=None; _flash("✓ Done",GRN)

        # Fast-forward seek while holding
        if _expanded=="seek":
            if btn_ff(BTN_UP):   seek_rel(-30)
            if btn_ff(BTN_DOWN): seek_rel(+30)
        elif _expanded=="volume":
            if btn_ff(BTN_UP):   adj_vol(+5)
            if btn_ff(BTN_DOWN): adj_vol(-5)

        return None

    # ── Normal scroll ──────────────────────────────────────
    if btn(BTN_UP):
        poke()
        c=(_menu_cursor-1)%n
        while not _selectable(items[c%n][1]) and c!= _menu_cursor:
            c=(c-1)%n
        _menu_cursor=c%n

    if btn(BTN_DOWN):
        poke()
        c=(_menu_cursor+1)%n
        while not _selectable(items[c%n][1]) and c!=_menu_cursor:
            c=(c+1)%n
        _menu_cursor=c%n

    if btn(BTN_ENTER):
        poke()
        _,action=items[_menu_cursor]
        result=_exec_item(action)
        if result: return result

    if btn(BTN_BACK):
        poke()
        return "radio"   # music keeps playing

    return None

# SCREEN: STATION LIST

def screen_radio(cursor, scroll):
    dc(); draw_statusbar("RADIO")
    dt(0, 24, "STATIONS", TEAL, FLG, cx=True)
    dt(0, 26, time.strftime("%H:%M"), DIM, FXS, rx=True)
    dline(44, TEAL)
    if not stations:
        dt(0, 110, "No stations yet", DIM, FMD, cx=True)
        dt(0, 130, "Add some from the", DIM, FXS, cx=True)
        dt(0, 144, "web UI", DIM, FXS, cx=True)
        dline(230); dt(4,232,"BACK menu",DIM,FXS)
        return scroll
    vis=6
    if cursor<scroll: scroll=cursor
    if cursor>=scroll+vis: scroll=cursor-vis+1
    for i in range(vis):
        idx=scroll+i
        if idx>=len(stations): break
        y=48+i*30; sel=idx==cursor
        playing_this=idx==st_idx and is_playing and src_type=="radio"
        if sel:
            draw.rectangle([4,y-2,W-4,y+26],fill=S1)
            draw.rectangle([4,y-2,7,  y+26],fill=TEAL)
        max_name_px = W-28 if playing_this else W-18
        name = trunc(stations[idx]["name"], FMD, max_name_px)
        dt(12, y+4, name, FG if sel else DIM, FMD)
        if playing_this:
            dot_c=GRN if int(time.time()*2)%2==0 else TEAL
            draw.ellipse([W-14,y+10,W-8,y+16],fill=dot_c)
    if len(stations)>vis:
        sh=max(8,int((vis/len(stations))*vis*30))
        sy=48+int((scroll/max(1,len(stations)))*vis*30)
        draw.rectangle([W-4,48,W-2,48+vis*30],fill=S2)
        draw.rectangle([W-4,sy,W-2,sy+sh],fill=TEAL)
    dline(230)
    dt(4,232,"▲▼ move",DIM,FXS)
    dt(90,232,"ENT play",DIM,FXS)
    dt(172,232,"BCK menu",DIM,FXS)
    return scroll

# SCREEN: HISTORY (recent + most played tabs)

_hist_tab = 0  # 0=recent 1=most played 2=suggestions

def screen_history(cursor):
    dc(); draw_statusbar("HISTORY")

    # Tab header
    tabs=["RECENT","TOP PLAYED","SUGGESTED"]
    tab_w=W//len(tabs)
    for i,t in enumerate(tabs):
        x=i*tab_w; active=i==_hist_tab
        col=TEAL if active else DIM
        if active: draw.rectangle([x,20,x+tab_w,34],fill=S2)
        bb=draw.textbbox((0,0),t,font=FXS); lw=bb[2]-bb[0]
        draw.text((x+(tab_w-lw)//2,22),t,font=FXS,fill=col)
    dline(34,TEAL)

    if _hist_tab==0:   items=db_recent(20)
    elif _hist_tab==1: items=db_most_played(20)
    else:              items=db_smart_suggestions(10)

    if not items:
        dt(0,110,"Nothing here yet",DIM,FMD,cx=True)
    else:
        vis=5; scroll=max(0,min(cursor,max(0,len(items)-vis)))
        for i in range(min(vis,len(items))):
            idx=scroll+i; y=40+i*36; sel=idx==cursor
            item=items[idx]
            if sel:
                draw.rectangle([4,y-1,W-4,y+31],fill=S1)
                draw.rectangle([4,y-1,7,  y+31],fill=AMBR)
            title=trunc(item.get("title","?"), FSM, W-50)
            dt(12,y+4,  title, FG if sel else DIM, FSM)
            meta=f"{item.get('type','')[:6]}  ×{item.get('plays',1)}"
            dt(12,y+19, meta, DIM, FXS)

    dline(222)
    dt(4,  224,"▲▼",DIM,FXS)
    dt(30, 224,"ENT play",DIM,FXS)
    dt(110,224,"ENT×2 tab",DIM,FXS)
    dt(200,224,"BCK back",DIM,FXS)

# SCREEN: PODCASTS

def screen_podcasts(pod_cursor, ep_cursor, viewing_eps):
    dc(); draw_statusbar("PODCASTS")
    if not viewing_eps:
        dt(0,24,"PODCASTS",TEAL,FLG,cx=True); dline(44,TEAL)
        if not podcasts:
            dt(0,110,"No podcasts added",DIM,FMD,cx=True)
            dt(0,132,"Add via web UI",DIM,FSM,cx=True)
        else:
            vis=5; scroll=max(0,min(pod_cursor,max(0,len(podcasts)-vis)))
            for i in range(min(vis,len(podcasts))):
                idx=scroll+i; y=50+i*36; sel=idx==pod_cursor
                if sel:
                    draw.rectangle([4,y-2,W-4,y+30],fill=S1)
                    draw.rectangle([4,y-2,7,  y+30],fill=TEAL)
                name=trunc(podcasts[idx]["name"],FMD,W-22)
                dt(12,y+4, name, FG if sel else DIM, FMD)
                n_eps=len(podcasts[idx].get("episodes",[]))
                dt(12,y+20,f"{n_eps} episodes",DIM,FXS)
        dline(228); dt(4,230,"ENT open",DIM,FXS); dt(100,230,"BCK back",DIM,FXS)
    else:
        pod=podcasts[pod_cursor]
        dt(0,24,trunc(pod["name"],FSM,W-12),TEAL,FSM,cx=True); dline(38,TEAL)
        eps=pod.get("episodes",[])
        if not eps: dt(0,110,"No episodes",DIM,FMD,cx=True)
        else:
            vis=5; scroll=max(0,min(ep_cursor,max(0,len(eps)-vis)))
            for i in range(min(vis,len(eps))):
                idx=scroll+i; y=44+i*36; sel=idx==ep_cursor
                if sel:
                    draw.rectangle([4,y-2,W-4,y+30],fill=S1)
                    draw.rectangle([4,y-2,7,  y+30],fill=PURP)
                title=trunc(eps[idx]["title"],FMD,W-22)
                dt(12,y+4, title, FG if sel else DIM, FMD)
                # Show resume position if exists
                res=db_get_resume(eps[idx]["url"])
                date_str=eps[idx].get("date","")[:10]
                extra=f"▶{fmt_time(res)}" if res>10 else date_str
                dt(12,y+20,extra,DIM,FXS)
        dline(228)
        dt(4,  230,"ENT play",DIM,FXS)
        dt(88, 230,"+Q queue",DIM,FXS)
        dt(172,230,"BCK back",DIM,FXS)

# SCREEN: QUEUE

def screen_queue(cursor):
    dc(); draw_statusbar("QUEUE")
    dt(0,24,f"QUEUE  {len(queue)}",TEAL,FLG,cx=True)
    flags=[]
    if shuffle: flags.append(("SHUF",AMBR))
    if repeat:  flags.append(("RPT",TEAL))
    for f,fc in flags: dpill(W-len(flags)*38+flags.index((f,fc))*36,26,f,fc)
    dline(44,TEAL)
    if not queue:
        dt(0,110,"Queue is empty",DIM,FMD,cx=True)
    else:
        vis=5; scroll=max(0,min(cursor,max(0,len(queue)-vis)))
        for i in range(min(vis,len(queue))):
            idx=scroll+i; y=50+i*36; sel=idx==cursor
            item=queue[idx]
            if sel:
                draw.rectangle([4,y-2,W-4,y+30],fill=S1)
                draw.rectangle([4,y-2,7,  y+30],fill=PURP)
            title=trunc(item["title"],FMD,W-22)
            dt(12,y+4,  title,                FG if sel else DIM, FMD)
            dt(12,y+20, item.get("type","url"),DIM, FXS)
    dline(228)
    dt(4,230,"ENT play next",DIM,FXS)
    dt(162,230,"BCK back",DIM,FXS)

# SCREEN: BLUETOOTH

def screen_bt():
    dc(); draw_statusbar("BLUETOOTH")
    dt(0,24,"BLUETOOTH",TEAL,FLG,cx=True); dline(44,TEAL)
    conn=bt_connected_list()
    if conn:
        dpill(6,50,"CONNECTED",GRN,BG,FXS)
        for i,d in enumerate(conn[:2]):
            dt(0,70+i*36,trunc(d["name"],FMD,W-12),FG,FMD,cx=True)
            dt(0,88+i*36,d["mac"],DIM,FXS,cx=True)
    else: dt(0,80,"No device connected",DIM,FMD,cx=True)
    if bt_scanning:
        frames=["◐","◓","◑","◒"]; f=frames[int(time.time()*4)%4]
        dt(0,140,f"{f} Scanning...",AMBR,FLG,cx=True)
    elif bt_devs:
        dt(0,130,f"{len(bt_devs)} found",DIM,FSM,cx=True)
        for i,d in enumerate(bt_devs[:3]):
            y=148+i*24; col=GRN if d.get("connected") else DIM
            dt(8,y,trunc(d["name"],FSM,W-50),col,FSM)
    dt(0,200,trunc(bt_status,FXS,W-8),DIM,FXS,cx=True)
    dline(216); dt(4,218,"ENT scan",DIM,FXS); dt(95,218,"BCK back",DIM,FXS)

# SCREEN: SYSTEM

def screen_system():
    import psutil
    dc(); draw_statusbar("SYSTEM")
    dt(0,24,"SYSTEM",TEAL,FLG,cx=True); dline(44,TEAL)
    cpu=psutil.cpu_percent(interval=None); ram=psutil.virtual_memory(); disk=psutil.disk_usage("/")
    rows=[("CPU",cpu,f"{cpu:.0f}%",TEAL),("RAM",ram.percent,f"{ram.percent:.0f}%",AMBR),
          ("DISK",disk.percent,f"{disk.percent:.0f}%",PURP)]
    y=52
    for lbl,pct,txt,col in rows:
        dt(8,y,lbl,DIM,FXS); dt(52,y,txt,col,FMD)
        dbar(8,y+18,224,6,pct/100,fg=col,bg=S2,r=3); y+=40
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f: tmp=float(f.read())/1000
        dt(8,y,f"TEMP  {tmp:.1f}°C",RED if tmp>75 else FG,FSM); y+=22
    except: pass
    dt(0,y,time.strftime("%H:%M:%S  %b %d %Y"),DIM,FXS,cx=True)
    dline(224); dt(4,226,"BCK back",DIM,FXS)

# SCREEN: MENU

MENU_ITEMS=[
    ("NOW PLAYING", TEAL, "player"),
    ("RADIO",       TEAL, "radio"),
    ("LIBRARY",     TEAL, "library"),
    ("QUEUE",       PURP, "queue"),
    ("PODCASTS",    AMBR, "podcasts"),
    ("HISTORY",     AMBR, "history"),
    ("BLUETOOTH",   GRN,  "bt"),
    ("SYSTEM",      DIM,  "system"),
]

def screen_menu(cursor):
    dc(); draw_statusbar("MENU")
    dt(0,24,"BOREALIS",TEAL,FXL,cx=True); dline(48,TEAL)
    vis=6; scroll=max(0,min(cursor,max(0,len(MENU_ITEMS)-vis)))
    for i in range(min(vis,len(MENU_ITEMS))):
        idx=scroll+i; y=54+i*30; sel=idx==cursor
        lbl,col,_=MENU_ITEMS[idx]
        if sel: draw.rounded_rectangle([6,y-2,W-6,y+24],radius=5,fill=S1,outline=col)
        dt(0,y+4,lbl,col if sel else DIM,FLG if sel else FMD,cx=True)
    dline(234); dt(4,236,"▲▼",DIM,FXS); dt(30,236,"ENT select",DIM,FXS)

# FLASK WEB UI

# LOCAL LIBRARY
# Scans ~/music and any USB drives at /media/**
# Tags read with tinytag (pip install tinytag)
# Library stored in borealis.db alongside history

# Music directories — explicit paths avoid sudo ~ confusion
# ~/music expands to /root/music when run as sudo, so we include both
MUSIC_DIRS   = [
    os.path.expanduser("~/music"),
    MUSIC_DIR,
    "/media",
]
AUDIO_EXTS   = {".mp3",".flac",".ogg",".m4a",".wav",".aac",".opus",".wma"}
_lib_status  = "Not scanned"
_lib_lock    = threading.Lock()
_usb_paths   = []   # currently mounted USB music paths

# ── DB schema for library ─────────────────────────────────────

def init_library_db():
    with _db_lock:
        con = _db()
        con.executescript("""
        CREATE TABLE IF NOT EXISTS library (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            path        TEXT UNIQUE NOT NULL,
            title       TEXT,
            artist      TEXT,
            album       TEXT,
            track       INTEGER DEFAULT 0,
            duration    REAL DEFAULT 0,
            bitrate     REAL DEFAULT 0,
            samplerate  INTEGER DEFAULT 0,
            format      TEXT,
            art_path    TEXT,
            added_at    TEXT,
            filesize    INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS lib_artist ON library(artist);
        CREATE INDEX IF NOT EXISTS lib_album  ON library(album);
        CREATE INDEX IF NOT EXISTS lib_title  ON library(title);
        """)
        con.commit(); con.close()

# ── Scanner ───────────────────────────────────────────────────

def _scan_dirs():
    """Return all audio file paths from MUSIC_DIRS."""
    paths = []
    # Deduplicate scan roots
    seen_roots = set()
    scan_roots = []
    for r in MUSIC_DIRS:
        real = os.path.realpath(r) if os.path.exists(r) else r
        if real not in seen_roots:
            seen_roots.add(real)
            scan_roots.append(r)

    for root in scan_roots:
        if not os.path.exists(root): continue
        for dirpath, dirnames, filenames in os.walk(root):
            # Skip hidden directories
            dirnames[:] = [d for d in dirnames if not d.startswith('.')]
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                if ext in AUDIO_EXTS:
                    paths.append(os.path.join(dirpath, fn))
    return paths

def _extract_art(path, tag):
    """
    Extract embedded album art and save to cache.
    Handles tinytag 1.x (tag.get_image()) and 2.x (tag.images.front_cover).
    Returns local art_path or None.
    """
    try:
        art_dir  = os.path.join(BASE, "art_cache")
        os.makedirs(art_dir, exist_ok=True)
        art_name = str(abs(hash(path))) + ".jpg"
        art_path = os.path.join(art_dir, art_name)
        if os.path.exists(art_path):
            return art_path

        img_data = None

        # tinytag 2.x API
        try:
            if hasattr(tag, "images") and tag.images:
                fc = getattr(tag.images, "front_cover", None) or                      getattr(tag.images, "any_cover", None)
                if fc and hasattr(fc, "data"):
                    img_data = fc.data
        except: pass

        # tinytag 1.x API fallback
        if not img_data:
            try:
                img_data = tag.get_image()
            except: pass

        if img_data and len(img_data) > 100:
            img = Image.open(io.BytesIO(img_data)).convert("RGB")
            iw, ih = img.size
            s = min(iw, ih)
            img = img.crop(((iw-s)//2,(ih-s)//2,(iw+s)//2,(ih+s)//2))
            img = img.resize((240,240), Image.LANCZOS)
            img.save(art_path, "JPEG", quality=85)
            return art_path
    except Exception as e:
        pass
    return None

def _safe_track_num(val):
    """Parse track number safely — handles '3', '3/12', None."""
    if not val: return 0
    try:
        s = str(val).strip().split("/")[0].strip()
        return int(s) if s.isdigit() else 0
    except: return 0

def lib_scan(force=False):
    """Scan all music directories and update library DB. Runs in background thread."""
    global _lib_status
    def _worker():
        global _lib_status
        _lib_status = "Scanning..."
        try:
            from tinytag import TinyTag, TinyTagException
        except ImportError:
            _lib_status = "tinytag not installed — pip install tinytag"
            return

        paths   = _scan_dirs()
        added   = 0
        skipped = 0
        now_str = datetime.now().isoformat()

        with _db_lock:
            con = _db()
            existing = set(r[0] for r in con.execute("SELECT path FROM library").fetchall())
            con.close()

        _lib_status = f"Scanning {len(paths)} files..."

        for path in paths:
            if not force and path in existing:
                skipped += 1
                continue
            try:
                tag      = TinyTag.get(path, image=True)
                art      = _extract_art(path, tag)
                title    = (tag.title or "").strip() or os.path.splitext(os.path.basename(path))[0]
                artist   = (tag.artist or "").strip() or "Unknown Artist"
                album    = (tag.album  or "").strip() or "Unknown Album"
                track    = _safe_track_num(tag.track)
                duration = float(tag.duration or 0)
                bitrate  = float(tag.bitrate  or 0)
                sr       = int(tag.samplerate or 0)
                fmt      = os.path.splitext(path)[1].lstrip(".").upper()
                fsize    = os.path.getsize(path)

                with _db_lock:
                    con = _db()
                    con.execute("""
                        INSERT OR REPLACE INTO library
                        (path,title,artist,album,track,duration,bitrate,
                         samplerate,format,art_path,added_at,filesize)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """, (path,title,artist,album,track,duration,bitrate,
                          sr,fmt,art,now_str,fsize))
                    con.commit(); con.close()
                added += 1
                if added % 10 == 0:
                    _lib_status = f"Scanned {added} files..."
            except Exception as e:
                print(f"[lib] {os.path.basename(path)}: {e}")

        # Remove DB entries for files that no longer exist
        with _db_lock:
            con = _db()
            all_paths = set(r[0] for r in con.execute("SELECT path FROM library").fetchall())
            gone = all_paths - set(paths)
            if gone:
                con.executemany("DELETE FROM library WHERE path=?", [(p,) for p in gone])
                con.commit()
            total = con.execute("SELECT COUNT(*) FROM library").fetchone()[0]
            con.close()

        _lib_status = f"{total} tracks  (+{added} new)"

    threading.Thread(target=_worker, daemon=True).start()

# ── Query helpers ─────────────────────────────────────────────

def lib_artists():
    with _db_lock:
        con = _db()
        rows = con.execute(
            "SELECT artist, COUNT(*) as n FROM library GROUP BY artist ORDER BY artist"
        ).fetchall()
        con.close()
    return [{"artist":r[0],"count":r[1]} for r in rows]

def lib_albums(artist=None):
    with _db_lock:
        con = _db()
        if artist:
            rows = con.execute(
                "SELECT album, artist, COUNT(*) as n FROM library "
                "WHERE artist=? GROUP BY album ORDER BY album", (artist,)
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT album, artist, COUNT(*) as n FROM library "
                "GROUP BY album ORDER BY album"
            ).fetchall()
        con.close()
    return [{"album":r[0],"artist":r[1],"count":r[2]} for r in rows]

def lib_tracks(album=None, artist=None, search=None, limit=200):
    with _db_lock:
        con = _db()
        if search:
            q = f"%{search}%"
            rows = con.execute(
                "SELECT id,path,title,artist,album,track,duration,bitrate,format,art_path "
                "FROM library WHERE title LIKE ? OR artist LIKE ? OR album LIKE ? "
                "ORDER BY artist,album,track LIMIT ?",
                (q,q,q,limit)
            ).fetchall()
        elif album:
            rows = con.execute(
                "SELECT id,path,title,artist,album,track,duration,bitrate,format,art_path "
                "FROM library WHERE album=? ORDER BY track,title LIMIT ?",
                (album,limit)
            ).fetchall()
        elif artist:
            rows = con.execute(
                "SELECT id,path,title,artist,album,track,duration,bitrate,format,art_path "
                "FROM library WHERE artist=? ORDER BY album,track,title LIMIT ?",
                (artist,limit)
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id,path,title,artist,album,track,duration,bitrate,format,art_path "
                "FROM library ORDER BY artist,album,track LIMIT ?",
                (limit,)
            ).fetchall()
        con.close()
    return [{"id":r[0],"path":r[1],"title":r[2],"artist":r[3],"album":r[4],
             "track":r[5],"duration":r[6],"bitrate":r[7],"format":r[8],"art":r[9]}
            for r in rows]

def lib_play_track(track_dict):
    """Play a local track from the library."""
    path  = track_dict["path"]
    title = track_dict.get("title") or os.path.basename(path)
    url   = "file://" + path
    # Art is a local file path — load it directly into the thumb cache
    art_path = track_dict.get("art") or ""
    if art_path and os.path.exists(art_path):
        # Load directly into cache so get_thumb() returns it immediately
        try:
            img = Image.open(art_path).convert("RGB")
            img = ImageEnhance.Brightness(img).enhance(0.3)
            img = img.resize((240,240), Image.LANCZOS)
            with _thumb_lock:
                _thumb_cache[art_path] = img
                globals()["_thumb_current"] = img
                globals()["_thumb_url_cur"] = art_path
        except: pass
    _play(url, title, "local", track_dict.get("duration", 0), thumb_url="", resume=True)

def lib_queue_album(album, artist=None):
    """Add all tracks from an album to the queue."""
    tracks = lib_tracks(album=album, artist=artist)
    for t in tracks:
        q_add(t["title"], "file://"+t["path"], "local")
    return len(tracks)

def lib_queue_artist(artist):
    """Add all tracks by an artist to the queue."""
    tracks = lib_tracks(artist=artist)
    for t in tracks:
        q_add(t["title"], "file://"+t["path"], "local")
    return len(tracks)

# ── USB hot-plug detection ─────────────────────────────────────

_usb_last_check = 0.0
_usb_known      = set()

def check_usb():
    """Poll /media for new USB drives every 30s. Triggers rescan if new drive found."""
    global _usb_last_check, _usb_known
    if time.time() - _usb_last_check < 30: return
    _usb_last_check = time.time()
    try:
        current = set()
        if not os.path.exists("/media"): return
        for d in os.listdir("/media"):
            full = os.path.join("/media", d)
            if not os.path.isdir(full): continue
            try:
                for f in os.listdir(full)[:20]:
                    if os.path.splitext(f)[1].lower() in AUDIO_EXTS:
                        current.add(full); break
                for sub in os.listdir(full)[:5]:
                    subpath = os.path.join(full, sub)
                    if os.path.isdir(subpath):
                        current.add(subpath)
            except PermissionError: pass
        new = current - _usb_known
        if new:
            print(f"[usb] New drives: {new}")
            _usb_known = current
            lib_scan()  # Rescan to pick up new files
        else:
            _usb_known = current
    except: pass

# ── On-device library screens ─────────────────────────────────

_lib_view    = "artists"   # "artists" | "albums" | "tracks"
_lib_artist  = None
_lib_album   = None
_lib_items   = []          # current list being displayed
_lib_cursor  = 0
_lib_scroll  = 0

def _lib_load_artists():
    global _lib_items, _lib_view, _lib_artist, _lib_album, _lib_cursor, _lib_scroll
    _lib_items  = lib_artists()
    _lib_view   = "artists"
    _lib_artist = None
    _lib_album  = None
    _lib_cursor = 0
    _lib_scroll = 0

def _lib_load_albums(artist=None):
    global _lib_items, _lib_view, _lib_artist, _lib_cursor, _lib_scroll
    _lib_artist = artist
    _lib_items  = lib_albums(artist=artist)
    _lib_view   = "albums"
    _lib_cursor = 0
    _lib_scroll = 0

def _lib_load_tracks(album=None, artist=None):
    global _lib_items, _lib_view, _lib_album, _lib_cursor, _lib_scroll
    _lib_album  = album
    _lib_items  = lib_tracks(album=album, artist=artist)
    _lib_view   = "tracks"
    _lib_cursor = 0
    _lib_scroll = 0

def screen_library(cursor, scroll):
    global _lib_cursor, _lib_scroll
    _lib_cursor = cursor
    _lib_scroll = scroll

    dc()
    draw_statusbar("LIBRARY")

    # Header
    if _lib_view == "artists":
        header = f"ARTISTS  {_lib_status}"
    elif _lib_view == "albums":
        header = f"ALBUMS — {_lib_artist or 'All'}"
    else:
        header = f"TRACKS — {_lib_album or _lib_artist or 'All'}"

    dt(0, 24, trunc(header, FSM, W-8), TEAL, FSM, cx=True)
    dline(38, TEAL)

    items = _lib_items
    n     = len(items)
    vis   = 8
    row_h = 24

    if cursor < scroll:          scroll = cursor
    if cursor >= scroll + vis:   scroll = cursor - vis + 1
    _lib_scroll = scroll

    if not items:
        dt(0, 110, "No tracks found", DIM, FMD, cx=True)
        dt(0, 132, "A = scan library", DIM, FSM, cx=True)
    else:
        for i in range(vis):
            idx = scroll + i
            if idx >= n: break
            item = items[idx]
            y    = 42 + i * row_h
            sel  = idx == cursor

            if sel:
                draw.rounded_rectangle([4,y-1,W-8,y+row_h-3], radius=4, fill=S1)
                draw.rounded_rectangle([4,y-1,8,  y+row_h-3], radius=3, fill=TEAL)

            if _lib_view == "artists":
                dt(12, y+2,  trunc(item["artist"],FMD,W-60), FG if sel else DIM, FMD)
                dt(W-8,y+5,  str(item["count"]),             DIM,             FXS, rx=True)
            elif _lib_view == "albums":
                dt(12, y+2,  trunc(item["album"],FMD,W-20),  FG if sel else DIM, FMD)
                dt(12, y+14, trunc(item["artist"],FXS,W-40), DIM,             FXS)
            else:
                # Tracks
                t_num = f"{item['track']}." if item.get("track") else ""
                dt(12, y+2,  trunc(t_num+item["title"],FMD,W-56), FG if sel else DIM, FMD)
                dur_s = fmt_time(item["duration"]) if item.get("duration") else ""
                fmt_s = item.get("format","")
                dt(W-8,y+2,  dur_s,  DIM, FXS, rx=True)
                dt(W-8,y+13, fmt_s,  TEAL if fmt_s in ("FLAC","WAV") else DIM, FXS, rx=True)

        # Scrollbar
        if n > vis:
            sh = max(8, int((vis/n)*vis*row_h))
            sy = 42 + int((scroll/max(1,n-vis))*vis*row_h)
            draw.rectangle([W-4,42,W-2,42+vis*row_h], fill=S2)
            draw.rectangle([W-4,sy,W-2,sy+sh],        fill=TEAL)

    dline(231)
    if _lib_view == "artists":
        dt(4,   233, "ENT open", DIM, FXS)
        dt(90,  233, "A scan",   DIM, FXS)
        dt(148, 233, "B menu",   DIM, FXS)
    elif _lib_view == "albums":
        dt(4,   233, "ENT open",    DIM, FXS)
        dt(90,  233, "A queue all", DIM, FXS)
        dt(175, 233, "B back",      DIM, FXS)
    else:
        dt(4,   233, "ENT play", DIM, FXS)
        dt(90,  233, "A +queue", DIM, FXS)
        dt(155, 233, "B back",   DIM, FXS)

    return scroll


flask_app=Flask(__name__)

WEB = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#06080e">
<link rel="manifest" href="/manifest.json">
<title>BOREALIS</title>
<style>
/* ── BOREALIS design system ─────────────────────────────────────────────────
   Dark-first. Sidebar on desktop, bottom tabs on mobile.
   One consistent visual language throughout.
   ─────────────────────────────────────────────────────────────────────────── */
:root {
  --bg:   #080c14;
  --s1:   #0e1420;
  --s2:   #141c2c;
  --s3:   #1a2438;
  --b:    #1e2d44;
  --b2:   #253650;
  --teal: #00c8aa;
  --teal-dim: rgba(0,200,170,.12);
  --purp: #7c4ddc;
  --ambr: #f0a000;
  --fg:   #dce4f0;
  --fg2:  #8898b0;
  --red:  #d03030;
  --grn:  #00c060;
  --r:    10px;
  --sidebar-w: 220px;
  --header-h:  54px;
  --bar-h:     72px;
  --safe-b: env(safe-area-inset-bottom, 0px);
}
.light {
  --bg: #f0f3f8; --s1: #fff; --s2: #eef1f7; --s3: #e4e8f0;
  --b: #d0d8e8; --b2: #b8c4da; --fg: #0f1928; --fg2: #5060808;
}

*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

body {
  font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
  background: var(--bg);
  color: var(--fg);
  height: 100vh; height: 100dvh;
  display: flex; flex-direction: column;
  overflow: clip;
  -webkit-font-smoothing: antialiased;
  overscroll-behavior: none;
}

/* ── Header ──────────────────────────────────────────────────────────────── */
header {
  flex-shrink: 0;
  height: var(--header-h);
  display: flex; align-items: center; gap: 12px;
  padding: 0 16px;
  background: var(--s1);
  border-bottom: 1px solid var(--b);
  z-index: 100;
}
.logo {
  font-size: .9rem; font-weight: 800; letter-spacing: .18em;
  background: linear-gradient(90deg, var(--teal), var(--purp));
  -webkit-background-clip: text; -webkit-text-fill-color: transparent;
  flex-shrink: 0;
}
.dot {
  width: 7px; height: 7px; border-radius: 50%;
  background: var(--fg2); flex-shrink: 0; transition: all .4s;
}
.dot.live { background: var(--grn); box-shadow: 0 0 8px var(--grn); }
.hm { flex: 1; font-size: .74rem; color: var(--fg2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tbtn {
  background: none; border: 1px solid var(--b); color: var(--fg2);
  border-radius: 6px; padding: 5px 10px; cursor: pointer;
  font-size: .78rem; font-family: inherit; flex-shrink: 0; transition: all .15s;
}
.tbtn:hover { border-color: var(--teal); color: var(--teal); }

/* ── App shell ───────────────────────────────────────────────────────────── */
#app-shell { display: flex; flex: 1; overflow: hidden; min-height: 0; }

/* ── Sidebar ─────────────────────────────────────────────────────────────── */
#sidebar {
  width: var(--sidebar-w); flex-shrink: 0;
  background: var(--s1); border-right: 1px solid var(--b);
  display: flex; flex-direction: column; overflow-y: auto;
}
#sidebar .brand {
  padding: 18px 16px 10px;
  font-size: .7rem; font-weight: 800; letter-spacing: .22em;
  background: linear-gradient(90deg, var(--teal), var(--purp));
  -webkit-background-clip: text; -webkit-text-fill-color: transparent;
}
.sb-sect {
  font-size: .58rem; font-weight: 700; letter-spacing: .14em;
  text-transform: uppercase; color: var(--fg2); opacity: .7;
  padding: 12px 16px 4px; flex-shrink: 0;
}
.tabs { display: none !important; }
#sidebar .tb {
  display: flex; align-items: center; gap: 10px;
  width: 100%; padding: 8px 16px;
  background: none; border: none; border-left: 3px solid transparent;
  color: var(--fg2); font-size: .83rem; font-weight: 500;
  cursor: pointer; text-align: left; font-family: inherit;
  min-height: 38px; transition: all .12s;
}
#sidebar .tb:hover { background: var(--s2); color: var(--fg); }
#sidebar .tb.on {
  color: var(--teal); background: var(--teal-dim);
  border-left-color: var(--teal); font-weight: 600;
}
#sidebar .tb .ico { font-size: 1rem; width: 20px; text-align: center; flex-shrink: 0; opacity: .8; }
#sidebar-foot {
  padding: 12px; border-top: 1px solid var(--b);
  display: flex; gap: 8px; flex-shrink: 0;
}

/* ── Content area ────────────────────────────────────────────────────────── */
#content-area {
  flex: 1; overflow-y: auto; overflow-x: hidden;
  -webkit-overflow-scrolling: touch; min-height: 0;
}
#content-area::-webkit-scrollbar { width: 4px; }
#content-area::-webkit-scrollbar-thumb { background: var(--b2); border-radius: 2px; }
.tab { display: none; padding: 20px; }
.tab.on { display: block; }

/* ── Now Playing tab ─────────────────────────────────────────────────────── */
#np-wrap {
  max-width: 480px; margin: 0 auto;
}
#np-art-hero {
  position: relative; border-radius: 14px; overflow: hidden;
  background: var(--s2); aspect-ratio: 1/1;
  margin-bottom: 20px;
  box-shadow: 0 16px 48px rgba(0,0,0,.5);
}
#np-art-hero img {
  width: 100%; height: 100%; object-fit: cover; display: block;
}
#np-art-bg {
  position: absolute; inset: 0;
  background-size: cover; background-position: center;
  filter: blur(0) brightness(1); opacity: 0; transition: opacity .6s;
}
#np-art-placeholder {
  width: 100%; height: 100%; min-height: 200px;
  display: flex; align-items: center; justify-content: center;
  font-size: 4rem; color: var(--b2);
}
#viz {
  position: absolute; bottom: 0; left: 0; right: 0;
  display: flex; align-items: flex-end; gap: 2px; height: 36px;
  padding: 0 8px 4px; background: linear-gradient(transparent, rgba(8,12,20,.7));
}
.vb { flex: 1; border-radius: 2px 2px 0 0; min-height: 2px; }

/* Track info */
#np-info { text-align: center; margin-bottom: 16px; padding: 0 4px; }
#p-src {
  font-size: .6rem; font-weight: 700; letter-spacing: .16em;
  text-transform: uppercase; color: var(--teal); margin-bottom: 6px;
}
#p-title {
  font-size: 1.15rem; font-weight: 700; line-height: 1.3;
  margin-bottom: 4px;
  overflow: hidden; text-overflow: ellipsis;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
}
#p-meta { font-size: .8rem; color: var(--fg2); }
#p-error {
  display: none; margin-top: 10px; font-size: .76rem; color: var(--red);
  background: rgba(208,48,48,.1); border: 1px solid rgba(208,48,48,.25);
  border-radius: 6px; padding: 6px 12px; cursor: pointer; text-align: center;
}

/* Progress */
#prog-wrap { margin-bottom: 16px; display: none; }
.prog-times {
  display: flex; justify-content: space-between;
  font-size: .68rem; color: var(--fg2);
  font-variant-numeric: tabular-nums; margin-bottom: 6px;
}
.prog-bar {
  height: 4px; background: var(--b2); border-radius: 2px; cursor: pointer;
  position: relative; transition: height .15s;
}
.prog-bar:hover { height: 6px; }
.prog-fill { height: 100%; border-radius: 2px; background: var(--teal); transition: width .5s linear; }

/* Controls */
#np-controls {
  display: flex; align-items: center; justify-content: center;
  gap: 8px; margin-bottom: 20px;
}
.ctrl-sec {
  width: 40px; height: 40px; border-radius: 50%;
  border: none; background: none; color: var(--fg2);
  cursor: pointer; display: flex; align-items: center; justify-content: center;
  transition: all .15s; flex-shrink: 0;
}
.ctrl-sec:hover { color: var(--fg); background: var(--s2); }
.ctrl-sec svg { width: 20px; height: 20px; }
.ctrl-sec.active { color: var(--teal); }
.ctrl-main {
  width: 60px; height: 60px; border-radius: 50%;
  border: none; background: var(--teal); color: #001a14;
  cursor: pointer; display: flex; align-items: center; justify-content: center;
  box-shadow: 0 4px 20px rgba(0,200,170,.35); transition: all .15s; flex-shrink: 0;
}
.ctrl-main:hover { transform: scale(1.05); box-shadow: 0 6px 24px rgba(0,200,170,.45); }
.ctrl-main svg { width: 28px; height: 28px; }
.ctrl-prev, .ctrl-next {
  width: 48px; height: 48px; border-radius: 50%;
  border: none; background: none; color: var(--fg);
  cursor: pointer; display: flex; align-items: center; justify-content: center;
  transition: all .15s; flex-shrink: 0;
}
.ctrl-prev:hover, .ctrl-next:hover { background: var(--s2); }
.ctrl-prev svg, .ctrl-next svg { width: 26px; height: 26px; }

/* Volume */
#np-volume {
  display: flex; align-items: center; gap: 10px;
  padding: 0 4px; margin-bottom: 16px;
}
#np-volume .vlbl { font-size: .7rem; color: var(--fg2); width: 22px; flex-shrink: 0; }
#np-volume .vval { font-size: .7rem; color: var(--fg2); width: 30px; text-align: right; flex-shrink: 0; }

/* Seek strip */
#seek-row {
  display: none;
  justify-content: center; gap: 8px; margin-bottom: 14px;
}
.seek-btn {
  font-size: .72rem; font-weight: 600; padding: 5px 12px;
  background: var(--s2); border: 1px solid var(--b); border-radius: 20px;
  color: var(--fg2); cursor: pointer; transition: all .15s;
}
.seek-btn:hover { border-color: var(--teal); color: var(--teal); }

/* Flag row */
#np-flags {
  display: flex; justify-content: center; gap: 8px; flex-wrap: wrap;
}
.flag {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: .7rem; font-weight: 600; padding: 5px 12px;
  border-radius: 20px; cursor: pointer; border: 1px solid var(--b);
  color: var(--fg2); background: none; transition: all .15s; user-select: none;
}
.flag:hover { border-color: var(--fg2); color: var(--fg); }
.flag.on    { background: var(--teal-dim); border-color: rgba(0,200,170,.4); color: var(--teal); }
.flag.off   { color: var(--fg2); }
.flag.on.red{ background: rgba(208,48,48,.1); border-color: rgba(208,48,48,.35); color: var(--red); }
.flag.on.pu { background: rgba(124,77,220,.12); border-color: rgba(124,77,220,.35); color: var(--purp); }
.flag.on.am { background: rgba(240,160,0,.12); border-color: rgba(240,160,0,.35); color: var(--ambr); }

/* ── Player bar (footer) ─────────────────────────────────────────────────── */
#player-bar {
  flex-shrink: 0; height: var(--bar-h);
  background: var(--s1); border-top: 1px solid var(--b);
  display: flex; align-items: center; gap: 12px;
  padding: 0 16px; padding-bottom: var(--safe-b);
  position: relative;
}
body.on-player #player-bar { display: none; }
#pb-prog {
  position: absolute; top: 0; left: 0; right: 0; height: 3px;
  background: var(--b); cursor: pointer;
}
#pb-prog-fill { height: 100%; background: var(--teal); transition: width .5s; width: 0%; }
#pb-art {
  width: 44px; height: 44px; border-radius: 8px; flex-shrink: 0;
  background: var(--s2); overflow: hidden; border: 1px solid var(--b);
  display: flex; align-items: center; justify-content: center; font-size: 1.1rem;
  cursor: pointer;
}
#pb-art img { width: 100%; height: 100%; object-fit: cover; display: none; }
#pb-info { flex: 1; min-width: 0; cursor: pointer; }
#pb-title { font-size: .84rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#pb-sub   { font-size: .72rem; color: var(--fg2); margin-top: 1px; }
#pb-btns  { display: flex; align-items: center; gap: 2px; flex-shrink: 0; }
.pb-btn {
  width: 36px; height: 36px; border-radius: 50%;
  border: none; background: none; color: var(--fg2);
  cursor: pointer; display: flex; align-items: center; justify-content: center;
  transition: all .15s;
}
.pb-btn:hover { background: var(--s2); color: var(--fg); }
#pb-play { background: var(--teal); color: #001a14; }
#pb-play:hover { filter: brightness(1.1); }

/* ── Bottom tabs (mobile) ────────────────────────────────────────────────── */
#bottom-tabs {
  display: none; flex-shrink: 0;
  background: var(--s1); border-top: 1px solid var(--b);
  padding-bottom: var(--safe-b);
}
@media (max-width: 639px) {
  #sidebar { display: none !important; }
  #app-shell { flex-direction: column; height: auto; }
  #content-area { height: auto; min-height: 0; }
  #bottom-tabs {
    display: flex; overflow-x: auto; overflow-y: hidden;
    -webkit-overflow-scrolling: touch; scroll-behavior: smooth;
    scrollbar-width: none;
  }
  #bottom-tabs::-webkit-scrollbar { display: none; }
  #bottom-tabs .tb {
    flex-shrink: 0; min-width: 62px;
    display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 3px;
    padding: 8px 6px; background: none; border: none;
    border-top: 2px solid transparent; color: var(--fg2);
    font-size: .55rem; font-weight: 700; letter-spacing: .05em;
    text-transform: uppercase; cursor: pointer; font-family: inherit;
    min-height: 56px; white-space: nowrap;
  }
  #bottom-tabs .tb .ico { font-size: 1.1rem; line-height: 1; }
  #bottom-tabs .tb.on { color: var(--teal); border-top-color: var(--teal); }
  
  .tab { padding: 14px !important; }
}

/* ── Cards ───────────────────────────────────────────────────────────────── */
.card {
  background: var(--s1); border: 1px solid var(--b);
  border-radius: var(--r); padding: 16px; margin-bottom: 12px;
}
.ct {
  font-size: .62rem; font-weight: 700; letter-spacing: .12em;
  color: var(--fg2); text-transform: uppercase; margin-bottom: 12px;
  display: flex; align-items: center; gap: 8px;
}
.ct::after { content: ''; flex: 1; height: 1px; background: var(--b); }

/* ── Buttons ─────────────────────────────────────────────────────────────── */
.btn {
  background: var(--s2); border: 1px solid var(--b); color: var(--fg);
  border-radius: 6px; padding: 8px 14px; font-size: .82rem;
  cursor: pointer; font-weight: 500; white-space: nowrap;
  text-align: center; font-family: inherit; transition: all .12s;
}
.btn:hover, .btn:active { background: var(--s3); }
.btn.p { background: var(--teal); color: #001a14; border-color: var(--teal); font-weight: 600; }
.btn.p:hover { filter: brightness(1.08); }
.btn.d { border-color: rgba(208,48,48,.4); color: var(--red); }
.btn.d:hover { background: rgba(208,48,48,.1); }
.btn.pu { border-color: rgba(124,77,220,.4); color: var(--purp); }
.btn.pu:hover { background: rgba(124,77,220,.1); }
.btn.am { border-color: rgba(240,160,0,.4); color: var(--ambr); }
.btn.am:hover { background: rgba(240,160,0,.1); }
.btn.sm { padding: 5px 10px; font-size: .74rem; }

/* ── Form elements ───────────────────────────────────────────────────────── */
.row { display: flex; gap: 8px; flex-wrap: wrap; }
.inp {
  flex: 1; min-width: 80px;
  background: var(--s2); border: 1px solid var(--b); color: var(--fg);
  border-radius: 6px; padding: 8px 11px; font-size: .82rem; font-family: inherit;
  outline: none; transition: border-color .15s;
}
.inp:focus { border-color: var(--teal); }
.inp::placeholder { color: var(--fg2); opacity: .6; }
select.inp { cursor: pointer; }
.stat { font-size: .73rem; color: var(--ambr); margin-top: 6px; min-height: 16px; }

/* ── Range sliders ───────────────────────────────────────────────────────── */
input[type=range] {
  flex: 1; cursor: pointer; height: 20px;
  -webkit-appearance: none; appearance: none;
  background: transparent; outline: none;
}
input[type=range]::-webkit-slider-runnable-track {
  height: 4px; border-radius: 2px; background: var(--b2);
}
input[type=range]::-webkit-slider-thumb {
  -webkit-appearance: none; width: 16px; height: 16px;
  border-radius: 50%; background: var(--teal);
  border: 2px solid var(--bg); margin-top: -6px; cursor: pointer;
}
input[type=range]::-moz-range-track { height: 4px; border-radius: 2px; background: var(--b2); }
input[type=range]::-moz-range-thumb {
  width: 16px; height: 16px; border-radius: 50%;
  background: var(--teal); border: 2px solid var(--bg); cursor: pointer;
}
input[type=range]::-moz-range-progress { height: 4px; background: var(--teal); }
.vrow { display: flex; align-items: center; gap: 10px; }
.vlbl { font-size: .72rem; color: var(--fg2); flex-shrink: 0; }
.vval { font-size: .72rem; color: var(--teal); width: 34px; text-align: right; flex-shrink: 0; font-variant-numeric: tabular-nums; }

/* ── Lists ───────────────────────────────────────────────────────────────── */
ul.lst { list-style: none; }
.li {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 6px; border-radius: 8px; border: 1px solid transparent;
  transition: background .1s;
}
.li:hover { background: var(--s2); }
.li.active { background: var(--teal-dim); border-color: rgba(0,200,170,.2); }
.li-n { font-size: .68rem; color: var(--fg2); width: 20px; text-align: right; flex-shrink: 0; }
.li-t { flex: 1; font-size: .84rem; cursor: pointer; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.li-m { font-size: .7rem; color: var(--fg2); flex-shrink: 0; }
.la { display: flex; gap: 2px; opacity: 0; flex-shrink: 0; transition: opacity .15s; }
.li:hover .la, .li.active .la { opacity: 1; }
@media (pointer: coarse) { .la { opacity: 1 !important; } }
.ib {
  background: none; border: none; color: var(--fg2); cursor: pointer;
  font-size: .88rem; padding: 4px 6px; border-radius: 4px;
  transition: all .12s; font-family: inherit;
}
.ib:hover { color: var(--fg); background: var(--b); }
.ib.del:hover { color: var(--red); background: rgba(208,48,48,.1); }
.edit-row {
  display: flex; gap: 6px; padding: 8px; background: var(--s2);
  border-radius: 6px; margin-top: 6px; border: 1px solid var(--b);
}

/* ── Search results ──────────────────────────────────────────────────────── */
.sr { padding: 10px; background: var(--s2); border-radius: 8px; margin-bottom: 6px; border: 1px solid var(--b); cursor: pointer; transition: border-color .15s; }
.sr:hover { border-color: var(--teal); }
.sr-wrap { display: flex; gap: 10px; align-items: flex-start; }
.sr-thumb { width: 64px; height: 48px; object-fit: cover; border-radius: 5px; flex-shrink: 0; background: var(--b); }
.sr-info { flex: 1; min-width: 0; }
.sr-t { font-size: .83rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sr-m { font-size: .7rem; color: var(--fg2); margin-top: 2px; }
.sr-acts { display: flex; gap: 6px; margin-top: 6px; }

/* ── Queue items ─────────────────────────────────────────────────────────── */
.qi {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 10px; background: var(--s2); border-radius: 7px; margin-bottom: 4px;
  border: 1px solid transparent; transition: border-color .1s;
}
.qi:hover { border-color: var(--b); }
.qi-t { flex: 1; font-size: .82rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; cursor: pointer; }

/* ── History ─────────────────────────────────────────────────────────────── */
.hi { display: flex; align-items: center; gap: 10px; padding: 8px 6px; border-radius: 8px; cursor: pointer; transition: background .1s; }
.hi:hover { background: var(--s2); }
.hi-info { flex: 1; min-width: 0; }
.hi-t { font-size: .84rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hi-m { font-size: .7rem; color: var(--fg2); margin-top: 1px; }
.hist-tabs { display: flex; background: var(--s2); border-radius: 8px; padding: 3px; gap: 3px; margin-bottom: 12px; }
.htb { flex: 1; background: none; border: none; color: var(--fg2); padding: 6px 4px; font-size: .72rem; font-weight: 600; cursor: pointer; text-align: center; border-radius: 6px; font-family: inherit; transition: all .12s; }
.htb.on { background: var(--s1); color: var(--teal); box-shadow: 0 1px 4px rgba(0,0,0,.3); }

/* ── Bluetooth ───────────────────────────────────────────────────────────── */
.btd { display: flex; align-items: center; gap: 10px; padding: 10px 12px; background: var(--s2); border-radius: 8px; margin-bottom: 6px; border: 1px solid var(--b); transition: border-color .15s; }
.btd.conn { border-color: rgba(0,200,170,.4); background: var(--teal-dim); }

/* ── System stats ────────────────────────────────────────────────────────── */
.sg { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.sc { background: var(--s2); border-radius: 8px; padding: 12px; }
.sl { font-size: .62rem; color: var(--fg2); letter-spacing: .08em; text-transform: uppercase; margin-bottom: 4px; }
.sv { font-size: 1.3rem; font-weight: 700; margin: 2px 0 6px; font-variant-numeric: tabular-nums; }
.pg { height: 3px; background: var(--b); border-radius: 2px; overflow: hidden; }
.pf { height: 100%; border-radius: 2px; transition: width .4s; }
.badge { display: inline-block; font-size: .65rem; font-weight: 700; padding: 2px 8px; border-radius: 20px; }
.bon { background: rgba(0,192,96,.14); color: var(--grn); }
.boff { background: var(--s2); color: var(--fg2); }

/* ── Download ────────────────────────────────────────────────────────────── */
.dlj { padding: 10px; background: var(--s2); border-radius: 7px; margin-bottom: 6px; border-left: 3px solid var(--b); }
.dlj-hd { display: flex; align-items: center; gap: 8px; margin-bottom: 5px; }
.dlj-t { flex: 1; font-size: .82rem; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.dlj-pb { height: 3px; background: var(--b); border-radius: 2px; overflow: hidden; margin-bottom: 3px; }
.dlj-pf { height: 100%; border-radius: 2px; transition: width .3s; }
.dlj-m { font-size: .7rem; color: var(--fg2); }
.preset-lbl { display: flex; align-items: center; gap: 8px; padding: 9px 10px; background: var(--s2); border-radius: 7px; cursor: pointer; margin-bottom: 5px; border: 1px solid var(--b); font-size: .82rem; transition: border-color .15s; }
.preset-lbl:hover { border-color: var(--fg2); }
.radio-dot { width: 14px; height: 14px; border-radius: 50%; border: 2px solid var(--fg2); flex-shrink: 0; transition: all .15s; }

/* ── Thumb bg (for cards that have art) ─────────────────────────────────── */
.thumb-bg { position: relative; border-radius: 8px; overflow: hidden; margin-bottom: 12px; background: var(--s2); min-height: 60px; }
.thumb-bg img { width: 100%; display: block; object-fit: cover; border-radius: 8px; max-height: 160px; }
.p-ov { position: absolute; bottom: 0; left: 0; right: 0; padding: 8px 10px; background: linear-gradient(transparent, rgba(8,12,20,.9)); }

/* ── Scrollbar ───────────────────────────────────────────────────────────── */
::-webkit-scrollbar { width: 4px; height: 4px; }
::-webkit-scrollbar-thumb { background: var(--b2); border-radius: 2px; }
::-webkit-scrollbar-track { background: transparent; }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { transition: none !important; animation: none !important; } }
</style>
</head>
<body>
<header>
  <div class="dot" id="hd"></div>
  <span class="logo">BOREALIS</span>
  <div style="flex:1"></div>
  <button class="tbtn" onclick="showShortcuts()" title="Keyboard shortcuts">?</button>
  <button class="tbtn" onclick="toggleTheme()" id="thbtn">☀</button>
</header>

<!-- Keyboard shortcuts modal -->
<div id="shortcuts-modal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.7);z-index:999;align-items:center;justify-content:center">
  <div style="background:var(--s1);border:1px solid var(--b);border-radius:12px;padding:20px;max-width:400px;width:90%;max-height:80vh;overflow-y:auto">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px">
      <span style="font-weight:700;font-size:.95rem">Keyboard Shortcuts</span>
      <button class="ib" onclick="hideShortcuts()">✕</button>
    </div>
    <table style="width:100%;font-size:.82rem;border-collapse:collapse">
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700;width:80px">Space</td><td style="padding:4px 8px;color:var(--dim)">Play / Pause</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">S</td><td style="padding:4px 8px;color:var(--dim)">Stop</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">→</td><td style="padding:4px 8px;color:var(--dim)">Next track</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">←</td><td style="padding:4px 8px;color:var(--dim)">Previous track</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">↑ / ↓</td><td style="padding:4px 8px;color:var(--dim)">Volume +/−</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">M</td><td style="padding:4px 8px;color:var(--dim)">Mute toggle</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">R</td><td style="padding:4px 8px;color:var(--dim)">Repeat toggle</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">F</td><td style="padding:4px 8px;color:var(--dim)">Shuffle toggle</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">[ / ]</td><td style="padding:4px 8px;color:var(--dim)">Seek −10s / +10s</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">B</td><td style="padding:4px 8px;color:var(--dim)">Add bookmark</td></tr>
      <tr><td style="padding:4px 8px;color:var(--teal);font-weight:700">?</td><td style="padding:4px 8px;color:var(--dim)">Show this help</td></tr>
    </table>
  </div>
</div>
<div id="app-shell">
<nav id="sidebar">
  <div style="padding:14px 16px 8px;font-size:.82rem;font-weight:800;letter-spacing:.18em;background:linear-gradient(90deg,var(--teal),var(--purp));-webkit-background-clip:text;-webkit-text-fill-color:transparent">BOREALIS</div>
  <div class="sb-sect">Playback</div>
  <button class="tb on" onclick="tab('player',this)">&#9654; Now Playing</button>
  <button class="tb" onclick="tab('radio',this)">&#128251; Radio</button>
  <button class="tb" onclick="tab('stream',this)">&#127760; Stream</button>
  <div class="sb-sect">Library</div>
  <button class="tb" onclick="tab('library',this)">&#127925; Library</button>
  <button class="tb" onclick="tab('queue',this)">&#9776; Queue</button>
  <button class="tb" onclick="tab('podcasts',this)">&#127897; Podcasts</button>
  <button class="tb" onclick="tab('history',this)">&#128336; History</button>
  <button class="tb" onclick="tab('bookmarks',this)">&#128278; Bookmarks</button>
  <div class="sb-sect">Discover</div>
  <button class="tb" onclick="tab('download',this)">&#11015; Download</button>
  <div class="sb-sect">System</div>
  <button class="tb" onclick="tab('audio',this)">&#127911; Audio / EQ</button>
  <button class="tb" onclick="tab('bt',this)">&#128309; Bluetooth</button>
  <button class="tb" onclick="tab('sys',this)">&#128421; System</button>
  <button class="tb" onclick="tab('settings',this)">&#9881; Settings</button>
  <div style="flex:1"></div>
  <div style="padding:10px 12px;border-top:1px solid var(--b);display:flex;gap:6px">
    <button class="btn sm" onclick="toggleTheme()" style="flex:1">&#9728; Theme</button>
    <button class="btn sm" onclick="showShortcuts()">?</button>
  </div>
</nav>
<div id="content-area">

<!-- PLAYER -->
<div id="tab-player" class="tab on">
  <div id="np-wrap">

    <!-- Album art -->
    <div id="np-art-hero">
      <div id="np-art-bg"></div>
      <div id="np-art-placeholder">♪</div>
      <img id="thumb-img" src="" alt="" style="display:none;position:absolute;inset:0;width:100%;height:100%;object-fit:cover">
      <div id="viz"></div>
    </div>

    <!-- Track info -->
    <div id="np-info">
      <div id="p-src">—</div>
      <div id="p-title">Nothing playing</div>
      <div id="p-meta">—</div>
      <div id="p-error" onclick="api('play').then(refresh)">Stream unavailable — tap to retry</div>
    </div>

    <!-- Progress bar (finite tracks only) -->
    <div id="prog-wrap">
      <div class="prog-times"><span id="pc">0:00</span><span id="pd">0:00</span></div>
      <div class="prog-bar" onclick="seekPct(event)"><div class="prog-fill" id="pf" style="width:0%"></div></div>
    </div>

    <!-- Primary transport -->
    <div id="np-controls">
      <button class="ctrl-sec" id="fl-shuf" onclick="api('shuffle').then(refresh)" title="Shuffle">
        <svg viewBox="0 0 24 24" fill="currentColor"><path d="M10.59 9.17L5.41 4 4 5.41l5.17 5.17 1.42-1.41zM14.5 4l2.04 2.04L4 18.59 5.41 20 17.96 7.46 20 9.5V4h-5.5zm.33 9.41l-1.41 1.41 3.13 3.13L14.5 20H20v-5.5l-2.04 2.04-3.13-3.13z"/></svg>
      </button>
      <button class="ctrl-prev" onclick="api('prev').then(refresh)" title="Previous">
        <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 6h2v12H6zm3.5 6 8.5 6V6z"/></svg>
      </button>
      <button class="ctrl-main" id="btn-tog" onclick="api('toggle').then(refresh)" title="Play / Pause">
        <svg id="ico-play"  viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
        <svg id="ico-pause" viewBox="0 0 24 24" fill="currentColor" style="display:none"><path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/></svg>
      </button>
      <button class="ctrl-next" onclick="api('next').then(refresh)" title="Next">
        <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 18l8.5-6L6 6v12zm2-8.14L11.03 12 8 14.14V9.86zM16 6h2v12h-2z"/></svg>
      </button>
      <button class="ctrl-sec" id="fl-rpt" onclick="api('repeat').then(refresh)" title="Repeat">
        <svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z"/></svg>
      </button>
    </div>

    <!-- Seek (finite only) -->
    <div id="seek-row" style="display:none">
      <button class="seek-btn" onclick="api('seek','POST',{seconds:-30}).then(refresh)">− 30s</button>
      <button class="seek-btn" onclick="api('seek','POST',{seconds:-10}).then(refresh)">− 10s</button>
      <button class="seek-btn" onclick="api('seek','POST',{seconds:10}).then(refresh)">+ 10s</button>
      <button class="seek-btn" onclick="api('seek','POST',{seconds:30}).then(refresh)">+ 30s</button>
    </div>

    <!-- Volume -->
    <div id="np-volume">
      <svg class="vlbl" viewBox="0 0 24 24" fill="currentColor" width="16" height="16"><path d="M3 9v6h4l5 5V4L7 9H3zm13.5 3A4.5 4.5 0 0 0 14 7.97v8.05c1.48-.73 2.5-2.25 2.5-4.02z"/></svg>
      <input type="range" id="vol" min="0" max="100" value="70" oninput="setVol(this.value)">
      <span class="vval" id="vval">70%</span>
    </div>

    <!-- Mute / Stop row -->
    <div id="np-flags">
      <span class="flag red" id="fl-mute" onclick="api('mute').then(refresh)">Mute</span>
      <span class="flag off" onclick="api('stop').then(refresh)">Stop</span>
    </div>

  </div>
</div>

<!-- RADIO -->
<div id="tab-radio" class="tab">
  <div class="card">
    <div class="ct">Search Stations</div>
    <input class="inp" placeholder="Filter stations..." oninput="stSearchChange(this.value)" style="width:100%;margin-bottom:0">
  </div>
  <div class="card">
    <div class="ct">Add Station</div>
    <div class="row">
      <input class="inp" id="st-n" placeholder="Name" maxlength="40">
      <input class="inp" id="st-u" placeholder="Stream URL" type="url">
      <button class="btn p" onclick="addSt()">+</button>
    </div>
  </div>
  <div class="card"><div class="ct">Stations</div><ul class="lst" id="st-list"></ul></div>
</div>

<!-- STREAM -->
<div id="tab-stream" class="tab">
  <div class="card">
    <div class="ct">Play Any URL</div>
    <p style="font-size:.75rem;color:var(--dim);margin-bottom:8px">YouTube · SoundCloud · Bandcamp · Mixcloud · 1000+ sites</p>
    <div class="row">
      <input class="inp" id="s-url" placeholder="Paste URL" type="url">
      <button class="btn p" onclick="playUrl(false)">▶</button>
      <button class="btn pu" onclick="playUrl(true)">+Q</button>
    </div>
    <div class="stat" id="s-stat"></div>
  </div>
  <div class="card">
    <div class="ct">YouTube Search</div>
    <div class="row">
      <input class="inp" id="yt-q" placeholder="Search..." type="search" onkeydown="if(event.key==='Enter')ytSearch()">
      <button class="btn p" onclick="ytSearch()">Search</button>
    </div>
    <div class="stat" id="yt-stat"></div>
    <div id="yt-res" style="margin-top:8px"></div>
  </div>
</div>

<!-- DOWNLOAD -->
<div id="tab-download" class="tab">
  <div class="card">
    <div class="ct">Download with yt-dlp</div>
    <p style="font-size:.76rem;color:var(--dim);margin-bottom:10px">
      Downloads go to <code style="background:var(--s2);padding:1px 5px;border-radius:3px">~/music</code> and are automatically added to the library.
      Requires ffmpeg for format conversion.
    </p>

    <!-- URL input -->
    <div class="row" style="margin-bottom:8px">
      <input class="inp" id="dl-url" placeholder="YouTube / SoundCloud / Bandcamp URL..." type="url">
    </div>

    <!-- Format selector -->
    <div class="ct" style="margin-bottom:6px">Download Format</div>
    <div id="dl-presets" style="display:flex;flex-direction:column;gap:6px;margin-bottom:12px">
      <!-- Populated by JS -->
    </div>

    <div style="font-size:.74rem;color:var(--dim);margin-bottom:8px" id="dl-save-note">
      Audio saves to ~/music/ · Video saves to ~/Videos/
    </div>
    <div style="display:flex;gap:8px">
      <button class="btn p" id="dl-btn" onclick="dlStart()">⬇ Download</button>
      <button class="btn" onclick="dlClear()">Clear Done</button>
    </div>
    <div class="stat" id="dl-stat"></div>
  </div>

  <!-- Search to download -->
  <div class="card">
    <div class="ct">Search &amp; Download</div>
    <div class="row" style="margin-bottom:8px">
      <input class="inp" id="dl-search" placeholder="Search YouTube to download..." type="search"
             onkeydown="if(event.key==='Enter')dlSearch()">
      <button class="btn p" onclick="dlSearch()">Search</button>
    </div>
    <div class="stat" id="dl-search-stat"></div>
    <div id="dl-search-results" style="margin-top:8px"></div>
  </div>

  <!-- Download queue -->
  <div class="card">
    <div class="ct">Download Queue</div>
    <div id="dl-queue"><p style="color:var(--dim);font-size:.82rem">No downloads yet</p></div>
  </div>
</div>

<!-- PODCASTS -->
<div id="tab-podcasts" class="tab">
  <div class="card">
    <div class="ct">Add RSS Feed</div>
    <div class="row">
      <input class="inp" id="pod-u" placeholder="Podcast RSS URL" type="url">
      <button class="btn p" onclick="addPod()">Add</button>
    </div>
    <div class="stat" id="pod-stat"></div>
  </div>
  <div id="pod-list"></div>
</div>

<!-- QUEUE -->
<div id="tab-queue" class="tab">
  <div class="card">
    <div class="ct">Play Queue</div>
    <div class="row" style="margin-bottom:10px">
      <button class="btn p" onclick="api('queue/next').then(refresh)">▶ Next</button>
      <button class="btn am" onclick="api('shuffle').then(refresh)">⇄</button>
      <button class="btn d" onclick="api('queue/clear','DELETE').then(refresh)">Clear</button>
    </div>
    <div id="q-list"><p style="color:var(--dim);font-size:.82rem">Queue is empty</p></div>
  </div>
</div>

<!-- HISTORY -->
<div id="tab-history" class="tab">
  <div class="card">
    <div class="ct">Listening History</div>
    <div class="hist-tabs">
      <button class="htb on" onclick="histTab(0,this)">Recent</button>
      <button class="htb" onclick="histTab(1,this)">Top Played</button>
      <button class="htb" onclick="histTab(2,this)">Suggested</button>
    </div>
    <div id="hist-list"></div>
  </div>
</div>

<!-- LIBRARY -->
<div id="tab-library" class="tab">
  <div class="card">
    <div class="ct">Local Music Library</div>
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap">
      <button class="btn p" onclick="libScan(false)">⟳ Scan Library</button>
      <button class="btn" onclick="libScan(true)">⟳ Full Rescan</button>
      <span class="stat" id="lib-status" style="margin:0"></span>
    </div>
    <div class="row" style="margin-bottom:10px">
      <input class="inp" id="lib-search" placeholder="Search tracks, artists, albums..." type="search"
             oninput="libSearch(this.value)" onkeydown="if(event.key==='Enter')libSearch(this.value)">
    </div>
    <div id="lib-search-results"></div>
  </div>
  <div id="lib-browser">
    <!-- Artist list loads here -->
  </div>
</div>


<!-- BOOKMARKS -->
<div id="tab-bookmarks" class="tab">
  <div class="card">
    <div class="ct">Bookmarks</div>
    <div class="row" style="margin-bottom:10px">
      <button class="btn p" onclick="bmAdd()">🔖 Bookmark Current Position</button>
    </div>
    <div class="stat" id="bm-stat"></div>
    <div id="bm-list"><p style="color:var(--dim);font-size:.82rem">No bookmarks yet</p></div>
  </div>
</div>

<!-- SETTINGS -->
<div id="tab-settings" class="tab">
  <div class="card">
    <div class="ct">Playback</div>
    <div class="vrow" style="margin-bottom:10px">
      <span class="vlbl">Default volume</span>
      <input type="range" id="cfg-vol" min="0" max="100" value="70" oninput="cfgVolLabel(this.value)">
      <span class="vval" id="cfg-vol-val">70%</span>
    </div>
    <div style="margin-bottom:10px">
      <div class="ct" style="margin-bottom:6px">Repeat mode</div>
      <div style="display:flex;gap:8px">
        <button class="btn" id="rpt-off" onclick="setRepeatMode('off')">Off</button>
        <button class="btn" id="rpt-one" onclick="setRepeatMode('one')">Repeat One</button>
        <button class="btn p" id="rpt-all" onclick="setRepeatMode('all')">Repeat All</button>
      </div>
    </div>
    <div style="margin-bottom:10px">
      <div class="ct" style="margin-bottom:6px">Crossfade (seconds between tracks)</div>
      <div class="vrow">
        <span class="vlbl">0s</span>
        <input type="range" id="cfg-cf" min="0" max="10" value="0" oninput="document.getElementById('cfg-cf-val').textContent=this.value+'s'">
        <span class="vval" id="cfg-cf-val">0s</span>
      </div>
    </div>
    <label style="display:flex;align-items:center;gap:10px;margin-bottom:10px;cursor:pointer">
      <input type="checkbox" id="cfg-rg" style="accent-color:var(--teal)">
      <span style="font-size:.84rem">ReplayGain normalisation</span>
    </label>
    <button class="btn p" onclick="savePlaybackSettings()">Save Playback Settings</button>
    <div class="stat" id="cfg-play-stat"></div>
  </div>

  <div class="card">
    <div class="ct">Display</div>
    <div class="ct" style="margin-bottom:6px;margin-top:0">Brightness</div>
    <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px">
      <svg viewBox="0 0 24 24" fill="currentColor" width="16" height="16" style="color:var(--fg2);flex-shrink:0;opacity:.6"><path d="M12 7c-2.76 0-5 2.24-5 5s2.24 5 5 5 5-2.24 5-5-2.24-5-5-5zM2 13h2c.55 0 1-.45 1-1s-.45-1-1-1H2c-.55 0-1 .45-1 1s.45 1 1 1zm18 0h2c.55 0 1-.45 1-1s-.45-1-1-1h-2c-.55 0-1 .45-1 1s.45 1 1 1zM11 2v2c0 .55.45 1 1 1s1-.45 1-1V2c0-.55-.45-1-1-1s-1 .45-1 1zm0 18v2c0 .55.45 1 1 1s1-.45 1-1v-2c0-.55-.45-1-1-1s-1 .45-1 1z"/></svg>
      <input type="range" id="brightness-slider" min="10" max="100" step="5" value="100" oninput="brightnessChange(this.value)">
      <span style="font-size:.72rem;color:var(--teal);width:36px;text-align:right;flex-shrink:0;font-variant-numeric:tabular-nums" id="brightness-val">100%</span>
    </div>

    <div style="margin-bottom:10px">
      <div class="ct" style="margin-bottom:6px">Sleep timer</div>
    <p style="font-size:.75rem;color:var(--fg2);margin-bottom:8px">Stop playback automatically after a set time.</p>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px">
      <button class="btn sm" onclick="setSleep(0)">Off</button>
      <button class="btn sm" onclick="setSleep(15)">15 min</button>
      <button class="btn sm" onclick="setSleep(30)">30 min</button>
      <button class="btn sm" onclick="setSleep(60)">1 hour</button>
      <button class="btn sm" onclick="setSleep(120)">2 hours</button>
    </div>
    <div class="stat" id="sleep-stat"></div>
  </div>
  <div class="card">
    <div class="ct" style="margin-bottom:6px">Screensaver timeout</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn" onclick="setSaverTimeout(60)">1 min</button>
        <button class="btn" onclick="setSaverTimeout(120)">2 min</button>
        <button class="btn" onclick="setSaverTimeout(300)">5 min</button>
        <button class="btn" onclick="setSaverTimeout(0)">Never</button>
      </div>
      <div class="stat" id="cfg-saver-stat"></div>
    </div>
  </div>

  <div class="card">
    <div class="ct">Audio Output</div>
    <div class="row" style="margin-bottom:8px">
      <select class="inp" id="cfg-sink-sel"></select>
      <button class="btn p" onclick="saveDefaultSink()">Set as Default</button>
    </div>
    <div class="stat" id="cfg-sink-stat"></div>
  </div>

  <div class="card">
    <div class="ct">Stream Recording</div>
    <p style="font-size:.76rem;color:var(--dim);margin-bottom:8px">
      Records current stream to <code style="background:var(--s2);padding:1px 5px;border-radius:3px">~/borealis/recordings/</code>
      as MP3. Requires ffmpeg.
    </p>
    <div style="display:flex;gap:8px;margin-bottom:8px">
      <button class="btn p" id="rec-btn" onclick="recToggle()">⏺ Start Recording</button>
    </div>
    <div class="stat" id="rec-stat"></div>
  </div>

  <div class="card">
    <div class="ct">A-B Loop</div>
    <p style="font-size:.76rem;color:var(--dim);margin-bottom:8px">
      Set two loop points to repeat a section of the current track.
    </p>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
      <button class="btn am" onclick="abSetA()">Set A point</button>
      <button class="btn am" onclick="abSetB()">Set B point</button>
      <button class="btn" onclick="abClear()">Clear loop</button>
    </div>
    <div class="stat" id="ab-stat"></div>
  </div>

  <div class="card">
    <div class="ct">Named Playlists</div>
    <div class="row" style="margin-bottom:8px">
      <input class="inp" id="pl-name" placeholder="Playlist name">
      <button class="btn p" onclick="plSave()">Save Queue</button>
    </div>
    <div id="pl-list"></div>
  </div>

  <div class="card">
    <div class="ct">Upload Music</div>
    <p style="font-size:.76rem;color:var(--dim);margin-bottom:8px">
      Drag and drop or select files. Supports MP3, FLAC, OGG, M4A, WAV, AAC, Opus.
    </p>
    <div id="upload-drop" style="border:2px dashed var(--b);border-radius:8px;padding:20px;text-align:center;cursor:pointer;transition:border-color .2s"
         onclick="document.getElementById('upload-input').click()"
         ondragover="event.preventDefault();this.style.borderColor='var(--teal)'"
         ondragleave="this.style.borderColor='var(--b)'"
         ondrop="handleDrop(event)">
      <div style="color:var(--dim);font-size:.84rem">Drop files here or tap to browse</div>
    </div>
    <input type="file" id="upload-input" multiple accept=".mp3,.flac,.ogg,.m4a,.wav,.aac,.opus" style="display:none" onchange="uploadFiles(this.files)">
    <div id="upload-status" style="margin-top:8px"></div>
  </div>

  <div class="card">
    <div class="ct">Station Import / Export</div>
    <div class="row" style="flex-wrap:wrap;gap:6px;margin-bottom:6px">
      <a class="btn sm" href="/api/stations/export/json" download="borealis-stations.json">Export JSON</a>
      <a class="btn sm" href="/api/stations/export/m3u"  download="borealis-stations.m3u">Export M3U</a>
      <button class="btn sm" onclick="document.getElementById('st-import-file').click()">Import</button>
    </div>
    <input type="file" id="st-import-file" accept=".json,.m3u" style="display:none" onchange="importStations(this)">
    <div class="stat" id="st-import-stat"></div>
  </div>
  <div class="card">
    <div class="ct">Startup Station</div>
    <p style="font-size:.75rem;color:var(--fg2);margin-bottom:8px">Auto-play a station when BOREALIS starts.</p>
    <div class="row" style="margin-bottom:8px">
      <select class="inp" id="cfg-startup-st"><option value="-1">None — do not auto-play</option></select>
      <button class="btn p sm" onclick="saveStartupStation()">Save</button>
    </div>
    <div class="stat" id="cfg-startup-stat"></div>
  </div>
    <input type="file" id="st-import-file" accept=".json,.m3u" style="display:none" onchange="importStations(this)">
    <div class="stat" id="st-import-stat"></div>
  </div>
</div>

<!-- BLUETOOTH -->
<div id="tab-bt" class="tab">
  <div class="card">
    <div class="ct">Bluetooth Audio</div>
    <p style="font-size:.75rem;color:var(--dim);margin-bottom:8px">
      Put your device in pairing mode first, then tap Scan.
    </p>
    <div class="row" style="margin-bottom:8px">
      <button class="btn p" onclick="btScan()">🔍 Scan (8s)</button>
      <button class="btn" onclick="refreshBt()">↻ Refresh</button>
      <button class="btn" onclick="btPowerOn()">⚡ Power On</button>
    </div>
    <div class="stat" id="bt-stat"></div>
  </div>
  <div class="card" id="bt-setup-card">
    <div class="ct">Setup Required?</div>
    <p style="font-size:.76rem;color:var(--dim);margin-bottom:8px">
      If Bluetooth isn't working, run these commands on your Pi:
    </p>
    <code style="display:block;background:var(--s2);padding:10px;border-radius:6px;
                 font-size:.72rem;line-height:1.8;white-space:pre-wrap">sudo apt install bluez pipewire pipewire-audio wireplumber libspa-0.2-bluetooth pipewire-pulse
sudo apt remove --purge pulseaudio-module-bluetooth 2>/dev/null || true
sudo systemctl enable bluetooth
sudo systemctl start bluetooth
systemctl --user restart wireplumber pipewire pipewire-pulse</code>
  </div>
  <div id="bt-devs"></div>
  <div class="card" id="sink-card" style="display:none">
    <div class="ct">Audio Output</div>
    <select class="inp" id="sink-sel" style="margin-bottom:8px"></select>
    <button class="btn p" onclick="setSink()">Set Output</button>
  </div>
</div>

<!-- SYSTEM -->
<div id="tab-sys" class="tab">
  <div class="card"><div class="ct">Hardware</div>
    <div class="sg">
      <div class="sc"><div class="sl">CPU</div><div class="sv" id="sy-c">—</div><div class="pg"><div class="pf" id="sy-cb" style="background:var(--teal)"></div></div></div>
      <div class="sc"><div class="sl">RAM</div><div class="sv" id="sy-r">—</div><div class="pg"><div class="pf" id="sy-rb" style="background:var(--ambr)"></div></div></div>
      <div class="sc"><div class="sl">Disk</div><div class="sv" id="sy-d">—</div><div class="pg"><div class="pf" id="sy-db" style="background:var(--purp)"></div></div></div>
      <div class="sc"><div class="sl">Temp</div><div class="sv" id="sy-t">—</div></div>
    </div>
  </div>
  <div class="card"><div class="ct">Now Playing</div>
    <div id="sy-src">—</div><div style="margin-top:6px" id="sy-badge"></div>
  </div>
  <div class="card">
    <div class="ct">Boot</div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
      <button class="btn" onclick="checkBootStatus()">Check status</button>
      <button class="btn p" onclick="setBoot(true)">Enable at boot</button>
      <button class="btn d" onclick="setBoot(false)">Disable at boot</button>
    </div>
    <div class="stat" id="boot-stat"></div>
  </div>
  <div class="card">
    <div class="ct">Updates</div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
      <button class="btn am" onclick="updateYtdlp()">⬆ Update yt-dlp</button>
      <button class="btn am" onclick="updatePip()">⬆ Update packages</button>
    </div>
    <div class="stat" id="ytdlp-update-stat"></div>
  </div>
</div>

<!-- AUDIO / EQ -->
<div id="tab-audio" class="tab">
  <div class="card">
    <div class="ct">Equalizer</div>
    <div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap">
      <select class="inp" id="eq-preset-sel" onchange="eqPreset(this.value)" style="flex:1"></select>
      <button class="btn sm" id="eq-toggle-btn" onclick="eqToggle()">EQ Off</button>
      <button class="btn sm" onclick="eqReset()">Reset</button>
    </div>
    <div style="display:flex;align-items:center;gap:8px;margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--b)">
      <span style="font-size:.7rem;color:var(--dim);width:52px;text-align:right;flex-shrink:0">Preamp</span>
      <input type="range" id="eq-preamp" min="-20" max="20" step="0.5" value="0" oninput="eqPreampChange(this.value)">
      <span style="font-size:.7rem;color:var(--purp);width:44px;flex-shrink:0" id="eq-preamp-v">0 dB</span>
    </div>
    <div id="eq-bands" style="display:flex;flex-direction:column;gap:10px"></div>
  </div>
  <div class="card">
    <div class="ct">Playback Speed</div>
    <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
      <span style="font-size:.7rem;color:var(--dim);width:32px">0.5x</span>
      <input type="range" id="speed-slider" min="0.5" max="2.0" step="0.05" value="1.0" oninput="speedChange(this.value)">
      <span style="font-size:.7rem;color:var(--dim);width:28px;text-align:right">2x</span>
    </div>
    <div style="text-align:center;font-size:.95rem;font-weight:700;color:var(--ambr);margin-bottom:8px" id="speed-val">1.00x</div>
    <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:center">
      <button class="btn sm" onclick="setSpeed(0.75)">0.75x</button>
      <button class="btn sm" onclick="setSpeed(1.0)">Normal</button>
      <button class="btn sm" onclick="setSpeed(1.25)">1.25x</button>
      <button class="btn sm" onclick="setSpeed(1.5)">1.5x</button>
      <button class="btn sm" onclick="setSpeed(2.0)">2x</button>
    </div>
  </div>
  <div class="card">
    <div class="ct">Output Mode</div>
    <div style="display:flex;gap:8px">
      <button class="btn sm p" id="sm-stereo" onclick="setStereo('stereo')">Stereo</button>
      <button class="btn sm"   id="sm-mono"   onclick="setStereo('mono')">Mono</button>
    </div>
    <p style="font-size:.72rem;color:var(--fg2);margin-top:8px">Mono is useful for single-speaker setups.</p>
  </div>
</div>

<script>
// Theme
let _dark=true;
function toggleTheme(){_dark=!_dark;document.body.classList.toggle('light',!_dark);document.getElementById('thbtn').textContent=_dark?'☀':'🌙';localStorage.setItem('borealis-theme',_dark?'dark':'light');}
(function(){const t=localStorage.getItem('borealis-theme');if(t==='light'){_dark=false;document.body.classList.add('light');document.getElementById('thbtn').textContent='🌙';}})();

// Keyboard shortcuts
document.addEventListener('keydown',e=>{
  if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT') return;
  const k={'Space':'toggle','ArrowRight':'next','ArrowLeft':'prev','KeyM':'mute','KeyS':'stop','KeyR':'repeat','KeyF':'shuffle'};
  if(k[e.code]){e.preventDefault();api(k[e.code]).then(refresh);}
  else if(e.code==='ArrowUp')  {e.preventDefault();api('volume','POST',{volume:Math.min(100,_vo+5)}).then(r=>{if(r.volume!=null)syncVol(r.volume);});}
  else if(e.code==='ArrowDown'){e.preventDefault();api('volume','POST',{volume:Math.max(0,_vo-5)}).then(r=>{if(r.volume!=null)syncVol(r.volume);});}
  else if(e.code==='BracketRight'){api('seek','POST',{seconds:10});}
  else if(e.code==='BracketLeft') {api('seek','POST',{seconds:-10});}
});
function syncVol(v){_vo=v;document.getElementById('vol').value=v;document.getElementById('vval').textContent=v+'%';}

// Viz
const VC=['#00c8aa','#00c8aa','#00c8aa','#ffb000','#ffb000','#ffb000','#ffb000','#8c50dc','#8c50dc','#8c50dc'];
const ve=document.getElementById('viz');
for(let i=0;i<10;i++){const b=document.createElement('div');b.className='vb';b.id='vb'+i;b.style.background=VC[i];b.style.height='2px';ve.appendChild(b);}
let _vz=Array(10).fill(0),_pl=false,_vo=70,_muted=false;
function animViz(){
  if(!_pl||_muted){_vz=_vz.map(v=>Math.max(0,v*.88));}
  else{const v=_vo/100;for(let i=0;i<10;i++){let t;if(i<3)t=Math.random()>.75?Math.random()*50+25:Math.random()*14+4;else if(i<7)t=Math.random()*38+12;else t=Math.random()*22+5;t*=v;const s=i<3?.22:i<7?.38:.58;_vz[i]=_vz[i]*(1-s)+t*s;}}
  _vz.forEach((h,i)=>{document.getElementById('vb'+i).style.height=Math.max(2,Math.min(h,42))+'px';});
  requestAnimationFrame(animViz);
}
animViz();

function goPlayer(){
  // Find the player button in whichever nav is visible
  var btn = document.querySelector('#sidebar .tb[onclick*="player"]') ||
            document.querySelector('#bottom-tabs .tb[onclick*="player"]');
  tab('player', btn);
}
function tab(n,el){
  document.querySelectorAll('.tab').forEach(e=>e.classList.remove('on'));
  document.querySelectorAll('.tb').forEach(e=>e.classList.remove('on'));
  const panel=document.getElementById('tab-'+n); if(panel) panel.classList.add('on');
  if(el) el.classList.add('on');
  document.querySelectorAll('.tb').forEach(e=>{
    if(e!==el && e.getAttribute('onclick') && e.getAttribute('onclick').includes("'"+n+"'")){e.classList.add('on');}
  });
  document.body.classList.toggle('on-player', n==='player');
  if(n==='audio') setTimeout(loadAudioPage,50);
  if(n==='bt')    setTimeout(refreshBt,50);
  var ca=document.getElementById('content-area'); if(ca) ca.scrollTop=0;
  if(el){
    var bt=document.getElementById('bottom-tabs');
    if(bt && el.parentElement===bt){
      var btnL=el.offsetLeft, btnR=btnL+el.offsetWidth;
      var tL=bt.scrollLeft, tR=tL+bt.offsetWidth;
      if(btnL<tL+20) bt.scrollTo({left:btnL-20,behavior:'smooth'});
      else if(btnR>tR-20) bt.scrollTo({left:btnR-bt.offsetWidth+20,behavior:'smooth'});
    }
  }
}
function esc(s){return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function fmt(s){if(!s)return'';s=parseInt(s);return`${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}`;}
async function api(ep,m='POST',b=null){const o={method:m,headers:{'Content-Type':'application/json'}};if(b)o.body=JSON.stringify(b);try{const r=await fetch('/api/'+ep,o);return r.json();}catch{return{};}}
async function setVol(v){_vo=parseInt(v);document.getElementById('vval').textContent=v+'%';await api('volume','POST',{volume:parseInt(v)});}
function seekPct(e){const pct=e.offsetX/e.currentTarget.offsetWidth;api('seek','POST',{pct});}

let _sts=[],_sidx=-1,_plSrc='',_editIdx=-1;
function renderStations(){
  const ul=document.getElementById('st-list');ul.innerHTML='';
  const filtered=_stSearch
    ? _sts.map((s,i)=>({...s,_i:i})).filter(s=>s.name.toLowerCase().includes(_stSearch))
    : _sts.map((s,i)=>({...s,_i:i}));
  if(!filtered.length){
    const msg = _sts.length===0
      ? 'No stations yet — add one below to get started'
      : 'No stations match your search';
    ul.innerHTML='<li style="color:var(--dim);font-size:.82rem;padding:8px">'+msg+'</li>';
    return;
  }
  filtered.forEach(s=>{
    const i=s._i;
    const li=document.createElement('li');li.className='li'+(i===_sidx&&_pl&&_plSrc==='radio'?' active':'');
    li.innerHTML=`<span class="li-n">${i+1}</span><span class="li-t">${esc(s.name)}</span><span class="la">
      <button class="ib" onclick="mvSt(${i},-1)">↑</button><button class="ib" onclick="mvSt(${i},1)">↓</button>
      <button class="ib" onclick="editSt(${i})">✎</button><button class="ib del" onclick="delSt(${i})">✕</button></span>`;
    li.querySelector('.li-t').onclick=()=>api('play','POST',{idx:i,source:'radio'}).then(refresh);
    ul.appendChild(li);
    if(_editIdx===i){
      const row=document.createElement('div');row.className='edit-row';
      row.innerHTML=`<input class="inp" id="edit-n" value="${esc(s.name)}" style="flex:1"><input class="inp" id="edit-u" value="${esc(s.url)}" style="flex:2"><button class="btn p sm" onclick="saveSt(${i})">Save</button><button class="btn sm" onclick="_editIdx=-1;renderStations()">✕</button>`;
      ul.appendChild(row);
    }
  });
}
function editSt(i){_editIdx=_editIdx===i?-1:i;renderStations();}
async function saveSt(i){const n=document.getElementById('edit-n').value.trim(),u=document.getElementById('edit-u').value.trim();if(!n||!u)return;await api('stations/'+i,'PUT',{name:n,url:u});_editIdx=-1;refresh();}
async function addSt(){const n=document.getElementById('st-n').value.trim(),u=document.getElementById('st-u').value.trim();if(!n||!u)return;await api('stations','POST',{name:n,url:u});document.getElementById('st-n').value='';document.getElementById('st-u').value='';refresh();}
async function delSt(i){if(!confirm('Remove?'))return;await fetch('/api/stations/'+i,{method:'DELETE'});refresh();}
async function mvSt(i,d){await api('stations/'+i+'/move','POST',{direction:d});refresh();}

async function playUrl(q){const url=document.getElementById('s-url').value.trim();if(!url)return;document.getElementById('s-stat').textContent='Resolving...';const r=await api('stream/play','POST',{url,queue:q});document.getElementById('s-stat').textContent=r.status||'';if(!q)document.getElementById('s-url').value='';}
let _ytBusy=false;
async function ytSearch(){if(_ytBusy)return;_ytBusy=true;const q=document.getElementById('yt-q').value.trim();if(!q){_ytBusy=false;return;}document.getElementById('yt-stat').textContent='Searching...';document.getElementById('yt-res').innerHTML='';const r=await api('stream/search','POST',{query:q});_ytBusy=false;document.getElementById('yt-stat').textContent='';const el=document.getElementById('yt-res');(r.results||[]).forEach(item=>{const d=document.createElement('div');d.className='sr';d.innerHTML=`<div class="sr-wrap">${item.thumb?`<img class="sr-thumb" src="${esc(item.thumb)}" onerror="this.style.display='none'">`:'<div class="sr-thumb"></div>'}<div class="sr-info"><div class="sr-t">${esc(item.title)}</div><div class="sr-m">${fmt(item.duration)||'Live'}</div><div class="sr-acts"><button class="btn p sm" onclick="playItem('${esc(item.url)}',false)">▶ Play</button><button class="btn pu sm" onclick="playItem('${esc(item.url)}',true)">+Q</button></div></div></div>`;el.appendChild(d);});}
async function playItem(url,q){document.getElementById('yt-stat').textContent=q?'Queued':'Loading...';await api('stream/play','POST',{url,queue:q});if(!q){document.getElementById('yt-stat').textContent='';refresh();}}

async function addPod(){const u=document.getElementById('pod-u').value.trim();if(!u)return;document.getElementById('pod-stat').textContent='Fetching...';await api('podcasts','POST',{url:u});document.getElementById('pod-u').value='';document.getElementById('pod-stat').textContent='Added';refreshPods();}
async function refreshPods(){const r=await api('podcasts','GET');const el=document.getElementById('pod-list');el.innerHTML='';(r.podcasts||[]).forEach((p,pi)=>{const c=document.createElement('div');c.className='card';let eps='';(p.episodes||[]).slice(0,10).forEach(ep=>{eps+=`<div class="li"><span class="li-t" onclick="api('play','POST',{url:'${esc(ep.url)}',title:'${esc(ep.title)}',source:'podcast'}).then(refresh)">${esc(ep.title)}</span><span class="la"><button class="ib pu" onclick="api('queue/add','POST',{url:'${esc(ep.url)}',title:'${esc(ep.title)}'})">+Q</button></span></div>`;});c.innerHTML=`<div class="ct" style="display:flex;justify-content:space-between">${esc(p.name)}<button class="ib del" onclick="delPod(${pi})">✕</button></div>${eps}`;el.appendChild(c);});}
async function delPod(i){await fetch('/api/podcasts/'+i,{method:'DELETE'});refreshPods();}

function renderQueue(q){
  const el=document.getElementById('q-list');
  if(!q||!q.length){el.innerHTML='<p style="color:var(--dim);font-size:.82rem">Queue is empty</p>';return;}
  el.innerHTML=q.map((item,i)=>`
    <div class="qi">
      <span style="color:var(--dim);font-size:.7rem;width:18px">${i+1}</span>
      <span class="qi-t" onclick="api('play','POST',{url:'${esc(item.url)}',title:'${esc(item.title)}',source:item.type||'url'}).then(refresh)">${esc(item.title)}</span>
      <span style="font-size:.68rem;color:var(--dim);margin-right:2px">${item.type||''}</span>
      <button class="ib" onclick="qMove(${i},-1)" title="Move up">↑</button>
      <button class="ib" onclick="qMove(${i},1)"  title="Move down">↓</button>
      <button class="ib del" onclick="rmQ(${i})">✕</button>
    </div>`).join('');
}
async function rmQ(i){await fetch('/api/queue/'+i,{method:'DELETE'});refresh();}

// History tabs
let _histMode=0;
function histTab(n,el){_histMode=n;document.querySelectorAll('.htb').forEach(e=>e.classList.remove('on'));el.classList.add('on');loadHist();}
async function loadHist(){
  const ep={'recent':'history/recent','top':'history/top','suggested':'history/suggested'}[['recent','top','suggested'][_histMode]];
  const r=await api(ep,'GET');
  const items=r.items||[];
  const el=document.getElementById('hist-list');
  if(!items.length){el.innerHTML='<p style="color:var(--dim);font-size:.82rem">Nothing here yet</p>';return;}
  el.innerHTML=items.map(item=>`<div class="hi" onclick="api('play','POST',{url:'${esc(item.url)}',title:'${esc(item.title)}',source:'${esc(item.type||'url')}'}).then(refresh)"><div class="hi-info"><div class="hi-t">${esc(item.title||'?')}</div><div class="hi-m">${item.type||''} · ×${item.plays||1}${item.ts?' · '+(item.ts||'').slice(0,10):''}</div></div><button class="ib pu" onclick="event.stopPropagation();api('queue/add','POST',{url:'${esc(item.url)}',title:'${esc(item.title)}'})">+Q</button></div>`).join('');
}

async function btPowerOn(){
  var stat=document.getElementById('bt-stat');
  if(stat) stat.textContent='Powering on...';
  await api('bluetooth/power','POST');
  if(stat) stat.textContent='Bluetooth powered on';
  setTimeout(refreshBt,1500);
}
async function btScan(){document.getElementById('bt-stat').textContent='Scanning (8s)...';await api('bluetooth/scan','POST');setTimeout(refreshBt,9500);}
async function refreshBt(){
  var r=await api('bluetooth/devices','GET'); renderBtDevs(r);
  var sr=await api('bluetooth/sinks','GET'); renderBtSinks(sr.sinks||[]);
}
function renderBtDevs(r){
  var stat=document.getElementById('bt-stat'); if(stat&&r.status) stat.textContent=r.status;
  var connected=(r.devices||[]).filter(function(d){return d.connected;});
  var others=(r.devices||[]).filter(function(d){return !d.connected;});
  var el=document.getElementById('bt-devs'); if(!el) return;
  var html='';
  if(connected.length) html+='<div class="card"><div class="ct">Connected</div>'+
    connected.map(function(d){return '<div class="btd conn"><div style="flex:1"><div style="font-weight:600;font-size:.86rem">'+esc(d.name)+'</div><div style="font-size:.7rem;color:var(--dim)">'+d.mac+'</div></div><button class="btn d sm" onclick="btDisc(\''  +esc(d.mac)+'\')" >Disconnect</button></div>';}).join('')+'</div>';
  html+=others.length?'<div class="card"><div class="ct">Available</div>'+
    others.map(function(d){return '<div class="btd"><div style="flex:1"><div style="font-weight:600;font-size:.86rem">'+esc(d.name)+'</div><div style="font-size:.7rem;color:var(--dim)">'+d.mac+'</div></div><button class="btn p sm" onclick="btConn(\''  +esc(d.mac)+'\')" >Connect</button></div>';}).join('')+'</div>':
    '<div class="card"><p style="color:var(--dim);font-size:.82rem">No devices found. Tap Scan.</p></div>';
  el.innerHTML=html;
}
function renderBtSinks(sinks){
  var card=document.getElementById('sink-card'); var sel=document.getElementById('sink-sel');
  if(card) card.style.display=sinks.length?'block':'none';
  if(sel) sel.innerHTML=sinks.map(function(s){return '<option value="'+esc(s.name)+'"'+(s.active?' selected':'')+'>'+esc(s.name)+' ('+s.type+')</option>';}).join('');
}
async function btConn(mac){document.getElementById('bt-stat').textContent='Connecting...';await api('bluetooth/connect','POST',{mac});setTimeout(refreshBt,5500);}
async function btDisc(mac){await api('bluetooth/disconnect','POST',{mac});setTimeout(refreshBt,2000);}
async function setSink(){await api('bluetooth/set-sink','POST',{sink:document.getElementById('sink-sel').value});}

async function refresh(){
  let s;try{s=await(await fetch('/api/status')).json();}catch{return;}
  _pl=s.is_playing;_vo=s.volume;_sts=s.stations||[];_sidx=s.station_idx;_plSrc=s.src_type||'';_muted=s.muted||false;
  document.getElementById('hd').className='dot'+(s.is_playing?' live':'');
  const img=document.getElementById('thumb-img');
  const nph=document.getElementById('np-art-placeholder');
  const npb=document.getElementById('np-art-bg');
  if(s.thumb_url){
    img.src=s.thumb_url;img.style.display='block';
    if(nph)nph.style.display='none';
    if(npb){npb.style.backgroundImage='url('+s.thumb_url+')';npb.style.opacity='1';}
  } else {
    img.src='';img.style.display='none';
    if(nph)nph.style.display='flex';
    if(npb){npb.style.backgroundImage='none';npb.style.opacity='0';}
  }
  document.getElementById('p-src').textContent=(s.src_type||'').toUpperCase()||'—';
  document.getElementById('p-title').textContent=s.src_title||'Nothing playing';
  document.getElementById('p-meta').textContent=s.now_playing||'—';
  const icoPlay=document.getElementById('ico-play');
  const icoPause=document.getElementById('ico-pause');
  if(icoPlay)  icoPlay.style.display =s.is_playing?'none':'block';
  if(icoPause) icoPause.style.display=s.is_playing?'block':'none';
  const btog=document.getElementById('btn-tog');
  if(btog) btog.style.opacity=s.is_playing?'1':'0.75';
  document.getElementById('vol').value=s.volume;document.getElementById('vval').textContent=s.volume+'%';
  // Flags
  const fl_map={shuf:{val:s.shuffle,cl:'am'},rpt:{val:s.repeat,cl:''},mute:{val:s.muted,cl:'red'}};
  Object.entries(fl_map).forEach(([k,{val,cl}])=>{
    const el=document.getElementById('fl-'+k);
    el.className='flag '+(val?'on '+(cl||''):'off');
  });
  // Progress
  const pw=document.getElementById('prog-wrap');
  const sr=document.getElementById('seek-row');
  if(s.duration>0){
    pw.style.display='block';
    if(sr) sr.style.display='flex';
    document.getElementById('pc').textContent=fmt(s.position);
    document.getElementById('pd').textContent=fmt(s.duration);
    document.getElementById('pf').style.width=((s.position/s.duration)*100)+'%';
  } else {
    pw.style.display='none';
    if(sr) sr.style.display='none';
  }
  if(s.ytdlp_status)document.getElementById('s-stat').textContent=s.ytdlp_status;
  renderStations();renderQueue(s.queue||[]);updatePlayerError(s);
  populateStartupStations(_sts, s.startup_station!=null?s.startup_station:-1);
  document.getElementById('sy-src').textContent=s.src_title||'—';
  document.getElementById('sy-badge').innerHTML=`<span class="badge ${s.is_playing?'bon':'boff'}">${s.is_playing?'LIVE':'IDLE'}</span>${s.muted?'<span class="badge" style="background:rgba(210,50,50,.18);color:var(--red);margin-left:6px">MUTED</span>':''}`;
  // Repeat mode buttons
  if(s.repeat_mode){['off','one','all'].forEach(m=>{const b=document.getElementById('rpt-'+m);if(b)b.className='btn'+(m===s.repeat_mode?' p':'');});}
  // Mini player
  updateMiniPlayer(s);
  // Recording status
  if(s.recording!==undefined){_recording=s.recording;const rb=document.getElementById('rec-btn');if(rb){rb.textContent=s.recording?'⏹ Stop Recording':'⏺ Start Recording';rb.className=s.recording?'btn d':'btn p';}}
}

async function sysPoll(){try{const s=await(await fetch('/api/status')).json();if(s.cpu!=null){document.getElementById('sy-c').textContent=s.cpu.toFixed(0)+'%';document.getElementById('sy-cb').style.width=s.cpu+'%';}if(s.ram!=null){document.getElementById('sy-r').textContent=s.ram.toFixed(0)+'%';document.getElementById('sy-rb').style.width=s.ram+'%';}if(s.disk!=null){document.getElementById('sy-d').textContent=s.disk.toFixed(0)+'%';document.getElementById('sy-db').style.width=s.disk+'%';}if(s.temp!=null){document.getElementById('sy-t').textContent=s.temp.toFixed(1)+'°C';}}catch{}}


// ── Download ─────────────────────────────────────────────────────────────────
let _dlPresets = {};
let _dlSelected = 'mp3';
let _dlPollTimer = null;

async function dlLoadPresets(){
  const r = await api('download/presets','GET');
  _dlPresets = r.presets || {};
  const cats = r.categories || {};
  const el = document.getElementById('dl-presets');
  if(!el) return;
  let html = '';
  // Group by category if available, else flat list
  if(Object.keys(cats).length){
    Object.entries(cats).forEach(([cat, keys])=>{
      html += `<div style="font-size:.7rem;font-weight:700;letter-spacing:.08em;color:var(--dim);
                           text-transform:uppercase;margin:8px 0 4px">${esc(cat)}</div>`;
      keys.forEach(key=>{
        const p = _dlPresets[key];
        if(!p) return;
        const isVid = key.startsWith('video') || key==='playlist_video';
        const col   = isVid ? 'var(--purp)' : 'var(--teal)';
        html += `<label style="display:flex;align-items:center;gap:8px;padding:7px 10px;
                  background:var(--s2);border-radius:6px;cursor:pointer;margin-bottom:4px;
                  border:1px solid var(--b);transition:border-color .15s"
                 id="dl-preset-${key}" onclick="dlSelectPreset('${key}')">
          <span style="width:14px;height:14px;border-radius:50%;border:2px solid ${col};
                       background:${key==='mp3'?col:'transparent'};flex-shrink:0;transition:background .15s"
                id="dl-radio-${key}"></span>
          <span style="font-size:.83rem">${esc(p.label)}</span>
        </label>`;
      });
    });
  } else {
    // Fallback flat list
    Object.entries(_dlPresets).forEach(([key,p])=>{
      html += `<label style="display:flex;align-items:center;gap:8px;padding:7px 10px;
                background:var(--s2);border-radius:6px;cursor:pointer;margin-bottom:4px;
                border:1px solid var(--b)" id="dl-preset-${key}" onclick="dlSelectPreset('${key}')">
        <span style="width:14px;height:14px;border-radius:50%;border:2px solid var(--teal);
                     background:${key==='mp3'?'var(--teal)':'transparent'};flex-shrink:0"
              id="dl-radio-${key}"></span>
        <span style="font-size:.83rem">${esc(p.label)}</span>
      </label>`;
    });
  }
  el.innerHTML = html;
}

function dlSelectPreset(key){
  _dlSelected = key;
  const isVid = key.startsWith('video') || key==='playlist_video';
  const selCol = isVid ? 'var(--purp)' : 'var(--teal)';
  Object.keys(_dlPresets).forEach(k=>{
    const kVid  = k.startsWith('video') || k==='playlist_video';
    const kCol  = kVid ? 'var(--purp)' : 'var(--teal)';
    const radio = document.getElementById('dl-radio-'+k);
    const label = document.getElementById('dl-preset-'+k);
    if(radio){
      radio.style.background  = k===key ? kCol : 'transparent';
      radio.style.borderColor = kCol;
    }
    if(label) label.style.borderColor = k===key ? kCol : 'var(--b)';
  });
  // Update download dir note
  const note = document.getElementById('dl-save-note');
  if(note) note.textContent = isVid ? 'Saves to ~/Videos/' : 'Saves to ~/music/';
}

async function dlStart(){
  const url = document.getElementById('dl-url').value.trim();
  if(!url){ document.getElementById('dl-stat').textContent='Enter a URL first'; return; }
  document.getElementById('dl-stat').textContent='Starting download...';
  document.getElementById('dl-url').value='';
  const r = await api('download/start','POST',{url, preset:_dlSelected});
  if(r.ok){
    document.getElementById('dl-stat').textContent='Download started — check queue below';
    dlPollStart();
  } else {
    document.getElementById('dl-stat').textContent='Error: '+(r.error||'Unknown');
  }
}

async function dlSearch(){
  const q = document.getElementById('dl-search').value.trim();
  if(!q) return;
  document.getElementById('dl-search-stat').textContent='Searching...';
  document.getElementById('dl-search-results').innerHTML='';
  const r = await api('download/search','POST',{query:q});
  document.getElementById('dl-search-stat').textContent='';
  const results = r.results||[];
  if(!results.length){
    document.getElementById('dl-search-results').innerHTML='<p style="color:var(--dim);font-size:.82rem">No results</p>';
    return;
  }
  document.getElementById('dl-search-results').innerHTML = results.map((item,i)=>`
    <div class="sr">
      <div class="sr-wrap">
        ${item.thumb?`<img class="sr-thumb" src="${esc(item.thumb)}" onerror="this.style.display='none'">`:'<div class="sr-thumb"></div>'}
        <div class="sr-info">
          <div class="sr-t">${esc(item.title)}</div>
          <div class="sr-m">${fmt(item.duration)||'Unknown duration'}</div>
          <div class="sr-acts" style="margin-top:6px">
            <button class="btn p sm" onclick="dlDownloadResult(${i})">⬇ Download</button>
            <button class="btn sm" onclick="dlStreamResult(${i})">▶ Stream</button>
          </div>
        </div>
      </div>
    </div>`).join('');
  // Store results for onclick access
  window._dlSearchResults = results;
}

async function dlDownloadResult(i){
  const item = window._dlSearchResults && window._dlSearchResults[i];
  if(!item) return;
  const r = await api('download/start','POST',{url:item.url, preset:_dlSelected});
  if(r.ok){
    document.getElementById('dl-search-stat').textContent='Downloading: '+item.title.slice(0,40);
    dlPollStart();
  }
}

async function dlStreamResult(i){
  const item = window._dlSearchResults && window._dlSearchResults[i];
  if(!item) return;
  document.getElementById('dl-search-stat').textContent='Loading...';
  await api('stream/play','POST',{url:item.url,queue:false});
  document.getElementById('dl-search-stat').textContent='';
  refresh();
}

async function dlClear(){
  await api('download/clear','DELETE');
  dlRefresh();
}

function dlPollStart(){
  if(_dlPollTimer) return;
  _dlPollTimer = setInterval(dlRefresh, 1500);
}

function dlPollStop(){
  if(_dlPollTimer){ clearInterval(_dlPollTimer); _dlPollTimer=null; }
}

async function dlRefresh(){
  const r = await api('download/status','GET');
  const jobs = r.jobs||[];
  const el = document.getElementById('dl-queue');
  if(!el) return;

  if(!jobs.length){
    el.innerHTML='<p style="color:var(--dim);font-size:.82rem">No downloads yet</p>';
    dlPollStop();
    return;
  }

  // Stop polling if nothing active
  const active = jobs.some(j=>j.status==='downloading'||j.status==='queued'||j.status==='processing');
  if(!active) dlPollStop();

  el.innerHTML = jobs.map(j=>{
    const pct = j.progress||0;
    const col = j.status==='done'    ? 'var(--grn)'  :
                j.status==='error'   ? 'var(--red)'  :
                j.status==='processing'?'var(--purp)':
                                        'var(--teal)';
    const icon= j.status==='done'    ? '✓' :
                j.status==='error'   ? '✕' :
                j.status==='queued'  ? '⋯' :
                j.status==='processing'?'⚙':'⬇';
    const meta= j.status==='downloading' ? (j.speed?(j.speed+' · '):'')+(j.eta?'ETA '+j.eta:'') :
                j.status==='error'       ? j.error :
                j.status==='processing'  ? 'Converting...' :
                j.status==='done'        ? 'Saved to ~/music' : 'Waiting...';
    return `<div style="padding:8px;background:var(--s2);border-radius:6px;margin-bottom:6px;border-left:3px solid ${col}">
      <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px">
        <span style="color:${col};font-size:1rem">${icon}</span>
        <span style="flex:1;font-size:.83rem;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(j.title||j.url)}</span>
        <span style="font-size:.68rem;color:var(--dim);flex-shrink:0">${j.preset||''}</span>
        ${j.status==='done'||j.status==='error'?`<button class="ib del" onclick="dlRemove(${j.id})">✕</button>`:''}
      </div>
      ${j.status==='downloading'||j.status==='processing'?`
        <div style="height:4px;background:var(--b);border-radius:2px;overflow:hidden">
          <div style="height:100%;width:${pct}%;background:${col};border-radius:2px;transition:width .3s"></div>
        </div>
        <div style="font-size:.7rem;color:var(--dim);margin-top:3px">${pct}% ${meta}</div>`:`
        <div style="font-size:.7rem;color:var(--dim)">${meta}</div>`}
    </div>`;
  }).join('');
}

async function dlRemove(id){
  await fetch('/api/download/cancel/'+id,{method:'DELETE'});
  dlRefresh();
}


// ── Shortcuts modal ───────────────────────────────────────────
function showShortcuts(){document.getElementById('shortcuts-modal').style.display='flex';}
function hideShortcuts(){document.getElementById('shortcuts-modal').style.display='none';}
document.addEventListener('keydown',e=>{
  if(e.key==='?' && !e.target.matches('input,select,textarea')){showShortcuts();return;}
  if(e.key==='Escape'){hideShortcuts();}
  if(e.key==='b' && !e.target.matches('input,select,textarea') && !e.shiftKey){bmAdd();return;}
});

// ── Mini player header ────────────────────────────────────────
function updateMiniPlayer(s){
  // Title and subtitle
  const pbt = document.getElementById('pb-title');
  const pbs = document.getElementById('pb-sub');
  if(pbt) pbt.textContent = s.src_title || 'Nothing playing';
  if(pbs) pbs.textContent = s.now_playing || (s.src_type ? s.src_type.toUpperCase() : '—');
  // Art thumbnail
  const pbImg = document.getElementById('pb-art-img');
  const pbIco = document.getElementById('pb-art-ico');
  if(s.thumb_url){
    if(pbImg){ pbImg.src=s.thumb_url; pbImg.style.display='block'; }
    if(pbIco) pbIco.style.display='none';
  } else {
    if(pbImg){ pbImg.src=''; pbImg.style.display='none'; }
    if(pbIco) pbIco.style.display='block';
  }
  // Play/pause button
  const pbPlay = document.getElementById('pb-play');
  if(pbPlay) pbPlay.innerHTML = s.is_playing
    ? '<svg viewBox="0 0 24 24" fill="currentColor" width="16" height="16"><path d="M6 19h4V5H6v14zm8-14v14h4V5h-4z"/></svg>'
    : '<svg viewBox="0 0 24 24" fill="currentColor" width="16" height="16"><path d="M8 5v14l11-7z"/></svg>';
  // Progress bar
  const pbPf = document.getElementById('pb-prog-fill');
  if(pbPf){
    if(s.duration > 0)
      pbPf.style.width = ((s.position / s.duration) * 100) + '%';
    else
      pbPf.style.width = s.is_playing ? '100%' : '0%';
  }
}

// ── Share current stream ──────────────────────────────────────
async function shareStream(){
  const r=await api('status','GET');
  const url=r.src_url||r.thumb_url||'';
  if(navigator.clipboard && url){
    await navigator.clipboard.writeText(url);
    alert('Stream URL copied to clipboard');
  }
}

// ── Bookmarks ─────────────────────────────────────────────────
async function bmAdd(name){
  name=name||prompt('Bookmark name (leave blank for auto):','');
  if(name===null)return; // cancelled
  const r=await api('bookmarks','POST',{name:name||null});
  document.getElementById('bm-stat').textContent=r.ok?'Bookmarked: '+r.bookmark?.name:'Failed';
  refreshBookmarks();
}

async function refreshBookmarks(){
  const r=await api('bookmarks','GET');
  const bms=r.bookmarks||[];
  const el=document.getElementById('bm-list');
  if(!el)return;
  if(!bms.length){el.innerHTML='<p style="color:var(--dim);font-size:.82rem">No bookmarks yet</p>';return;}
  el.innerHTML=bms.map((b,i)=>`
    <div class="li">
      <div style="flex:1;min-width:0">
        <div class="li-t" onclick="bmPlay(${i})">${esc(b.name)}</div>
        <div class="li-m">${esc(b.title||'')} · ${fmt(b.position)}</div>
      </div>
      <button class="ib del" onclick="bmDel(${i})">✕</button>
    </div>`).join('');
}

async function bmPlay(i){await api('bookmarks/'+i+'/play','POST');refresh();}
async function bmDel(i){await api('bookmarks/'+i,'DELETE');refreshBookmarks();}

// ── Named playlists ───────────────────────────────────────────
async function plSave(){
  const name=document.getElementById('pl-name').value.trim();
  if(!name){alert('Enter a playlist name');return;}
  const r=await api('playlists','POST',{name});
  if(r.ok)document.getElementById('pl-name').value='';
  refreshPlaylists();
}

async function plLoad(name){
  await api('playlists/'+encodeURIComponent(name)+'/load','POST');
  refresh();
}

async function plDel(name){
  if(!confirm('Delete playlist "'+name+'"?'))return;
  await api('playlists/'+encodeURIComponent(name),'DELETE');
  refreshPlaylists();
}

async function refreshPlaylists(){
  const r=await api('playlists','GET');
  const pls=r.playlists||[];
  const el=document.getElementById('pl-list');
  if(!el)return;
  if(!pls.length){el.innerHTML='<p style="color:var(--dim);font-size:.82rem">No saved playlists</p>';return;}
  el.innerHTML=pls.map(p=>`
    <div class="li">
      <span class="li-t">${esc(p.name)}</span>
      <span class="li-m">${p.count} tracks</span>
      <span class="la">
        <button class="ib p" onclick="plLoad('${esc(p.name)}')">Load</button>
        <button class="ib del" onclick="plDel('${esc(p.name)}')">✕</button>
      </span>
    </div>`).join('');
}

// ── A-B Loop ──────────────────────────────────────────────────
async function abSetA(){
  const r=await api('ab/set-a','POST');
  document.getElementById('ab-stat').textContent='A = '+fmt(r.a);
}
async function abSetB(){
  const r=await api('ab/set-b','POST');
  document.getElementById('ab-stat').textContent='A-B loop '+(r.active?'active':'set — need A < B');
}
async function abClear(){
  await api('ab/clear','POST');
  document.getElementById('ab-stat').textContent='Loop cleared';
}

// ── Stream recording ──────────────────────────────────────────
let _recording=false;
async function recToggle(){
  const btn=document.getElementById('rec-btn');
  const stat=document.getElementById('rec-stat');
  if(!_recording){
    const r=await api('record/start','POST');
    _recording=r.ok;
    btn.textContent=r.ok?'⏹ Stop Recording':'⏺ Start Recording';
    btn.className=r.ok?'btn d':'btn p';
    stat.textContent=r.ok?'Recording to: '+r.path:'Failed — is ffmpeg installed?';
  } else {
    const r=await api('record/stop','POST');
    _recording=false;
    btn.textContent='⏺ Start Recording';
    btn.className='btn p';
    stat.textContent='Saved: '+r.path;
  }
}

// ── Settings ──────────────────────────────────────────────────
function cfgVolLabel(v){document.getElementById('cfg-vol-val').textContent=v+'%';}
var _brightnessTimer=null;
function brightnessChange(v){
  document.getElementById('brightness-val').textContent=v+'%';
  clearTimeout(_brightnessTimer);
  _brightnessTimer=setTimeout(()=>api('brightness','POST',{level:parseInt(v)}),200);
}

async function savePlaybackSettings(){
  const vol=parseInt(document.getElementById('cfg-vol').value);
  const cf =parseInt(document.getElementById('cfg-cf').value);
  const rg =document.getElementById('cfg-rg').checked;
  const r=await api('settings','POST',{volume:vol,crossfade_secs:cf,replaygain:rg});
  document.getElementById('cfg-play-stat').textContent=r.ok?'Saved':'Error';
  setTimeout(()=>{document.getElementById('cfg-play-stat').textContent='';},2000);
}

async function setRepeatMode(mode){
  await api('repeat-mode','POST',{mode});
  ['off','one','all'].forEach(m=>{
    const b=document.getElementById('rpt-'+m);
    if(b) b.className='btn'+(m===mode?' p':'');
  });
}

async function setSleep(mins){
  const r=await api('settings','POST',{sleep_mins:mins});
  const el=document.getElementById('sleep-stat');
  if(el) el.textContent=mins===0?'Sleep timer off':`Stops in ${mins} min`;
}
async function setSaverTimeout(secs){
  await api('settings','POST',{screensaver_secs:secs});
  document.getElementById('cfg-saver-stat').textContent=
    secs===0?'Screensaver disabled':`Screensaver: ${secs}s`;
}

async function saveDefaultSink(){
  const sink=document.getElementById('cfg-sink-sel').value;
  await api('settings','POST',{default_sink:sink});
  document.getElementById('cfg-sink-stat').textContent='Default output saved';
}

async function loadSettingsPage(){
  populateStartupStations(_sts,-1);
  const r=await api('settings','GET');
  if(!r) return;
  const vi=document.getElementById('cfg-vol');
  if(vi){vi.value=r.volume||70;cfgVolLabel(r.volume||70);}
  const cf=document.getElementById('cfg-cf');
  if(cf){cf.value=r.crossfade_secs||0;document.getElementById('cfg-cf-val').textContent=(r.crossfade_secs||0)+'s';}
  const rg=document.getElementById('cfg-rg');
  if(rg) rg.checked=r.replaygain||false;
  setRepeatMode(r.repeat_mode||'all');
  var bs=document.getElementById('brightness-slider');
  var bv=document.getElementById('brightness-val');
  if(bs&&r.brightness!=null){bs.value=r.brightness;if(bv)bv.textContent=r.brightness+'%';}
  // Populate sink selector
  const sr=await api('bluetooth/sinks','GET');
  const sinks=sr.sinks||[];
  const sel=document.getElementById('cfg-sink-sel');
  if(sel){
    sel.innerHTML='<option value="">Default</option>'+
      sinks.map(s=>`<option value="${esc(s.name)}"${s.name===r.default_sink?' selected':''}>${esc(s.name)} (${s.type})</option>`).join('');
  }
}

async function checkBootStatus(){
  const r=await api('settings/boot-status','GET');
  document.getElementById('boot-stat').textContent=
    'BOREALIS at boot: '+(r.enabled?'ENABLED':'DISABLED');
}

async function setBoot(enable){
  const r=await api('settings/boot','POST',{enable});
  document.getElementById('boot-stat').textContent=
    r.ok?(enable?'Enabled at boot':'Disabled at boot'):'Error: '+r.output;
}

async function updatePip(){
  const el=document.getElementById('ytdlp-update-stat');
  if(el) el.textContent='Updating packages...';
  const r=await api('pip/update','POST');
  if(el) el.textContent=r.status||'Done';
  const poll=setInterval(async()=>{
    const s=await api('pip/status','GET');
    if(el) el.textContent=s.status||'';
    if(s.status && !s.status.startsWith('Updat')) clearInterval(poll);
  },2000);
}
async function updateYtdlp(){
  document.getElementById('ytdlp-update-stat').textContent='Updating...';
  await api('ytdlp/update','POST');
  const poll=setInterval(async()=>{
    const r=await api('ytdlp/status','GET');
    document.getElementById('ytdlp-update-stat').textContent=r.status||'';
    if(r.status && !r.status.startsWith('Updat')) clearInterval(poll);
  },2000);
}

// ── File upload ────────────────────────────────────────────────
async function uploadFiles(files){
  if(!files||!files.length)return;
  const status=document.getElementById('upload-status');
  status.textContent=`Uploading ${files.length} file(s)...`;
  const fd=new FormData();
  for(const f of files) fd.append('files',f);
  try{
    const r=await fetch('/api/upload',{method:'POST',body:fd});
    const data=await r.json();
    const ok=data.files.filter(f=>f.ok).length;
    const fail=data.files.filter(f=>!f.ok).length;
    status.textContent=`Done: ${ok} uploaded${fail?' · '+fail+' failed':''}. Library scanning...`;
  } catch(e){
    status.textContent='Upload failed: '+e.message;
  }
}

function handleDrop(e){
  e.preventDefault();
  document.getElementById('upload-drop').style.borderColor='var(--b)';
  uploadFiles(e.dataTransfer.files);
}

// ── Station search ─────────────────────────────────────────────
let _stSearch='';
function stSearchChange(val){
  _stSearch=val.toLowerCase();
  renderStations();
}

// ── Queue reorder ─────────────────────────────────────────────
async function qMove(i,dir){
  await api('queue/'+i+'/move','POST',{direction:dir});
  refresh();
}


// ── Library ─────────────────────────────────────────────────────────────────
// Uses a data store (_libData) instead of embedding JSON in onclick attrs.
// This avoids all quote-escaping issues with artist/album/track names.
const _libData = { artists:[], albums:[], tracks:[], artist:null, album:null };

async function libScan(force=false){
  const el=document.getElementById('lib-status');
  if(el) el.textContent='Scanning...';
  await api('library/scan','POST',{force});
  setTimeout(async()=>{
    const r=await api('library/status','GET');
    if(el) el.textContent=r.status||'';
  },4000);
  setTimeout(libLoadArtists,5000);
}

async function libSearch(q){
  const el=document.getElementById('lib-search-results');
  if(!q.trim()){el.innerHTML='';return;}
  const r=await api('library/tracks?q='+encodeURIComponent(q),'GET');
  _libData.tracks=r.tracks||[];
  if(!_libData.tracks.length){el.innerHTML='<p style="color:var(--dim);font-size:.82rem;padding:8px">No results</p>';return;}
  el.innerHTML='<div class="ct">'+_libData.tracks.length+' results</div>'+
    _libData.tracks.map((t,i)=>`<div class="li">
      <div style="flex:1;min-width:0">
        <div class="li-t" data-tidx="${i}" onclick="libPlaySearchResult(${i})">${esc(t.title)}</div>
        <div class="li-m">${esc(t.artist||'')} — ${esc(t.album||'')} · ${t.format||''}</div>
      </div>
      <button class="ib pu" data-tidx="${i}" onclick="libQueueSearchResult(${i})">+Q</button>
    </div>`).join('');
}

async function libPlaySearchResult(i){
  const t=_libData.tracks[i];
  if(!t) return;
  await api('library/play','POST',{album:t.album,artist:t.artist,idx:0});
  refresh();
}

async function libQueueSearchResult(i){
  const t=_libData.tracks[i];
  if(!t) return;
  await api('queue/add','POST',{url:'file://'+t.path,title:t.title,type:'local'});
}

async function libLoadArtists(){
  _libData.artist=null; _libData.album=null;
  const r=await api('library/artists','GET');
  _libData.artists=r.artists||[];
  const el=document.getElementById('lib-browser');
  if(!_libData.artists.length){
    el.innerHTML='<div class="card"><p style="color:var(--dim);font-size:.82rem">No tracks found. Tap Scan Library above.</p></div>';
    return;
  }
  let html='<div class="card"><div class="ct">Artists ('+_libData.artists.length+')</div>';
  _libData.artists.forEach((a,i)=>{
    html+=`<div class="li">
      <span class="li-t" onclick="libLoadAlbums(${i})">${esc(a.artist)}</span>
      <span class="li-m">${a.count} tracks</span>
      <button class="ib" onclick="libQueueArtistIdx(${i})">+Q all</button>
    </div>`;
  });
  el.innerHTML=html+'</div>';
}

async function libLoadAlbums(artistIdx){
  const a=_libData.artists[artistIdx];
  if(!a) return;
  _libData.artist=a.artist;
  const r=await api('library/albums?artist='+encodeURIComponent(a.artist),'GET');
  _libData.albums=r.albums||[];
  const el=document.getElementById('lib-browser');
  let html=`<div class="card">
    <div class="ct" style="display:flex;justify-content:space-between">
      <span>${esc(a.artist)}</span>
      <button class="ib" onclick="libLoadArtists()">← Artists</button>
    </div>`;
  _libData.albums.forEach((alb,i)=>{
    html+=`<div class="li">
      <span class="li-t" onclick="libLoadTracks(${i})">${esc(alb.album)}</span>
      <span class="li-m">${alb.count} tracks</span>
      <button class="ib" onclick="libQueueAlbumIdx(${i})">+Q</button>
    </div>`;
  });
  el.innerHTML=html+'</div>';
}

async function libLoadTracks(albumIdx){
  const alb=_libData.albums[albumIdx];
  if(!alb) return;
  _libData.album=alb.album;
  const r=await api('library/tracks?album='+encodeURIComponent(alb.album)+'&artist='+encodeURIComponent(_libData.artist||''),'GET');
  _libData.tracks=r.tracks||[];
  const el=document.getElementById('lib-browser');
  let html=`<div class="card">
    <div class="ct" style="display:flex;justify-content:space-between">
      <span>${esc(alb.album)}</span>
      <span style="display:flex;gap:6px">
        <button class="ib pu" onclick="libQueueCurrentAlbum()">+Q album</button>
        <button class="ib" onclick="libBackToAlbums()">← Albums</button>
      </span>
    </div>`;
  _libData.tracks.forEach((t,i)=>{
    html+=`<div class="li">
      <div style="flex:1;min-width:0">
        <div class="li-t" onclick="libPlayTrackIdx(${i})">${t.track?t.track+'. ':''}${esc(t.title)}</div>
        <div class="li-m">${fmt(t.duration)} · ${t.format||''} ${t.bitrate?Math.round(t.bitrate)+'kbps':''}</div>
      </div>
      <button class="ib pu" onclick="libQueueTrackIdx(${i})">+Q</button>
    </div>`;
  });
  el.innerHTML=html+'</div>';
}

async function libBackToAlbums(){
  // Re-find current artist index
  const idx=_libData.artists.findIndex(a=>a.artist===_libData.artist);
  if(idx>=0) await libLoadAlbums(idx);
  else libLoadArtists();
}

async function libPlayTrackIdx(i){
  const t=_libData.tracks[i];
  if(!t) return;
  // Pass path directly — most reliable way to identify the right track
  await api('library/play','POST',{path:t.path,album:t.album,artist:t.artist,idx:i});
  // Queue remaining tracks in album
  for(let j=i+1;j<_libData.tracks.length;j++){
    const tr=_libData.tracks[j];
    await api('queue/add','POST',{url:'file://'+tr.path,title:tr.title,type:'local'});
  }
  refresh();
}

async function libQueueTrackIdx(i){
  const t=_libData.tracks[i];
  if(!t) return;
  await api('queue/add','POST',{url:'file://'+t.path,title:t.title,type:'local'});
}

async function libQueueCurrentAlbum(){
  if(_libData.album && _libData.artist){
    await api('library/queue','POST',{album:_libData.album,artist:_libData.artist});
    refresh();
  }
}

async function libQueueAlbumIdx(i){
  const alb=_libData.albums[i];
  if(!alb) return;
  await api('library/queue','POST',{album:alb.album,artist:_libData.artist||''});
  refresh();
}

async function libQueueArtistIdx(i){
  const a=_libData.artists[i];
  if(!a) return;
  await api('library/queue','POST',{artist:a.artist});
  refresh();
}

async function libStatus_(){
  const r=await api('library/status','GET');
  const el=document.getElementById('lib-status');
  if(el) el.textContent=r.status||'';
  if(r.status && r.status!=='Not scanned' && !r.status.startsWith('Scan')){
    libLoadArtists();
  }
}


var _lastQ=[];
function renderQueue(q){
  _lastQ=q||[];
  const el=document.getElementById('q-list');
  if(!el) return;
  if(!q||!q.length){el.innerHTML='<p style="color:var(--dim);font-size:.82rem">Queue is empty</p>';return;}
  el.innerHTML=q.map((item,i)=>`
    <div class="qi">
      <span style="color:var(--dim);font-size:.7rem;width:18px">${i+1}</span>
      <span class="qi-t" onclick="api('play','POST',{url:'${esc(item.url)}',title:'${esc(item.title)}',source:item.type||'url'}).then(refresh)">${esc(item.title)}</span>
      <span style="font-size:.68rem;color:var(--dim);margin-right:2px">${item.type||''}</span>
      ${i>0?`<button class="ib" onclick="playNext('${esc(item.url)}','${esc(item.title)}','${item.type||'url'}')" title="Play next">&#9197;</button>`:''}
      <button class="ib del" onclick="rmQ(${i})">&#10005;</button>
    </div>`).join('');
}
async function rmQ(i){await fetch('/api/queue/'+i,{method:'DELETE'});refresh();}
async function exportQueueM3U(){
  var lines=['#EXTM3U'];
  (_lastQ||[]).forEach(function(item){lines.push('#EXTINF:-1,'+item.title);lines.push(item.url);});
  var blob=new Blob([lines.join('\n')],{type:'audio/x-mpegurl'});
  var a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='borealis-queue.m3u';a.click();URL.revokeObjectURL(a.href);
}
async function playNext(url,title,type){
  await api('queue/insert-next','POST',{url:url,title:title,type:type||'url'}); refresh();
}
function populateStartupStations(sts,cur){
  var sel=document.getElementById('cfg-startup-st'); if(!sel) return;
  var html='<option value="-1">None</option>';
  (sts||[]).forEach(function(s,i){html+='<option value="'+i+'"'+(i===cur?' selected':'')+'>'+esc(s.name)+'</option>';});
  sel.innerHTML=html;
}
async function saveStartupStation(){
  var v=parseInt(document.getElementById('cfg-startup-st').value);
  await api('settings','POST',{startup_station:v});
  document.getElementById('cfg-startup-stat').textContent=v<0?'Disabled':'Auto-start: '+(_sts[v]?_sts[v].name:'');
}
async function importStations(input){
  var file=input.files[0]; if(!file) return;
  var stat=document.getElementById('st-import-stat'); stat.textContent='Reading...';
  var text=await file.text(); var fmt=file.name.endsWith('.m3u')?'m3u':'json';
  var mode=confirm('Replace ALL stations?\n\nOK=Replace  Cancel=Append')?'replace':'append';
  var r=await api('stations/import','POST',{format:fmt,data:text,mode:mode});
  stat.textContent=r.ok?'Imported '+r.added+' stations. Total: '+r.total:'Error: '+(r.error||'');
  input.value=''; await refresh();
}
function updatePlayerError(s){
  var el=document.getElementById('p-error'); if(!el) return;
  var err=!s.is_playing&&!s.duration&&s.src_title&&(s.src_type==='radio'||s.src_type==='url');
  el.style.display=err?'block':'none';
}

// ── Audio / EQ ───────────────────────────────────────────────────────────────
var _eqState=null;
async function loadAudioPage(){
  var r=await api('audio/state','GET'); if(!r||!r.eq) return;
  _eqState=r.eq; renderEQBands(r.eq); renderEQPresets(r.eq);
  var ss=document.getElementById('speed-slider');
  if(ss) ss.value=r.speed||1.0;
  var sv=document.getElementById('speed-val');
  if(sv) sv.textContent=(r.speed||1.0).toFixed(2)+'x';
  renderStereoMode(r.stereo||'stereo');
}
function renderEQBands(eq){
  var c=document.getElementById('eq-bands'); if(!c) return;
  var b=eq.bands||[]; var f=eq.freqs||[31,62,125,250,500,1000,2000,4000,8000,16000];
  function ff(hz){ return hz>=1000?(hz/1000).toFixed(hz%1000?1:0)+'k':hz+''; }
  c.innerHTML=b.map(function(db,i){
    return '<div style="display:flex;align-items:center;gap:8px">'
      +'<span style="font-size:.68rem;color:var(--fg2);width:36px;text-align:right;flex-shrink:0">'+ff(f[i]||0)+'</span>'
      +'<input type="range" min="-20" max="20" step="0.5" value="'+db.toFixed(1)+'" style="flex:1" oninput="eqBandInput('+i+',this.value)">'
      +'<span style="font-size:.68rem;color:var(--teal);width:44px;text-align:right;flex-shrink:0" id="eq-band-v-'+i+'">'+(db>=0?'+':'')+db.toFixed(1)+' dB</span>'
      +'</div>';
  }).join('');
  var pa=document.getElementById('eq-preamp');
  if(pa) pa.value=eq.preamp||0;
  var pav=document.getElementById('eq-preamp-v');
  if(pav){ var p=eq.preamp||0; pav.textContent=(p>=0?'+':'')+p.toFixed(1)+' dB'; }
  var tb=document.getElementById('eq-toggle-btn');
  if(tb){ tb.textContent=eq.enabled?'EQ On':'EQ Off'; tb.className='btn sm'+(eq.enabled?' p':''); }
}
function renderEQPresets(eq){
  var sel=document.getElementById('eq-preset-sel'); if(!sel) return;
  var presets=(eq.presets||[]).concat(['Custom']);
  sel.innerHTML=presets.map(function(n,i){
    return '<option value="'+i+'"'+(i===eq.preset?' selected':'')+'>'+esc(n)+'</option>';
  }).join('');
}
var _eqBandTimer=null;
function eqBandInput(band,val){
  var v=parseFloat(val);
  var label=document.getElementById('eq-band-v-'+band);
  if(label) label.textContent=(v>=0?'+':'')+v.toFixed(1)+' dB';
  clearTimeout(_eqBandTimer);
  _eqBandTimer=setTimeout(function(){ api('eq/band','POST',{band:band,db:v}); },120);
}
var _eqPreampTimer=null;
function eqPreampChange(val){
  var v=parseFloat(val);
  var label=document.getElementById('eq-preamp-v');
  if(label) label.textContent=(v>=0?'+':'')+v.toFixed(1)+' dB';
  clearTimeout(_eqPreampTimer);
  _eqPreampTimer=setTimeout(function(){ api('eq/preamp','POST',{db:v}); },120);
}
async function eqPreset(idx){
  var r=await api('eq/preset','POST',{preset:parseInt(idx)});
  if(r&&r.state){ _eqState=r.state; renderEQBands(r.state); }
}
async function eqToggle(){
  if(_eqState&&_eqState.enabled) await api('eq/off','POST');
  else await api('eq/preset','POST',{preset:_eqState?_eqState.preset:0});
  var r=await api('eq','GET');
  if(r){ _eqState=r; renderEQBands(r); renderEQPresets(r); }
}
async function eqReset(){
  await api('eq/preset','POST',{preset:0});
  var r=await api('eq','GET');
  if(r){ _eqState=r; renderEQBands(r); renderEQPresets(r); }
}
var _speedTimer=null;
function speedChange(val){
  var v=parseFloat(val);
  var sv=document.getElementById('speed-val');
  if(sv) sv.textContent=v.toFixed(2)+'x';
  clearTimeout(_speedTimer);
  _speedTimer=setTimeout(function(){ api('audio/speed','POST',{speed:v}); },150);
}
async function setSpeed(v){
  var ss=document.getElementById('speed-slider'); if(ss) ss.value=v;
  var sv=document.getElementById('speed-val'); if(sv) sv.textContent=v.toFixed(2)+'x';
  await api('audio/speed','POST',{speed:v});
}
async function setStereo(mode){
  await api('audio/stereo','POST',{mode:mode});
  renderStereoMode(mode);
}
function renderStereoMode(mode){
  ['stereo','mono'].forEach(function(m){
    var b=document.getElementById('sm-'+m);
    if(b) b.className='btn sm'+(m===mode?' p':'');
  });
}

(async()=>{
  refreshPods();loadHist();await refresh();
  libStatus_(); dlLoadPresets(); dlRefresh();
  refreshBookmarks(); refreshPlaylists(); loadSettingsPage();
  populateStartupStations(_sts,-1);
  setInterval(refresh,3500);setInterval(sysPoll,10000);setInterval(loadHist,30000);
})();
</script>
</div><!-- /content-area -->
</div><!-- /app-shell -->

<div id="player-bar">
  <div id="pb-prog" style="position:absolute;top:0;left:0;right:0;height:3px;background:var(--b);cursor:pointer" onclick="seekPct(event)">
    <div id="pb-prog-fill" style="height:100%;background:var(--teal);transition:width .5s;width:0%"></div>
  </div>
  <div id="pb-art" style="cursor:pointer" onclick="goPlayer()">
    <img id="pb-art-img" src="" alt="" style="display:none">
    <span id="pb-art-ico">&#9834;</span>
  </div>
  <div id="pb-info" style="cursor:pointer" onclick="goPlayer()">
    <div id="pb-title">Nothing playing</div>
    <div id="pb-sub">&#8212;</div>
  </div>
  <div id="pb-btns">
    <button class="pb-btn" onclick="api('prev').then(refresh)">&#9198;</button>
    <button class="pb-btn" id="pb-play" onclick="api('toggle').then(refresh)">&#9654;</button>
    <button class="pb-btn" onclick="api('next').then(refresh)">&#9197;</button>
  </div>
</div>

<div id="bottom-tabs">
  <button class="tb on" onclick="tab('player',this)"><span class="ico">&#9654;</span>Player</button>
  <button class="tb" onclick="tab('radio',this)"><span class="ico">&#128251;</span>Radio</button>
  <button class="tb" onclick="tab('stream',this)"><span class="ico">&#127760;</span>Stream</button>
  <button class="tb" onclick="tab('library',this)"><span class="ico">&#127925;</span>Library</button>
  <button class="tb" onclick="tab('queue',this)"><span class="ico">&#9776;</span>Queue</button>
  <button class="tb" onclick="tab('podcasts',this)"><span class="ico">&#127897;</span>Podcasts</button>
  <button class="tb" onclick="tab('history',this)"><span class="ico">&#128336;</span>History</button>
  <button class="tb" onclick="tab('bookmarks',this)"><span class="ico">&#128278;</span>Bookmarks</button>
  <button class="tb" onclick="tab('download',this)"><span class="ico">&#11015;</span>Download</button>
  <button class="tb" onclick="tab('audio',this)"><span class="ico">&#127911;</span>Audio</button>
  <button class="tb" onclick="tab('bt',this)"><span class="ico">&#128309;</span>Bluetooth</button>
  <button class="tb" onclick="tab('sys',this)"><span class="ico">&#128421;</span>System</button>
  <button class="tb" onclick="tab('settings',this)"><span class="ico">&#9881;</span>Settings</button>
</div>
</body>
</html>"""

# ── Flask routes ──────────────────────────────────────────────

def _temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f: return float(f.read())/1000
    except: return None

def _status():
    import psutil
    pos,dur=get_position()
    return {
        "is_playing":   is_playing,    "volume":      volume,
        "muted":        muted,         "shuffle":     shuffle,
        "repeat":       repeat,        "repeat_mode": cfg("repeat_mode"),
        "src_type":     src_type,      "src_title":   src_title,
        "now_playing":  now_playing,   "position":    pos,   "duration":dur,
        "station_idx":  st_idx,        "stations":    stations,
        "queue":        queue,
        "ytdlp_status": _yt_status,    "thumb_url":   _thumb_url_cur,
        "recording":    _recording,
        "ab":           {"a":_ab_a,"b":_ab_b,"active":_ab_active},
        "bookmarks":    _bookmarks[:5],
        "playlists":    playlist_list(),
        "crossfade":    cfg("crossfade_secs"),
        "replaygain":   cfg("replaygain"),
        "cpu":  psutil.cpu_percent(interval=None),
        "ram":  psutil.virtual_memory().percent,
        "disk": psutil.disk_usage("/").percent,
        "temp": _temp(),
        "brightness": _brightness,
    }

@flask_app.route("/")
def web_index(): return WEB

@flask_app.route("/manifest.json")
def manifest():
    return jsonify({"name":"BOREALIS","short_name":"BOREALIS","start_url":"/","display":"standalone","background_color":"#06080e","theme_color":"#06080e","icons":[]})

@flask_app.route("/api/status")
def api_status(): return jsonify(_status())

@flask_app.route("/api/play",    methods=["POST"])
def api_play():
    d=request.get_json(silent=True) or {}
    src=d.get("source","radio"); url=d.get("url"); title=d.get("title","")
    if src=="radio": play_station(d.get("idx"))
    elif url: _play(url,title,src,resume=src in ("podcast","youtube"))
    return jsonify({"ok":True})

@flask_app.route("/api/stop",    methods=["POST"])
def api_stop():   stop();   return jsonify({"ok":True})
@flask_app.route("/api/toggle",  methods=["POST"])
def api_toggle(): toggle(); return jsonify({"ok":True})
@flask_app.route("/api/next",    methods=["POST"])
def api_next():
    if src_type=="radio": next_station()
    elif queue: q_next()
    return jsonify({"ok":True})
@flask_app.route("/api/prev",    methods=["POST"])
def api_prev():
    if src_type=="radio": prev_station()
    return jsonify({"ok":True})
@flask_app.route("/api/volume",  methods=["POST"])
def api_volume():
    d=request.get_json(silent=True) or {}; set_vol(int(d.get("volume",volume)))
    return jsonify({"ok":True,"volume":volume})
@flask_app.route("/api/mute",    methods=["POST"])
def api_mute():    toggle_mute(); return jsonify({"ok":True,"muted":muted})
@flask_app.route("/api/shuffle", methods=["POST"])
def api_shuffle():
    global shuffle; shuffle=not shuffle; return jsonify({"ok":True,"shuffle":shuffle})
@flask_app.route("/api/repeat",  methods=["POST"])
def api_repeat():
    global repeat; repeat=not repeat; return jsonify({"ok":True,"repeat":repeat})
@flask_app.route("/api/seek",    methods=["POST"])
def api_seek():
    if not _is_seekable():
        return jsonify({"ok":False,"reason":"live"})
    d=request.get_json(silent=True) or {}
    if "seconds" in d: seek_rel(int(d["seconds"]))
    elif "pct" in d:
        _,dur=get_position()
        if dur>0: seek_abs(float(d["pct"])*dur)
    return jsonify({"ok":True})

# Stations
@flask_app.route("/api/stations", methods=["POST"])
def api_add_st():
    d=request.get_json(silent=True) or {}
    n,u=d.get("name","").strip(),d.get("url","").strip()
    if not n or not u: return jsonify({"ok":False}),400
    stations.append({"name":n,"url":u}); save_stations(); return jsonify({"ok":True})
@flask_app.route("/api/stations/<int:i>", methods=["PUT"])
def api_edit_st(i):
    d=request.get_json(silent=True) or {}
    n,u=d.get("name","").strip(),d.get("url","").strip()
    if 0<=i<len(stations) and n and u: stations[i]={"name":n,"url":u}; save_stations()
    return jsonify({"ok":True})
@flask_app.route("/api/stations/<int:i>", methods=["DELETE"])
def api_del_st(i):
    global st_idx
    if 0<=i<len(stations):
        if is_playing and st_idx==i: stop()
        stations.pop(i); st_idx=min(st_idx,len(stations)-1); save_stations()
    return jsonify({"ok":True})
@flask_app.route("/api/stations/<int:i>/move", methods=["POST"])
def api_mv_st(i):
    d=request.get_json(silent=True) or {}; n=i+int(d.get("direction",0))
    if 0<=i<len(stations) and 0<=n<len(stations):
        stations[i],stations[n]=stations[n],stations[i]; save_stations()
    return jsonify({"ok":True})

# Stream
@flask_app.route("/api/stream/play",   methods=["POST"])
def api_stream():
    d=request.get_json(silent=True) or {}; url=d.get("url","").strip(); q=d.get("queue",False)
    if not url: return jsonify({"ok":False,"status":"No URL"}),400
    play_url_async(url,add_to_queue=q)
    return jsonify({"ok":True,"status":"Resolving..." if not q else "Added to queue"})
@flask_app.route("/api/stream/search", methods=["POST"])
def api_search():
    d=request.get_json(silent=True) or {}; q=d.get("query","").strip()
    if not q: return jsonify({"results":[]})
    try: return jsonify({"results":search_youtube(q)})
    except Exception as e: return jsonify({"results":[],"error":str(e)})

# Queue
@flask_app.route("/api/queue/next",    methods=["POST"])
def api_q_next():  q_next(); return jsonify({"ok":True})
@flask_app.route("/api/queue/clear",  methods=["DELETE"])
def api_q_clear(): queue.clear(); return jsonify({"ok":True})
@flask_app.route("/api/queue/add",    methods=["POST"])
def api_q_add():
    d=request.get_json(silent=True) or {}
    q_add(d.get("title","?"),d.get("url",""),d.get("type","url")); return jsonify({"ok":True})
@flask_app.route("/api/queue/<int:i>", methods=["DELETE"])
def api_q_rm(i):
    if 0<=i<len(queue): queue.pop(i)
    return jsonify({"ok":True})

# Podcasts
@flask_app.route("/api/podcasts",         methods=["GET"])
def api_pods_get(): return jsonify({"podcasts":podcasts})
@flask_app.route("/api/podcasts",         methods=["POST"])
def api_pods_add():
    d=request.get_json(silent=True) or {}; url=d.get("url","").strip()
    if not url: return jsonify({"ok":False}),400
    add_podcast(url); return jsonify({"ok":True,"status":"Fetching..."})
@flask_app.route("/api/podcasts/<int:i>", methods=["DELETE"])
def api_pod_del(i):
    if 0<=i<len(podcasts): podcasts.pop(i); save_podcasts()
    return jsonify({"ok":True})

# History (SQLite)
@flask_app.route("/api/history/recent")
def api_hist_recent(): return jsonify({"items":db_recent(30)})
@flask_app.route("/api/history/top")
def api_hist_top():    return jsonify({"items":db_most_played(30)})
@flask_app.route("/api/history/suggested")
def api_hist_sugg():   return jsonify({"items":db_smart_suggestions(10)})

# Library
@flask_app.route("/api/library/status")
def api_lib_status():
    return jsonify({"status":_lib_status})

@flask_app.route("/api/library/scan", methods=["POST"])
def api_lib_scan():
    d=request.get_json(silent=True) or {}
    lib_scan(force=d.get("force",False))
    return jsonify({"ok":True,"status":"Scanning..."})

@flask_app.route("/api/library/artists")
def api_lib_artists():
    return jsonify({"artists":lib_artists()})

@flask_app.route("/api/library/albums")
def api_lib_albums():
    artist=request.args.get("artist")
    return jsonify({"albums":lib_albums(artist=artist)})

@flask_app.route("/api/library/tracks")
def api_lib_tracks():
    album  = request.args.get("album")
    artist = request.args.get("artist")
    search = request.args.get("q")
    return jsonify({"tracks":lib_tracks(album=album,artist=artist,search=search)})

@flask_app.route("/api/library/play", methods=["POST"])
def api_lib_play():
    d      = request.get_json(silent=True) or {}
    path   = d.get("path","").strip()
    # If a direct path is provided, play it (most reliable)
    if path:
        tracks = lib_tracks(search=os.path.basename(path))
        # Find exact match
        match = next((t for t in tracks if t["path"]==path), None)
        if match:
            lib_play_track(match)
            return jsonify({"ok":True})
    # Fallback: query by album/artist and use idx
    tracks = lib_tracks(album=d.get("album"),artist=d.get("artist"),search=d.get("q"))
    idx    = int(d.get("idx",0))
    if 0<=idx<len(tracks):
        lib_play_track(tracks[idx])
    return jsonify({"ok":True})

@flask_app.route("/api/library/queue", methods=["POST"])
def api_lib_queue():
    d=request.get_json(silent=True) or {}
    if d.get("album"):   n=lib_queue_album(d["album"],d.get("artist"))
    elif d.get("artist"):n=lib_queue_artist(d["artist"])
    else:
        tracks=lib_tracks(search=d.get("q",""))
        for t in tracks: q_add(t["title"],"file://"+t["path"],"local")
        n=len(tracks)
    return jsonify({"ok":True,"queued":n})

@flask_app.route("/api/library/art/<path:art_path>")
def api_lib_art(art_path):
    from flask import send_file
    full = os.path.join(BASE,"art_cache",os.path.basename(art_path))
    if os.path.exists(full):
        return send_file(full, mimetype="image/jpeg")
    return "",404

# Downloads
@flask_app.route("/api/download/presets")
def api_dl_presets():
    return jsonify({
        "presets":    {k: {"label": v["label"]} for k,v in DOWNLOAD_PRESETS.items()},
        "categories": PRESET_CATEGORIES,
    })

@flask_app.route("/api/download/start", methods=["POST"])
def api_dl_start():
    d      = request.get_json(silent=True) or {}
    url    = d.get("url","").strip()
    preset = d.get("preset","mp3")
    if not url:
        return jsonify({"ok":False,"error":"No URL provided"}),400
    if preset not in DOWNLOAD_PRESETS:
        return jsonify({"ok":False,"error":"Unknown preset"}),400
    job_id = dl_start(url, preset)
    return jsonify({"ok":True,"job_id":job_id})

@flask_app.route("/api/download/status")
def api_dl_status():
    return jsonify({"jobs": dl_status()})

@flask_app.route("/api/download/cancel/<int:job_id>", methods=["DELETE"])
def api_dl_cancel(job_id):
    ok = dl_cancel(job_id)
    return jsonify({"ok":ok})

@flask_app.route("/api/download/clear", methods=["DELETE"])
def api_dl_clear():
    dl_clear_done()
    return jsonify({"ok":True})

@flask_app.route("/api/download/search", methods=["POST"])
def api_dl_search():
    d = request.get_json(silent=True) or {}
    q = d.get("query","").strip()
    if not q: return jsonify({"results":[]})
    try:
        results = dl_search_then_download(q, limit=8)
        return jsonify({"results":results})
    except Exception as e:
        return jsonify({"results":[],"error":str(e)})

# Settings
@flask_app.route("/api/settings", methods=["GET"])
def api_settings_get():
    return jsonify(_cfg)

@flask_app.route("/api/settings", methods=["POST"])
def api_settings_set():
    d = request.get_json(silent=True) or {}
    for k,v in d.items():
        if k in DEFAULTS:
            _cfg[k] = v
    save_settings()
    # Apply immediately
    if "volume" in d:           set_vol(int(d["volume"]))
    if "screensaver_secs" in d: globals()["SAVER_TIMEOUT"] = int(d["screensaver_secs"])
    if "default_sink" in d and d["default_sink"]: bt_set_sink(d["default_sink"])
    if "repeat_mode" in d:      globals()["repeat_mode"] = d["repeat_mode"]
    if "sleep_mins"  in d:      set_sleep(int(d["sleep_mins"]))
    return jsonify({"ok":True,"settings":_cfg})

@flask_app.route("/api/settings/boot", methods=["POST"])
def api_settings_boot():
    """Toggle systemd service for start on boot."""
    d      = request.get_json(silent=True) or {}
    enable = d.get("enable", True)
    cmd    = "enable" if enable else "disable"
    r = subprocess.run(
        f"systemctl {cmd} borealis",
        shell=True, capture_output=True, text=True, timeout=10
    )
    return jsonify({"ok": r.returncode==0, "output": r.stdout+r.stderr})

@flask_app.route("/api/settings/boot-status")
def api_boot_status():
    r = subprocess.run(
        "systemctl is-enabled borealis",
        shell=True, capture_output=True, text=True, timeout=5
    )
    return jsonify({"enabled": r.stdout.strip()=="enabled"})

# A-B Loop
@flask_app.route("/api/ab/set-a", methods=["POST"])
def api_ab_a():
    pos = ab_set_a()
    return jsonify({"ok":True,"a":pos})

@flask_app.route("/api/ab/set-b", methods=["POST"])
def api_ab_b():
    pos = ab_set_b()
    return jsonify({"ok":True,"b":pos,"active":_ab_active})

@flask_app.route("/api/ab/clear", methods=["POST"])
def api_ab_clear():
    ab_clear()
    return jsonify({"ok":True})

@flask_app.route("/api/ab/status")
def api_ab_status():
    return jsonify({"a":_ab_a,"b":_ab_b,"active":_ab_active})

# Bookmarks
@flask_app.route("/api/bookmarks", methods=["GET"])
def api_bm_list():
    return jsonify({"bookmarks":_bookmarks})

@flask_app.route("/api/bookmarks", methods=["POST"])
def api_bm_add():
    d    = request.get_json(silent=True) or {}
    name = d.get("name","").strip() or None
    bm   = bookmark_add(name)
    return jsonify({"ok": bm is not None, "bookmark": bm})

@flask_app.route("/api/bookmarks/<int:idx>/play", methods=["POST"])
def api_bm_play(idx):
    bookmark_play(idx)
    return jsonify({"ok":True})

@flask_app.route("/api/bookmarks/<int:idx>", methods=["DELETE"])
def api_bm_del(idx):
    bookmark_delete(idx)
    return jsonify({"ok":True})

# Named playlists
@flask_app.route("/api/playlists", methods=["GET"])
def api_pl_list():
    return jsonify({"playlists": playlist_list()})

@flask_app.route("/api/playlists", methods=["POST"])
def api_pl_save():
    d    = request.get_json(silent=True) or {}
    name = d.get("name","").strip()
    if not name: return jsonify({"ok":False,"error":"Name required"}),400
    ok = playlist_save(name)
    return jsonify({"ok":ok})

@flask_app.route("/api/playlists/<name>/load", methods=["POST"])
def api_pl_load(name):
    ok = playlist_load(name)
    return jsonify({"ok":ok})

@flask_app.route("/api/playlists/<name>", methods=["DELETE"])
def api_pl_del(name):
    ok = playlist_delete(name)
    return jsonify({"ok":ok})

# Queue reorder
@flask_app.route("/api/queue/<int:i>/move", methods=["POST"])
def api_q_move(i):
    d   = request.get_json(silent=True) or {}
    j   = i + int(d.get("direction",0))
    if 0<=i<len(queue) and 0<=j<len(queue):
        queue[i],queue[j] = queue[j],queue[i]
    return jsonify({"ok":True})

# Repeat mode
@flask_app.route("/api/eq",          methods=["GET"])
def api_eq_get(): return jsonify(get_eq_state())
@flask_app.route("/api/eq/preset",   methods=["POST"])
def api_eq_preset():
    d=request.get_json(silent=True) or {}; set_eq(int(d.get("preset",0)))
    return jsonify({"ok":True,"state":get_eq_state()})
@flask_app.route("/api/eq/band",     methods=["POST"])
def api_eq_band():
    d=request.get_json(silent=True) or {}; set_eq_band(int(d.get("band",0)),float(d.get("db",0)))
    return jsonify({"ok":True,"state":get_eq_state()})
@flask_app.route("/api/eq/preamp",   methods=["POST"])
def api_eq_preamp():
    d=request.get_json(silent=True) or {}; set_eq_preamp(float(d.get("db",0)))
    return jsonify({"ok":True,"state":get_eq_state()})
@flask_app.route("/api/eq/off",      methods=["POST"])
def api_eq_off(): eq_off(); return jsonify({"ok":True})
@flask_app.route("/api/audio/stereo",methods=["POST"])
def api_audio_stereo():
    d=request.get_json(silent=True) or {}; set_stereo_mode(d.get("mode","stereo"))
    return jsonify({"ok":True,"mode":_stereo_mode})
@flask_app.route("/api/audio/speed", methods=["POST"])
def api_audio_speed():
    d=request.get_json(silent=True) or {}; set_speed(float(d.get("speed",1.0)))
    return jsonify({"ok":True,"speed":_pb_speed})
@flask_app.route("/api/audio/delay", methods=["POST"])
def api_audio_delay():
    d=request.get_json(silent=True) or {}; set_audio_delay(int(d.get("ms",0)))
    return jsonify({"ok":True,"delay_ms":_audio_delay_ms})
@flask_app.route("/api/audio/state", methods=["GET"])
def api_audio_state():
    return jsonify({"eq":get_eq_state(),"speed":_pb_speed,"stereo":_stereo_mode,
                    "delay_ms":_audio_delay_ms,"replaygain":cfg("replaygain")})
@flask_app.route("/api/stations/export/m3u")
def api_st_export_m3u():
    from flask import Response
    return Response(stations_to_m3u(), mimetype="audio/x-mpegurl",
                    headers={"Content-Disposition":"attachment; filename=borealis-stations.m3u"})
@flask_app.route("/api/stations/export/json")
def api_st_export_json():
    from flask import Response
    return Response(json.dumps({"stations":stations},indent=2), mimetype="application/json",
                    headers={"Content-Disposition":"attachment; filename=borealis-stations.json"})
@flask_app.route("/api/stations/import", methods=["POST"])
def api_st_import():
    d=request.get_json(silent=True) or {}
    raw=d.get("data",""); fmt=d.get("format","json"); mode=d.get("mode","append")
    try:
        imported = stations_from_m3u(raw) if fmt=="m3u" else (
            lambda obj: obj.get("stations",obj) if isinstance(obj,dict) else obj)(json.loads(raw))
    except Exception as e: return jsonify({"ok":False,"error":str(e)}),400
    imported = [s for s in imported if s.get("name") and s.get("url")]
    if mode=="replace": stations.clear()
    stations.extend(imported); save_stations()
    return jsonify({"ok":True,"added":len(imported),"total":len(stations)})
@flask_app.route("/api/queue/insert-next", methods=["POST"])
def api_q_insert_next():
    d=request.get_json(silent=True) or {}
    q_insert_next(d.get("title","?"),d.get("url",""),d.get("type","url"))
    return jsonify({"ok":True})
@flask_app.route("/api/repeat-mode", methods=["POST"])
def api_repeat_mode():
    d    = request.get_json(silent=True) or {}
    mode = d.get("mode","all")
    if mode in ("off","one","all"):
        cfg("repeat_mode", mode)
        globals()["repeat_mode"] = mode
    return jsonify({"ok":True,"mode":mode})

# Stream recording
@flask_app.route("/api/record/start", methods=["POST"])
def api_rec_start():
    ok = record_start()
    return jsonify({"ok":ok,"path":_rec_path if ok else ""})

@flask_app.route("/api/record/stop", methods=["POST"])
def api_rec_stop():
    path = record_stop()
    return jsonify({"ok":True,"path":path})

@flask_app.route("/api/record/status")
def api_rec_status():
    return jsonify(record_status())

@flask_app.route("/api/stations/search")
def api_st_search():
    q = request.args.get("q","").lower()
    results = [{"idx":i,"name":s["name"],"url":s["url"]}
               for i,s in enumerate(stations)
               if q in s["name"].lower()] if q else []
    return jsonify({"results":results})

# File upload
@flask_app.route("/api/upload", methods=["POST"])
def api_upload():
    results = []
    for f in request.files.getlist("files"):
        path = handle_upload(f, request.form.get("subdir",""))
        results.append({"filename":f.filename,"ok":path is not None,"path":path or ""})
    return jsonify({"ok":True,"files":results})

# yt-dlp update
_pip_update_status = ""

def pip_update():
    global _pip_update_status
    _pip_update_status = "Updating..."
    def _w():
        global _pip_update_status
        try:
            r = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade",
                 "yt-dlp", "flask", "Pillow", "feedparser", "psutil",
                 "tinytag", "pexpect"],
                capture_output=True, text=True, timeout=120
            )
            _pip_update_status = "Updated successfully" if r.returncode == 0 else f"Error: {r.stderr[:80]}"
        except Exception as e:
            _pip_update_status = f"Error: {e}"
    threading.Thread(target=_w, daemon=True).start()

@flask_app.route("/api/pip/update", methods=["POST"])
def api_pip_update():
    pip_update()
    return jsonify({"ok":True,"status":"Updating..."})

@flask_app.route("/api/pip/status")
def api_pip_status():
    return jsonify({"status": _pip_update_status})

@flask_app.route("/api/ytdlp/update", methods=["POST"])
def api_ytdlp_update():
    ytdlp_update()
    return jsonify({"ok":True,"status":"Updating..."})

@flask_app.route("/api/ytdlp/status")
def api_ytdlp_status():
    return jsonify({"status": _ytdlp_update_status})

# Bluetooth
@flask_app.route("/api/bluetooth/power",      methods=["POST"])
def api_bt_power():
    _bt_power_on()
    return jsonify({"ok":True})

@flask_app.route("/api/bluetooth/scan",       methods=["POST"])
def api_bt_scan():   bt_scan(); return jsonify({"ok":True})
@flask_app.route("/api/bluetooth/devices")
def api_bt_devs():   return jsonify({"devices":bt_devs,"status":bt_status})
@flask_app.route("/api/bluetooth/connect",    methods=["POST"])
def api_bt_conn():
    d=request.get_json(silent=True) or {}; bt_connect(d.get("mac","")); return jsonify({"ok":True})
@flask_app.route("/api/bluetooth/disconnect", methods=["POST"])
def api_bt_disc():
    d=request.get_json(silent=True) or {}; bt_disconnect(d.get("mac","")); return jsonify({"ok":True})
@flask_app.route("/api/bluetooth/sinks")
def api_bt_sinks():  return jsonify({"sinks":get_audio_sinks()})
@flask_app.route("/api/brightness", methods=["POST"])
def api_brightness():
    d = request.get_json(silent=True) or {}
    set_brightness(d.get("level", 100))
    return jsonify({"ok": True, "brightness": _brightness})

@flask_app.route("/api/bluetooth/set-sink",  methods=["POST"])
def api_bt_sink():
    d=request.get_json(silent=True) or {}; bt_set_sink(d.get("sink","")); return jsonify({"ok":True})

# ═══════════════════════════════════════════════════════════════
# MAIN LOOP
# ═══════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════════
# MPRIS2 — Media Player Remote Interfacing Specification
# Exposes BOREALIS to desktop media controls (keyboard media keys,
# taskbar widgets, GNOME/KDE media overlays) via D-Bus.
# Only active when a D-Bus session bus is available (user session, not root).
# ═══════════════════════════════════════════════════════════════════════════════

_mpris_ok = False

def _start_mpris():
    """Register BOREALIS as an MPRIS2 media player on the session D-Bus."""
    global _mpris_ok
    try:
        import dbus
        import dbus.service
        import dbus.mainloop.glib
        from gi.repository import GLib
    except ImportError:
        return  # dbus-python or python3-gi not installed

    try:
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        bus = dbus.SessionBus()
    except Exception:
        return  # No session bus — running as root or headless service

    IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
    IFACE_ROOT   = "org.mpris.MediaPlayer2"
    OBJ_PATH     = "/org/mpris/MediaPlayer2"
    BUS_NAME     = "org.mpris.MediaPlayer2.borealis"

    class BorealisMPRIS(dbus.service.Object):

        def __init__(self):
            bus_name = dbus.service.BusName(BUS_NAME, bus=bus)
            super().__init__(bus_name, OBJ_PATH)

        # ── org.mpris.MediaPlayer2 ──────────────────────────────────────────
        @dbus.service.method(IFACE_ROOT)
        def Raise(self): pass

        @dbus.service.method(IFACE_ROOT)
        def Quit(self): stop()

        @dbus.service.property(IFACE_ROOT, signature="b")
        def CanQuit(self): return True

        @dbus.service.property(IFACE_ROOT, signature="b")
        def CanRaise(self): return False

        @dbus.service.property(IFACE_ROOT, signature="b")
        def HasTrackList(self): return False

        @dbus.service.property(IFACE_ROOT, signature="s")
        def Identity(self): return "BOREALIS"

        @dbus.service.property(IFACE_ROOT, signature="as")
        def SupportedMimeTypes(self):
            return ["audio/mpeg","audio/ogg","audio/flac","audio/mp4"]

        @dbus.service.property(IFACE_ROOT, signature="as")
        def SupportedUriSchemes(self):
            return ["http","https","file"]

        # ── org.mpris.MediaPlayer2.Player ───────────────────────────────────
        @dbus.service.method(IFACE_PLAYER)
        def Play(self):
            if _paused: resume()

        @dbus.service.method(IFACE_PLAYER)
        def Pause(self):
            if is_playing and not _paused: pause()

        @dbus.service.method(IFACE_PLAYER)
        def PlayPause(self):
            if is_playing and not _paused: pause()
            elif _paused: resume()

        @dbus.service.method(IFACE_PLAYER)
        def Stop(self): stop()

        @dbus.service.method(IFACE_PLAYER)
        def Next(self):
            if queue: advance_queue()

        @dbus.service.method(IFACE_PLAYER)
        def Previous(self):
            if _last_url: _play(_last_url, src_title, src_type, src_duration)

        @dbus.service.method(IFACE_PLAYER, in_signature="x")
        def Seek(self, offset_us):
            pos, _ = get_position()
            try: player.set_time(max(0, pos * 1000 + offset_us // 1000))
            except Exception: pass

        @dbus.service.method(IFACE_PLAYER, in_signature="ox")
        def SetPosition(self, track_id, position_us):
            try: player.set_time(int(position_us // 1000))
            except Exception: pass

        @dbus.service.method(IFACE_PLAYER, in_signature="s")
        def OpenUri(self, uri): play_url_async(uri)

        @dbus.service.property(IFACE_PLAYER, signature="s")
        def PlaybackStatus(self):
            if is_playing and not _paused: return "Playing"
            if _paused: return "Paused"
            return "Stopped"

        @dbus.service.property(IFACE_PLAYER, signature="s")
        def LoopStatus(self):
            rm = cfg("repeat_mode") or "off"
            return {"off":"None","one":"Track","all":"Playlist"}.get(rm,"None")

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def Shuffle(self): return bool(shuffle)

        @dbus.service.property(IFACE_PLAYER, signature="d")
        def Volume(self): return volume / 100.0

        @dbus.service.property(IFACE_PLAYER, signature="x")
        def Position(self):
            pos, _ = get_position()
            return pos * 1_000_000

        @dbus.service.property(IFACE_PLAYER, signature="d")
        def Rate(self): return 1.0

        @dbus.service.property(IFACE_PLAYER, signature="d")
        def MinimumRate(self): return 0.5

        @dbus.service.property(IFACE_PLAYER, signature="d")
        def MaximumRate(self): return 2.0

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def CanGoNext(self): return bool(queue)

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def CanGoPrevious(self): return bool(_last_url)

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def CanPlay(self): return True

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def CanPause(self): return is_playing

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def CanSeek(self): return _is_seekable()

        @dbus.service.property(IFACE_PLAYER, signature="b")
        def CanControl(self): return True

        @dbus.service.property(IFACE_PLAYER, signature="a{sv}")
        def Metadata(self):
            pos, dur = get_position()
            meta = {
                "mpris:trackid":   dbus.ObjectPath("/org/borealis/track/1"),
                "xesam:title":     dbus.String(src_title or ""),
                "mpris:length":    dbus.Int64(dur * 1_000_000),
            }
            if now_playing:
                meta["xesam:artist"] = dbus.Array([dbus.String(now_playing)], signature="s")
            if _thumb_url_cur:
                meta["mpris:artUrl"] = dbus.String(_thumb_url_cur)
            return dbus.Dictionary(meta, signature="sv")

        def emit_properties_changed(self):
            """Notify desktop that playback state changed."""
            try:
                changed = {
                    "PlaybackStatus": dbus.String(self.PlaybackStatus),
                    "Metadata":       self.Metadata,
                    "CanPause":       dbus.Boolean(self.CanPause),
                    "CanGoNext":      dbus.Boolean(self.CanGoNext),
                }
                self.PropertiesChanged(IFACE_PLAYER, changed, [])
            except Exception: pass

        @dbus.service.signal("org.freedesktop.DBus.Properties", signature="sa{sv}as")
        def PropertiesChanged(self, iface, changed, invalid): pass

    try:
        obj = BorealisMPRIS()
        _mpris_ok = True
        print("[mpris] MPRIS2 registered on session bus")
        # Run GLib main loop in background thread for D-Bus signal handling
        loop = GLib.MainLoop()
        t = threading.Thread(target=loop.run, daemon=True)
        t.start()
        # Poll playback state every 2s and emit PropertiesChanged
        def _poll_mpris():
            last = None
            while True:
                time.sleep(2)
                state = (is_playing, _paused, src_title, volume)
                if state != last:
                    try: obj.emit_properties_changed()
                    except Exception: pass
                    last = state
        threading.Thread(target=_poll_mpris, daemon=True).start()
    except Exception as e:
        print(f"[mpris] Could not register: {e}")




def main():
    init_db(); init_library_db()
    load_settings(); load_stations(); load_podcasts()
    load_favourites(); load_playlists(); load_bookmarks(); lib_scan()
    # Apply saved settings
    set_vol(cfg('volume'))
    if cfg('default_sink'): bt_set_sink(cfg('default_sink'))
    _ss = cfg('startup_station')
    if isinstance(_ss, int) and 0 <= _ss < len(stations):
        def _autoplay():
            import time as _t; _t.sleep(3)
            play_station(_ss)
        threading.Thread(target=_autoplay, daemon=True).start()
    _setup_gpio()

    _port = getattr(_args,"port",7777)
    threading.Thread(
        target=lambda: flask_app.run(host=getattr(_args,"host","0.0.0.0"),port=_port,debug=False,use_reloader=False),
        daemon=True).start()
    _start_mpris()
    
    screen       = "player"
    r_cursor=0;  r_scroll=0
    q_cursor=0;  m_cursor=0
    pod_cursor=0;ep_cursor=0; viewing_eps=False
    hist_cursor=0
    ice_cursor=0
    lib_cursor=0; lib_scroll=0
    _hist_enter_count=0; _hist_enter_t=0.0

    while True:
        _poll()   # update button state machine first
        check_sleep(); check_usb(); check_ab_loop(); poll_meta(); tick_viz(); check_reconnect(); check_track_end()
        check_saver()

        if _saver_active:
            for p in _BTNS:
                if _active(p): poke(); break
            if _saver_active: draw_saver(); time.sleep(0.5); continue

        if screen=="player":
            screen_player()
            result=handle_player_btns()
            if result: screen=result

        elif screen=="radio":
            r_scroll=screen_radio(r_cursor,r_scroll)
            if stations:
                if btn(BTN_UP):    poke(); r_cursor=(r_cursor-1)%len(stations)
                if btn(BTN_DOWN):  poke(); r_cursor=(r_cursor+1)%len(stations)
                if btn(BTN_ENTER): poke(); play_station(r_cursor); screen="player"; _title_scroll_pos=0; _menu_cursor=0; _expanded=None
            if btn(BTN_BACK):  poke(); screen="menu"; m_cursor=0

        elif screen=="queue":
            screen_queue(q_cursor)
            if btn(BTN_UP):    poke(); q_cursor=max(0,q_cursor-1)
            if btn(BTN_DOWN):  poke(); q_cursor=min(max(0,len(queue)-1),q_cursor+1)
            if btn(BTN_ENTER) and queue: poke(); q_next(); screen="player"; _title_scroll_pos=0; _menu_cursor=0; _expanded=None
            if btn(BTN_BACK):  poke(); screen="menu"

        elif screen=="podcasts":
            screen_podcasts(pod_cursor,ep_cursor,viewing_eps)
            if not viewing_eps:
                if btn(BTN_UP):    poke(); pod_cursor=max(0,pod_cursor-1)
                if btn(BTN_DOWN):  poke(); pod_cursor=min(max(0,len(podcasts)-1),pod_cursor+1)
                if btn(BTN_ENTER) and podcasts: poke(); viewing_eps=True; ep_cursor=0
                if btn(BTN_BACK):  poke(); screen="menu"
            else:
                eps=podcasts[pod_cursor].get("episodes",[]) if podcasts else []
                if btn(BTN_UP):    poke(); ep_cursor=max(0,ep_cursor-1)
                if btn(BTN_DOWN):  poke(); ep_cursor=min(max(0,len(eps)-1),ep_cursor+1)
                if btn(BTN_ENTER) and eps:
                    poke(); ep=eps[ep_cursor]
                    _play(ep["url"],ep["title"],"podcast",resume=True); screen="player"; _title_scroll_pos=0; _menu_cursor=0; _expanded=None
                # Long press ENTER adds to queue (btn_long OK here as we're in a list, not player)
                if btn(BTN_BACK):  poke(); viewing_eps=False

        elif screen=="history":
            screen_history(hist_cursor)
            if btn(BTN_UP):    poke(); hist_cursor=max(0,hist_cursor-1)
            if btn(BTN_DOWN):  poke(); hist_cursor=min(29,hist_cursor+1)
            if btn(BTN_ENTER):
                poke()
                now=time.time()
                if now-_hist_enter_t<0.5: _hist_enter_count+=1
                else: _hist_enter_count=1
                _hist_enter_t=now
                if _hist_enter_count>=2:
                    global _hist_tab
                    _hist_tab=(_hist_tab+1)%3; _hist_enter_count=0; hist_cursor=0
                else:
                    items=(db_recent(20) if _hist_tab==0 else
                           db_most_played(20) if _hist_tab==1 else
                           db_smart_suggestions(10))
                    if items and hist_cursor<len(items):
                        item=items[hist_cursor]
                        _play(item["url"],item["title"],item.get("type","url"),resume=True); screen="player"; _title_scroll_pos=0; _menu_cursor=0; _expanded=None
            if btn(BTN_BACK):  poke(); screen="menu"

        elif screen=="bt":
            screen_bt()
            if btn(BTN_ENTER): poke(); bt_scan()
            if btn(BTN_BACK):  poke(); screen="menu"

        elif screen=="library":
            lib_scroll = screen_library(lib_cursor, lib_scroll)
            if not _lib_items:
                # No items — A triggers scan
                if btn(BTN_ENTER): poke(); lib_scan(); _lib_load_artists()
                if btn(BTN_BACK):  poke(); screen="menu"
            else:
                if btn(BTN_UP):   poke(); lib_cursor=max(0,lib_cursor-1)
                if btn(BTN_DOWN): poke(); lib_cursor=min(max(0,len(_lib_items)-1),lib_cursor+1)
                if btn(BTN_BACK):
                    poke()
                    if _lib_view=="tracks":  _lib_load_albums(_lib_artist)
                    elif _lib_view=="albums":_lib_load_artists()
                    else:                     screen="menu"
                if btn(BTN_ENTER):
                    poke()
                    item=_lib_items[lib_cursor]
                    if _lib_view=="artists":
                        _lib_load_albums(item["artist"]); lib_cursor=0
                    elif _lib_view=="albums":
                        _lib_load_tracks(item["album"],item["artist"]); lib_cursor=0
                    else:
                        lib_play_track(item); screen="player"
                        _title_scroll_pos=0; _menu_cursor=0; _expanded=None
                # A in track view = add to queue
                # (we only have 4 buttons; A=ENTER here does play,
                #  so queue-add comes from web UI or from the player menu)

        elif screen=="system":
            screen_system()
            if btn(BTN_BACK): poke(); screen="menu"

        elif screen=="menu":
            screen_menu(m_cursor)
            if btn(BTN_UP):    poke(); m_cursor=(m_cursor-1)%len(MENU_ITEMS)
            if btn(BTN_DOWN):  poke(); m_cursor=(m_cursor+1)%len(MENU_ITEMS)
            if btn(BTN_ENTER): poke(); screen=MENU_ITEMS[m_cursor][2]
            if btn(BTN_BACK):  poke(); screen="radio"

        drefresh()
        time.sleep(0.04)

def _shutdown(signum=None, frame=None):
    print("[BOREALIS] Shutting down...")
    try:
        if _last_url and _play_start:
            pos,_ = get_position(); db_save_resume(_last_url, pos)
    except: pass
    try: stop()
    except: pass
    try: dc(); drefresh()
    except: pass
    try:
        if _lines: _lines.release()
        if _chip:  _chip.close()
    except: pass
    sys.exit(0)

signal.signal(signal.SIGTERM, _shutdown)

if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: pass
    finally: _shutdown()