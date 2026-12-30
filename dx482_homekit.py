#!/usr/bin/env python3
"""Γέφυρα HomeKit για το θυροτηλέφωνο DX471S: κλειδαριά "Door" στο Σπίτι της Apple."""
import argparse
import array
import asyncio
import hashlib
import logging
import logging.handlers
import os
import signal
import socket
import subprocess
import sys
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from dx482 import vdp  # noqa: E402
from dx482.session import DX482Session  # noqa: E402
from dx482_webapi import WebAPI  # noqa: E402

def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

CALL_DEADLINE = 25   # μετά από τόσα δευτερόλεπτα δεν ανοίγουμε πια: το πάτημα θεωρείται παλιό
MAX_CALLS = 3        # όχι περισσότερες κλήσεις ανά πάτημα, για να μη ζορίζεται το θυροτηλέφωνο
SETTLE = 5           # η κλήση μένει ανοιχτή τόσο μετά την εικόνα: το απότομο κλείσιμο κολλάει το θυροτηλέφωνο
KEEP_WARM = 20       # μετά από ξεκλείδωμα κρατάμε την κλήση ζεστή τόσο, ώστε το αμέσως επόμενο (άλλη πόρτα) να είναι ομαλή εναλλαγή αντί για κρύα κλήση (που τρώει 603 cooldown)
BOTH_GAP = 4.0       # κλειδαριά «Και τα δύο»: κενό ανάμεσα σε Δρόμο (DS1) και Είσοδο (DS2)
REDIAL_PAUSE = 1.0   # παύση ανάμεσα σε κλείσιμο και ξανακάλεσμα· πιο κάτω ρισκάρει 603 στο ξανακάλεσμα
REFUSED_PAUSE = 20  # μετά από απόρριψη (603) δεν το βομβαρδίζουμε με κλήσεις
RETRY_PAUSE = 4      # αναμονή πριν από νέα κλήση όταν το θυροτηλέφωνο είναι απασχολημένο

class Station:
    """Μία είσοδος του θυροτηλεφώνου."""
    def __init__(self, name, code, lock_name, lock_file, bell_name, bell_file, port, relay=1):
        self.name, self.code, self.port, self.relay = name, code, port, relay
        self.lock_name, self.lock_file, self.bell_name, self.bell_file = lock_name, lock_file, bell_name, bell_file

STATIONS = [
    Station("DS2 είσοδος", "0x35", "Door", "dx482_homekit", "Doorbell", "dx482_doorbell", 0, relay=1),
    Station("DS1 δρόμος", "0x34", "Street Door", "dx482_street_door", "Street Doorbell", "dx482_street_doorbell", 2, relay=1),
]

ANSWER_FLAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "answer_next_ring")
ANSWER_SECONDS = 45

