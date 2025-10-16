#!/usr/bin/env python3
"""
GPS Bridge Manager for Victron Cerbo GX
========================================

This script bridges GPS coordinates from an MQTT broker to the Victron Cerbo GX,
enabling automatic location updates in the VRM portal for solar production forecasts.

Author: Community contribution
License: MIT
Repository: [Add your repository URL here]

How it works:
-------------
1. Subscribes to an MQTT topic to receive GPS coordinates
2. Creates virtual serial devices (/dev/ttyACM0 and /tmp/ttyV0)
3. Converts GPS coordinates to NMEA format (GPGGA sentences)
4. Writes NMEA data to the virtual serial device every 2 seconds
5. Starts the Victron gps-dbus service to read from the virtual device
6. The Cerbo GX publishes GPS data to VRM for automatic location updates

Requirements:
-------------
- Victron Cerbo GX with root access
- MQTT broker accessible from the Cerbo GX
- GPS source publishing to MQTT (e.g., Teltonika router, smartphone app, etc.)
- Python 3 (pre-installed on Cerbo GX)
- socat package (pre-installed on Cerbo GX)
- mosquitto-clients package (pre-installed on Cerbo GX)

Installation:
-------------
1. Copy this script to /data/gps_manager.py on your Cerbo GX
2. Make it executable: chmod +x /data/gps_manager.py
3. Configure the MQTT settings in the CONFIGURATION section below
4. Test it: /data/gps_manager.py -v start
5. Create /data/rc.local to start on boot (see README.md)

Usage:
------
/data/gps_manager.py start          # Start the GPS bridge and service
/data/gps_manager.py stop           # Stop everything
/data/gps_manager.py restart        # Restart both components
/data/gps_manager.py status         # Show current status
/data/gps_manager.py -v start       # Start with verbose output
/data/gps_manager.py -d start       # Start with debug output
/data/gps_manager.py test-data      # Test GPS data flow

Troubleshooting:
----------------
- Check status: /data/gps_manager.py status
- View startup logs: cat /var/log/gps_startup.log
- View gps-dbus logs: cat /var/log/gps-dbus.ttyACM0/current
- Test MQTT connection: mosquitto_sub -h <host> -u <user> -P <pass> -t <topic> -C 1
- Kill conflicting services: killall gps_dbus

"""

import time
import subprocess
import json
import os
import signal
import sys
import threading
import argparse
from datetime import datetime, timezone
from pathlib import Path

# ============================================================================
# CONFIGURATION - Customize these values for your setup
# ============================================================================

# MQTT Broker Configuration
MQTT_CONFIG = {
    'host': '',          # MQTT broker IP address or hostname
    'port': 1883,                    # MQTT broker port (default: 1883)
    'username': 'user',             # MQTT username
    'password': 'password',   # MQTT password
    'topic': 'location'              # MQTT topic where GPS data is published
}

# Expected MQTT JSON payload format:
# {
#   "GPS": {
#     "latitude": 43.150752,
#     "longitude": -4.920648,
#     "altitude": 923.7
#   }
# }
#
# The script will extract latitude, longitude, and altitude from this structure.
# If your payload format is different, modify the fetch_mqtt_position() method
# in the GPSBridge class.

# GPS Update Configuration
GPS_UPDATE_CONFIG = {
    'mqtt_timeout': 30,              # Timeout for MQTT messages (seconds)
    'mqtt_update_interval': 60,      # How often to check for new GPS data (seconds)
    'nmea_write_interval': 2,        # How often to write NMEA data (seconds)
    'initial_position_attempts': 10  # Max attempts to get initial GPS position
}

# File Paths (usually don't need to change these)
FILE_PATHS = {
    'virtual_device': '/tmp/ttyV0',
    'bridge_pid_file': '/tmp/gps_bridge.pid',
    'service_pid_file': '/tmp/gps_service.pid',
    'gps_dbus_path': '/opt/victronenergy/gps-dbus/gps_dbus'
}

# ============================================================================
# END CONFIGURATION
# ============================================================================


