#!/bin/bash
# Install the FrED device dependencies into the project environment.
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

# Raspberry Pi OS supplies the native PyQt5 build through apt.
if ! python3 -c 'from PyQt5.QtWidgets import QApplication' >/dev/null 2>&1; then
    printf 'Install the Raspberry Pi OS prerequisites first: sudo apt install python3-venv python3-dev python3-pyqt5 build-essential libgl1 libglib2.0-0\n' >&2
    exit 1
fi

python3 -m venv --system-site-packages .venv

# Remove the older OpenCV package, whose bundled Qt conflicts with system PyQt5.
.venv/bin/python -m pip uninstall -y opencv-python

.venv/bin/python -m pip install \
    opencv-python-headless==4.12.0.88 \
    PyYAML==6.0.2 \
    adafruit-blinka==8.67.0 \
    adafruit-circuitpython-mcp3xxx==1.4.22 \
    RPi.GPIO==0.7.1 \
    numpy==2.2.4 \
    matplotlib==3.10.7 \
    gpiozero==2.0.1 \
    spidev

printf '\nFrED dependencies installed. Start the UI with ./start_fred.sh.\n'