class Opener:
    def __init__(self, args):
        self.args = args
        self.busy = asyncio.Lock()
        self.session = None
        self.cancel_test = False
        self.users = 0
        self._warm_until = 0.0   # ως πότε κρατάμε τη γραμμή ζεστή μετά από ξεκλείδωμα
        self.talk_call = None
        self.line_lock = asyncio.Lock()
        self.on_ring = None
        self.refused_at = self.called_at = float("-inf")
        self.on_session = None
        self.on_switch = None
        self.on_switched = None

    async def start(self):
        a = self.args

        def on_event(event, data):
            say(f"   [συμβάν] {event}: {data}")
            if event == "ring" and self.on_ring:
                self.on_ring()
            if event == "ring" and self._answer_armed():
                self._answer_task = asyncio.ensure_future(self._answer_once())

        self.session = DX482Session(
            local_ip=a.local_ip,
            device_ip=a.device_ip,
            device_user=a.device_account,
            phone_user=a.phone_account,
            mon_code=STATIONS[0].code,
            sip_port=a.sip_port,
            device_sip_port=int(a.ports.split(",")[0]),
            on_event=on_event,
        )
        if self.on_session:
            self.on_session(self.session)
        await self.session.start()
        say(f"Ακούω στο {a.local_ip} (UDP {a.sip_port}, TCP 8850) και περιμένω το θυροτηλέφωνο να εγγραφεί...")
        asyncio.ensure_future(self._announce_registration())
        asyncio.ensure_future(self._keep_line())

    def _answer_armed(self):
        """Δοκιμή ήχου: ισχύει για ένα χτύπημα και μόνο αν ζητήθηκε την τελευταία μισή ώρα."""
        try:
            age = time.time() - os.path.getmtime(ANSWER_FLAG)
            os.remove(ANSWER_FLAG)
        except OSError:
            return False
        return age < 1800

    async def _answer_once(self):
        """Απαντά στο χτύπημα για λίγο και μετρά αν έρχεται ήχος. Δεν ανοίγει πόρτα, δεν αποθηκεύει ήχο."""
        s = self.session
        if self.line_lock.locked():
            say("ΔΟΚΙΜΗ ΗΧΟΥ: η γραμμή είναι σε χρήση, δεν απαντώ.")
            return
        self.users += 1
        original = s._on_rtp
        try:
            async with self.line_lock:
                v, heard = s.rtp_video_packets, []

                def count(kind, data, addr):
                    if kind == "audio":
                        heard.append(addr[1])
                    original(kind, data, addr)

                s._on_rtp = count
                say("ΔΟΚΙΜΗ ΗΧΟΥ: απαντώ στο κουδούνι.")
                s.answer_ring()
                until = time.monotonic() + ANSWER_SECONDS
                while time.monotonic() < until and s._incoming is not None and not self.door_audio.live:
                    await asyncio.sleep(0.2)
                await asyncio.sleep(1.5)
                for word, style in (("ena", "rtp49"), ("dyo", "rtp0"), ("tria", "door")) * 2:
                    if s._incoming is None:
                        break
                    pcm = array.array("h")
                    with wave.open(os.path.join(HERE, "test_" + word + ".wav")) as w:
                        pcm.frombytes(w.readframes(w.getnframes()))
                    say(f"   λέω «{word}» με μορφή {style} ({await self.door_audio.play(pcm, style)} πακέτα)")
                    await asyncio.sleep(1)
                say(f"ΔΟΚΙΜΗ ΗΧΟΥ ΤΕΛΟΣ: ήχος {len(heard)} πακέτα (θύρες {sorted(set(heard))}), εικόνα {s.rtp_video_packets - v} πακέτα.")
                await s.hangup()
        finally:
            s.__dict__["_on_rtp"] = original
            self.users -= 1

    async def _keep_line(self):
        """Όσο κάποιος βλέπει, η κλήση δεν θεωρείται αδρανής."""
        while True:
            await asyncio.sleep(5)
            if self.users > 0:
                self.session._touch()

    async def _announce_registration(self):
        while self.session.registered_at is None:
            await asyncio.sleep(1)
        say("ΕΠΙΤΥΧΙΑ: το θυροτηλέφωνο είναι εγγεγραμμένο στο MacBook.")

    async def acquire(self, station, action=None, wanted=None, fast=False):
        """Ζητά γραμμή με εικόνα από συγκεκριμένη είσοδο. Κάθε επιτυχία κλείνει με release().

        Η action τρέχει πριν μπορέσει κάποιος άλλος να γυρίσει τη γραμμή σε άλλη είσοδο.
        Με fast=True δεν περιμένει να έρθει εικόνα: μόλις επιβεβαιωθεί η γραμμή στη σωστή
        είσοδο τρέχει την action (για γρήγορο/αξιόπιστο ξεκλείδωμα, χωρίς αναμονή καρέ).
        """
        self.users += 1
        ok = False
        try:
            async with self.line_lock:
                # wanted: όποιος περίμενε στην ουρά μπορεί στο μεταξύ να μη θέλει πια εικόνα
                if wanted is None or wanted():
                    ok = await self._get_picture(station, time.monotonic() + CALL_DEADLINE, bool(action), fast)
                if ok and action:
                    await action()
        except BaseException:
            ok = False
            raise
        finally:
            if not ok:
                self._leave()
        return ok

    def release(self):
        self._leave()

    def _leave(self):
        self.users -= 1
        if self.users == 0:
            asyncio.ensure_future(self._hangup_later())

    async def _hangup_later(self):
        """Η κλήση κλείνει ομαλά, και μόνο αν δεν τη χρειάζεται πια κανείς.

        Μετά από ξεκλείδωμα την κρατάμε ζεστή μέχρι _warm_until, ώστε το αμέσως
        επόμενο ξεκλείδωμα άλλης πόρτας να είναι ομαλή εναλλαγή (χωρίς 603 cooldown).
        """
        await asyncio.sleep(SETTLE)
        while self.users == 0 and time.monotonic() < self._warm_until:
            await asyncio.sleep(0.5)
        if self.users == 0:
            async with self.line_lock:
                if self.users == 0:
                    await self.session.hangup()

    def is_exact(self, station):
        """Η γραμμή δείχνει σίγουρα αυτή την είσοδο."""
        return self.session is not None and self.session.live_code == station.code

    def is_live(self, station):
        """Για προβολή: όσο μιλάμε με όποιον χτύπησε, μένουμε σε αυτή την κλήση."""
        return self.is_exact(station) or (self.session is not None and self.session._incoming is not None)

    async def talk(self, station):
        """Ανοίγει την ομιλία όσο βλέπουμε κάμερα χωρίς χτύπημα. Μία προσπάθεια σε κάθε κλήση."""
        s = self.session
        dlg = s._dialog
        if dlg is None or s._incoming is not None or not self.is_exact(station) or self.talk_call == dlg.call_id:
            return
        self.talk_call = dlg.call_id
        say(f"   ζητάω ομιλία από το θυροτηλέφωνο [{station.name}]...")
        try:
            await s._send_ctrl(vdp.ctrl_app_talk())
            say("   το αίτημα ομιλίας έγινε δεκτό.")
        except Exception as e:  # noqa: BLE001
            say(f"   το αίτημα ομιλίας δεν απαντήθηκε: {type(e).__name__}: {e}")

    async def _join_ring(self, station, urgent):
        """Σηκώνει το χτύπημα χωρίς να ζητήσει κάμερα: η εικόνα έρχεται μόνη της."""
        s = self.session
        if s.ringing:
            say("   απαντώ στο κουδούνι.")
            s.answer_ring()
        until = time.monotonic() + 6
        while s._incoming is not None and time.monotonic() < until:
            if urgent:
                # Για άνοιγμα πόρτας πρέπει να ξέρουμε σίγουρα ποια πόρτα είναι.
                if s.live_code is not None:
                    return s.live_code == station.code and s.ring_picture()
                # Άγνωστη πόρτα: κλείνουμε για να καλέσουμε τη σωστή, όχι όμως αμέσως μόλις σηκώσαμε.
                if time.monotonic() > max(until - 5, s._incoming["at"] + 4):
                    return False
            elif s.ring_picture():
                return True
            await asyncio.sleep(0.1)
        return False

    async def _get_picture(self, station, deadline, urgent=False, fast=False):
        """Καλεί μέχρι να έρθει εικόνα από τη σωστή είσοδο. Δεν χρειάζεται να έχει προηγηθεί εγγραφή."""
        s = self.session
        s.mon_code = station.code
        s.device_sip_port = int(self.args.ports.split(",")[0])
        if not urgent and time.monotonic() - self.refused_at < REFUSED_PAUSE:
            say("   το θυροτηλέφωνο μόλις απέρριψε κλήση, δεν το ξανακαλώ αμέσως")
            return False
        if s.ringing or s._incoming is not None:
            if await self._join_ring(station, urgent):
                return True
            if s._incoming is not None:
                say(f"   κλείνω το χτύπημα και καλώ κατευθείαν: {station.name}")
                await s.hangup()
                await asyncio.sleep(REDIAL_PAUSE)
        attempt = 0
        while attempt < MAX_CALLS and time.monotonic() < deadline and not self.cancel_test:
            attempt += 1
            before = s.rtp_video_packets
            try:
                if s.live_code not in (None, station.code):
                    # Ποτέ αλλαγή κάμερας μέσα στην ίδια κλήση: μετά από αυτήν το θυροτηλέφωνο κολλούσε.
                    say(f"   κλείνω και ξανακαλώ για την άλλη κάμερα: {station.name}")
                    if self.on_switch:
                        self.on_switch(station)
                    await s.hangup()
                    await asyncio.sleep(REDIAL_PAUSE)
                    before = s.rtp_video_packets
                if s.live_code is None:
                    self.called_at = time.monotonic()
                    if self.on_switch:
                        self.on_switch(station)   # νέα κλήση: καμία παλιά εικόνα, καμία άλλη είσοδος ανοιχτή
                await asyncio.wait_for(s.start_video(), max(1, deadline - time.monotonic()))
                if s.live_code != station.code:
                    raise ConnectionError("το θυροτηλέφωνο έδωσε άλλη κάμερα")
                if fast:
                    # Γρήγορο ξεκλείδωμα: η γραμμή επιβεβαιώθηκε στη σωστή μπουτονιέρα — στέλνουμε
                    # αμέσως την εντολή, χωρίς να περιμένουμε καρέ εικόνας. (Το περιστασιακό
                    # κόλλημα είναι το 603 cooldown του θυροτηλεφώνου, άσχετο με τον χρόνο αυτό.)
                    return True
                until = min(deadline, time.monotonic() + 6)
                while time.monotonic() < until:
                    if s.rtp_video_packets > before and s.live_code == station.code:
                        return True
                    await asyncio.sleep(0.1)
                say(f"   προσπάθεια {attempt}: δεν ήρθε εικόνα")
            except Exception as e:  # noqa: BLE001
                say(f"   προσπάθεια {attempt}: {type(e).__name__}: {e}")
                if "603" in str(e):
                    self.refused_at = time.monotonic()
                    if not urgent or attempt >= 2:
                        say("   ΑΠΟΡΡΙΨΗ: το πάνελ είναι σε χρήση ή κόλλησε (αν έχει κόκκινο λαμπάκι, θέλει βγάλσιμο από το ρεύμα).")
                        return False
            await s.hangup()
            await asyncio.sleep(RETRY_PAUSE)
        return False

    async def open_door(self, station, unlock=True, on_open=None):
        """Με unlock=False κάνει μόνο έλεγχο κάμερας, χωρίς εντολή ανοίγματος."""
        s = self.session
        relay = station.relay   # κάθε πόρτα το δικό της: Δρόμος(DS1)=1, Είσοδος(DS2)=2
        if self.busy.locked():
            if not unlock:
                say("Υπάρχει ήδη κλήση σε εξέλιξη, ο έλεγχος παραλείπεται.")
                return False
            self.cancel_test = True   # το πραγματικό άνοιγμα προηγείται του ελέγχου
        async with self.busy:
            self.cancel_test = False
            say(f"{'Άνοιγμα πόρτας' if unlock else 'Έλεγχος χωρίς άνοιγμα'} [{station.name}]: καλώ το θυροτηλέφωνο...")
            state = {"sent": False}

            async def send_unlock():
                if s.live_code != station.code:
                    raise ConnectionError("η γραμμή δεν είναι στη σωστή είσοδο, δεν ανοίγω")
                say(f"Στέλνω εντολή ανοίγματος [{station.name}] (relay {relay})...")
                # Όχι s.unlock(): αυτό θα μπορούσε να ανοίξει νέα κλήση σε άλλη είσοδο.
                await s._send_ctrl(vdp.ctrl_unlock(relay))
                state["sent"] = True
                say("   η εντολή ανοίγματος έγινε δεκτή από το θυροτηλέφωνο.")
                if on_open:
                    on_open()

            try:
                if not await self.acquire(station, send_unlock if unlock else None, fast=unlock):
                    say("ΑΠΟΤΥΧΙΑ: δεν ήρθε εικόνα από το θυροτηλέφωνο, δεν στέλνω εντολή ανοίγματος.")
                    return False
                if unlock:
                    # Κράτα τη γραμμή ζεστή: το επόμενο ξεκλείδωμα άλλης πόρτας θα είναι εναλλαγή.
                    self._warm_until = time.monotonic() + KEEP_WARM
                self.release()
                if not unlock:
                    say(f"ΕΛΕΓΧΟΣ ΟΚ [{station.name}]: το θυροτηλέφωνο απαντά και στέλνει εικόνα. Δεν στάλθηκε εντολή ανοίγματος.")
                return True
            except Exception as e:  # noqa: BLE001
                say(f"ΑΠΟΤΥΧΙΑ ανοίγματος: {type(e).__name__}: {e}")
                return state["sent"]

    async def test_all(self):
        for st in STATIONS:
            await self.open_door(st, unlock=False)

