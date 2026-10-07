#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import math
import os
import tempfile
import time
import sys

OUT_FILE = "/tmp/rb2_imu.json"

BUS_NUM = 1
ADDR = 0x28

# BNO055 registers
REG_CHIP_ID = 0x00
REG_PAGE_ID = 0x07
REG_CALIB = 0x35
REG_SYS_STAT = 0x39
REG_SYS_ERR = 0x3A
REG_UNIT_SEL = 0x3B
REG_OPR_MODE = 0x3D
REG_PWR_MODE = 0x3E

REG_ACC_X = 0x08
REG_GYR_X = 0x14
REG_EULER_H = 0x1A
REG_EULER_R = 0x1C
REG_EULER_P = 0x1E

MODE_CONFIG = 0x00
MODE_ACCGYRO = 0x05   # accel + gyro bruts, sans fusion
MODE_IMUPLUS = 0x08   # gyro + accel, sans magnétomètre
MODE_NDOF = 0x0C      # gyro + accel + magnétomètre

# Pas de magnétomètre : les moteurs, BTS7960 et câbles de puissance le perturbent.
# Pas de fusion non plus : en IMUPLUS, la puce efface les rotations lentes
# (essai 2026-10-07 : 10° en 35 s -> cap +2° seulement ; même gyro.z est
# compensé). En ACCGYRO on intègre nous-mêmes le gyro brut (90° lents -> 92°),
# et roulis/tangage viennent de l'accéléromètre.
MODE_USED = MODE_ACCGYRO
MODE_NAME = "ACCGYRO"

LOOP_PERIOD_S = 0.02        # intégration du gyro à 50 Hz
WRITE_EVERY = 5             # fichier JSON à 10 Hz, comme avant
TILT_FILTER_TC_S = 0.3      # filtre passe-bas du roulis/tangage (accéléromètre)

# Recalage lent du biais gyro Z, seulement quand RB2 est immobile.
# Fenêtre de 2 s : on la juge immobile si le gyro (biais retiré) reste petit
# sur les 3 axes et si l'accéléromètre ne vibre pas (moteurs arrêtés).
REST_WINDOW_S = 2.0
REST_GYRO_MAX_DPS = 0.5     # chaque échantillon, 3 axes
REST_MEAN_Z_MAX_DPS = 0.1   # moyenne Z de la fenêtre
REST_ACC_STD_MAX = 0.08     # écart-type de |accel| en m/s²
REST_BIAS_GAIN = 0.02       # constante de temps ~100 s : une rotation lente
                            # vraie n'est presque pas absorbée

try:
    from smbus2 import SMBus
except ImportError:
    try:
        from smbus import SMBus
    except ImportError:
        print("ERREUR: module smbus/smbus2 absent", flush=True)
        sys.exit(1)


def atomic_write_json(path, data):
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(prefix=".rb2_imu_", suffix=".json", dir=directory)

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


def s16(lo, hi):
    v = lo | (hi << 8)
    if v & 0x8000:
        v -= 65536
    return v


def read_s16(bus, reg):
    d = bus.read_i2c_block_data(ADDR, reg, 2)
    return s16(d[0], d[1])


def read_vec3(bus, reg, scale):
    d = bus.read_i2c_block_data(ADDR, reg, 6)

    x = s16(d[0], d[1]) / scale
    y = s16(d[2], d[3]) / scale
    z = s16(d[4], d[5]) / scale

    return x, y, z


def write_byte(bus, reg, val, delay=0.03):
    bus.write_byte_data(ADDR, reg, val)
    time.sleep(delay)


def tilt_from_accel(ax, ay, az):
    """Roulis/tangage (degrés) dans la convention des angles d'Euler BNO055 d'avant."""
    roll = math.degrees(math.atan2(ax, math.sqrt(ay * ay + az * az)))
    pitch = math.degrees(math.atan2(ay, az))
    return roll, pitch


def norm_angle_180(deg):
    while deg > 180.0:
        deg -= 360.0
    while deg < -180.0:
        deg += 360.0
    return deg


