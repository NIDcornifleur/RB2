#!/usr/bin/env python3
import os
import subprocess
import time

WATCH_FILES = [
    "/tmp/rb2_lidar.json",
    "/tmp/rb2_lidar_map.json",
]

STALE_S = 5.0
CHECK_S = 2.0

# Cooldown après une simple relance des ponts JSON (étape 1) : léger, peu perturbant.
BRIDGE_COOLDOWN_S = 45.0

# Cooldown après une relance complète de rb2-bringup (étape 2) : beaucoup plus long.
# L'étape 2 relance tous les nœuds ROS2 d'un coup (lidar, IMU, tickets-roues,
# odométrie) ; la redécouverte DDS a besoin de temps pour se stabiliser. Avec
# l'ancien cooldown unique de 45s, une nouvelle étape 2 pouvait se redéclencher
# avant que le graphe DDS ait fini de se stabiliser, créant une boucle de
# redémarrages qui ne se résolvait jamais toute seule et coupait les roues à
# répétition pendant la conduite (épisodes du 11 au 23 juillet 2026).
BRINGUP_COOLDOWN_S = 150.0

BRIDGE_SETTLE_S = 5.0
BRINGUP_SETTLE_S = 8.0

# Disjoncteur : si l'étape 2 se déclenche ce nombre de fois de suite sans qu'un
# cycle de vérification confirme un retour à la fraîcheur entre deux tentatives,
# on arrête d'essayer et on attend une longue pause avant de retenter, plutôt
# que de continuer à tout redémarrer indéfiniment sans jamais se stabiliser.
MAX_CONSECUTIVE_BRINGUP_RESTARTS = 3
GIVEUP_BACKOFF_S = 600.0

BRIDGE_SERVICES = [
    "rb2-lidar-json.service",
    "rb2-lidar-map-json.service",
]

BRINGUP_SERVICE = "rb2-bringup.service"

# Réinitialisation USB du LIDAR : à partir de la 2e relance de rb2-bringup
# consécutive, on débranche/rebranche logiquement le port USB du LIDAR avant de
# relancer bringup. Cas du 2026-10-09 : la puce CP2102 du LIDAR ne répondait
# plus (noyau : "cp210x ttyUSB1: failed set request 0x12 status: -110"), /scan
# restait muet malgré "communication is normal" du pilote, et les relances de
# rb2-bringup seules n'y changeaient rien.
LIDAR_DEV = "/dev/lidar"
USB_RESET_FROM_ATTEMPT = 2
USB_OFF_S = 2.0
USB_REAPPEAR_TIMEOUT_S = 15.0


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def file_age_s(path):
    try:
        return time.time() - os.path.getmtime(path)
    except FileNotFoundError:
        return float("inf")


def stale_files():
    result = {}
    for path in WATCH_FILES:
        age = file_age_s(path)
        if age > STALE_S:
            result[path] = age
    return result


def restart_services(services):
    cmd = ["systemctl", "restart"] + list(services)
    log("RUN: " + " ".join(cmd))
    try:
        p = subprocess.run(
            cmd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=35,
        )
        output = (p.stdout or "").strip()
        if output:
            log(output)
        log(f"EXIT: {p.returncode}")
        return p.returncode == 0
    except Exception as e:
        log(f"ERREUR restart_services: {e}")
        return False


def lidar_usb_device_dir():
    """Dossier sysfs du périphérique USB (ex. .../usb4/4-1) derrière /dev/lidar."""
    tty = os.path.basename(os.path.realpath(LIDAR_DEV))
    path = os.path.realpath(f"/sys/class/tty/{tty}/device")
    while path not in ("/", "/sys"):
        if os.path.exists(os.path.join(path, "authorized")) and os.path.exists(
            os.path.join(path, "idVendor")
        ):
            return path
        path = os.path.dirname(path)
    return None


def write_sysfs(path, value):
    with open(path, "w") as f:
        f.write(value)


def systemctl(action, service):
    cmd = ["systemctl", action, service]
    log("RUN: " + " ".join(cmd))
    try:
        p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=35)
        if (p.stdout or "").strip():
            log(p.stdout.strip())
        log(f"EXIT: {p.returncode}")
    except Exception as e:
        log(f"ERREUR systemctl {action} {service}: {e}")


def active_dependents(service):
    """Services actifs qui ont Requires= sur service."""
    try:
        p = subprocess.run(["systemctl", "show", "-p", "RequiredBy", "--value", service],
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=10)
        units = (p.stdout or "").split()
        return [u for u in units
                if subprocess.run(["systemctl", "is-active", "--quiet", u],
                                  timeout=10).returncode == 0]
    except Exception as e:
        log(f"ERREUR liste des dépendants de {service}: {e}")
        return []