def build_accessory(driver, opener, loop, hold, station):
    from pyhap.accessory import Accessory
    from pyhap.const import CATEGORY_DOOR_LOCK

    class Door(Accessory):
        category = CATEGORY_DOOR_LOCK

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.active = False
            serv = self.add_preload_service("LockMechanism")
            self.cur = serv.configure_char("LockCurrentState", value=1)
            self.tgt = serv.configure_char("LockTargetState", value=1, setter_callback=self.on_target)

        def on_target(self, value):
            if value == 0 and self.active:
                say("Το άνοιγμα είναι ήδη σε εξέλιξη, δεν χρειάζεται δεύτερο πάτημα.")
            elif value == 0:
                self.active = True
                say(f"Το Σπίτι ζήτησε ξεκλείδωμα [{station.name}].")
                asyncio.run_coroutine_threadsafe(self.do_open(), loop)

        async def do_open(self):
            try:
                if await opener.open_door(station, on_open=lambda: self.cur.set_value(0)):
                    await asyncio.sleep(hold)
            finally:
                self.cur.set_value(1)
                self.tgt.set_value(1)
                self.active = False

    return Door(driver, station.lock_name)

def build_both_accessory(driver, opener, loop, hold, first, second, gap):
    """Κλειδαριά HomeKit «Και τα δύο»: ανοίγει πρώτα first (Δρόμος), μετά gap δευτ το second
    (Είσοδος). Εγγυημένη σειρά — το δεύτερο δεν ξεκινά αν δεν τελειώσει το πρώτο."""
    from pyhap.accessory import Accessory
    from pyhap.const import CATEGORY_DOOR_LOCK

    class BothDoors(Accessory):
        category = CATEGORY_DOOR_LOCK

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.active = False
            serv = self.add_preload_service("LockMechanism")
            self.cur = serv.configure_char("LockCurrentState", value=1)
            self.tgt = serv.configure_char("LockTargetState", value=1, setter_callback=self.on_target)

        def on_target(self, value):
            if value == 0 and self.active:
                say("Το άνοιγμα και των δύο είναι ήδη σε εξέλιξη.")
            elif value == 0:
                self.active = True
                say(f"Το Σπίτι ζήτησε άνοιγμα ΚΑΙ ΤΩΝ ΔΥΟ [{first.name} → {second.name}].")
                asyncio.run_coroutine_threadsafe(self.do_open(), loop)

        async def do_open(self):
            try:
                self.cur.set_value(0)
                await opener.open_door(first, unlock=True)
                await asyncio.sleep(gap)
                await opener.open_door(second, unlock=True)
                await asyncio.sleep(hold)
            finally:
                self.cur.set_value(1)
                self.tgt.set_value(1)
                self.active = False

    return BothDoors(driver, "Both Doors")

ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# Το QR φτιάχνεται με το CoreImage του macOS, χωρίς επιπλέον βιβλιοθήκες.
QR_JXA = """
ObjC.import('AppKit'); ObjC.import('CoreImage');
function run(argv) {
  const f = $.CIFilter.filterWithName('CIQRCodeGenerator');
  f.setValueForKey($(argv[0]).dataUsingEncoding($.NSUTF8StringEncoding), 'inputMessage');
  f.setValueForKey($('Q'), 'inputCorrectionLevel');
  const qr = f.outputImage.imageByApplyingTransform($.CGAffineTransformMakeScale(16, 16));
  const white = $.CIImage.imageWithColor($.CIColor.colorWithRedGreenBlue(1, 1, 1));
  const img = qr.imageByCompositingOverImage(white.imageByCroppingToRect($.CGRectInset(qr.extent, -64, -64)));
  const rep = $.NSBitmapImageRep.alloc.initWithCIImage(img);
  const png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
  if (!png.writeToFileAtomically($(argv[1]), true)) throw new Error('write failed');
}
"""

