"""File to control the spooling process"""
import math
import time
import numpy as np
import RPi.GPIO as GPIO
import spidev 

from database import Database
from user_interface import UserInterface


class Spooler:
    """DC Motor Controller for the spooling process"""
    SLAVE_SELECT_ENC = 1
    PWM_PIN = 5
    
    PULSES_PER_REVOLUTION = 4704  # Updated for the new encoder 4*12*98
    READINGS_TO_AVERAGE = 10
    SAMPLE_TIME = 0.1
    # At low speed, average over the nominal time for 16 quadrature counts.
    FEEDBACK_COUNTS = 16
    MIN_FILTER_TIME = 0.2
    MAX_FILTER_TIME = 1.0
    MIN_CALIBRATION_DUTY = 20
    CALIBRATION_SETTLE_TIME = 2.0
    DIAMETER_PREFORM = 7
    DIAMETER_SPOOL = 15.2

    def __init__(self, gui: UserInterface) -> None:
        self.gui = gui
        self.pwm = None
        self.slope = Database.get_calibration_data("motor_slope")
        self.intercept = Database.get_calibration_data("motor_intercept")
        self.motor_calibration = (math.isfinite(self.slope) and self.slope > 0
                                  and math.isfinite(self.intercept) and self.intercept != -1)
        self.calibration_sequence = None
        
        # Initialize GPIO
        GPIO.setmode(GPIO.BCM)
        GPIO.setup(Spooler.SLAVE_SELECT_ENC, GPIO.OUT, initial=GPIO.HIGH)
        GPIO.setup(Spooler.PWM_PIN, GPIO.OUT, initial=GPIO.LOW)

        self.encoder_error = None
        try:
            self.initialize_encoder()
        except (OSError, RuntimeError) as error:
            self.encoder_error = f"Encoder setup failed: {error}. Spooler drive is off."
            self.gui.show_message("Spooler unavailable", self.encoder_error)
            print(self.encoder_error, flush=True)
        
        # Control parameters
        self.previous_time = None
        self.integral_diameter = 0.0
        self.previous_error_diameter = 0.0
        self.previous_position = 0
        self.integral_duty = 0.0
        self.feedback_rpm = None
        self.motion_check_time = None

    def initialize_encoder(self) -> None:
        """Set and verify the LS7366R counting mode at every startup."""
        self.spi = spidev.SpiDev()
        self.spi.open(0, 0)
        self.transfer_encoder([0x88, 0x03])  # MDR0: x4 quadrature.
        self.transfer_encoder([0x90, 0x00])  # MDR1: four-byte counter, counting enabled.
        mdr0 = self.transfer_encoder([0x48, 0])[1]
        mdr1 = self.transfer_encoder([0x50, 0])[1]
        if (mdr0, mdr1) != (0x03, 0x00):
            raise RuntimeError(f"expected MDR0=0x03, MDR1=0x00, read MDR0=0x{mdr0:02X}, MDR1=0x{mdr1:02X}")
        self.clear_encoder_count()
        print(f"Spooler encoder counting enabled (MDR0=0x{mdr0:02X}, MDR1=0x{mdr1:02X})", flush=True)

    def transfer_encoder(self, data):
        """Select only the encoder. The thermistor ADC shares this SPI bus."""
        previous_no_cs = self.spi.no_cs
        self.spi.no_cs = True
        try:
            GPIO.output(self.SLAVE_SELECT_ENC, GPIO.LOW)
            return self.spi.xfer2(data, 50000)
        finally:
            try:
                GPIO.output(self.SLAVE_SELECT_ENC, GPIO.HIGH)
            finally:
                self.spi.no_cs = previous_no_cs

    def clear_encoder_count(self) -> None:
        """Clear the LS7366R count register."""
        self.transfer_encoder([0x20])

    def read_encoder(self) -> int:
        """Read all four position bytes in one transaction."""
        if self.encoder_error:
            raise RuntimeError(self.encoder_error)
        response = self.transfer_encoder([0x60, 0, 0, 0, 0])
        return int.from_bytes(response[1:], byteorder="big")

    def start(self, frequency: float, duty_cycle: float) -> None:
        """Start the DC Motor PWM"""
        if duty_cycle and self.encoder_error:
            raise RuntimeError(self.encoder_error)
        self.pwm = GPIO.PWM(Spooler.PWM_PIN, frequency)
        self.pwm.start(duty_cycle)

    def stop(self) -> None:
        """Stop the DC Motor PWM"""
        try:
            self.cancel_calibration()
        finally:
            if self.pwm:
                self.pwm.stop()

    def update_duty_cycle(self, duty_cycle: float) -> None:
        """Update the DC Motor PWM duty cycle"""
        if duty_cycle and self.encoder_error:
            raise RuntimeError(self.encoder_error)
        self.pwm.ChangeDutyCycle(duty_cycle)

    def idle(self) -> None:
        """Remove drive and discard the previous run's speed-control history."""
        self.update_duty_cycle(0)
        self.previous_time = None
        self.integral_duty = 0.0
        self.feedback_rpm = None
        self.motion_check_time = None

    def _sample_due(self, current_time: float) -> bool:
        if self.previous_time is None:
            # Measure speed from restart, excluding idle time and coasting.
            self.previous_position = self.read_encoder()
            self.previous_time = current_time
            return False
        return current_time - self.previous_time >= Spooler.SAMPLE_TIME

    def encoder_rpm(self, start, end, dt):
        # Decode the signed change across the 32-bit encoder's rollover.
        delta = ((end - start + 2**31) % 2**32) - 2**31
        return -delta * 60 / (Spooler.PULSES_PER_REVOLUTION * dt)

    def get_average_diameter(self) -> float:
        """Get the average diameter of the fiber"""
        if len(Database.diameter_readings) < Spooler.READINGS_TO_AVERAGE:
            return (sum(Database.diameter_readings) /
                    len(Database.diameter_readings))
        else:
            return (sum(Database.diameter_readings[-Spooler.READINGS_TO_AVERAGE:])
                    / Spooler.READINGS_TO_AVERAGE)

    def diameter_to_rpm(self, diameter: float) -> float: #old code but reading it right now why stepper?
        """Convert the fiber diameter to RPM of the spooling motor"""
        stepper_rpm = self.gui.control_values["extrusion_motor_speed"]
        return 25/28 * 11 * stepper_rpm * (Spooler.DIAMETER_PREFORM**2 /
                                        (Spooler.DIAMETER_SPOOL * diameter**2))

    def rpm_to_duty_cycle(self, rpm: float) -> float:
        """Convert the RPM to duty cycle"""
        return self.slope * rpm + self.intercept

    def feedback_speed(self, raw_rpm, target, dt):
        """Estimate speed from signed encoder motion using elapsed time."""
        tau = self.MAX_FILTER_TIME
        if target > 0:
            count_time = self.FEEDBACK_COUNTS * 60 / (self.PULSES_PER_REVOLUTION * target)
            tau = max(self.MIN_FILTER_TIME, min(self.MAX_FILTER_TIME, count_time))
        previous = self.feedback_rpm
        if previous is None:
            self.feedback_rpm = raw_rpm
            return self.feedback_rpm, 0.0
        self.feedback_rpm += -math.expm1(-dt / tau) * (raw_rpm - previous)
        return self.feedback_rpm, (self.feedback_rpm - previous) / dt

    def speed_loop_duty(self, target, measured, acceleration, dt, kp, ki, kd):
        error = target - measured
        feedforward = max(0.0, min(100.0, self.rpm_to_duty_cycle(target)))
        base = feedforward + self.slope * (kp * error - kd * acceleration)
        old = self.integral_duty if ki else 0.0
        candidate = max(-feedforward, min(100 - feedforward, old + self.slope * ki * error * dt))
        # At a drive limit, unwind existing bias but do not accumulate more in that direction.
        if base + candidate < 0 and error < 0:
            candidate = min(old, max(0.0, candidate))
        elif base + candidate > 100 and error > 0:
            candidate = max(old, min(0.0, candidate))
        self.integral_duty = max(-feedforward, min(100 - feedforward, candidate))
        return max(0.0, min(100.0, base + self.integral_duty))

    def check_motor_motion(self, now, position, duty):
        """Check net forward counts when drive reaches the calibration range."""
        if duty < self.MIN_CALIBRATION_DUTY:
            self.motion_check_time = None
            return
        if self.motion_check_time is not None:
            elapsed = now - self.motion_check_time
            if self.encoder_rpm(self.motion_check_position, position, elapsed) <= 0:
                if elapsed >= self.CALIBRATION_SETTLE_TIME:
                    raise ValueError("No forward encoder movement. Check the spool and encoder before restarting.")
                return
        self.motion_check_time = now
        self.motion_check_position = position
    
    def dc_motor_close_loop_control(self, current_time: float) -> None:
        """Closed loop control of the DC motor using PID"""
        try:
            if self.gui.control_values["motor_setpoint"] <= 0:
                self.update_duty_cycle(0)
                self.integral_duty = 0.0
                self.motion_check_time = None
            if not self._sample_due(current_time):
                return
            if not self.motor_calibration:
                raise ValueError("Check spooler calibration before starting the speed loop.")
            # Read current position and calculate RPM
            current_position = self.read_encoder()
            delta_time = current_time - self.previous_time
            current_rpm = self.encoder_rpm(self.previous_position, current_position, delta_time)
            if abs(current_rpm) > 65:
                raise ValueError(f"Encoder reported {current_rpm:.1f} RPM outside the feedback range.")
            
            # Update previous values
            self.previous_position = current_position
            self.previous_time = current_time
            
            # Get setpoint and PID parameters from GUI
            controls = self.gui.control_values
            setpoint_rpm = controls["motor_setpoint"]
            motor_kp = controls["motor_kp"]
            motor_ki = controls["motor_ki"]
            motor_kd = controls["motor_kd"]
            
            feedback_rpm, acceleration = self.feedback_speed(current_rpm, setpoint_rpm, delta_time)
            output_duty_cycle = 0.0
            if setpoint_rpm > 0:
                output_duty_cycle = self.speed_loop_duty(
                    setpoint_rpm, feedback_rpm, acceleration, delta_time, motor_kp, motor_ki, motor_kd)
            if (not self.gui.dc_motor_close_loop_enabled or self.gui.spc_stop_requested.is_set()
                    or self.gui.control_values["motor_setpoint"] <= 0):
                self.integral_duty = 0.0
                output_duty_cycle = 0.0

            self.check_motor_motion(current_time, current_position, output_duty_cycle)
            self.update_duty_cycle(output_duty_cycle)
            
            # Update plots
            self.gui.motor_plot.update_plot(current_time, feedback_rpm, setpoint_rpm)
            
            # Store data
            Database.spooler_timestamps.append(current_time)
            Database.spooler_delta_time.append(delta_time)
            Database.spooler_feedback_rpm.append(feedback_rpm)
            Database.spooler_readings.append(current_rpm)
            Database.spooler_setpoint.append(setpoint_rpm)
            Database.spooler_dutycycle.append(output_duty_cycle)
            Database.spooler_kp.append(motor_kp)
            Database.spooler_ki.append(motor_ki)
            Database.spooler_kd.append(motor_kd)
            
        except Exception as e:
            self.gui.dc_motor_close_loop_enabled = False
            self.idle()
            self.gui.show_message("Spooler stopped", str(e))


    
    def calibration_steps(self):
        """Yield settling and measurement intervals so other controls keep running."""
        rpm_values = []
        duty_cycles = []
        num_samples = 5

        try:
            for duty_cycle in range(self.MIN_CALIBRATION_DUTY, 101, 10):
                rpm_samples = []
                for _ in range(num_samples):
                    self.update_duty_cycle(duty_cycle)
                    yield self.CALIBRATION_SETTLE_TIME
                    
                    # Measure RPM
                    start_time = time.perf_counter()
                    start_position = self.read_encoder()
                    yield Spooler.SAMPLE_TIME
                    end_time = time.perf_counter()
                    end_position = self.read_encoder()
                    
                    delta_time = end_time - start_time
                    rpm = self.encoder_rpm(start_position, end_position, delta_time)
                    
                    rpm_samples.append(rpm)
                avg_rpm = sum(rpm_samples) / num_samples
                duty_cycles.append(duty_cycle)
                rpm_values.append(avg_rpm)
                print(f"Duty Cycle: {duty_cycle}% -> Avg RPM: {avg_rpm:.2f}")

            # Fit a curve to the data
            if max(rpm_values) <= min(rpm_values):
                raise ValueError("Encoder speed did not change during calibration.")
            slope, intercept = np.polyfit(rpm_values, duty_cycles, 1)
            if not math.isfinite(slope) or slope <= 0 or not math.isfinite(intercept):
                raise ValueError("Check encoder direction and calibration readings.")
            self.slope, self.intercept = slope, intercept
            Database.update_calibration_data("motor_slope", str(self.slope))
            Database.update_calibration_data("motor_intercept", str(self.intercept))
            self.motor_calibration = True
            self.gui.show_message("Spooler calibration", "Calibration saved.")
        finally:
            self.idle()

    def advance_calibration(self, now):
        if self.calibration_sequence is None:
            self.calibration_sequence = self.calibration_steps()
            self.next_calibration_at = now
        if now >= self.next_calibration_at:
            try:
                self.next_calibration_at = now + next(self.calibration_sequence)
            except StopIteration:
                self.cancel_calibration()
            except Exception as error:
                self.cancel_calibration()
                self.gui.show_message("Spooler calibration stopped", str(error))

    def cancel_calibration(self):
        if self.calibration_sequence is not None:
            self.calibration_sequence.close()
            self.calibration_sequence = None
        self.gui.start_motor_calibration = False
        

    def dc_motor_open_loop_control(self, current_time: float) -> None:
        """Open loop control of the DC motor using PWM"""
        try:
            if not self._sample_due(current_time):
                return
            pwm_value = self.gui.control_values["dc_motor_pwm"]
            delta_time = current_time - self.previous_time
            self.previous_time = current_time
            
            # Measure current RPM
            current_position = self.read_encoder()
            current_rpm = self.encoder_rpm(self.previous_position, current_position, delta_time)
            
            #update previous values
            self.previous_position = current_position
            self.previous_time = current_time
            
            # Limit RPM to 0-60 range
            current_rpm = max(min(current_rpm, 60), 0)
            
            if not self.gui.dc_motor_open_loop_enabled or self.gui.spc_stop_requested.is_set():
                pwm_value = 0
            self.update_duty_cycle(pwm_value)
            
            # Update plot
            self.gui.motor_plot.update_plot(current_time, current_rpm, 0)
            
            # Store data
            Database.spooler_timestamps.append(current_time)
            Database.spooler_delta_time.append(delta_time)
            Database.spooler_feedback_rpm.append("")
            Database.spooler_setpoint.append(0)
            Database.spooler_readings.append(current_rpm)
            Database.spooler_dutycycle.append(pwm_value)
            Database.spooler_kp.append("")
            Database.spooler_ki.append("")
            Database.spooler_kd.append("")
            
        except Exception as e:
            self.gui.dc_motor_open_loop_enabled = False
            self.idle()
            self.gui.show_message("Spooler stopped", str(e))

    # def motor_control_loop(self, current_time: float) -> None:
    #     """Closed loop control of the DC motor for desired diameter"""
    #     if current_time - self.previous_time <= Spooler.SAMPLE_TIME:
    #         return
    #     try:
    #         if not self.motor_calibration:
    #             self.gui.show_message("Motor calibration data not found",
    #                                 "Please calibrate the motor.")
    #             self.motor_calibration = True
            
    #         # Read current position and calculate RPM    new check
    #         current_position = self.read_encoder()
    #         delta_time = current_time - self.previous_time
    #         delta_position = current_position - self.previous_position
    #         current_rpm = (delta_position / Spooler.PULSES_PER_REVOLUTION) * (60 / delta_time)
            
    #         #update previous values
    #         self.previous_position = current_position
    #         self.previous_time = current_time
            
    #         target_diameter = self.gui.target_diameter.value()
    #         current_diameter = self.get_average_diameter()

    #         #diameter_ku = self.gui.diameter_gain.value()
    #         #diameter_tu = self.gui.diameter_oscilation_period.value()
    #         #diameter_kp = 0.6 * diameter_ku
    #         #diameter_ti = diameter_tu / 2
    #         #diameter_td = diameter_tu / 8
    #         #diameter_ki = diameter_kp / diameter_ti
    #         #diameter_kd = diameter_kp * diameter_td

    #         #motor_ku = self.gui.motor_gain.value()
    #         #motor_tu = self.gui.motor_oscilation_period.value()
    #         #motor_kp = 0.6 * motor_ku
    #         #motor_ti = motor_tu / 2
    #         #motor_td = motor_tu / 8
    #         #motor_ki = motor_kp / motor_ti
    #         #motor_kd = motor_kp * motor_td
            
    #         #intragated control old check it

    #         error = target_diameter - current_diameter
    #         self.integral_diameter += error * delta_time
    #         self.integral_diameter = max(min(self.integral_diameter, 0.5), -0.5)
    #         derivative = (error - self.previous_error_diameter) / delta_time
    #         self.previous_error_diameter = error
    #         output = (diameter_kp * error + diameter_ki * self.integral_diameter
    #                   + diameter_kd * derivative)
    #         setpoint_rpm = self.diameter_to_rpm(target_diameter)
    #         setpoint_rpm = max(min(setpoint_rpm, 0), 60)

    #         # Control the motor old cheeck it
             
    #         error = setpoint_rpm - current_rpm
    #         self.integral_motor += error * delta_time
    #         self.integral_motor = max(min(self.integral_motor, 100), -100)
    #         derivative = (error - self.previous_error_motor) / delta_time
    #         self.previous_error_motor = error
    #         output = (motor_kp * error + motor_ki * self.integral_motor +
    #                     motor_kd * derivative)
    #         output_duty_cycle = self.rpm_to_duty_cycle(output) 
    #         output_duty_cycle = max(min(output_duty_cycle, 100), 0)
    #         self.update_duty_cycle(output_duty_cycle)

    #         # Update plots
    #         self.gui.motor_plot.update_plot(current_time, current_rpm,
    #                                         setpoint_rpm)
    #         self.gui.diameter_plot.update_plot(current_time, current_diameter,target_diameter)


    #         # Add data to the database
    #         Database.spooler_timestamps.append(current_time)
    #         Database.spooler_delta_time.append(delta_time)
    #     except Exception as e:
    #         print(f"Error in motor control loop: {e}")
    #         self.gui.show_message("Error", "Error in motor control loop",
    #                               "Please restart the program.")
