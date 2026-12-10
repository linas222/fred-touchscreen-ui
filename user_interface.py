from collections import deque
from math import isfinite, nan
from pathlib import Path
from threading import Event, Lock
from time import monotonic

from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from matplotlib.layout_engine import ConstrainedLayoutEngine
from PyQt5.QtCore import QObject, QSettings, QTimer, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDoubleSpinBox, QFormLayout, QGridLayout,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
    QSlider, QStackedWidget, QStyle, QTabBar, QTabWidget, QVBoxLayout, QWidget,
)

from database import Database
from fiber_camera import FiberCamera
from spc import BASELINE_SIZE, RULE_NAMES, SPC
from timed_exports import ExportSchedule


class LiveChartLayout(ConstrainedLayoutEngine):
    """Recalculate chart margins when the canvas or tick-label space changes."""

    def __init__(self):
        super().__init__()
        self.last_geometry = None

    def execute(self, figure):
        if figure.bbox.width < 200 or figure.bbox.height < 80 * len(figure.axes):
            return
        label_widths = []
        for axes in figure.axes:
            for axis in (axes.xaxis, axes.yaxis):
                labels = axis.get_ticklabels()
                label_widths.append(max((len(label.get_text()) for label in labels), default=0))
                label_widths.append(len(axis.get_major_formatter().get_offset()))
        geometry = (*figure.bbox.size, figure.dpi, *label_widths)
        if geometry != self.last_geometry:
            super().execute(figure)
            self.last_geometry = geometry