def stable_setup_id(mac):
    """Ίδιο αναγνωριστικό σε κάθε εκκίνηση, ώστε να μην αλλάζει το QR."""
    digest = hashlib.sha256(mac.encode()).digest()
    return "".join(ALNUM[b % 36] for b in digest[:4])

def setup_uri(category, pin, setup_id):
    n = (category << 31) | (2 << 27) | int(pin.replace("-", ""))
    out = ""
    while n:
        n, d = divmod(n, 36)
        out = ALNUM[d] + out
    return "X-HM://" + out.rjust(9, "0") + setup_id

def make_qr(uri, path):
    try:
        subprocess.run(["osascript", "-l", "JavaScript", "-e", QR_JXA, uri, path],
                       check=True, capture_output=True, text=True, timeout=30)
        os.chmod(path, 0o600)
        return True
    except Exception as e:  # noqa: BLE001
        say(f"Δεν βγήκε QR code: {type(e).__name__}: {e}")
        return False

def port_in_use(ip, port):
    with socket.socket() as c:
        c.settimeout(2)
        return c.connect_ex((ip, port)) == 0

def has_ip(ip):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as c:
        try:
            c.bind((ip, 0))
            return True
        except OSError:
            return False

async def watchdog(ip, quit_with):
    """Μετά από ύπνο ή αλλαγή δικτύου τερματίζει, ώστε το launchd να ξεκινήσει καθαρή σύνδεση."""
    misses = 0
    while True:
        t = time.time()
        await asyncio.sleep(10)
        if time.time() - t > 60:
            say("Το Mac ξύπνησε από ύπνο, επανεκκινώ τη γέφυρα.")
            return quit_with(1)
        misses = 0 if has_ip(ip) else misses + 1
        if misses >= 2:
            say("Χάθηκε το Wi-Fi ή άλλαξε η IP, επανεκκινώ τη γέφυρα.")
            return quit_with(1)

