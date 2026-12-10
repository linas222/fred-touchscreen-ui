"""Module to process video from camera to obtain the fiber diameter and display it"""
import time
import sys
from threading import Event, Lock, Thread
import cv2
import numpy as np
from typing import Tuple
from PyQt5.QtWidgets import QWidget, QLabel, QDoubleSpinBox, QSizePolicy
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtCore import Qt, pyqtSignal

from database import Database
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from user_interface import UserInterface

class FiberCamera(QWidget):
    """Process video from camera to obtain the fiber diameter and display it"""
    use_binary_for_edges = True
    calibration_finished = pyqtSignal(str)

    def __init__(self, target_diameter: QDoubleSpinBox, gui: 'UserInterface') -> None:
        super().__init__()
        self.raw_image = QLabel()
        self.canny_image = QLabel()
        self.processed_image = QLabel()
        for preview in (self.raw_image, self.canny_image, self.processed_image):
            preview.setAlignment(Qt.AlignCenter)
            preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            preview.setText("Waiting for camera")
        self.target_diameter = target_diameter
        self.gui = gui
        self.diameter_coefficient = Database.get_calibration_data("diameter_coefficient")
        self.previous_time = None
        self.frame_available = None
        self.last_frame_at = None
        self.stop_requested = Event()
        self.calibration_requested = Event()
        self.lock = Lock()
        self.feedback_enabled = False
        self.feedback_generation = 0
        self.measurement = None
        self.preview_requested = False
        self.preview = None
        self.worker = None

        # Live filter toggles (default: enabled)
        self.erode_enabled = True
        self.dilate_enabled = True
        self.gaussian_enabled = True
        self.binary_enabled = True
        self.canny_lower = 100
        self.canny_upper = 250
        self.hough_threshold = 30

    def start_capture(self):
        if self.worker is None:
            self.worker = Thread(target=self.capture_loop, name="FrED camera", daemon=True)
            self.worker.start()

    def set_feedback(self, enabled):
        with self.lock:
            self.feedback_enabled = enabled
            self.feedback_generation += 1
            self.measurement = None
            self.previous_time = None

    @staticmethod
    def detect_lines(edges, threshold):
        return cv2.HoughLinesP(edges, 1, np.pi / 180, threshold, minLineLength=30, maxLineGap=100)

    def capture_loop(self):
        """This worker owns the device. Neither the GUI nor the outputs wait for a frame."""
        capture = None
        widths = []
        try:
            while not self.stop_requested.is_set():
                with self.lock:
                    measure = self.feedback_enabled and self.measurement is None
                    generation = self.feedback_generation
                preview = self.preview_requested
                try:
                    if capture is None:
                        capture = cv2.VideoCapture(0)
                    success, frame = capture.read()
                    if not success:
                        raise ValueError("Camera unavailable")
                    self.last_frame_at = time.monotonic()
                    self.frame_available = True
                    if preview or measure or self.calibration_requested.is_set():
                        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                        if self.calibration_requested.is_set():
                            edges, _ = self.get_edges(rgb)
                            widths.append(self.get_fiber_diameter_in_pixels(self.detect_lines(edges, 30)))
                            if len(widths) == 50:
                                valid = [width for width in widths if width > 0]
                                if valid:
                                    coefficient = 0.94 / (sum(valid) / len(valid))
                                    Database.update_calibration_data("diameter_coefficient", str(coefficient))
                                    self.diameter_coefficient = coefficient
                                self.finish_calibration("Calibration saved." if valid else "No measurable wire detected.")
                                widths.clear()
                        if preview or measure:
                            height = rgb.shape[0]
                            crop = rgb[height // 4:3 * height // 4]
                            edges, binary = self.get_edges(crop)
                            lines = self.detect_lines(edges, 30) if measure else None
                            if measure:
                                diameter = self.get_fiber_diameter(lines)
                                target = self.gui.control_values["target_diameter"]
                                with self.lock:
                                    if generation == self.feedback_generation:
                                        self.measurement = (diameter, target)
                            if preview:
                                if not measure or self.hough_threshold != 30:
                                    lines = self.detect_lines(edges, self.hough_threshold)
                                self.preview = (self.plot_lines(crop, lines), binary)
                except Exception as error:
                    self.frame_available = False
                    self.preview = None
                    if self.calibration_requested.is_set():
                        widths.clear()
                        self.finish_calibration(str(error))
                    if capture is not None:
                        capture.release()
                        capture = None
                    self.stop_requested.wait(2)
                    continue
                self.stop_requested.wait(0.05 if self.feedback_enabled or self.calibration_requested.is_set() else 0.2)
        finally:
            if capture is not None:
                capture.release()

    def camera_loop(self):
        self.preview_requested = self.raw_image.isVisible() or self.processed_image.isVisible()
        if not self.preview_requested:
            return
        preview = self.preview
        if self.frame_available is False:
            self.raw_image.setText("Camera unavailable")
            self.processed_image.setText("Camera unavailable")
        elif preview is not None:
            if self.raw_image.isVisible():
                self.show_frame(self.raw_image, preview[0], QImage.Format_RGB888)
            else:
                self.show_frame(self.processed_image, preview[1], QImage.Format_Grayscale8)

    @staticmethod
    def show_frame(label: QLabel, frame: np.ndarray, image_format: QImage.Format) -> None:
        height, width = frame.shape[:2]
        image = QImage(frame.data, width, height, frame.strides[0], image_format)
        pixmap = QPixmap.fromImage(image)
        label.setPixmap(pixmap.scaled(label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def get_edges(self, frame: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """Filter the frame to enhance the edges, with live toggling of filters"""
        frame = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        kernel = np.ones((5, 5), np.uint8)
        if self.erode_enabled:
            frame = cv2.erode(frame, kernel, iterations=2)
        if self.dilate_enabled:
            frame = cv2.dilate(frame, kernel, iterations=2)
        if self.gaussian_enabled:
            frame = cv2.GaussianBlur(frame, (5, 5), 0)
        if self.binary_enabled:
            _, binary_frame = cv2.threshold(frame, 100, 255, cv2.THRESH_BINARY)
        else:
            binary_frame = frame.copy()

        if FiberCamera.use_binary_for_edges:
            edges = cv2.Canny(binary_frame, self.canny_lower, self.canny_upper, apertureSize=3)
        else:
            edges = cv2.Canny(frame, self.canny_lower, self.canny_upper, apertureSize=3)
        return edges, binary_frame

    def get_fiber_diameter(self, lines):
        return self.get_fiber_diameter_in_pixels(lines) * self.diameter_coefficient

    def get_fiber_diameter_in_pixels(self, lines):
        """Get the fiber diameter in pixels from the detected lines"""
        leftmost_min = sys.maxsize
        leftmost_max = 0
        rightmost_min = sys.maxsize
        rightmost_max = 0
        if lines is None or len(lines) <= 1:
            return 0
        for line in lines:
            x0, _, x1, _ = line[0]
            leftmost_min = min(leftmost_min, x0, x1)
            leftmost_max = max(leftmost_max, min(x0, x1))
            rightmost_min = min(rightmost_min, max(x0, x1))
            rightmost_max = max(rightmost_max, x0, x1)
        return (((leftmost_max - leftmost_min) + (rightmost_max - rightmost_min)) / 2)

    def plot_lines(self, frame, lines):
        """Plot the detected lines on the frame"""
        if lines is not None:
            for line in lines:
                x0, y0, x1, y1 = line[0]
                cv2.line(frame, (x0, y0), (x1, y1), (255, 0, 0), 2)
        return frame

    def calibrate(self):
        self.calibration_requested.set()

    def finish_calibration(self, message):
        self.calibration_requested.clear()
        self.calibration_finished.emit(message)

    def camera_feedback(self, current_time: float) -> None:
        """Consume one completed measurement on the hardware thread before its SPC check."""
        with self.lock:
            if self.measurement is None:
                return
            diameter, target = self.measurement
            self.measurement = None
            dt = 0 if self.previous_time is None else current_time - self.previous_time
            self.previous_time = current_time
        self.gui.diameter_plot.update_plot(current_time, diameter, target)
        Database.camera_timestamps.append(current_time)
        Database.diameter_delta_time.append(dt)
        Database.diameter_readings.append(diameter)
        Database.diameter_setpoint.append(target)
