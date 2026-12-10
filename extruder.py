"""File to control the extrusion process"""
import math
import RPi.GPIO as GPIO
import busio
import board
import digitalio
import adafruit_mcp3xxx.mcp3008 as MCP
from adafruit_mcp3xxx.analog_in import AnalogIn

from database import Database
from user_interface import UserInterface
from controller import PID, LowPassFilter

class Heater:
    """Class to control the heater via PWM"""

    def __init__(self, heater_pin: int) -> None:
        self.heater_pin = heater_pin

        GPIO.setup(self.heater_pin, GPIO.OUT)
        self.pwm = GPIO.PWM(self.heater_pin, 1)  # 1Hz frequency
        self.pwm.start(0)

    def set_duty_cycle(self, duty_cycle: float) -> None:
        """Set the duty cycle of the heater PWM"""
        if duty_cycle < 0:
            duty_cycle = 0
        elif duty_cycle > 100:
            duty_cycle = 100
        self.pwm.ChangeDutyCycle(duty_cycle)
    
    def stop(self) -> None:
        """Stop the Heater PWM"""
        if self.pwm:
            self.pwm.stop()


class StepperMotor:
    """Class to control the stepper motor"""
    STEPS_PER_REVOLUTION = 200

    def __init__(self, step_pin: int, direction_pin: int, M0_pin: int, M1_pin: int, M2_pin: int) -> None:
        self.step_pin = step_pin
        self.direction_pin = direction_pin
        self.M0_pin = M0_pin
        self.M1_pin = M1_pin
        self.M2_pin = M2_pin
        self.state = False  # PWM state: False = stopped, True = running
        self.current_rpm = 0.0

        GPIO.setup(self.step_pin, GPIO.OUT)
        self.pwm = GPIO.PWM(self.step_pin, 1)  # Initial frequency

        GPIO.setup(self.direction_pin, GPIO.OUT)
        self.set_direction(clockwise=True)

        GPIO.setup(self.M0_pin, GPIO.OUT)
        GPIO.output(self.M0_pin, False)
        GPIO.setup(self.M1_pin, GPIO.OUT)
        GPIO.output(self.M1_pin, False)
        GPIO.setup(self.M2_pin, GPIO.OUT)
        GPIO.output(self.M2_pin, False)
        self.pwm.start(0)

    def set_direction(self, clockwise: bool) -> None:
        """Set motor direction"""
        GPIO.output(self.direction_pin, not clockwise)

    def set_speed(self, rpm: float) -> None:
        """Set motor speed in RPM"""
        if rpm == self.current_rpm:
            return
        if rpm > 0:
            self.pwm.ChangeFrequency(rpm * self.STEPS_PER_REVOLUTION / 60)
            if not self.state:
                self.pwm.ChangeDutyCycle(50)
            self.state = True
        else:
            self.hold_stopped()
        self.current_rpm = rpm

    def hold_stopped(self):
        self.pwm.ChangeDutyCycle(0)
        self.state = False
        self.current_rpm = 0.0
        


class ThermistorVoltageError(ValueError):
    """ADC voltage outside the range usable for thermistor conversion."""


class Thermistor:
    """Constants and util functions for the thermistor"""
    REFERENCE_TEMPERATURE = 298.15 # K
    RESISTANCE_AT_REFERENCE = 100000 # Ω
    BETA_COEFFICIENT = 3977 # K
    VOLTAGE_SUPPLY = 3.3 # V
    RESISTOR = 100000 # Ω
    READINGS_TO_AVERAGE = 10

    def __init__(self, cs_pin: int = board.D8) -> None:
        """Initialize the SPI for thermistor temperature readings"""
        spi = busio.SPI(clock=board.SCK, MISO=board.MISO, MOSI=board.MOSI) #intialize SPI bus
        cs = digitalio.DigitalInOut(cs_pin) # Create the cs (chip select)
        mcp = MCP.MCP3008(spi, cs) # Create the mcp object
        self.channel_0 = AnalogIn(mcp, MCP.P0) # Create analog inputs connected to the input pins on the MCP3008

    def get_voltage(self) -> float:
        """Get the voltage from the thermistor"""
        return self.channel_0.voltage
     

    def get_temperature(self) -> float:
        """Get the average temperature from the voltage using Steinhart-Hart 
        equation"""
        voltage = self.get_voltage()
        if not 0.0001 <= voltage < self.VOLTAGE_SUPPLY:
            raise ThermistorVoltageError(f"Thermistor voltage out of range ({voltage:.4g} V). Check its connection.")
        
        resistance = ((self.VOLTAGE_SUPPLY - voltage) * self.RESISTOR )/ voltage
        ln = math.log(resistance / self.RESISTANCE_AT_REFERENCE)
        temperature = (1 / ((ln / self.BETA_COEFFICIENT) + (1 / self.REFERENCE_TEMPERATURE))) - 273.15

        return temperature


    def get_movavg_temperature(self, temperature) -> float:
        """Get the moving average temperature from the thermistor readings"""

        average_temperature = 0
        if len(Database.temperature_readings) > Thermistor.READINGS_TO_AVERAGE-1:
            # Get last constant readings
            average_temperature = ((sum(Database.temperature_readings
                                      [-Thermistor.READINGS_TO_AVERAGE+1:])+temperature) /
                                      Thermistor.READINGS_TO_AVERAGE)
        else:
            average_temperature = ((sum(Database.temperature_readings)+temperature) /
                                   (len(Database.temperature_readings)+1))
        
        return average_temperature
    