class TouchSlider(QSlider):
    """Set a value by tapping or dragging anywhere along the track."""

    def set_value_at(self, x):
        inset = self.style().pixelMetric(QStyle.PM_SliderLength, None, self) // 2
        self.setValue(QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), x - inset,
            max(1, self.width() - 2 * inset), self.invertedAppearance(),
        ))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setSliderDown(True)
            self.set_value_at(event.x())
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self.set_value_at(event.x())
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.isSliderDown():
            self.set_value_at(event.x())
            self.setSliderDown(False)
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class SetpointKeypad(QDialog):
    """Enter a setpoint with touch and commit it explicitly."""

    def __init__(self, name, unit, control, parent):
        super().__init__(parent)
        self.setWindowTitle(name)
        self.control = control
        self.decimals = control.decimals() if isinstance(control, QDoubleSpinBox) else 0
        layout = QVBoxLayout(self)
        minimum = control.minimum()
        maximum = control.maximum()
        layout.addWidget(QLabel(f"{minimum:g}–{maximum:g} {unit}"))
        self.entry = QLineEdit(f"{control.value():.{self.decimals}f}")
        self.entry.selectAll()
        layout.addWidget(self.entry)
        self.error = QLabel()
        self.error.setStyleSheet("color: #a12620;")
        layout.addWidget(self.error)
        keys = QGridLayout()
        for index, digit in enumerate("123456789"):
            key = QPushButton(digit)
            key.setFocusPolicy(Qt.NoFocus)
            key.clicked.connect(lambda checked, digit=digit: self.entry.insert(digit))
            keys.addWidget(key, index // 3, index % 3)
        decimal = QPushButton(".")
        decimal.setFocusPolicy(Qt.NoFocus)
        decimal.setEnabled(self.decimals > 0)
        decimal.clicked.connect(lambda: self.entry.insert("."))
        keys.addWidget(decimal, 3, 0)
        zero = QPushButton("0")
        zero.setFocusPolicy(Qt.NoFocus)
        zero.clicked.connect(lambda: self.entry.insert("0"))
        keys.addWidget(zero, 3, 1)
        backspace = QPushButton("⌫")
        backspace.setFocusPolicy(Qt.NoFocus)
        backspace.setAccessibleName("Delete last digit")
        backspace.clicked.connect(self.entry.backspace)
        keys.addWidget(backspace, 3, 2)
        layout.addLayout(keys)
        actions = QHBoxLayout()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        apply = QPushButton("Apply")
        apply.clicked.connect(self.apply_value)
        self.entry.returnPressed.connect(self.apply_value)
        actions.addWidget(cancel)
        actions.addWidget(apply)
        layout.addLayout(actions)
        self.resize(320, self.sizeHint().height())

    def apply_value(self):
        try:
            value = float(self.entry.text())
        except ValueError:
            self.error.setText("Enter a number.")
            return
        if not self.control.minimum() <= value <= self.control.maximum():
            self.error.setText("Enter a value within the displayed range.")
            return
        self.control.setValue(value if self.decimals else round(value))
        self.accept()


class ExportScheduleDialog(QDialog):
    def __init__(self, schedule, parent):
        super().__init__(parent)
        self.setWindowTitle("Automatic CSV exports")
        self.schedule = schedule
        self.mode = None
        self.drafts = ["5", "1,5,10", ""]
        if schedule.text == "off":
            initial_mode = 2
        elif schedule.text.startswith("every "):
            initial_mode = 0
            self.drafts[0] = schedule.text[len("every "):]
        else:
            initial_mode = 1
            self.drafts[1] = schedule.text

        layout = QVBoxLayout(self)
        modes = QTabBar()
        modes.setAccessibleName("Export timing")
        for title in ("Repeat", "At set times", "Off"):
            modes.addTab(title)
        modes.setCurrentIndex(initial_mode)
        layout.addWidget(modes)
        self.prompt = QLabel()
        layout.addWidget(self.prompt)
        self.entry = QLineEdit()
        self.entry.setAccessibleName("Export times in minutes")
        layout.addWidget(self.entry)

        self.keypad = QWidget()
        keys = QGridLayout(self.keypad)
        keys.setContentsMargins(0, 0, 0, 0)
        for row, labels in enumerate((("1", "2", "3", "0", "⌫"),
                                       ("4", "5", "6", ".", "Clear"),
                                       ("7", "8", "9", "Next time (,)"))):
            for column, label in enumerate(labels):
                key = QPushButton(label)
                key.setFocusPolicy(Qt.NoFocus)
                key.setAutoDefault(False)
                span = 1
                if label == "⌫":
                    key.setAccessibleName("Backspace")
                    key.clicked.connect(self.entry.backspace)
                elif label == "Clear":
                    key.clicked.connect(self.entry.clear)
                elif label == "Next time (,)":
                    self.separator = key
                    key.clicked.connect(lambda: self.entry.insert(","))
                    span = 2
                else:
                    key.clicked.connect(lambda checked, digit=label: self.entry.insert(digit))
                keys.addWidget(key, row, column, 1, span)
        layout.addWidget(self.keypad)
        self.error = QLabel()
        self.error.setStyleSheet("color: #a12620;")
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        apply = QPushButton("Apply")
        apply.setObjectName("action")
        apply.setDefault(True)
        apply.clicked.connect(self.apply_schedule)
        actions.addWidget(cancel)
        actions.addWidget(apply)
        layout.addLayout(actions)
        modes.currentChanged.connect(self.select_mode)
        self.select_mode(initial_mode)
        self.setMinimumWidth(420)

    def select_mode(self, index):
        if self.mode is not None:
            self.drafts[self.mode] = self.entry.text()
        self.mode = index
        self.prompt.setText(("Minutes between exports", "Minutes after session start, separated by commas",
                             "Automatic CSV export is off.")[index])
        self.entry.setVisible(index != 2)
        self.keypad.setVisible(index != 2)
        self.separator.setEnabled(index == 1)
        self.entry.setText(self.drafts[index])
        if index != 2:
            self.entry.setFocus(Qt.OtherFocusReason)
            self.entry.selectAll()
        self.error.clear()

    def apply_schedule(self):
        value = self.entry.text().strip()
        try:
            if self.mode != 2 and not value:
                raise ValueError("Enter a time in minutes.")
            text = ("every " + value, value, "off")[self.mode]
            self.schedule = ExportSchedule.parse(text)
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.accept()


class UserInterface(QObject):
    """Local FrED controls, camera preview, and trends."""

    notice_received = pyqtSignal(str, str)
    controls_changed = pyqtSignal()
    export_status_received = pyqtSignal(str)

    def __init__(self) -> None:
        app = QApplication.instance() or QApplication([])
        super().__init__()
        self.app = app
        self.window = QWidget()
        self.window.setObjectName("console")
        self.window.setWindowTitle("MIT FrED")
        self.notice = ""
        self.notice_received.connect(self.display_notice, Qt.QueuedConnection)
        self.export_settings = QSettings("MIT", "FrED")
        stored_schedule = self.export_settings.value("timedExports/schedule", "every 5", type=str)
        try:
            self.export_schedule = ExportSchedule.parse(stored_schedule)
        except ValueError:
            self.export_schedule = ExportSchedule.parse("every 5")

        self.spc_stop_requested = Event()
        self.spc_stop_armed = Event()
        self.spc_stop_reason = ""
        self.spc_stop_result = ""
        self.spc_stop_lock = Lock()
        self.heater_stop_requested = Event()
        self.stepper_stop_requested = Event()
        self.spooler_stop_requested = Event()
        self.hardware_failed = False
        self.device_started = False
        self.start_motor_calibration = False
        self.heater_open_loop_enabled = False
        self.heater_sensor_paused = False
        self.stepper_command_rpm = 0.0
        self.dc_motor_open_loop_enabled = False
        self.camera_feedback_enabled = False
        self.dc_motor_close_loop_enabled = False
        self.break_level1_enabled = False
        self.break_level2_enabled = False
        self.break_level3_enabled = False

        self.target_diameter = self.add_diameter_controls()
        self.extrusion_motor_speed = self.add_motor_controls()
        (
            self.target_temperature_label, self.target_temperature,
            self.temperature_kp, self.temperature_ki, self.temperature_kd,
        ) = self.add_temperature_controls()
        self.fan_duty_cycle_label, self.fan_duty_cycle = self.add_fan_controls()
        self.heater_open_loop_pwm_label, self.heater_open_loop_pwm = self.add_heater_open_loop_pwm_control()
        self.dc_motor_pwm_label, self.dc_motor_pwm = self.add_dc_motor_controls()
        self.motor_setpoint, self.motor_kp, self.motor_ki, self.motor_kd = self.add_motor_pid_controls()
        # The hardware and camera threads read plain values, owned by the GUI controls.
        self.control_values = {}
        for name in ("target_temperature", "extrusion_motor_speed", "motor_setpoint", "target_diameter",
                     "temperature_kp", "temperature_ki", "temperature_kd", "motor_kp", "motor_ki",
                     "motor_kd", "fan_duty_cycle", "heater_open_loop_pwm", "dc_motor_pwm"):
            control = getattr(self, name)
            self.control_values[name] = control.value()
            control.valueChanged.connect(lambda value, name=name: self.control_values.__setitem__(name, value))

        self.fiber_camera = FiberCamera(self.target_diameter, self)
        self.fiber_camera.calibration_finished.connect(self.camera_calibration_result, Qt.QueuedConnection)
        if self.fiber_camera.diameter_coefficient == -1:
            self.show_message("Camera calibration data not found", "Please calibrate the camera.")
            self.fiber_camera.diameter_coefficient = 0.00782324

        self.tabs = QTabWidget()
        self.tabs.setObjectName("navigation")
        self.tabs.tabBar().setObjectName("navigationBar")
        brand = QLabel("FrED")
        brand.setObjectName("brand")
        brand.setFixedSize(96, 49)
        brand.setAlignment(Qt.AlignCenter)
        self.tabs.setCornerWidget(brand, Qt.TopLeftCorner)
        self.tabs.addTab(self.build_run_tab(), "Run Status")
        self.tabs.addTab(self.build_camera_tab(), "Camera")
        self.tabs.addTab(self.build_trends_tab(), "Trends")
        self.tabs.addTab(self.build_settings_tab(), "Settings")
        self.exit_button = self.button("×", self.exit_app)
        self.exit_button.setObjectName("exitButton")
        self.exit_button.setAccessibleName("Exit FrED")
        self.exit_button.setToolTip("Exit FrED")
        self.exit_button.setFixedSize(48, 48)
        exit_corner = QWidget()
        exit_layout = QHBoxLayout(exit_corner)
        exit_layout.setContentsMargins(0, 0, 16, 0)
        exit_layout.addWidget(self.exit_button)
        self.tabs.setCornerWidget(exit_corner, Qt.TopRightCorner)
        layout = QVBoxLayout(self.window)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tabs)
        self.apply_theme()
        self.window.resize(800, 480)

        self.status_timer = QTimer(self.window)
        self.status_timer.timeout.connect(self.refresh_run_status)
        self.extrusion_motor_speed.valueChanged.connect(self.update_stepper_setpoint)
        self.controls_changed.connect(self.refresh_run_status, Qt.QueuedConnection)
        self.status_timer.start(250)
        self.refresh_run_status()

    def apply_theme(self):
        self.app.setStyleSheet("""
            QWidget { font-family: Inter, "DejaVu Sans", sans-serif; font-size: 15px; color: #203a46; }
            QWidget#console { background: #142f3b; }
            QMainWindow, QDialog, QTabWidget::pane, QScrollArea, QWidget#page { background: #f1f5f5; }
            QTabWidget::pane { border: 0; }
            QTabBar { font-weight: 600; }
            QTabBar::tab { background: #e2eaea; color: #37535f; min-height: 41px; min-width: 111px;
                padding: 0 7px; border-bottom: 3px solid transparent; }
            QTabBar::tab:selected { background: #ffffff; color: #096c67; border-bottom-color: #158179; }
            QTabBar#navigationBar::tab { background: #142f3b; color: #cedcdc; min-height: 46px;
                min-width: 104px; padding: 0 9px; }
            QTabBar#navigationBar { font-size: 16px; }
            QTabBar#navigationBar::tab:selected { color: white; background: #234553; border-bottom-color: #61dbbd; }
            QLabel#brand { color: #ffffff; font-size: 23px; font-weight: bold; }
            QPushButton, QLineEdit, QDoubleSpinBox { background: white; border: 1px solid #aec1c3;
                border-radius: 6px; padding: 0 10px; min-height: 42px; }
            QPushButton { font-weight: 600; }
            QPushButton:pressed, QPushButton:checked { background: #d5eeea; }
            QPushButton:disabled { background: #e7eded; color: #6d7f85; border-color: #d0dbdc; }
            QPushButton#action { background: #116e65; border-color: #116e65; color: white; min-height: 45px; }
            QPushButton#action:pressed { background: #084d47; }
            QPushButton#action[running="true"] { background: #8b3e35; border-color: #8b3e35; }
            QPushButton#action:disabled { background: #e1e9e8; color: #687c80; border-color: #c7d4d4; }
            QPushButton#exitButton { min-height: 44px; font-size: 24px; padding: 0;
                color: #f3f7f7; border: 0; background: #234553; }
            QFrame#reading { background: #ffffff; border: 1px solid #c9d7d8; border-radius: 9px; }
            QLabel#readingName, QLabel#fieldName { color: #47656c; font-size: 14px; font-weight: 600; }
            QLabel#measured { color: #173e48; font-size: 28px; font-weight: bold; }
            QLabel#runStatus { font-size: 15px; font-weight: 600; }
            QLabel#heading { font-size: 17px; font-weight: bold; color: #225d58; padding-top: 8px; }
            QLabel#runAlert { color: #43616b; padding: 3px 6px; }
            QLabel#runAlert[alert="true"] { color: #833a28; background: #fff1e7; border-radius: 5px; }
            QPushButton#adjust { color: #0d655f; font-size: 21px; padding: 0; }
            QPushButton#value { color: #193e49; background: #fbfdfd; font-size: 17px; }
            QPushButton#value:pressed { background: #d5eeea; }
            QScrollArea { border: 0; }
            QScrollBar:vertical { width: 15px; background: #e0e8e8; }
            QScrollBar::handle:vertical { background: #94aaa9; min-height: 35px; border-radius: 5px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QCheckBox { min-height: 37px; spacing: 9px; }
            QCheckBox::indicator { width: 20px; height: 20px; }
            QSlider::groove:horizontal { height: 7px; border-radius: 3px; background: #bccbcb; }
            QSlider::sub-page:horizontal { background: #227c73; border-radius: 3px; }
            QSlider::handle:horizontal { width: 26px; margin: -10px 0; border-radius: 13px; background: #116e65; }
        """)

    @staticmethod
    def style_flag(widget, name, value):
        if widget.property(name) != value:
            widget.setProperty(name, value)
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

    def exit_app(self) -> None:
        if (
            self.device_started
            or self.heater_open_loop_enabled
            or self.stepper_command_rpm > 0
            or self.dc_motor_open_loop_enabled
            or self.dc_motor_close_loop_enabled
            or self.start_motor_calibration
            or self.spc_stop_requested.is_set()
        ):
            choice = QMessageBox.question(
                self.window, "Exit FrED",
                "Exit FrED and shut down its outputs, including the fan?",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if choice != QMessageBox.Yes:
                return
        self.window.close()

    @staticmethod
    def button(label, handler):
        button = QPushButton(label)
        button.clicked.connect(handler)
        return button

    def build_run_tab(self):
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        self.run_status = QLabel()
        self.run_status.setWordWrap(True)
        self.run_status.setObjectName("runStatus")
        layout.addWidget(self.run_status)

        readings = QGridLayout()
        self.reading_labels = []
        for column, name in enumerate(("Temperature", "Spooler speed", "Fiber diameter")):
            card = QFrame()
            card.setObjectName("reading")
            content = QVBoxLayout(card)
            content.setContentsMargins(13, 12, 13, 12)
            content.setSpacing(1)
            title = QLabel(name)
            title.setObjectName("readingName")
            content.addWidget(title)
            value = QLabel()
            value.setObjectName("measured")
            self.reading_labels.append(value)
            content.addWidget(value)
            readings.addWidget(card, 0, column)
            readings.setColumnStretch(column, 1)
        layout.addLayout(readings)

        setpoints = QGridLayout()
        setpoints.setHorizontalSpacing(18)
        setpoints.setVerticalSpacing(13)
        for index, (name, unit, control) in enumerate((
            ("Target temperature", "°C", self.target_temperature),
            ("Extrusion speed", "RPM", self.extrusion_motor_speed),
            ("Spooler target", "RPM", self.motor_setpoint),
            ("Target diameter", "mm", self.target_diameter),
        )):
            field = QVBoxLayout()
            field.setSpacing(5)
            title = QLabel(name)
            title.setObjectName("fieldName")
            field.addWidget(title)
            field.addLayout(self.setpoint_buttons(name, unit, control))
            setpoints.addLayout(field, index // 2, index % 2)
        layout.addLayout(setpoints)
        layout.addStretch()

        self.run_alert = QLabel()
        self.run_alert.setWordWrap(True)
        self.run_alert.setObjectName("runAlert")
        layout.addWidget(self.run_alert)

        actions = QHBoxLayout()
        self.temperature_button = self.button("Start temperature loop", self.set_start_device)
        self.stepper_button = self.button("Start stepper", self.toggle_stepper)
        self.spooler_button = self.button("Start spooler loop", self.set_motor_close_loop)
        for button in (self.temperature_button, self.stepper_button, self.spooler_button):
            button.setObjectName("action")
            actions.addWidget(button, 1)
        layout.addLayout(actions)
        return page

    def setpoint_buttons(self, name, unit, control):
        row = QHBoxLayout()
        minus = self.button("−", lambda: control.setValue(control.value() - control.singleStep()))
        plus = self.button("+", lambda: control.setValue(control.value() + control.singleStep()))
        value_button = self.button("", lambda: SetpointKeypad(name, unit, control, self.window).exec_())
        minus.setAccessibleName(f"Decrease {name.lower()}")
        plus.setAccessibleName(f"Increase {name.lower()}")
        value_button.setAccessibleName(f"Enter {name.lower()}")
        for button in (minus, plus):
            button.setFixedWidth(50)
            button.setObjectName("adjust")
        value_button.setObjectName("value")

        def update_buttons(value):
            value_button.setText(f"{value:g} {unit}".rstrip())
            minus.setEnabled(value > control.minimum())
            plus.setEnabled(value < control.maximum())

        control.valueChanged.connect(update_buttons)
        update_buttons(control.value())
        row.addWidget(minus)
        row.addWidget(value_button, 1)
        row.addWidget(plus)
        return row

    def refresh_run_status(self):
        spc_stopped = self.spc_stop_requested.is_set()
        if spc_stopped:
            self.stepper_command_rpm = 0.0
        heat = "closed loop" if self.device_started else "open loop" if self.heater_open_loop_enabled else "idle"
        checking_sensor = heat != "idle" and self.heater_sensor_paused
        if checking_sensor:
            heat = "paused"
        speed_selected = self.extrusion_motor_speed.value() > 0
        if self.stepper_command_rpm > 0:
            stepper = f"{self.stepper_command_rpm:g} RPM requested"
        elif not speed_selected:
            stepper = "set RPM"
        else:
            stepper = "stopped"
        spooler = "calibrating" if self.start_motor_calibration else "closed loop" if self.dc_motor_close_loop_enabled else "open loop" if self.dc_motor_open_loop_enabled else "idle"
        self.run_status.setText(f"Heater {heat}     ·     Stepper {stepper}     ·     Spooler {spooler}")
        locked = spc_stopped or self.hardware_failed
        heater_active = heat != "idle"
        spooler_active = spooler != "idle"
        self.temperature_button.setText("Stop temperature loop" if heater_active else "Start temperature loop")
        self.temperature_button.setEnabled(not locked and not self.heater_stop_requested.is_set())
        self.stepper_button.setText("Stop stepper" if self.stepper_command_rpm > 0 else "Start stepper")
        self.stepper_button.setEnabled(speed_selected and not locked and not self.stepper_stop_requested.is_set())
        self.spooler_button.setText("Stop spooler loop" if spooler_active else "Start spooler loop")
        self.spooler_button.setEnabled(not locked and not self.spooler_stop_requested.is_set())
        self.heater_open_loop_button.setEnabled(not locked and not self.device_started and not self.heater_stop_requested.is_set())
        self.heater_open_loop_button.setText("Stop manual heater" if self.heater_open_loop_enabled else "Start manual heater")
        self.motor_open_loop_button.setEnabled(not locked and not self.dc_motor_close_loop_enabled and not self.start_motor_calibration and not self.spooler_stop_requested.is_set())
        self.motor_open_loop_button.setText("Stop manual spooler" if self.dc_motor_open_loop_enabled else "Start manual spooler")
        for button, running in ((self.temperature_button, heater_active), (self.stepper_button, self.stepper_command_rpm > 0),
                                (self.spooler_button, spooler_active)):
            self.style_flag(button, "running", running)

        now = monotonic()
        alerts = []
        for label, plot, name, unit, decimals, active in zip(
            self.reading_labels,
            (self.temperature_plot, self.motor_plot, self.diameter_plot),
            ("Temperature", "Spooler speed", "Fiber diameter"),
            ("°C", "RPM", "mm"),
            (1, 1, 3),
            (heat != "idle", spooler != "idle", self.camera_feedback_enabled),
        ):
            if checking_sensor and plot is self.temperature_plot:
                label.setText("Checking sensor")
            elif plot.last_sample_at is None:
                label.setText("Waiting" if active else "—")
            elif now - plot.last_sample_at > 3:
                label.setText("Stale" if active else "—")
                if active:
                    alerts.append(f"{name} reading stale")
            else:
                label.setText(f"{plot.y_data[-1]:.{decimals}f} {unit}")

        if self.fiber_camera.frame_available is False:
            camera_status = "Camera unavailable"
        elif self.fiber_camera.last_frame_at is None:
            camera_status = "Waiting for camera"
        elif now - self.fiber_camera.last_frame_at > 3:
            camera_status = "Camera feed stale"
        else:
            camera_status = "Camera live"
        self.camera_status.setText(camera_status)
        self.camera_calibrate.setEnabled(self.fiber_camera.frame_available is True and not self.fiber_camera.calibration_requested.is_set())
        self.camera_calibrate.setText("Calibrating…" if self.fiber_camera.calibration_requested.is_set() else "Calibrate camera")
        if spc_stopped:
            self.run_status.setText("SPC stop latched")
            self.temperature_button.setEnabled(False)
            self.spooler_button.setEnabled(False)
            self.heater_open_loop_button.setEnabled(False)
            self.motor_open_loop_button.setEnabled(False)
            self.spc_arm_checkbox.setEnabled(False)
            alerts.insert(0, f"{self.spc_stop_reason} · {self.spc_stop_result or 'Stopping…'}")
        if self.hardware_failed:
            self.run_status.setText("Hardware control stopped")
        if checking_sensor:
            alerts.append("Heater power off while checking thermistor")
        if self.notice:
            alerts.append(self.notice)
        self.run_alert.setText("  ·  ".join([*alerts, camera_status]))
        self.style_flag(self.run_alert, "alert", bool(alerts) or camera_status == "Camera feed stale")

    def build_camera_tab(self):
        page = QWidget()
        page.setObjectName("page")
        layout = QHBoxLayout(page)
        previews = QTabWidget()
        previews.addTab(self.fiber_camera.raw_image, "Raw")
        previews.addTab(self.fiber_camera.processed_image, "Processed")
        preview_column = QVBoxLayout()
        self.camera_status = QLabel("Waiting for camera")
        preview_column.addWidget(self.camera_status)
        preview_column.addWidget(previews, 1)
        layout.addLayout(preview_column, 2)

        options = QWidget()
        controls = QVBoxLayout(options)
        options.setObjectName("page")
        self.camera_button = self.button("Start diameter feedback", self.set_camera_feedback)
        self.camera_calibrate = self.button("Calibrate camera", self.set_calibrate_camera)
        controls.addWidget(self.camera_button)
        controls.addWidget(self.camera_calibrate)
        for text, handler in (
            ("Erode", self.toggle_erode_filter),
            ("Dilate", self.toggle_dilate_filter),
            ("Gaussian blur", self.toggle_gaussian_filter),
            ("Binary threshold", self.toggle_binary_filter),
        ):
            checkbox = QCheckBox(text)
            checkbox.setChecked(True)
            checkbox.stateChanged.connect(handler)
            controls.addWidget(checkbox)

        for label, minimum, maximum, initial, field in (
            ("Canny lower", 0, 150, 100, "canny_lower"),
            ("Canny upper", 150, 500, 250, "canny_upper"),
            ("Hough threshold", 5, 500, 30, "hough_threshold"),
        ):
            value_label = QLabel(f"{label}: {initial}")
            slider = TouchSlider(Qt.Horizontal)
            slider.setMinimumHeight(36)
            slider.setRange(minimum, maximum)
            slider.setSingleStep(5)
            slider.setTickInterval(5)
            slider.setValue(initial)
            setattr(self.fiber_camera, field, initial)
            slider.valueChanged.connect(
                lambda value, label=label, value_label=value_label, field=field:
                self.update_camera_threshold(value, label, value_label, field)
            )
            controls.addWidget(value_label)
            controls.addWidget(slider)
        controls.addStretch()

        scroll = QScrollArea()
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(262)
        scroll.setWidgetResizable(True)
        scroll.setWidget(options)
        layout.addWidget(scroll, 1)
        return page

    def update_camera_threshold(self, value, label, value_label, field):
        value_label.setText(f"{label}: {value}")
        setattr(self.fiber_camera, field, value)

    def build_trends_tab(self):
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        trends = QTabWidget()
        self.temperature_plot = self.Plot("Temperature", "Temperature (°C)")
        self.temperature_spc = SPCPanel(self.temperature_plot, "°C", self.request_spc_stop)
        self.motor_plot = self.Plot("Spooler speed", "Speed (RPM)")
        self.diameter_plot = self.Plot("Fiber diameter", "Diameter (mm)")
        self.diameter_spc = SPCPanel(self.diameter_plot, "mm", self.request_spc_stop, positive_only=True)
        trends.addTab(self.temperature_spc, "Temperature")
        trends.addTab(self.motor_plot, "Motor Speed")
        trends.addTab(self.diameter_spc, "Diameter")
        layout.addWidget(trends)

        export = QHBoxLayout()
        self.csv_filename = QLineEdit()
        self.csv_filename.setPlaceholderText("CSV file name")
        export.addWidget(self.csv_filename, 1)
        export.addWidget(self.button("Export CSV", self.set_download_csv))
        layout.addLayout(export)
        return page

    def build_settings_tab(self):
        options = QWidget()
        options.setObjectName("page")
        form = QFormLayout(options)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setContentsMargins(16, 10, 16, 12)
        form.setVerticalSpacing(8)
        fan_controls = QVBoxLayout()
        fan_controls.addWidget(self.fan_duty_cycle)
        fan_controls.addLayout(self.setpoint_buttons("Fan duty cycle", "%", self.fan_duty_cycle))
        form.addRow(self.fan_duty_cycle_label, fan_controls)
        manual = QLabel("Manual outputs")
        manual.setObjectName("heading")
        form.addRow(manual)
        form.addRow(self.heater_open_loop_pwm_label, self.setpoint_buttons("Heater duty", "%", self.heater_open_loop_pwm))
        self.heater_open_loop_button = self.button("Toggle heater open loop", self.set_heater_open_loop)
        form.addRow(self.heater_open_loop_button)
        form.addRow(self.dc_motor_pwm_label, self.setpoint_buttons("Spooler duty", "%", self.dc_motor_pwm))
        self.motor_open_loop_button = self.button("Toggle motor open loop", self.set_dc_motor_open_loop)
        form.addRow(self.motor_open_loop_button)
        self.spc_arm_checkbox = QCheckBox("Arm SPC stop on X control-limit breach")
        self.spc_arm_checkbox.toggled.connect(self.set_spc_stop_armed)
        form.addRow(self.spc_arm_checkbox)
        exports = QLabel("Automatic CSV exports")
        exports.setObjectName("heading")
        form.addRow(exports)
        self.export_schedule_label = QLabel(self.export_schedule.label)
        self.export_schedule_label.setWordWrap(True)
        form.addRow("Schedule", self.export_schedule_label)
        form.addRow(self.button("Edit export schedule", self.edit_export_schedule))
        form.addRow("Saved to", QLabel("~/Desktop/FrED Runs"))
        self.export_status_label = QLabel("No automatic export yet this session.")
        self.export_status_label.setTextFormat(Qt.PlainText)
        self.export_status_label.setWordWrap(True)
        self.export_status_received.connect(self.export_status_label.setText, Qt.QueuedConnection)
        form.addRow("Last export", self.export_status_label)
        tuning = QLabel("PID tuning")
        tuning.setObjectName("heading")
        form.addRow(tuning)
        for label, control in (
            ("Temperature Kp", self.temperature_kp),
            ("Temperature Ki", self.temperature_ki),
            ("Temperature Kd", self.temperature_kd),
            ("Motor Kp", self.motor_kp),
            ("Motor Ki", self.motor_ki),
            ("Motor Kd", self.motor_kd),
        ):
            form.addRow(label, self.setpoint_buttons(label, "", control))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(options)
        return scroll

    def edit_export_schedule(self):
        dialog = ExportScheduleDialog(self.export_schedule, self.window)
        if dialog.exec_() == QDialog.Accepted:
            self.export_settings.setValue("timedExports/schedule", dialog.schedule.text)
            self.export_settings.sync()
            self.export_schedule = dialog.schedule
            self.export_schedule_label.setText(dialog.schedule.label)

    def toggle_erode_filter(self, state):
        self.fiber_camera.erode_enabled = bool(state)

    def toggle_dilate_filter(self, state):
        self.fiber_camera.dilate_enabled = bool(state)

    def toggle_gaussian_filter(self, state):
        self.fiber_camera.gaussian_enabled = bool(state)

    def toggle_binary_filter(self, state):
        self.fiber_camera.binary_enabled = bool(state)

    def add_diameter_controls(self) -> QDoubleSpinBox:
        target_diameter = QDoubleSpinBox()
        target_diameter.setMinimum(0.3)
        target_diameter.setMaximum(0.6)
        target_diameter.setValue(0.35)
        target_diameter.setSingleStep(0.01)
        target_diameter.setDecimals(2)

        return target_diameter

    def add_motor_controls(self) -> QDoubleSpinBox:
        extrusion_motor_speed = QDoubleSpinBox()
        extrusion_motor_speed.setMinimum(0.0)
        extrusion_motor_speed.setMaximum(20.0)
        extrusion_motor_speed.setValue(0.0)
        extrusion_motor_speed.setSingleStep(0.1)
        extrusion_motor_speed.setDecimals(2)

        return extrusion_motor_speed

    def add_temperature_controls(self):
        font_style = "font-size: %ipx; font-weight: bold;"
        target_temperature_label = QLabel("Temperature Setpoint(C)")
        target_temperature_label.setStyleSheet(font_style % 16)
        target_temperature = QSlider(Qt.Horizontal)
        target_temperature.setMinimum(65)
        target_temperature.setMaximum(150)
        target_temperature.setValue(95)
        target_temperature.valueChanged.connect(self.update_temperature_slider_label)

        temperature_kp = QDoubleSpinBox()
        temperature_kp.setDecimals(5)
        temperature_kp.setSingleStep(0.001)
        temperature_kp.setMinimum(0.0)
        temperature_kp.setMaximum(2.0)
        temperature_kp.setValue(1.0)

        temperature_ki = QDoubleSpinBox()
        temperature_ki.setDecimals(5)
        temperature_ki.setSingleStep(0.001)
        temperature_ki.setMinimum(0.0)
        temperature_ki.setMaximum(2.0)
        temperature_ki.setValue(0.001)

        temperature_kd = QDoubleSpinBox()
        temperature_kd.setDecimals(5)
        temperature_kd.setSingleStep(0.001)
        temperature_kd.setMinimum(0.0)
        temperature_kd.setMaximum(2.0)
        temperature_kd.setValue(0.05)

        return target_temperature_label, target_temperature, temperature_kp, temperature_ki, temperature_kd

    def add_fan_controls(self):
        font_style = "font-size: %ipx; font-weight: bold;"
        fan_duty_cycle_label = QLabel("Fan duty cycle")
        fan_duty_cycle_label.setStyleSheet(font_style % 14)
        fan_duty_cycle = TouchSlider(Qt.Horizontal)
        fan_duty_cycle.setObjectName("fanSlider")
        fan_duty_cycle.setAccessibleName("Fan duty cycle")
        fan_duty_cycle.setMinimumHeight(48)
        fan_duty_cycle.setMinimum(0)
        fan_duty_cycle.setMaximum(100)
        fan_duty_cycle.setSingleStep(5)
        fan_duty_cycle.setValue(30)

        return fan_duty_cycle_label, fan_duty_cycle

    def add_heater_open_loop_pwm_control(self):
        font_style = "font-size: %ipx; font-weight: bold;"
        heater_open_loop_pwm_label = QLabel("Heater duty")
        heater_open_loop_pwm_label.setStyleSheet(font_style % 14)
        heater_open_loop_pwm = QDoubleSpinBox()
        heater_open_loop_pwm.setMinimum(0)
        heater_open_loop_pwm.setMaximum(100)
        heater_open_loop_pwm.setValue(0)
        heater_open_loop_pwm.setSingleStep(1)
        heater_open_loop_pwm.setDecimals(0)
        return heater_open_loop_pwm_label, heater_open_loop_pwm

    def add_dc_motor_controls(self):
        font_style = "font-size: %ipx; font-weight: bold;"
        dc_motor_pwm_label = QLabel("Spooler duty")
        dc_motor_pwm_label.setStyleSheet(font_style % 14)
        dc_motor_pwm = QDoubleSpinBox()
        dc_motor_pwm.setMinimum(0)
        dc_motor_pwm.setMaximum(100)
        dc_motor_pwm.setValue(0)
        dc_motor_pwm.setSingleStep(1)
        dc_motor_pwm.setDecimals(0)
        return dc_motor_pwm_label, dc_motor_pwm

    def add_motor_pid_controls(self):
        motor_setpoint = QDoubleSpinBox()
        motor_setpoint.setMinimum(0)
        motor_setpoint.setMaximum(60)
        motor_setpoint.setValue(30)
        motor_setpoint.setSingleStep(1)
        motor_setpoint.setDecimals(1)

        motor_kp = QDoubleSpinBox()
        motor_kp.setDecimals(3)
        motor_kp.setSingleStep(0.01)
        motor_kp.setMinimum(0)
        motor_kp.setMaximum(10)
        motor_kp.setValue(0.50)

        motor_ki = QDoubleSpinBox()
        motor_ki.setDecimals(3)
        motor_ki.setSingleStep(0.01)
        motor_ki.setMinimum(0)
        motor_ki.setMaximum(10)
        motor_ki.setValue(0.5)

        motor_kd = QDoubleSpinBox()
        motor_kd.setDecimals(3)
        motor_kd.setSingleStep(0.01)
        motor_kd.setMinimum(0)
        motor_kd.setMaximum(10)
        motor_kd.setValue(0.0)

        return motor_setpoint, motor_kp, motor_ki, motor_kd

    def update_temperature_slider_label(self, value) -> None:
        self.target_temperature_label.setText(f"Target temperature: {value} °C")

    def set_spc_stop_armed(self, armed):
        with self.spc_stop_lock:
            if armed:
                self.spc_stop_armed.set()
            else:
                self.spc_stop_armed.clear()

    def request_spc_stop(self, reason):
        with self.spc_stop_lock:
            if self.spc_stop_armed.is_set() and not self.spc_stop_requested.is_set():
                self.spc_stop_reason = reason
                self.spc_stop_requested.set()

    def set_heater_open_loop(self) -> None:
        if self.heater_open_loop_enabled:
            self.stop_heat()
        elif not (self.device_started or self.controls_locked() or self.heater_stop_requested.is_set()):
            self.heater_open_loop_enabled = True
            self.clear_notice("Heater stopped")
        self.refresh_run_status()

    def controls_locked(self):
        return self.spc_stop_requested.is_set() or self.hardware_failed

    def stop_heat(self):
        self.device_started = False
        self.heater_open_loop_enabled = False
        self.heater_stop_requested.set()

    def toggle_stepper(self) -> None:
        if self.stepper_command_rpm > 0:
            self.stepper_command_rpm = 0.0
            self.stepper_stop_requested.set()
        elif not self.controls_locked() and not self.stepper_stop_requested.is_set():
            self.stepper_command_rpm = self.extrusion_motor_speed.value()
            self.clear_notice("Stepper stopped")
        self.refresh_run_status()

    def update_stepper_setpoint(self, rpm: float) -> None:
        if self.stepper_command_rpm > 0:
            self.stepper_command_rpm = rpm
            if rpm == 0:
                self.stepper_stop_requested.set()
        self.refresh_run_status()

    def stop_spooler(self):
        self.dc_motor_open_loop_enabled = False
        self.dc_motor_close_loop_enabled = False
        self.start_motor_calibration = False
        self.spooler_stop_requested.set()

    def set_dc_motor_open_loop(self) -> None:
        if self.dc_motor_open_loop_enabled:
            self.stop_spooler()
        elif not (self.dc_motor_close_loop_enabled or self.start_motor_calibration
                  or self.controls_locked() or self.spooler_stop_requested.is_set()):
            self.dc_motor_open_loop_enabled = True
            self.clear_notice("Spooler stopped")
        self.refresh_run_status()

    def set_motor_close_loop(self) -> None:
        if self.dc_motor_close_loop_enabled or self.dc_motor_open_loop_enabled or self.start_motor_calibration:
            self.stop_spooler()
        elif not self.controls_locked() and not self.spooler_stop_requested.is_set():
            self.dc_motor_close_loop_enabled = True
            self.clear_notice("Spooler stopped")
        self.refresh_run_status()

    def set_camera_feedback(self) -> None:
        self.camera_feedback_enabled = not self.camera_feedback_enabled
        self.fiber_camera.set_feedback(self.camera_feedback_enabled)
        self.camera_button.setText("Stop diameter feedback" if self.camera_feedback_enabled else "Start diameter feedback")
        self.refresh_run_status()

    def set_start_device(self) -> None:
        if self.device_started or self.heater_open_loop_enabled:
            self.stop_heat()
        elif not self.controls_locked() and not self.heater_stop_requested.is_set():
            self.device_started = True
            self.clear_notice("Heater stopped")
        self.refresh_run_status()

    def set_calibrate_camera(self) -> None:
        if self.fiber_camera.frame_available:
            self.fiber_camera.calibrate()
            self.refresh_run_status()

    def camera_calibration_result(self, message):
        self.refresh_run_status()
        QMessageBox.information(self.window, "Camera calibration", message)

    def set_download_csv(self) -> None:
        filename = self.csv_filename.text().strip()
        if not filename:
            QMessageBox.warning(self.window, "Export CSV", "Enter a file name.")
            return
        try:
            stem = filename.removesuffix(".csv")
            Database.generate_csv(stem)
        except OSError as error:
            QMessageBox.warning(self.window, "Export CSV", f"Could not save the file. {error}")
            return
        QMessageBox.information(self.window, "Export CSV", f"Saved to {Path(stem + '.csv').resolve()}")

    def show_message(self, title: str, message: str) -> None:
        self.notice_received.emit(title, message)

    def display_notice(self, title, message):
        self.notice = f"{title} · {message}"
        self.refresh_run_status()

    def clear_notice(self, title):
        if self.notice.startswith(title):
            self.notice = ""

    class Plot(FigureCanvas):
        sample_received = pyqtSignal(float, float, float)

        def __init__(self, title: str, y_label: str) -> None:
            self.figure = Figure(layout=LiveChartLayout())
            self.axes = self.figure.add_subplot(111)
            super(UserInterface.Plot, self).__init__(self.figure)
            self.axes.set_title(title, loc="center", fontsize=11, color="#203a46")
            self.axes.grid(axis="y", color="#d9e4e4", linewidth=0.7)
            self.axes.spines[["top", "right"]].set_visible(False)
            self.axes.set_xlabel("Time (s)")
            self.axes.set_ylabel(y_label)
            self.progress_line, = self.axes.plot([], [], lw=2, color="#11756b", label=title)
            self.setpoint_line, = self.axes.plot([], [], lw=1.4, color="#a75a31", linestyle="--", label="Target")
            self.legend = self.axes.legend(loc="upper right", fontsize=8, framealpha=0.9)
            self.value_legend_text = self.legend.get_texts()[0]
            self.live_artists = (self.progress_line, self.setpoint_line, self.legend)
            for artist in self.live_artists:
                artist.set_animated(True)
            self.background = None
            self.extent = None
            self.axes_fitted = False
            self.mpl_connect("draw_event", self.capture_background)
            self.mpl_connect("resize_event", self.invalidate_background)
            self.x_data = []
            self.y_data = []
            self.setpoint_data = []
            self.last_sample_at = None
            self.sample_observer = None
            self.chart_dirty = False
            self.render_timer = QTimer(self)
            self.render_timer.setInterval(250)
            self.render_timer.timeout.connect(self.render_pending)
            self.sample_received.connect(self.append_sample, Qt.QueuedConnection)

        def update_plot(self, x: float, y: float, setpoint: float) -> None:
            self.sample_received.emit(x, y, setpoint)
            if self.sample_observer is not None:
                self.sample_observer(x, y, setpoint)

        def append_sample(self, x: float, y: float, setpoint: float) -> None:
            self.last_sample_at = monotonic()
            self.x_data.append(x)
            self.y_data.append(y)
            self.setpoint_data.append(setpoint)
            levels = [v for v in (y, setpoint) if isfinite(v)]
            if isfinite(x) and levels:
                if self.extent is None:
                    self.extent = (x, x, min(levels), max(levels))
                else:
                    x0, x1, y0, y1 = self.extent
                    self.extent = (min(x0, x), max(x1, x), min(y0, *levels), max(y1, *levels))
            self.chart_dirty = True

        def invalidate_background(self, event):
            self.background = None

        def capture_background(self, event):
            self.background = self.copy_from_bbox(self.axes.bbox)
            for artist in self.live_artists:
                self.axes.draw_artist(artist)

        def fit_axes(self):
            if self.extent is None:
                return
            x0, x1, y0, y1 = self.extent
            left, right = self.axes.get_xlim()
            low, high = self.axes.get_ylim()
            if x0 < left or x1 >= right or not self.axes_fitted:
                pad = min(60, max(2, (x1 - x0) * 0.1))
                self.axes.set_xlim(x0, x1 + pad)
                self.background = None
            if y0 <= low or y1 >= high or not self.axes_fitted:
                pad = max((y1 - y0) * 0.1, max(abs(y0), abs(y1)) * 0.01, 0.001)
                self.axes.set_ylim(y0 - pad, y1 + pad)
                self.background = None
            self.axes_fitted = True

        def showEvent(self, event):
            super().showEvent(event)
            self.render_pending()
            self.render_timer.start()

        def hideEvent(self, event):
            self.render_timer.stop()
            super().hideEvent(event)

        def render_pending(self):
            if not self.chart_dirty or not self.isVisible():
                return
            self.chart_dirty = False
            label = f"{self.axes.get_title()}: {self.y_data[-1]:.2f}"
            self.progress_line.set_label(label)
            self.value_legend_text.set_text(label)
            self.progress_line.set_data(self.x_data, self.y_data)
            self.setpoint_line.set_data(self.x_data, self.setpoint_data)
            self.fit_axes()
            if self.background is None:
                self.draw_idle()
            else:
                self.restore_region(self.background)
                for artist in self.live_artists:
                    self.axes.draw_artist(artist)
                self.blit(self.axes.bbox)

    def start_gui(self) -> None:
        self.fiber_camera.start_capture()
        self.app.aboutToQuit.connect(self.fiber_camera.stop_requested.set)
        timer = QTimer(self.window)
        timer.timeout.connect(self.fiber_camera.camera_loop)
        timer.start(200)
        screen = self.app.primaryScreen().geometry()
        if screen.width() <= 800 and screen.height() <= 480:
            self.window.showFullScreen()
        else:
            self.window.show()
        self.app.exec_()


class SPCPanel(QWidget):
    """Show the live trend or target-centered X and moving-range charts."""

    point_received = pyqtSignal(object)

    def __init__(self, trend, unit, request_stop, positive_only=False):
        super().__init__()
        self.model = SPC()
        self.model_lock = Lock()
        self.baseline_version = 0
        self.unit = unit
        self.channel = trend.axes.get_title()
        self.positive_only = positive_only
        self.request_stop = request_stop
        self.points = deque(maxlen=120)
        self.last_signal = ""
        self.chart_dirty = False
        self.display_limits = None
        self.plotted_target = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.switch = QPushButton("Show SPC")
        self.switch.setCheckable(True)
        self.status = QLabel(f"SPC baseline 0/{BASELINE_SIZE}")
        self.status.setWordWrap(True)
        row.addWidget(self.switch)
        row.addWidget(self.status, 1)
        reset = QPushButton("New baseline")
        reset.clicked.connect(self.reset_baseline)
        row.addWidget(reset)
        layout.addLayout(row)
        self.signal_label = QLabel()
        self.signal_label.setWordWrap(True)
        self.signal_label.setStyleSheet("color: #a12620;")
        layout.addWidget(self.signal_label)

        figure = Figure(layout=LiveChartLayout())
        self.canvas = FigureCanvas(figure)
        self.x_axes, self.mr_axes = figure.subplots(2, 1, sharex=True)
        self.x_axes.set_ylabel(f"X ({unit})", fontsize=9)
        self.mr_axes.set_ylabel(f"MR ({unit})", fontsize=9)
        self.mr_axes.set_xlabel("Time (s)", fontsize=9)
        self.artists = []
        for axes in (self.x_axes, self.mr_axes):
            axes.tick_params(labelsize=8)
            axes.grid(alpha=0.2)
            line, = axes.plot([], [], color="#11756b", marker=".", markersize=3)
            signals, = axes.plot([], [], "o", color="#b3261e", markersize=5)
            limits = [axes.axhline(color=color, linestyle=style, visible=False)
                      for color, style in (("#64748b", "-"), ("#b3261e", "--"), ("#b3261e", "--"))]
            self.artists.append((line, signals, limits))

        self.views = QStackedWidget()
        self.views.addWidget(trend)
        self.views.addWidget(self.canvas)
        layout.addWidget(self.views, 1)
        self.switch.toggled.connect(self.show_spc)
        self.point_received.connect(self.display_point, Qt.QueuedConnection)
        trend.sample_observer = self.record_point
        self.render_timer = QTimer(self)
        self.render_timer.timeout.connect(self.draw_spc)
        self.render_timer.start(250)

    def record_point(self, timestamp, value, target):
        # Called by the measurement producer before the GUI draws the sample.
        if self.positive_only and value <= 0:
            value = nan
        with self.model_lock:
            moving_range, rules, high_range = self.model.record(value, target)
            limits = self.model.limits
            if 1 in rules:
                self.request_stop(
                    f"{self.channel} {value:.4g} {self.unit} outside "
                    f"{limits.lower:.4g}–{limits.upper:.4g}"
                )
            self.point_received.emit((
                self.baseline_version, timestamp, value, target, moving_range,
                rules, high_range, len(self.model.baseline), limits,
            ))

    def reset_baseline(self):
        with self.model_lock:
            self.baseline_version += 1
            self.model.reset()
        self.points.clear()
        self.last_signal = ""
        self.display_limits = None
        self.chart_dirty = True
        self.status.setText(f"SPC baseline 0/{BASELINE_SIZE}")
        self.status.setToolTip("")
        self.signal_label.clear()
        self.draw_spc()

    def show_spc(self, enabled):
        self.switch.setText("Show trend" if enabled else "Show SPC")
        self.views.setCurrentIndex(int(enabled))
        if enabled:
            self.draw_spc()

    def display_point(self, sample):
        version, timestamp, value, target, moving_range, rules, high_range, count, limits = sample
        if version != self.baseline_version:
            return
        if target != self.plotted_target:
            self.points.clear()
            self.last_signal = ""
            self.plotted_target = target
        self.display_limits = limits
        self.points.append((timestamp, value, moving_range, rules, high_range))
        self.chart_dirty = True

        if rules or high_range:
            events = [f"R{rule} {RULE_NAMES[rule - 1]}" for rule in rules]
            if high_range:
                events.append("MR above UCL")
            self.last_signal = f"Last signal at {timestamp:.1f} s · " + ", ".join(events)

        if limits is None:
            text = f"SPC baseline {count}/{BASELINE_SIZE}"
        elif limits.sigma == 0:
            text = f"SPC baseline has zero moving variation · RMS from target {limits.target_rms:.4g} {self.unit}"
        else:
            text = (
                f"X LCL {limits.lower:.4g} · UCL {limits.upper:.4g} · "
                f"SD {limits.sample_sd:.4g} · RMS from target {limits.target_rms:.4g} {self.unit}"
            )
        if not isfinite(value):
            text += " · Measurement unavailable"
        self.status.setText(text)
        self.status.setToolTip(self.last_signal or text)
        self.signal_label.setText(self.last_signal)

    def draw_spc(self):
        if not self.canvas.isVisible() or not getattr(self, "chart_dirty", False):
            return
        self.chart_dirty = False
        limits = self.display_limits
        x_limits = (limits.target, limits.lower, limits.upper) if limits and limits.sigma else ()
        mr_limits = (limits.mean_range, 0, limits.range_upper) if limits and limits.sigma else ()
        for axes, artists, data_index, signal_index, limit_values in zip(
            (self.x_axes, self.mr_axes), self.artists, (1, 2), (3, 4), (x_limits, mr_limits)
        ):
            line, signals, limit_lines = artists
            x = [point[0] for point in self.points]
            y = [point[data_index] if point[data_index] is not None else nan for point in self.points]
            flagged = [(point[0], point[data_index]) for point in self.points if point[signal_index]]
            line.set_data(x, y)
            signals.set_data([point[0] for point in flagged], [point[1] for point in flagged])
            for index, limit_line in enumerate(limit_lines):
                limit_line.set_visible(bool(limit_values))
                if limit_values:
                    level = limit_values[index]
                    limit_line.set_ydata((level, level))
            axes.relim(visible_only=True)
            axes.autoscale_view()
        self.canvas.draw_idle()