def run(drivers, opener, loop, args):
    code = {"rc": 0}
    done = asyncio.Event()

    def quit_with(rc):
        code["rc"] = rc
        done.set()

    async def body():
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, quit_with, 0)
        # Έλεγχος κάμερας χωρίς άνοιγμα: kill -USR1 <pid>
        loop.add_signal_handler(signal.SIGUSR1, lambda: loop.create_task(opener.test_all()))
        # Δοκιμαστική ειδοποίηση κουδουνιού: kill -USR2 <pid>
        loop.add_signal_handler(signal.SIGUSR2, lambda: opener.on_ring and opener.on_ring())
        try:
            await opener.start()
            for d in drivers:
                await d.async_start()
            if getattr(opener, "webapi", None):
                await opener.webapi.start()
                say(f"HTTP API (ζωντανή εικόνα + άνοιγμα) στο http://{args.local_ip}:8870")
        except Exception as e:  # noqa: BLE001
            logging.exception("startup failed")
            say(f"ΑΠΟΤΥΧΙΑ εκκίνησης: {type(e).__name__}: {e}")
            return 1
        dog = loop.create_task(watchdog(args.local_ip, quit_with)) if args.service else None
        await done.wait()
        if dog:
            dog.cancel()
        say("Κλείνω τη γέφυρα...")
        stops = [d.async_stop for d in drivers]
        if getattr(opener, "webapi", None):
            stops.append(opener.webapi.stop)
        stops.append(opener.session.stop)
        for stop in stops:
            try:
                await asyncio.wait_for(stop(), 13 if stop == opener.session.stop else 2)
            except Exception:  # noqa: BLE001
                logging.exception("shutdown")
        return code["rc"]

    return loop.run_until_complete(body())

