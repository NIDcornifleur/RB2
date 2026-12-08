#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Pont JSON pour la caméra thermique Waveshare 80x62 (90°, puce MI48 + MI0801).
#
# Câblage RB2 (différent du câblage Waveshare par défaut) :
#   I2C  : bus i2c-1 (GPIO2/3), adresse 0x40, partagé avec le BNO055
#   SPI  : spidev0.1 (CE1 = GPIO7, broche 26), mode 0, 1 MHz
#   nRESET  : GPIO5 (broche 29)   - Waveshare utilise GPIO23, déjà pris
#   D_READY : GPIO6 (broche 31)   - Waveshare utilise GPIO24, déjà pris
#   (GPIO23/24 = bus i2c-gpio n° 3 des capteurs ToF)
#
# Mode de lecture : image unique sur demande (FRAME_MODE 0xB1 = 0x21 :
# GET_SINGLE_FRAME + NO_HEADER). La puce lève D_READY ~170 ms plus tard ;
# on lit alors 4960 mots de 16 bits big-endian en déci-kelvins.
# Une seule écriture I2C par image : on charge le moins possible le bus i2c-1,
# historiquement fragile avec le BNO055.
#
# Sortie : /tmp/rb2_thermal.json (écriture atomique), lue par esp32_panel.py
# (/thermal_json). L'image est quantifiée sur 8 bits entre tmin et tmax
# (base64, ~6,6 ko) pour rester légère sur le Wi-Fi.

import base64
import json
import os
import sys
import tempfile
import time

OUT_FILE = "/tmp/rb2_thermal.json"

I2C_BUS = 1
ADDR = 0x40
REG_FRAME_MODE = 0xB1
REG_STATUS = 0xB6
FRAME_MODE_IDLE = 0x20          # NO_HEADER, pas de capture
FRAME_MODE_SINGLE = 0x21        # NO_HEADER + GET_SINGLE_FRAME
STATUS_BOOTING = 0x20

SPI_BUS = 0
SPI_CS = 1
SPI_HZ = 1_000_000
SPI_CHUNK = 4000                # < bufsiz spidev (4096)

GPIO_RESET = 5
GPIO_DRDY = 6

WIDTH = 80
HEIGHT = 62
NPIX = WIDTH * HEIGHT
NBYTES = NPIX * 2

PERIOD_S = 0.5                  # 2 images/s publiées
DRDY_TIMEOUT_S = 0.5              # normal : ~0,17 s
DISCARD_AFTER_RESET = 1         # première image après reset parfois invalide
FLIP_V = True                   # orientation de montage sur RB2 : retournement haut/bas seul
FLIP_H = False                  # (rotation 180° = les deux : gauche/droite était alors inversé)
EMA_ALPHA = 0.5                 # lissage temporel léger (bruit brut ~1,5 °C)
T_MIN_OK = -40.0                # plage plausible du capteur (°C)
T_MAX_OK = 400.0
MAX_BAD_IN_A_ROW = 5            # au-delà : reset matériel

try:
    import lgpio
    import numpy as np
    import spidev
    from smbus2 import SMBus
except ImportError as e:
    print(f"ERREUR: module absent ({e}) - lgpio, numpy, spidev, smbus2 requis", flush=True)
    sys.exit(1)