class Logger:
    def __init__(self, verbose=False, debug=False):
        self.verbose = verbose
        self.debug = debug

    def log(self, message, level="INFO"):
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        if level == "DEBUG" and not self.debug:
            return
        if level == "VERBOSE" and not (self.verbose or self.debug):
            return
        print(f"[{timestamp}] [{level}] {message}", flush=True)


class GPSBridge:
    def __init__(self, logger):
        self.logger = logger
        self.socat_proc = None
        self.virtual_device = FILE_PATHS['virtual_device']
        self.pid_file = FILE_PATHS['bridge_pid_file']

        self.mqtt_host = MQTT_CONFIG['host']
        self.mqtt_port = MQTT_CONFIG['port']
        self.mqtt_user = MQTT_CONFIG['username']
        self.mqtt_pass = MQTT_CONFIG['password']
        self.gps_topic = MQTT_CONFIG['topic']

        self.last_coords = {'lat': None, 'lon': None, 'alt': None}
        self.last_update_time = None
        self.running = True
        self.mqtt_connected = False
        self.nmea_write_count = 0
        self.mqtt_update_count = 0

    def write_pid_file(self):
        try:
            with open(self.pid_file, 'w') as f:
                f.write(str(os.getpid()))
            self.logger.log(f"PID file written: {self.pid_file}", "DEBUG")
        except Exception as e:
            self.logger.log(f"Could not write PID file: {e}", "ERROR")

    def remove_pid_file(self):
        try:
            if os.path.exists(self.pid_file):
                os.unlink(self.pid_file)
                self.logger.log("PID file removed", "DEBUG")
        except Exception as e:
            self.logger.log(f"Could not remove PID file: {e}", "ERROR")

    def create_virtual_gps(self):
        self.logger.log("Creating virtual serial devices...", "INFO")

        for device in ["/dev/ttyACM0", self.virtual_device]:
            if os.path.exists(device):
                try:
                    os.unlink(device)
                    self.logger.log(f"Removed existing device: {device}", "DEBUG")
                except Exception as e:
                    self.logger.log(f"Could not remove {device}: {e}", "VERBOSE")

        cmd = ['socat',
               f'pty,raw,echo=0,link={self.virtual_device}',
               f'pty,raw,echo=0,link=/dev/ttyACM0']

        self.logger.log(f"Starting socat: {' '.join(cmd)}", "DEBUG")
        self.socat_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        time.sleep(3)

        for device in ["/dev/ttyACM0", self.virtual_device]:
            if os.path.exists(device):
                os.chmod(device, 0o666)
                self.logger.log(f"Device created and permissions set: {device}", "VERBOSE")
            else:
                self.logger.log(f"WARNING: Device not created: {device}", "ERROR")

        return self.socat_proc

    def fetch_mqtt_position(self, timeout=None):
        if timeout is None:
            timeout = GPS_UPDATE_CONFIG['mqtt_timeout']

        try:
            cmd = [
                'mosquitto_sub',
                '-h', self.mqtt_host,
                '-p', str(self.mqtt_port),
                '-u', self.mqtt_user,
                '-P', self.mqtt_pass,
                '-t', self.gps_topic,
                '-C', '1'
            ]

            self.logger.log(f"Fetching MQTT message (timeout: {timeout}s)...", "DEBUG")
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

            if result.returncode == 0 and result.stdout.strip():
                gps_data = json.loads(result.stdout.strip())
                self.logger.log(f"MQTT raw data: {result.stdout.strip()}", "DEBUG")

                gps_info = gps_data.get('GPS', {})
                lat = gps_info.get('latitude')
                lon = gps_info.get('longitude')
                alt = gps_info.get('altitude', 0)

                if lat is not None and lon is not None:
                    self.last_coords = {'lat': float(lat), 'lon': float(lon), 'alt': float(alt)}
                    self.last_update_time = datetime.now()
                    self.mqtt_update_count += 1
                    self.mqtt_connected = True
                    self.logger.log(f"GPS updated from MQTT (#{self.mqtt_update_count}): {lat:.6f}, {lon:.6f}, {alt:.1f}m", "INFO")
                    return True
                else:
                    self.logger.log("MQTT message missing latitude/longitude", "VERBOSE")
                    return False
            else:
                self.logger.log(f"MQTT returned no data (rc={result.returncode})", "VERBOSE")
                return False

        except subprocess.TimeoutExpired:
            self.logger.log(f"MQTT timeout after {timeout}s - continuing with last position", "VERBOSE")
            self.mqtt_connected = False
            return False
        except json.JSONDecodeError as e:
            self.logger.log(f"Invalid JSON from MQTT: {e}", "ERROR")
            return False
        except Exception as e:
            self.logger.log(f"MQTT fetch error: {e}", "ERROR")
            self.mqtt_connected = False
            return False

    def mqtt_updater(self):
        self.logger.log("MQTT updater thread started", "DEBUG")
        update_interval = GPS_UPDATE_CONFIG['mqtt_update_interval']

        while self.running:
            self.fetch_mqtt_position()
            time.sleep(update_interval)

        self.logger.log("MQTT updater thread stopped", "DEBUG")

    def generate_nmea(self, lat, lon, alt=0):
        lat_deg = int(abs(lat))
        lat_min = (abs(lat) - lat_deg) * 60
        lat_dir = 'N' if lat >= 0 else 'S'

        lon_deg = int(abs(lon))
        lon_min = (abs(lon) - lon_deg) * 60
        lon_dir = 'E' if lon >= 0 else 'W'

        now = datetime.now(timezone.utc)
        time_str = now.strftime('%H%M%S')

        gga = f"GPGGA,{time_str},{lat_deg:02d}{lat_min:07.4f},{lat_dir},{lon_deg:03d}{lon_min:07.4f},{lon_dir},1,08,1.0,{alt:.1f},M,0.0,M,,"
        checksum = 0
        for char in gga:
            checksum ^= ord(char)

        nmea_sentence = f"${gga}*{checksum:02X}\r\n"

        self.logger.log(f"Generated NMEA: {nmea_sentence.strip()}", "DEBUG")
        return nmea_sentence.encode('ascii')

    def cleanup(self, signum=None, frame=None):
        self.logger.log("GPS Bridge cleaning up...", "INFO")
        self.running = False

        if self.socat_proc:
            self.socat_proc.terminate()
            self.logger.log("Socat process terminated", "VERBOSE")

        self.remove_pid_file()

        self.logger.log(f"Session stats: NMEA writes={self.nmea_write_count}, MQTT updates={self.mqtt_update_count}", "INFO")
        sys.exit(0)

    def wait_for_initial_position(self):
        max_attempts = GPS_UPDATE_CONFIG['initial_position_attempts']
        self.logger.log(f"Waiting for initial GPS position (max {max_attempts} attempts)...", "INFO")

        for attempt in range(1, max_attempts + 1):
            self.logger.log(f"Initial position attempt {attempt}/{max_attempts}", "VERBOSE")

            if self.fetch_mqtt_position():
                self.logger.log(f"Initial GPS position acquired: {self.last_coords}", "INFO")
                return True

            if attempt < max_attempts:
                self.logger.log("Retrying in 5 seconds...", "VERBOSE")
                time.sleep(5)

        self.logger.log("Could not acquire initial GPS position", "ERROR")
        return False

    def run(self):
        self.write_pid_file()
        signal.signal(signal.SIGINT, self.cleanup)
        signal.signal(signal.SIGTERM, self.cleanup)

        self.logger.log(f"Starting GPS bridge (PID {os.getpid()})", "INFO")

        self.create_virtual_gps()
        self.logger.log(f"Virtual GPS devices created: {self.virtual_device} <-> /dev/ttyACM0", "INFO")

        if not self.wait_for_initial_position():
            self.logger.log("CRITICAL: Failed to get initial position, exiting", "ERROR")
            self.cleanup()
            return

        mqtt_thread = threading.Thread(target=self.mqtt_updater, daemon=True)
        mqtt_thread.start()
        self.logger.log("Background MQTT updater started", "VERBOSE")

        write_interval = GPS_UPDATE_CONFIG['nmea_write_interval']
        self.logger.log(f"Starting continuous GPS transmission ({write_interval}s interval)...", "INFO")

        try:
            loop_count = 0

            while self.running:
                if self.last_coords['lat'] is not None:
                    nmea_data = self.generate_nmea(
                        self.last_coords['lat'],
                        self.last_coords['lon'],
                        self.last_coords['alt']
                    )

                    try:
                        with open(self.virtual_device, 'wb') as device:
                            device.write(nmea_data)
                            device.flush()

                        self.nmea_write_count += 1

                        if loop_count % 30 == 0:
                            age = ""
                            if self.last_update_time:
                                age_seconds = (datetime.now() - self.last_update_time).total_seconds()
                                age = f" (age: {age_seconds:.0f}s)"

                            mqtt_status = "connected" if self.mqtt_connected else "disconnected"
                            self.logger.log(f"Position: {self.last_coords['lat']:.6f}, {self.last_coords['lon']:.6f}, "
                                   f"{self.last_coords['alt']:.1f}m{age} | MQTT: {mqtt_status} | "
                                   f"Writes: {self.nmea_write_count}", "INFO")

                        loop_count += 1

                    except Exception as e:
                        self.logger.log(f"Write error to {self.virtual_device}: {e}", "ERROR")
                else:
                    self.logger.log("No GPS coordinates available", "ERROR")

                time.sleep(write_interval)

        except Exception as e:
            self.logger.log(f"Fatal error in main loop: {e}", "ERROR")
        finally:
            self.cleanup()