def make_driver(args, loop, name, port):
    from pyhap.accessory_driver import AccessoryDriver
    driver = AccessoryDriver(
        port=port,
        persist_file=os.path.join(HERE, name + ".state"),
        address=args.local_ip,
        pincode=args.pin.encode(),
        loop=loop,
    )
    driver.state.setup_id = stable_setup_id(driver.state.mac)
    return driver

def build_all(args, loop, opener):
    """Για κάθε είσοδο: μία κλειδαριά και ένα βιντεο-κουδούνι."""
    from dx482_doorbell import VideoTap, build_doorbell
    tap = VideoTap()
    drivers, bells = [], []
    for st in STATIONS:
        d = make_driver(args, loop, st.lock_file, args.hap_port + st.port)
        d.add_accessory(accessory=build_accessory(d, opener, loop, args.hold, st))
        drivers.append((d, st.lock_name, st.lock_file))
        if args.no_doorbell:
            continue
        d = make_driver(args, loop, st.bell_file, args.hap_port + st.port + 1)
        bell = build_doorbell(d, opener, tap, args.local_ip, say, st)
        d.add_accessory(accessory=bell)
        bells.append(bell)
        drivers.append((d, st.bell_name, st.bell_file))

    # Κλειδαριά «Και τα δύο» (HomeKit): εγγυημένη σειρά Δρόμος(DS1) -> Είσοδος(DS2) με κενό.
    if not args.no_both:
        street = next((s for s in STATIONS if s.name.split()[0].upper() == "DS1"), None)
        entrance = next((s for s in STATIONS if s.name.split()[0].upper() == "DS2"), None)
        if street and entrance:
            d = make_driver(args, loop, "dx482_both", args.hap_port + 4)
            d.add_accessory(accessory=build_both_accessory(
                d, opener, loop, args.hold, street, entrance, BOTH_GAP))
            drivers.append((d, "Both Doors", "dx482_both"))

    def on_switch(station):
        for b in bells:
            if b.station is not station:
                b.kick()
        tap.reset()
    opener.on_session = tap.attach
    opener.door_audio = tap.door
    opener.on_switch, opener.on_switched = on_switch, tap.reset
    # Μέχρι να μάθουμε πώς ξεχωρίζει το θυροτηλέφωνο ποιο κουδούνι πατήθηκε, ειδοποιούν και τα δύο.
    opener.on_ring = lambda: [b.ring() for b in bells]
    opener.webapi = WebAPI(opener, tap, STATIONS, args.local_ip, say=say)
    for d, name, file in drivers:
        if d.state.paired:
            say(f"{name}: συνδεδεμένο με το Σπίτι.")
        else:
            qr = os.path.join(HERE, file + "_qr.png")
            make_qr(setup_uri(d.accessory.category, args.pin, d.state.setup_id), qr)
            say(f"{name}: περιμένει σύνδεση, QR στο {os.path.basename(qr)}")
    return [d for d, _, _ in drivers]

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--local-ip", required=True)
    p.add_argument("--device-ip", required=True)
    p.add_argument("--device-account", required=True)
    p.add_argument("--phone-account", required=True)
    p.add_argument("--relay", type=int, default=1)
    p.add_argument("--sip-port", type=int, default=5068)
    p.add_argument("--ports", default="5069")
    p.add_argument("--hold", type=float, default=6)
    p.add_argument("--pin", default="031-45-154")
    p.add_argument("--hap-port", type=int, default=51826)
    p.add_argument("--no-doorbell", action="store_true", help="μόνο η κλειδαριά, χωρίς βιντεο-κουδούνι")
    p.add_argument("--no-both", action="store_true", help="χωρίς την κλειδαριά «Και τα δύο» στο HomeKit")
    p.add_argument("--service", action="store_true",
                   help="λειτουργία υπηρεσίας: χωρίς παράθυρο QR, το Mac μένει ξύπνιο όσο φορτίζει")
    args = p.parse_args()

    if not has_ip(args.local_ip):
        say(f"Το Mac δεν έχει τώρα την IP {args.local_ip} (Wi-Fi κλειστό ή άλλη IP).")
        return 1

    if port_in_use(args.local_ip, args.hap_port):
        say("Το πρόγραμμα τρέχει ήδη σε άλλο παράθυρο. Σταμάτησέ το εκεί με Ctrl-C και ξαναδοκίμασε.")
        return 1

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s",
                        handlers=[logging.handlers.RotatingFileHandler(
                            os.path.join(HERE, "homekit.log"), maxBytes=2_000_000, backupCount=2)])
    logging.getLogger("dx482").setLevel(logging.DEBUG)
    logging.getLogger("pyhap.accessory_driver").setLevel(logging.DEBUG)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    if args.service and sys.platform == "darwin":
        # -s: κρατά το Mac ξύπνιο μόνο όταν είναι στο ρεύμα (δεν ισχύει στο Raspberry Pi).
        subprocess.Popen(["caffeinate", "-s", "-w", str(os.getpid())])
    opener = Opener(args)
    drivers = build_all(args, loop, opener)
    say(f"Κωδικός σύζευξης: {args.pin}")
    rc = run(drivers, opener, loop, args)
    os._exit(rc)  # μη μείνουν νήματα της βιβλιοθήκης ανοιχτά

if __name__ == "__main__":
    sys.exit(main())