def atomic_write_json(path, data):
    fd, tmp_path = tempfile.mkstemp(prefix=".rb2_thermal_", suffix=".json",
                                    dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except Exception:
            pass


def write_error(error_text):
    atomic_write_json(OUT_FILE, {
        "ok": False,
        "stamp": time.time(),
        "source": "mi48",
        "error": str(error_text),
    })


def open_rp1_gpiochip():
    # Pi 5 : le connecteur 40 broches est sur le contrôleur « pinctrl-rp1 »
    # (gpiochip4 sous Ubuntu 24.04, gpiochip0 sur les noyaux récents).
    for n in (4, 0, 1, 2, 3):
        try:
            h = lgpio.gpiochip_open(n)
        except Exception:
            continue
        try:
            if lgpio.gpio_get_chip_info(h)[3] == "pinctrl-rp1":
                return h
        except Exception:
            pass
        lgpio.gpiochip_close(h)
    raise RuntimeError("contrôleur GPIO pinctrl-rp1 introuvable")


class MI48:
    def __init__(self):
        self.bus = SMBus(I2C_BUS)
        self.h = open_rp1_gpiochip()
        lgpio.gpio_claim_input(self.h, GPIO_DRDY)
        lgpio.gpio_claim_output(self.h, GPIO_RESET, 1)
        self.spi = spidev.SpiDev()
        self.spi.open(SPI_BUS, SPI_CS)
        self.spi.mode = 0
        self.spi.max_speed_hz = SPI_HZ

    def close(self):
        for fn in (lambda: self.bus.write_byte_data(ADDR, REG_FRAME_MODE, FRAME_MODE_IDLE),
                   self.spi.close,
                   lambda: lgpio.gpiochip_close(self.h),
                   self.bus.close):
            try:
                fn()
            except Exception:
                pass

    def status(self):
        return self.bus.read_byte_data(ADDR, REG_STATUS)

    def hard_reset(self):
        lgpio.gpio_write(self.h, GPIO_RESET, 0)
        time.sleep(0.05)
        lgpio.gpio_write(self.h, GPIO_RESET, 1)
        t0 = time.time()
        while time.time() - t0 < 3.0:
            time.sleep(0.05)
            try:
                if not self.status() & STATUS_BOOTING:
                    break
            except OSError:
                pass        # I2C muet pendant le démarrage : normal
        else:
            raise RuntimeError("la caméra ne termine pas son démarrage après reset")
        self.bus.write_byte_data(ADDR, REG_FRAME_MODE, FRAME_MODE_IDLE)

    def _spi_read(self):
        buf = bytearray()
        while len(buf) < NBYTES:
            buf += bytes(self.spi.readbytes(min(SPI_CHUNK, NBYTES - len(buf))))
        return np.frombuffer(bytes(buf), dtype=">u2")

    def read_frame(self):
        """(image en °C HEIGHT x WIDTH, None) si valide, sinon (None, raison)."""
        # Une image restée en attente (lecture précédente interrompue) bloquerait
        # la suivante (STATUS 0x02 « lecture trop lente ») : on la vide d'abord.
        if lgpio.gpio_read(self.h, GPIO_DRDY):
            self._spi_read()
        self.bus.write_byte_data(ADDR, REG_FRAME_MODE, FRAME_MODE_SINGLE)
        t0 = time.time()
        while not lgpio.gpio_read(self.h, GPIO_DRDY):
            if time.time() - t0 > DRDY_TIMEOUT_S:
                return None, "D_READY n'arrive pas"
            time.sleep(0.005)
        w = self._spi_read()
        # Une coupure de la liaison SPI donne des mots à 0 (0 K) et la puce,
        # qui n'a pas vu toute la lecture, garde D_READY levé.
        zeros = np.flatnonzero(w == 0)
        if zeros.size:
            return None, (f"{zeros.size} pixels à zéro (mots {zeros[0]}-{zeros[-1]}), "
                          f"D_READY {lgpio.gpio_read(self.h, GPIO_DRDY)}")
        if lgpio.gpio_read(self.h, GPIO_DRDY):
            return None, "lecture incomplète (D_READY encore levé)"
        c = (w.astype(np.float32) / 10.0 - 273.15).reshape(HEIGHT, WIDTH)
        if not frame_is_valid(c):
            return None, f"valeurs hors plage ({c.min():.1f} à {c.max():.1f} °C)"
        if FLIP_V:
            c = c[::-1, :]
        if FLIP_H:
            c = c[:, ::-1]
        return np.ascontiguousarray(c), None


def frame_is_valid(c):
    return (c is not None and np.isfinite(c).all()
            and c.min() >= T_MIN_OK and c.max() <= T_MAX_OK)


def build_payload(c, raw_mean):
    tmin = float(c.min())
    tmax = float(c.max())
    span = max(tmax - tmin, 0.1)
    q = np.clip(np.rint((c - tmin) * (255.0 / span)), 0, 255).astype(np.uint8)
    iy, ix = np.unravel_index(int(np.argmax(c)), c.shape)
    cy, cx = HEIGHT // 2, WIDTH // 2
    return {
        "ok": True,
        "stamp": time.time(),
        "source": "mi48",
        "width": WIDTH,
        "height": HEIGHT,
        "tmin_c": round(tmin, 1),
        "tmax_c": round(tmax, 1),
        "tmean_c": round(float(raw_mean), 1),
        "tcentre_c": round(float(c[cy - 1:cy + 1, cx - 1:cx + 1].mean()), 1),
        "hot_x": int(ix),
        "hot_y": int(iy),
        "pixels_u8_b64": base64.b64encode(q.tobytes()).decode("ascii"),
    }


# Compteurs depuis le démarrage du service (diagnostic de la liaison SPI)
STATS = {"good_frames": 0, "bad_frames": 0, "resets": 0, "last_bad": None}


def run_once():
    cam = MI48()
    try:
        cam.hard_reset()
        STATS["resets"] += 1
        print(f"RB2 thermique active: i2c-{I2C_BUS} 0x{ADDR:02X}, spidev{SPI_BUS}.{SPI_CS} "
              f"{SPI_HZ // 1000} kHz, RESET GPIO{GPIO_RESET}, READY GPIO{GPIO_DRDY} -> {OUT_FILE}",
              flush=True)
        discard = DISCARD_AFTER_RESET
        bad = 0
        ema = None
        while True:
            t0 = time.time()
            c, reason = cam.read_frame()
            if c is None:
                bad += 1
                STATS["bad_frames"] += 1
                STATS["last_bad"] = time.strftime("%H:%M:%S") + " " + reason
                print(f"{time.strftime('%H:%M:%S')} RB2 thermique image rejetée: {reason}", flush=True)
                if reason.startswith("D_READY"):
                    # Après une coupure SPI (parasites des moteurs en roulant), la puce
                    # reste bloquée (STATUS 0x02) : un reset matériel (~0,2 s) la relance
                    # bien plus vite que d'attendre plusieurs délais D_READY.
                    cam.hard_reset()
                    STATS["resets"] += 1
                    discard = DISCARD_AFTER_RESET
                if bad >= MAX_BAD_IN_A_ROW:
                    try:
                        st = hex(cam.status())
                    except OSError as e:
                        st = f"I2C {e}"
                    raise RuntimeError(f"{bad} images invalides de suite (STATUS {st}), reset")
                continue
            bad = 0
            STATS["good_frames"] += 1
            if discard > 0:
                discard -= 1
                continue
            ema = c if ema is None else ema + EMA_ALPHA * (c - ema)
            payload = build_payload(ema, c.mean())
            payload.update(STATS)
            atomic_write_json(OUT_FILE, payload)
            time.sleep(max(0.0, PERIOD_S - (time.time() - t0)))
    finally:
        cam.close()


def main():
    while True:
        try:
            run_once()
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"RB2 thermique erreur: {e}", flush=True)
            try:
                write_error(e)
            except Exception:
                pass
            time.sleep(3.0)


if __name__ == "__main__":
    main()
