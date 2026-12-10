# FrED touchscreen UI

A local touchscreen controller for the Fiber Extrusion Device (FrED). This version targets the Raspberry Pi 4 and a 7-inch, 800 × 480 touch display. It builds on the [original MIT FrED device software](https://github.com/mit-fredfactory/fred-device/tree/94f8520).

![Run Status showing simulated temperature, spooler speed, and diameter readings](docs/run-status.png)

*Run Status with simulated readings.*

## Install on a Raspberry Pi

Use 64-bit Raspberry Pi OS with Desktop. Enable SPI in **raspi-config → Interface Options → SPI**, and reboot if prompted. The following commands install the dependencies and clone this private repository for a fresh setup. Git must be signed in with an account that can read the repository, or you can clone over SSH with an authorized key.

```sh
sudo apt update
sudo apt install git python3-venv python3-dev python3-pyqt5 build-essential libgl1 libglib2.0-0
mkdir -p "$HOME/Desktop/fred"
git clone https://github.com/linas222/fred-touchscreen-ui.git "$HOME/Desktop/fred/fred-device"
cd "$HOME/Desktop/fred/fred-device"
bash setup_install.sh
```

Connect the FrED electronics and camera. From a terminal in the Pi desktop session, run the following command in the checkout. Opening the app starts the cooling fan. The heater, extrusion stepper and take-up spooler have separate start controls.

```sh
./start_fred.sh
```

To add the touchscreen launcher for the standard FrED account and checkout at `/home/pi/Desktop/fred/fred-device`, run `install -m 755 FrED.desktop "$HOME/Desktop/FrED.desktop"`. For another account or checkout location, update the `Exec` path in the desktop entry to point to that checkout's `start_fred.sh`.

## Touchscreen pages

| Page | Controls and readings |
| --- | --- |
| Run Status | Set the temperature, extrusion speed, spooler target and target diameter. Start or stop each loop. The stepper displays requested RPM and the spooler displays measured RPM. |
| Camera | View the raw or processed image, calibrate the camera and start diameter feedback. |
| Trends | View temperature, motor speed and fiber diameter. Temperature and diameter have individual-value and moving-range SPC charts. Export the session as a CSV. |
| Settings | Adjust the cooling fan and controller tuning, arm the optional SPC stop and set an automatic CSV export schedule. |

## Recording a run

Automatic exports default to every five minutes of elapsed session time. Each CSV contains readings since the previous automatic save. Files go to `~/Desktop/FrED Runs/<session>/`, and closing the app normally saves the final interval when scheduling is enabled. To change the interval or choose specific elapsed times, open **Settings → Edit export schedule**. For a cumulative copy of the session, use **Trends → Export CSV**.

Camera-based diameter collection starts from **Camera → Start diameter feedback**. The SPC baseline uses 30 accepted measurements. A steady-state detector is still a planned improvement.