def reset_lidar_usb_and_restart_bringup():
    """Arrête bringup, réinitialise le port USB du LIDAR, puis relance bringup.

    Retourne False si le port USB est introuvable (bringup est alors relancé
    normalement par l'appelant)."""
    usb_dir = lidar_usb_device_dir()
    if not usb_dir:
        log(f"Réinitialisation USB impossible: périphérique USB de {LIDAR_DEV} introuvable")
        return False

    authorized = os.path.join(usb_dir, "authorized")
    log(f"Réinitialisation USB du LIDAR: {usb_dir}")
    # « stop » arrête aussi les services qui ont Requires=rb2-bringup
    # (rb2-imu-json), mais « start » ne les relance pas : on les note ici
    # pour les redémarrer après bringup.
    dependents = active_dependents(BRINGUP_SERVICE)
    systemctl("stop", BRINGUP_SERVICE)
    try:
        write_sysfs(authorized, "0")
        time.sleep(USB_OFF_S)
        write_sysfs(authorized, "1")
    except Exception as e:
        log(f"ERREUR réinitialisation USB: {e}")
        try:
            write_sysfs(authorized, "1")
        except Exception:
            pass

    deadline = time.time() + USB_REAPPEAR_TIMEOUT_S
    while not os.path.exists(LIDAR_DEV) and time.time() < deadline:
        time.sleep(0.5)
    if os.path.exists(LIDAR_DEV):
        log(f"{LIDAR_DEV} réapparu -> {os.path.realpath(LIDAR_DEV)}")
    else:
        log(f"{LIDAR_DEV} toujours absent après {USB_REAPPEAR_TIMEOUT_S:.0f}s")
        # udev peut créer le lien juste après : petite marge avant de relancer.
        time.sleep(2.0)

    systemctl("start", BRINGUP_SERVICE)
    for unit in dependents:
        systemctl("start", unit)
    return True


def main():
    log("RB2 LIDAR watchdog actif")
    log(f"Surveillance: {', '.join(WATCH_FILES)}")
    log(f"Seuil stale: {STALE_S} s")

    last_action = 0.0
    cooldown = BRIDGE_COOLDOWN_S
    consecutive_bringup_restarts = 0

    while True:
        stale = stale_files()

        if not stale:
            consecutive_bringup_restarts = 0
            time.sleep(CHECK_S)
            continue

        now = time.time()

        if now - last_action < cooldown:
            time.sleep(CHECK_S)
            continue

        details = ", ".join(
            f"{path} age={age:.1f}s" for path, age in stale.items()
        )
        log("LIDAR stale détecté: " + details)

        log("Étape 1: redémarrage des ponts JSON LIDAR")
        restart_services(BRIDGE_SERVICES)
        last_action = time.time()
        cooldown = BRIDGE_COOLDOWN_S
        time.sleep(BRIDGE_SETTLE_S)

        still_stale = stale_files()
        if still_stale:
            details = ", ".join(
                f"{path} age={age:.1f}s" for path, age in still_stale.items()
            )
            log("Toujours stale après ponts JSON: " + details)

            consecutive_bringup_restarts += 1

            if consecutive_bringup_restarts > MAX_CONSECUTIVE_BRINGUP_RESTARTS:
                log(
                    f"ABANDON: {MAX_CONSECUTIVE_BRINGUP_RESTARTS} relances complètes de "
                    f"rb2-bringup consécutives sans stabilisation. Pause de "
                    f"{GIVEUP_BACKOFF_S:.0f}s avant nouvelle tentative, pour éviter "
                    "de continuer à couper les roues en boucle."
                )
                last_action = time.time()
                cooldown = GIVEUP_BACKOFF_S
                consecutive_bringup_restarts = 0
                time.sleep(CHECK_S)
                continue

            log(
                f"Étape 2: redémarrage rb2-bringup puis ponts JSON "
                f"(tentative {consecutive_bringup_restarts}/{MAX_CONSECUTIVE_BRINGUP_RESTARTS})"
            )
            if not (
                consecutive_bringup_restarts >= USB_RESET_FROM_ATTEMPT
                and reset_lidar_usb_and_restart_bringup()
            ):
                restart_services([BRINGUP_SERVICE])
            time.sleep(BRINGUP_SETTLE_S)
            restart_services(BRIDGE_SERVICES)
            last_action = time.time()
            cooldown = BRINGUP_COOLDOWN_S

        time.sleep(CHECK_S)


if __name__ == "__main__":
    main()
