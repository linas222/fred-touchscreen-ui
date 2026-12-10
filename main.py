"""Run the FrED device and own its hardware outputs."""
import threading
import time
from pathlib import Path

import RPi.GPIO as GPIO
from PyQt5.QtCore import QLockFile, QStandardPaths
from PyQt5.QtWidgets import QApplication, QMessageBox

from database import Database
from extruder import Extruder
from fan import Fan
from spooler import Spooler
from timed_exports import TimedExports
from user_interface import UserInterface


def stop_process(extruder, spooler):
    """Attempt every output shutdown even if an individual command fails."""
    failures = []
    if extruder is not None:
        for name, stop in (
            ("heater", extruder.heater.stop),
            ("extrusion motor", extruder.stepper_motor.pwm.stop),
        ):
            try:
                stop()
            except Exception as error:
                failures.append(name)
                print(f"Could not stop {name}: {error}")
    if spooler is not None:
        try:
            spooler.stop()
        except Exception as error:
            failures.append("spooler")
            print(f"Could not stop spooler: {error}")
    return failures


def hardware_control(gui: UserInterface, shutdown: threading.Event, exports=None) -> None:
    """Thread to handle hardware control."""
    fan = spooler = extruder = None
    process_stopped = False
    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)
        fan = Fan(gui)
        spooler = Spooler(gui)
        extruder = Extruder(gui)
        fan.start(50)
        spooler.start(1000, 0)
        init_time = time.monotonic()
        while not shutdown.is_set():
            current_time = time.monotonic() - init_time
            if exports is not None:
                exports.advance(current_time)
            if gui.spc_stop_requested.is_set():
                if not process_stopped:
                    failures = stop_process(extruder, spooler)
                    gui.device_started = False
                    gui.heater_open_loop_enabled = False
                    gui.stepper_command_rpm = 0.0
                    gui.dc_motor_open_loop_enabled = False
                    gui.dc_motor_close_loop_enabled = False
                    gui.start_motor_calibration = False
                    process_stopped = True
                    try:
                        fan.update_duty_cycle(50)
                    except Exception as error:
                        failures.append("cooling fan command")
                        print(f"Could not set cooldown fan: {error}")
                    gui.spc_stop_result = (
                        f"Check outputs: {', '.join(failures)}" if failures
                        else "Outputs commanded off · fan at 50%"
                    )
                shutdown.wait(0.05)
                continue

            Database.time_readings.append(current_time)

            if gui.heater_stop_requested.is_set():
                extruder.idle_heater(force=True)
                gui.heater_stop_requested.clear()
                gui.controls_changed.emit()
            if gui.stepper_stop_requested.is_set():
                extruder.stepper_motor.hold_stopped()
                gui.stepper_stop_requested.clear()
                gui.controls_changed.emit()
            if gui.spooler_stop_requested.is_set():
                spooler.cancel_calibration()
                spooler.idle()
                gui.spooler_stop_requested.clear()
                gui.controls_changed.emit()

            if gui.camera_feedback_enabled:
                gui.fiber_camera.camera_feedback(current_time)
            if gui.spc_stop_requested.is_set():
                continue

            if gui.heater_open_loop_enabled and not gui.device_started:
                extruder.temperature_open_loop_control(current_time)
            elif gui.device_started:
                extruder.temperature_control_loop(current_time)
            else:
                extruder.idle_heater()
            if gui.spc_stop_requested.is_set():
                continue

            extruder.stepper_control_loop(current_time)

            if gui.start_motor_calibration:
                spooler.advance_calibration(current_time)
            elif gui.dc_motor_open_loop_enabled and not gui.dc_motor_close_loop_enabled:
                spooler.dc_motor_open_loop_control(current_time)
            elif gui.dc_motor_close_loop_enabled and not gui.dc_motor_open_loop_enabled:
                spooler.dc_motor_close_loop_control(current_time)
            else:
                spooler.idle()

            fan.control_loop(current_time)
            shutdown.wait(0.05)
    except Exception as error:
        gui.hardware_failed = True
        gui.device_started = gui.heater_open_loop_enabled = False
        gui.dc_motor_close_loop_enabled = gui.dc_motor_open_loop_enabled = False
        gui.stepper_command_rpm = 0.0
        gui.start_motor_calibration = False
        gui.show_message("Hardware control stopped", str(error))
        print(f"Error in hardware control: {error}")
    finally:
        stop_process(extruder, spooler)
        if fan is not None:
            fan.stop()


def run():
    app = QApplication.instance() or QApplication([])
    lock = QLockFile(str(Path(QStandardPaths.writableLocation(QStandardPaths.RuntimeLocation)) / "fred-device.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        QMessageBox.information(None, "FrED", "FrED is already open or the session is locked.")
        return
    print("Starting FrED Device...")
    ui = UserInterface()
    shutdown = threading.Event()
    exports = TimedExports(lambda: ui.export_schedule, ui.export_status_received.emit)
    hardware_thread = threading.Thread(target=hardware_control, args=(ui, shutdown, exports))
    exports.start()
    hardware_thread.start()
    try:
        ui.start_gui()
    except KeyboardInterrupt:
        print("GUI stopped.")
    finally:
        shutdown.set()
        ui.fiber_camera.stop_requested.set()
        hardware_thread.join()
        export_error = exports.close()
        if ui.fiber_camera.worker is not None:
            ui.fiber_camera.worker.join(timeout=1)
        lock.unlock()
        if export_error:
            QMessageBox.warning(None, "Final CSV could not be saved", export_error)
    print("FrED Device Closed.")


if __name__ == "__main__":
    run()
