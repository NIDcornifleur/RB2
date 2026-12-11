# Caméra thermique — Waveshare 80×62 (MI48)

Installée sur RB2 le 8 décembre 2026 (PR #43 et #44). Avant cela, elle avait été essayée
sur un Pi 4 temporaire.

## Matériel et câblage

Caméra thermique Waveshare 80×62, objectif 90°, puces MI48 + MI0801.
Le câblage RB2 **diffère du câblage Waveshare par défaut** (GPIO23/24 sont déjà pris par
le bus i2c-gpio n° 3 des capteurs ToF) :

| Signal  | RB2                               | Waveshare par défaut |
|---------|-----------------------------------|----------------------|
| I2C     | bus i2c-1 (GPIO2/3), adresse 0x40 — partagé avec le BNO055 | — |
| SPI     | spidev0.1 (CE1 = GPIO7, broche 26), mode 0, 1 MHz | — |
| nRESET  | GPIO5 (broche 29)                 | GPIO23 |
| D_READY | GPIO6 (broche 31)                 | GPIO24 |

## Logiciel

- `opt/rb2/rb2_thermal_json.py` : lecteur. Image unique sur demande, 2 images/s,
  écrite dans `/tmp/rb2_thermal.json` (quantifiée sur 8 bits, ~7 ko, pour ménager le Wi-Fi).
  Une seule écriture I2C par image pour ménager le bus i2c-1, déjà fragile avec le BNO055.
  Les images coupées par les parasites SPI (moteurs) sont rejetées ; reset matériel
  immédiat si la puce se bloque ; compteurs d'erreurs.
  Orientation : retournement haut/bas seul (`FLIP_V = True`, `FLIP_H = False`).
- `systemd/rb2-thermal-json.service` : service du lecteur (utilisateur `rj`).
  `LG_WD=/tmp` est obligatoire : lgpio écrit ses fichiers `.lgd-nfy*` dans son dossier de
  travail, et `/opt/rb2` appartient à root (PR #44).
- `opt/rb2/esp32_panel.py` : routes `/thermal_json` (données) et `/thermique` (page).
- `opt/rb2/thermique.html` : page plein écran — palette fer ou gris, échelle des
  températures, lecture de la température sous le pointeur, bouton figer, compteur d'erreurs.
- `opt/rb2/terrain4.html` : bouton **THERMIQUE** dans la barre du haut ; ouvre la page dans
  une fenêtre séparée, réutilisée (pratique sur un deuxième écran).

## Utilisation

- Page : `http://192.168.2.221:5051/thermique` (ou bouton THERMIQUE de `/terrain4`).
- Vérifier le service : `systemctl status rb2-thermal-json`.
- Données brutes : `cat /tmp/rb2_thermal.json`.
