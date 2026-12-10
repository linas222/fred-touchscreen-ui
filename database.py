"""Session measurement histories and FrED data export."""
import csv
import os
from bisect import bisect_right
from contextlib import suppress
from pathlib import Path
from stat import S_IMODE
from typing import NamedTuple
from uuid import uuid4

import yaml


class _CsvTable(NamedTuple):
    title: str
    columns: tuple
    count_field: str
    count_nonempty: bool = False


_CSV_TABLES = (
    _CsvTable("TEMPERATURE DATA", (
        ("Timestamp (s)", "temperature_timestamps"),
        ("dt (s)", "temperature_delta_time"),
        ("Temperature (C)", "temperature_readings"),
        ("Temperature filtered (C)", "temperature_filtered"),
        ("Temperature setpoint (C)", "temperature_setpoint"),
        ("Temperature Duty Cycle %", "temperature_dutycycle"),
        ("Temperature Kp", "temperature_kp"),
        ("Temperature Ki", "temperature_ki"),
        ("Temperature Kd", "temperature_kd"),
    ), "temperature_readings", True),
    _CsvTable("EXTRUDER MOTOR DATA", (
        ("Timestamp (s)", "extruder_motor_timestamps"),
        ("Extruder RPM", "extruder_motor_rpm"),
    ), "extruder_motor_timestamps"),
    _CsvTable("COOLING DATA", (
        ("Timestamp (s)", "fan_timestamps"),
        ("dt (s)", "fan_delta_time"),
        ("Fan Duty Cycle %", "fan_duty_cycle"),
    ), "fan_timestamps"),
    _CsvTable("DIAMETER DATA", (
        ("Timestamp (s)", "camera_timestamps"),
        ("dt (s)", "diameter_delta_time"),
        ("Diameter (mm)", "diameter_readings"),
        ("Diameter setpoint (mm)", "diameter_setpoint"),
    ), "diameter_readings"),
    _CsvTable("SPOOLER DATA", (
        ("Timestamp (s)", "spooler_timestamps"),
        ("dt (s)", "spooler_delta_time"),
        ("Spooler RPM", "spooler_readings"),
        ("Spooler setpoint (RPM)", "spooler_setpoint"),
        ("Spooler Duty Cycle %", "spooler_dutycycle"),
        ("Spooler Kp", "spooler_kp"),
        ("Spooler Ki", "spooler_ki"),
        ("Spooler Kd", "spooler_kd"),
        ("Spooler feedback RPM", "spooler_feedback_rpm"),
    ), "spooler_readings", True),
)


class Database():
    """Class to store the raw data and generate the CSV file"""
    time_readings = []
    
    temperature_timestamps = []  # For future temperature measurements
    temperature_delta_time = []
    temperature_readings = []
    temperature_filtered = []
    temperature_setpoint = []
    temperature_dutycycle = []
    temperature_kp = []
    temperature_ki = []
    temperature_kd = []

    extruder_motor_timestamps = []
    extruder_motor_rpm = []
    
    camera_timestamps = []  # Timestamps for diameter measurements
    diameter_delta_time = []
    diameter_readings = []
    diameter_setpoint = []

    spooler_timestamps = []  # For future spooler measurements
    spooler_delta_time = []
    spooler_readings = []
    spooler_feedback_rpm = []
    spooler_setpoint = []
    spooler_dutycycle = []
    spooler_kp = []
    spooler_ki = []
    spooler_kd = []

    fan_timestamps = []
    fan_delta_time = []
    fan_duty_cycle = []

    @classmethod
    def _export_rows(cls, table, after, through):
        # Columns grow only by appending. Freeze lengths before iterating on a writer thread.
        columns = [getattr(cls, field) for _, field in table.columns]
        lengths = [len(column) for column in columns]
        count_index = next(i for i, (_, field) in enumerate(table.columns) if field == table.count_field)
        count_column = columns[count_index]
        end = lengths[count_index]
        start = 0
        if after is not None or through is not None:
            timestamps = columns[0]
            end = min(end, lengths[0])
            if through is not None:
                end = bisect_right(timestamps, through, hi=end)
            if after is not None:
                start = bisect_right(timestamps, after, hi=end)
        elif table.count_nonempty:
            # Preserve the original manual export's count for partially populated histories.
            end = sum(count_column[i] != "" for i in range(end))
        time_columns = [i for i, (header, _) in enumerate(table.columns)
                        if header in ("Timestamp (s)", "dt (s)")]

        def rows():
            for i in range(start, end):
                row = [column[i] if i < length else "" for column, length in zip(columns, lengths)]
                for index in time_columns:
                    if row[index] != "":
                        row[index] = f"{row[index]:.3f}"
                yield row
        return rows()

    @classmethod
    def generate_csv(cls, filename: str, *, after=None, through=None) -> None:
        """Atomically export all channels for the session interval (after, through]."""
        destination = Path(f"{filename}.csv")
        sections = [(table, cls._export_rows(table, after, through)) for table in _CSV_TABLES]
        temporary = None
        try:
            try:
                previous_mode = S_IMODE(destination.stat().st_mode)
            except FileNotFoundError:
                previous_mode = None
            candidate = destination.parent / f".fred-csv-{uuid4().hex}"
            with candidate.open(mode="x", newline="", encoding="utf-8") as file:
                temporary = candidate
                if previous_mode is not None:
                    os.fchmod(file.fileno(), previous_mode)
                writer = csv.writer(file)
                for index, (table, rows) in enumerate(sections):
                    if index:
                        writer.writerows(((), ()))
                    writer.writerow((table.title,))
                    writer.writerow([header for header, _ in table.columns])
                    writer.writerows(rows)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, destination)
            temporary = None
            # Some removable filesystems support file sync but do not support directory sync.
            with suppress(OSError):
                directory = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        print(f"CSV file {destination} generated.")

    @staticmethod
    def get_calibration_data(field: str) -> float:
        """Get calibration data from the yaml file"""
        with open("calibration.yaml", "r", encoding="utf-8") as file:
            calibration_data = yaml.unsafe_load(file)
        return calibration_data[field]

    @staticmethod
    def update_calibration_data(field: str, value: str) -> None:
        """Update calibration data in the yaml file"""
        with open("calibration.yaml", "r") as file:
            calibration_data = yaml.unsafe_load(file)
        with open("calibration.yaml", "w") as file:
            calibration_data[field] = float(value)
            yaml.dump(calibration_data, file)