def init_bno055(bus):
    time.sleep(0.7)

    chip = None
    for _ in range(10):
        try:
            chip = bus.read_byte_data(ADDR, REG_CHIP_ID)
            if chip == 0xA0:
                break
        except Exception:
            pass
        time.sleep(0.2)

    if chip != 0xA0:
        raise RuntimeError(f"BNO055 CHIP_ID inattendu: {chip!r}")

    write_byte(bus, REG_PAGE_ID, 0x00)
    write_byte(bus, REG_OPR_MODE, MODE_CONFIG, 0.08)
    write_byte(bus, REG_PWR_MODE, 0x00, 0.03)

    # Unités par défaut:
    # Euler en degrés, accel en m/s², gyro en degrés/s.
    write_byte(bus, REG_UNIT_SEL, 0x00, 0.03)

    write_byte(bus, REG_OPR_MODE, MODE_USED, 0.7)

    return chip


def auto_zero(bus, seconds=3.0):
    print("BNO055: zéro automatique roll/pitch + biais gyro, garder RB2 immobile et à plat...", flush=True)

    tilts = []
    gyro_z = []
    t_end = time.time() + seconds

    while time.time() < t_end:
        try:
            tilts.append(tilt_from_accel(*read_vec3(bus, REG_ACC_X, 100.0)))
            gyro_z.append(read_vec3(bus, REG_GYR_X, 16.0)[2])
        except Exception:
            pass
        time.sleep(LOOP_PERIOD_S)

    if len(tilts) < 20 or len(gyro_z) < 20:
        raise RuntimeError("pas assez d'échantillons pour zéro automatique")

    roll0 = sum(x[0] for x in tilts) / len(tilts)
    pitch0 = sum(x[1] for x in tilts) / len(tilts)
    bias_z = sum(gyro_z) / len(gyro_z)

    print(
        f"BNO055: zéro établi roll0={roll0:.2f} pitch0={pitch0:.2f} biais_z={bias_z:.4f}°/s",
        flush=True
    )

    return roll0, pitch0, bias_z


def write_error(error_text):
    data = {
        "ok": False,
        "stamp": time.time(),
        "source": "bno055",
        "address": "0x28",
        "mode": MODE_NAME,
        "error": str(error_text),
    }
    atomic_write_json(OUT_FILE, data)