class Extruder:
    """Controller of the extrusion process: the heater and stepper motor"""
    HEATER_PIN = 6

    DIRECTION_PIN = 16
    STEP_PIN = 20
    M0_PIN = 17
    M1_PIN = 27
    M2_PIN = 22

    STEPS_PER_REVOLUTION = 200
    
    SAMPLE_TIME = 0.1
    SENSOR_FAULT_TIMEOUT = 2.0
    SENSOR_RECOVERY_TIME = 1.0
    SENSOR_RECOVERY_SPREAD = 5.0  # °C, peak to peak during automatic recovery
    MAX_OUTPUT = 100
    MIN_OUTPUT = 0

    def __init__(self, gui: UserInterface) -> None:
        self.gui = gui
        self.speed = 0.0
        self.duty_cycle = 0.0
        # self.channel_0 = None
        
        self.heater = Heater(Extruder.HEATER_PIN)
        self.thermistor = Thermistor()
        self.stepper_motor = StepperMotor(Extruder.STEP_PIN, Extruder.DIRECTION_PIN, Extruder.M0_PIN, Extruder.M1_PIN, Extruder.M2_PIN)

        # Control parameters
        self.previous_time = None
        self.temperature_mode = None
        self.sensor_fault_since = None
        self.recovery_since = None
        self.pid = PID(kp=0.0, ki=0.0, kd=0.0, dt=Extruder.SAMPLE_TIME, output_limits=(Extruder.MIN_OUTPUT, Extruder.MAX_OUTPUT), tau=0.0)
        self.lpf = LowPassFilter(tau=Extruder.SAMPLE_TIME*5, dt=Extruder.SAMPLE_TIME)

    def stepper_control_loop(self, current_time: float) -> None:
        """Apply the stepper RPM requested on the Run Status tab."""
        try:
            setpoint_rpm = 0.0 if self.gui.spc_stop_requested.is_set() else self.gui.stepper_command_rpm

            self.stepper_motor.set_speed(setpoint_rpm)

            Database.extruder_motor_timestamps.append(current_time)
            Database.extruder_motor_rpm.append(setpoint_rpm)

        except Exception as e:
            self.gui.stepper_command_rpm = 0.0
            self.stepper_motor.hold_stopped()
            self.gui.show_message("Stepper stopped", str(e))

    def idle_heater(self, force=False):
        if force or self.temperature_mode is not None:
            self.heater.set_duty_cycle(0)
            self.temperature_mode = None
            self.previous_time = None
            self.pid.reset()
            self.clear_sensor_check()

    def clear_sensor_check(self):
        self.sensor_fault_since = None
        self.recovery_since = None
        self.gui.heater_sensor_paused = False

    def sensor_recovered(self, now, dt, temperature):
        """Qualify fresh readings while heater duty remains zero."""
        if temperature > self.gui.control_values["target_temperature"]:
            self.recovery_since = None
            return False
        if self.recovery_since is None or dt > 2.5 * self.SAMPLE_TIME:
            self.recovery_since = now
            self.recovery_low = self.recovery_high = temperature
        self.recovery_low = min(self.recovery_low, temperature)
        self.recovery_high = max(self.recovery_high, temperature)
        if self.recovery_high - self.recovery_low > self.SENSOR_RECOVERY_SPREAD:
            self.recovery_since = None
            return False
        return now - self.recovery_since >= self.SENSOR_RECOVERY_TIME

    def sample_temperature(self, current_time, mode):
        first = self.temperature_mode != mode
        dt = self.SAMPLE_TIME if first else current_time - self.previous_time
        if not first and dt < self.SAMPLE_TIME:
            return None
        if first:
            self.pid.reset()
        self.temperature_mode = mode
        self.previous_time = current_time
        try:
            temperature = self.thermistor.get_temperature()
        except ThermistorVoltageError as error:
            self.heater.set_duty_cycle(0)
            self.recovery_since = None
            if self.sensor_fault_since is None:
                self.sensor_fault_since = current_time
                self.gui.heater_sensor_paused = True
                self.gui.controls_changed.emit()
                self.pid.reset()
                print(f"Heater power paused at {current_time:.3f} s: {error}", flush=True)
            if current_time - self.sensor_fault_since >= self.SENSOR_FAULT_TIMEOUT:
                raise
            return None

        if self.sensor_fault_since is not None:
            if current_time - self.sensor_fault_since >= self.SENSOR_FAULT_TIMEOUT:
                raise ThermistorVoltageError("Thermistor signal did not recover within 2 s. Check its connection.")
            if not self.sensor_recovered(current_time, dt, temperature):
                return None
            self.clear_sensor_check()
            self.gui.controls_changed.emit()
            first = True
            dt = self.SAMPLE_TIME
            print(f"Thermistor signal recovered at {current_time:.3f} s.", flush=True)
        if first:
            self.lpf.y = temperature
            self.pid.prev_measurement = temperature
        return dt, temperature, self.lpf.update_dynamic(temperature, dt)

    def temperature_fault(self, error):
        self.heater.set_duty_cycle(0)
        self.gui.device_started = False
        self.gui.heater_open_loop_enabled = False
        self.clear_sensor_check()
        self.temperature_mode = None
        self.previous_time = None
        self.gui.show_message("Heater stopped", str(error))
        print(f"Heater stopped: {error}", flush=True)

    def temperature_control_loop(self, current_time: float) -> None:
        """Closed loop control of the temperature of the extruder for desired diameter"""
        try:
            sample = self.sample_temperature(current_time, "closed")
            if sample is None:
                return
            dt, temperature, temperature_filtered = sample
            target_temperature = self.gui.control_values["target_temperature"]
            kp = self.gui.control_values["temperature_kp"]
            ki = self.gui.control_values["temperature_ki"]
            kd = self.gui.control_values["temperature_kd"]

            pid_output = self.pid.update(target_temperature, temperature_filtered, dt, kp, ki, kd)
            
            self.gui.temperature_plot.update_plot(current_time, temperature_filtered, target_temperature)
            if not self.gui.device_started or self.gui.spc_stop_requested.is_set() or self.gui.heater_stop_requested.is_set():
                pid_output = 0
            self.heater.set_duty_cycle(pid_output)
            
            Database.temperature_timestamps.append(current_time)
            Database.temperature_delta_time.append(dt)
            Database.temperature_readings.append(temperature)
            Database.temperature_filtered.append(temperature_filtered)
            Database.temperature_setpoint.append(target_temperature)
            Database.temperature_dutycycle.append(pid_output)
            Database.temperature_kp.append(kp)
            Database.temperature_ki.append(ki)
            Database.temperature_kd.append(kd)

        except Exception as e:
            self.temperature_fault(e)
            
    
    def temperature_open_loop_control(self, current_time: float) -> None:
        """Open loop PWM control of the heater"""
        try:
            sample = self.sample_temperature(current_time, "open")
            if sample is None:
                return
            dt, temperature, temperature_filtered = sample
            target_temperature = self.gui.control_values["target_temperature"]
            pwm_value = self.gui.control_values["heater_open_loop_pwm"]

            pwm_value = max(Extruder.MIN_OUTPUT, pwm_value)
            pwm_value = min(Extruder.MAX_OUTPUT, pwm_value)
            self.gui.temperature_plot.update_plot(current_time, temperature_filtered, target_temperature)
            if not self.gui.heater_open_loop_enabled or self.gui.spc_stop_requested.is_set() or self.gui.heater_stop_requested.is_set():
                pwm_value = 0
            self.heater.set_duty_cycle(pwm_value)

            Database.temperature_timestamps.append(current_time)
            Database.temperature_delta_time.append(dt)
            Database.temperature_readings.append(temperature)
            Database.temperature_filtered.append(temperature_filtered)
            Database.temperature_setpoint.append(target_temperature)
            Database.temperature_dutycycle.append(pwm_value)
            Database.temperature_kp.append(0)
            Database.temperature_ki.append(0)
            Database.temperature_kd.append(0)

        except Exception as e:
            self.temperature_fault(e)
    
    def stop(self) -> None:
        """Stop the extruder components"""
        try:
            self.heater.stop()
        finally:
            self.stop_stepper()

    def stop_stepper(self) -> None:
        self.stepper_motor.set_speed(0)
                 