class GPSManager:
    def __init__(self, logger):
        self.logger = logger
        self.bridge_pid_file = FILE_PATHS['bridge_pid_file']
        self.service_pid_file = FILE_PATHS['service_pid_file']
        self.gps_dbus_path = FILE_PATHS['gps_dbus_path']

    def get_pid(self, pid_file):
        try:
            if os.path.exists(pid_file):
                with open(pid_file, 'r') as f:
                    pid = int(f.read().strip())
                    try:
                        os.kill(pid, 0)
                        return pid
                    except OSError:
                        os.unlink(pid_file)
                        return None
            return None
        except:
            return None

    def kill_process(self, pid, name, timeout=5):
        if pid is None:
            return

        try:
            self.logger.log(f"Sending TERM signal to {name} (PID {pid})", "VERBOSE")
            os.kill(pid, signal.SIGTERM)

            for i in range(timeout):
                try:
                    os.kill(pid, 0)
                    time.sleep(1)
                except OSError:
                    self.logger.log(f"{name} stopped gracefully", "VERBOSE")
                    return

            self.logger.log(f"{name} still running, sending KILL signal", "VERBOSE")
            os.kill(pid, signal.SIGKILL)
            time.sleep(1)
            self.logger.log(f"{name} force killed", "VERBOSE")

        except ProcessLookupError:
            self.logger.log(f"{name} already stopped", "VERBOSE")
        except Exception as e:
            self.logger.log(f"Error killing {name}: {e}", "ERROR")

    def stop_gps_service(self):
        self.logger.log("Stopping GPS service...", "INFO")

        pid = self.get_pid(self.service_pid_file)
        if pid:
            self.kill_process(pid, "GPS service")
        else:
            self.logger.log("GPS service not running", "VERBOSE")

        if os.path.exists(self.service_pid_file):
            os.unlink(self.service_pid_file)

        subprocess.run(['pkill', '-f', 'gps_dbus.*ttyACM0'],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_gps_bridge(self):
        self.logger.log("Stopping GPS bridge...", "INFO")

        pid = self.get_pid(self.bridge_pid_file)
        if pid:
            self.kill_process(pid, "GPS bridge")
        else:
            self.logger.log("GPS bridge not running", "VERBOSE")

        if os.path.exists(self.bridge_pid_file):
            os.unlink(self.bridge_pid_file)

        subprocess.run(['pkill', '-f', 'socat.*ttyACM0'],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def check_gps_data(self, timeout=5):
        self.logger.log(f"Checking for GPS data on /dev/ttyACM0 (timeout: {timeout}s)...", "VERBOSE")

        if not os.path.exists("/dev/ttyACM0"):
            self.logger.log("Device /dev/ttyACM0 does not exist", "VERBOSE")
            return False

        try:
            proc = subprocess.Popen(['cat', '/dev/ttyACM0'],
                                   stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)

            for i in range(timeout * 2):
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
                try:
                    data = proc.stdout.read(100)
                    if data:
                        proc.terminate()
                        self.logger.log(f"GPS data detected: {data[:50]}", "DEBUG")
                        return True
                except:
                    pass

            proc.terminate()
            proc.wait(timeout=2)
            return False

        except Exception as e:
            self.logger.log(f"Error checking GPS data: {e}", "ERROR")
            return False

    def start_gps_bridge(self):
        self.logger.log("Starting GPS bridge...", "INFO")

        cmd = [sys.executable, __file__, 'run-bridge']
        if self.logger.verbose:
            cmd.append('-v')
        if self.logger.debug:
            cmd.append('-d')

        self.logger.log(f"Running: {' '.join(cmd)}", "DEBUG")
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        time.sleep(2)

        pid = self.get_pid(self.bridge_pid_file)
        if not pid:
            self.logger.log("ERROR: Bridge failed to start", "ERROR")
            return False

        self.logger.log(f"GPS bridge started with PID {pid}", "INFO")

        self.logger.log("Waiting for virtual GPS device...", "VERBOSE")
        for i in range(15):
            if os.path.exists("/dev/ttyACM0"):
                self.logger.log("Virtual GPS device created", "INFO")
                break
            time.sleep(2)
            self.logger.log(f"Waiting for device... ({i+1}/15)", "VERBOSE")
        else:
            self.logger.log("ERROR: Virtual GPS device not created", "ERROR")
            return False

        self.logger.log("Waiting for GPS data to start flowing...", "VERBOSE")
        for i in range(60):
            if self.check_gps_data(timeout=2):
                self.logger.log("GPS data confirmed flowing", "INFO")
                return True
            time.sleep(2)
            self.logger.log(f"Waiting for data... ({i+1}/60)", "VERBOSE")

        if self.get_pid(self.bridge_pid_file):
            self.logger.log("WARNING: No data detected but bridge is running, continuing...", "VERBOSE")
            return True
        else:
            self.logger.log("ERROR: Bridge process died", "ERROR")
            return False

    def start_gps_service(self):
        self.logger.log("Starting GPS service...", "INFO")

        cmd = [self.gps_dbus_path,
               '-v', '--banner', '--dbus', 'system',
               '--timeout', '60', '-s', '/dev/ttyACM0', '-b', '4800']

        self.logger.log(f"Running: {' '.join(cmd)}", "DEBUG")

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        with open(self.service_pid_file, 'w') as f:
            f.write(str(proc.pid))

        self.logger.log(f"GPS service started with PID {proc.pid}", "INFO")

        for i in range(15):
            time.sleep(1)

            if not self.get_pid(self.service_pid_file):
                self.logger.log("ERROR: GPS service died during startup", "ERROR")

                try:
                    stdout, stderr = proc.communicate(timeout=1)
                    if stdout:
                        self.logger.log(f"Service stdout: {stdout.decode('utf-8', errors='ignore')}", "DEBUG")
                    if stderr:
                        self.logger.log(f"Service stderr: {stderr.decode('utf-8', errors='ignore')}", "ERROR")
                except:
                    pass

                return False

            self.logger.log(f"Service health check {i+1}/15: OK", "VERBOSE")

        self.logger.log("GPS service is running", "INFO")
        return True

    def status(self):
        print("=== GPS System Status ===")

        bridge_pid = self.get_pid(self.bridge_pid_file)
        if bridge_pid:
            print(f"GPS Bridge: RUNNING (PID {bridge_pid})")
            if self.logger.verbose:
                result = subprocess.run(['ps'], capture_output=True, text=True)
                for line in result.stdout.splitlines():
                    if str(bridge_pid) in line:
                        print(f"  {line}")
        else:
            print("GPS Bridge: NOT RUNNING")

        service_pid = self.get_pid(self.service_pid_file)
        if service_pid:
            print(f"GPS Service: RUNNING (PID {service_pid})")
            if self.logger.verbose:
                result = subprocess.run(['ps'], capture_output=True, text=True)
                for line in result.stdout.splitlines():
                    if str(service_pid) in line:
                        print(f"  {line}")
        else:
            print("GPS Service: NOT RUNNING")

        if os.path.exists("/dev/ttyACM0"):
            print("Virtual GPS device: PRESENT")
            subprocess.run(['ls', '-l', '/dev/ttyACM0'])

            if self.check_gps_data(timeout=2):
                print("GPS data: FLOWING")
                if self.logger.debug:
                    print("\nSample data (first 3 lines):")
                    try:
                        proc = subprocess.Popen(['cat', '/dev/ttyACM0'], stdout=subprocess.PIPE)
                        for i in range(3):
                            line = proc.stdout.readline()
                            if line:
                                print(f"  {line.decode('ascii', errors='ignore').strip()}")
                        proc.terminate()
                        proc.wait(timeout=1)
                    except:
                        pass
            else:
                print("GPS data: NO DATA")
        else:
            print("Virtual GPS device: MISSING")

        if os.path.exists(FILE_PATHS['virtual_device']):
            print("Internal virtual device: PRESENT")
        else:
            print("Internal virtual device: MISSING")

        print("\nActive socat processes:")
        result = subprocess.run(['pgrep', '-a', 'socat'], capture_output=True, text=True)
        print(result.stdout if result.stdout else "  None")

        print("Active gps_dbus processes:")
        result = subprocess.run(['pgrep', '-a', 'gps_dbus'], capture_output=True, text=True)
        print(result.stdout if result.stdout else "  None")

        print("\nTo check GPS values in UI: Settings > Debug & Develop > Values > gps")

    def start(self):
        self.logger.log("Starting GPS system...", "INFO")

        self.stop_gps_service()
        self.stop_gps_bridge()
        time.sleep(2)

        if not self.start_gps_bridge():
            self.logger.log("Failed to start GPS bridge", "ERROR")
            return False

        print()

        if not self.start_gps_service():
            self.logger.log("Failed to start GPS service", "ERROR")
            return False

        print()
        self.logger.log("GPS system started successfully!", "INFO")
        print()
        self.status()
        return True

    def stop(self):
        self.logger.log("Stopping GPS system...", "INFO")
        self.stop_gps_service()
        self.stop_gps_bridge()
        self.logger.log("GPS system stopped", "INFO")

    def restart(self):
        self.stop()
        time.sleep(3)
        self.start()

    def test_data(self):
        self.logger.log("Testing GPS data flow for 10 seconds...", "INFO")
        if not os.path.exists("/dev/ttyACM0"):
            self.logger.log("ERROR: /dev/ttyACM0 does not exist", "ERROR")
            return

        proc = subprocess.Popen(['cat', '/dev/ttyACM0'], stdout=subprocess.PIPE)
        try:
            time.sleep(10)
            proc.terminate()
            data = proc.stdout.read(500)
            if data:
                print("\nCaptured GPS data:")
                print(data.decode('ascii', errors='ignore'))
            else:
                print("\nNo data captured")
        except Exception as e:
            self.logger.log(f"Error: {e}", "ERROR")


def main():
    parser = argparse.ArgumentParser(
        description='GPS Manager for Victron Cerbo GX',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s start              Start the GPS bridge and service
  %(prog)s -v start           Start with verbose output
  %(prog)s -d start           Start with debug output
  %(prog)s stop               Stop all GPS services
  %(prog)s restart            Restart GPS services
  %(prog)s status             Show current status
  %(prog)s test-data          Test GPS data flow

For more information, see the README.md file.
        """
    )

    parser.add_argument('command',
                       choices=['start', 'stop', 'restart', 'status', 'test-data', 'run-bridge'],
                       help='Command to execute')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Enable verbose output')
    parser.add_argument('-d', '--debug', action='store_true',
                       help='Enable debug output (includes verbose)')

    args = parser.parse_args()

    if args.debug:
        args.verbose = True

    logger = Logger(verbose=args.verbose, debug=args.debug)

    if args.command == 'run-bridge':
        bridge = GPSBridge(logger)
        bridge.run()
    else:
        manager = GPSManager(logger)

        if args.command == 'start':
            sys.exit(0 if manager.start() else 1)
        elif args.command == 'stop':
            manager.stop()
        elif args.command == 'restart':
            manager.restart()
        elif args.command == 'status':
            manager.status()
        elif args.command == 'test-data':
            manager.test_data()


if __name__ == "__main__":
    main()