def run_once():
    with SMBus(BUS_NUM) as bus:
        chip = init_bno055(bus)
        roll0, pitch0, bias_z = auto_zero(bus, seconds=3.0)

        print(f"RB2 IMU JSON BNO055 actif: 0x{ADDR:02X} {MODE_NAME} -> {OUT_FILE}", flush=True)

        # Cap intégré, relatif au démarrage du service (comme avant).
        # Signe : -gyro.z, pour que le cap augmente en tournant à droite
        # comme le cap Euler du BNO055.
        heading_raw = 0.0
        roll_f, pitch_f = roll0, pitch0
        t_prev = time.monotonic()
        n = 0
        win_t0 = t_prev
        win = []            # (gx, gy, gz, |accel|) de la fenêtre d'immobilité
        rest_ok = True
        bias_updates = 0

        while True:
            ax, ay, az = read_vec3(bus, REG_ACC_X, 100.0)   # m/s²
            gx, gy, gz = read_vec3(bus, REG_GYR_X, 16.0)    # degrés/s

            now = time.monotonic()
            dt = min(now - t_prev, 0.2)   # une lecture bloquée ne doit pas tout fausser
            t_prev = now

            heading_raw -= (gz - bias_z) * dt

            r, p = tilt_from_accel(ax, ay, az)
            k = dt / (TILT_FILTER_TC_S + dt)
            roll_f += k * (r - roll_f)
            pitch_f += k * (p - pitch_f)

            # Recalage du biais sur une fenêtre immobile.
            if (abs(gx) > REST_GYRO_MAX_DPS or abs(gy) > REST_GYRO_MAX_DPS
                    or abs(gz - bias_z) > REST_GYRO_MAX_DPS):
                rest_ok = False
            win.append((gz, math.sqrt(ax * ax + ay * ay + az * az)))
            if now - win_t0 >= REST_WINDOW_S:
                if rest_ok and len(win) >= 20:
                    mean_z = sum(w[0] for w in win) / len(win)
                    mean_a = sum(w[1] for w in win) / len(win)
                    std_a = math.sqrt(sum((w[1] - mean_a) ** 2 for w in win) / len(win))
                    if abs(mean_z - bias_z) < REST_MEAN_Z_MAX_DPS and std_a < REST_ACC_STD_MAX:
                        bias_z += REST_BIAS_GAIN * (mean_z - bias_z)
                        bias_updates += 1
                win = []
                win_t0 = now
                rest_ok = True

            n += 1
            if n % WRITE_EVERY:
                time.sleep(LOOP_PERIOD_S)
                continue

            # Convention RB2:
            # - roll: gauche/droite
            # - pitch: avant/arrière
            # Test observé: avant levé -> pitch BNO devient négatif.
            # On inverse donc pitch pour que avant levé devienne positif côté RB2.
            heading = norm_angle_180(heading_raw)
            roll = roll_f - roll0
            pitch = -(pitch_f - pitch0)

            cal = bus.read_byte_data(ADDR, REG_CALIB)
            sys_cal = (cal >> 6) & 3
            gyr_cal = (cal >> 4) & 3
            acc_cal = (cal >> 2) & 3
            mag_cal = cal & 3

            sys_stat = bus.read_byte_data(ADDR, REG_SYS_STAT)
            sys_err = bus.read_byte_data(ADDR, REG_SYS_ERR)
            opr_mode = bus.read_byte_data(ADDR, REG_OPR_MODE)

            # Le chip peut retomber en CONFIGMODE (ex: coupure/glitch d'alimentation
            # pendant une manipulation du câblage) sans qu'aucune lecture I2C n'échoue.
            # Dans ce cas les lectures restent "valides" mais figées à zéro, et le
            # service continuait avant ce correctif à répondre ok:true indéfiniment.
            # On force une réinitialisation dès que le mode ou le statut dérive.
            if opr_mode != MODE_USED or sys_stat == 1:
                raise RuntimeError(
                    f"BNO055 hors mode {MODE_NAME}: OPR_MODE=0x{opr_mode:02X} "
                    f"sys_stat={sys_stat} sys_err={sys_err} -> réinitialisation"
                )

            data = {
                "ok": True,
                "stamp": time.time(),
                "source": "bno055",
                "address": "0x28",
                "chip_id": f"0x{chip:02X}",
                "mode": MODE_NAME,
                "frame_id": "imu_link",

                "roll_deg": roll,
                "pitch_deg": pitch,
                "heading_deg": heading,

                "euler_raw": {
                    "heading_deg": heading_raw % 360.0,
                    "roll_deg": roll_f,
                    "pitch_deg": pitch_f,
                },

                "zero": {
                    "heading_deg": 0.0,
                    "roll_deg": roll0,
                    "pitch_deg": pitch0,
                },

                "gyro_bias_z": bias_z,
                "gyro_bias_updates": bias_updates,

                "accel": {
                    "x": ax,
                    "y": ay,
                    "z": az,
                },

                "gyro": {
                    "x": gx,
                    "y": gy,
                    "z": gz,
                },

                "calibration": {
                    "sys": sys_cal,
                    "gyro": gyr_cal,
                    "accel": acc_cal,
                    "mag": mag_cal,
                },

                "status": {
                    "sys_stat": sys_stat,
                    "sys_err": sys_err,
                    "opr_mode": f"0x{opr_mode:02X}",
                },
            }

            atomic_write_json(OUT_FILE, data)
            time.sleep(LOOP_PERIOD_S)


def main():
    while True:
        try:
            run_once()

        except KeyboardInterrupt:
            raise

        except Exception as e:
            print(f"RB2 IMU BNO055 erreur: {e}", flush=True)
            write_error(e)
            time.sleep(2.0)


if __name__ == "__main__":
    main()
