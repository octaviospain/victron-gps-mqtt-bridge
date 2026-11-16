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
- View managed driver logs: cat /var/log/gps-manager-driver.log
- View managed bridge logs: cat /var/log/gps-manager-bridge.log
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
import select
import re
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
    'gps_device': '/dev/ttyACM0',
    'bridge_pid_file': '/tmp/gps_bridge.pid',
    'service_pid_file': '/tmp/gps_service.pid',
    'gps_dbus_path': '/opt/victronenergy/gps-dbus/gps_dbus',
    'bridge_log': '/var/log/gps-manager-bridge.log',
    'service_log': '/var/log/gps-manager-driver.log'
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
        self.gps_device = FILE_PATHS['gps_device']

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

        for device in [self.gps_device, self.virtual_device]:
            if os.path.lexists(device):
                if not os.path.islink(device):
                    raise RuntimeError(f"Refusing to replace a non-symlink device: {device}")
                try:
                    os.unlink(device)
                    self.logger.log(f"Removed existing device: {device}", "DEBUG")
                except Exception as e:
                    self.logger.log(f"Could not remove {device}: {e}", "VERBOSE")

        cmd = ['socat',
               f'pty,raw,echo=0,link={self.virtual_device}',
               f'pty,raw,echo=0,link={self.gps_device}']

        self.logger.log(f"Starting socat: {' '.join(cmd)}", "DEBUG")
        # Inherit the bridge log so socat errors are not discarded.
        self.socat_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL)

        time.sleep(3)

        for device in [self.gps_device, self.virtual_device]:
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

        try:
            self.create_virtual_gps()
        except Exception as e:
            self.logger.log(f"Could not create virtual GPS devices: {e}", "ERROR")
            self.cleanup()
            return
        self.logger.log(f"Virtual GPS devices created: {self.virtual_device} <-> {self.gps_device}", "INFO")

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
        self.gps_device = FILE_PATHS['gps_device']
        self.dbus_name = 'com.victronenergy.gps.ve_' + os.path.basename(self.gps_device)

    def get_pid(self, pid_file):
        try:
            if os.path.exists(pid_file):
                with open(pid_file, 'r') as f:
                    pid = int(f.read().strip())
                    if pid <= 1:
                        return None
                    try:
                        os.kill(pid, 0)
                        # kill(pid, 0) also succeeds for zombies and reused PIDs.
                        stat = Path(f'/proc/{pid}/stat').read_text()
                        if stat.rsplit(')', 1)[1].split()[0] == 'Z':
                            os.unlink(pid_file)
                            return None
                        argv = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
                        if pid_file == self.service_pid_file:
                            expected = os.fsencode(self.gps_dbus_path)
                            valid = expected in argv and os.fsencode(self.gps_device) in argv
                        elif pid_file == self.bridge_pid_file:
                            valid = b'run-bridge' in argv and os.fsencode(os.path.abspath(__file__)) in argv
                        else:
                            valid = True
                        if not valid:
                            return None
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

        subprocess.run(['pkill', '-f', 'gps_dbus.*' + re.escape(self.gps_device)],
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

        subprocess.run(['pkill', '-f', 'socat.*' + re.escape(self.gps_device)],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def check_gps_data(self, timeout=5):
        return bool(self.read_gps_data(timeout))

    def gps_readers(self):
        readers = []
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / 'cmdline').read_bytes().split(b'\0')
                # Inspect only GPS driver commands; never print MQTT argv/passwords.
                if argv and os.path.basename(os.fsdecode(argv[0])) == 'gps_dbus':
                    if os.fsencode(self.gps_device) in argv:
                        readers.append(int(entry.name))
            except OSError:
                pass
        return sorted(readers)

    def read_gps_data(self, timeout=5):
        if self.gps_readers():
            self.logger.log("Refusing serial read while gps_dbus is running; it would steal GPS input", "ERROR")
            return b''
        fd = None
        try:
            fd = os.open(self.gps_device, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
            deadline = time.monotonic() + timeout
            data = bytearray()
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], max(0, deadline - time.monotonic()))
                if not ready:
                    break
                chunk = os.read(fd, 512)
                if not chunk:
                    break
                data.extend(chunk)
                if b'\n' in data:
                    return bytes(data)
            return bytes(data)
        except OSError as e:
            self.logger.log(f"Error reading GPS data: {e}", "ERROR")
            return b''
        finally:
            if fd is not None:
                os.close(fd)

    def start_gps_bridge(self):
        self.logger.log("Starting GPS bridge...", "INFO")

        cmd = [sys.executable, os.path.abspath(__file__), 'run-bridge']
        if self.logger.verbose:
            cmd.append('-v')
        if self.logger.debug:
            cmd.append('-d')

        self.logger.log(f"Running: {' '.join(cmd)}", "DEBUG")
        try:
            with open(FILE_PATHS['bridge_log'], 'ab', buffering=0) as log:
                log.write(f"\n=== GPS bridge launch {datetime.now().isoformat()} ===\n".encode())
                subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            self.logger.log(f"Could not start GPS bridge: {e}", "ERROR")
            return False

        time.sleep(2)

        pid = self.get_pid(self.bridge_pid_file)
        if not pid:
            self.logger.log("ERROR: Bridge failed to start", "ERROR")
            return False

        self.logger.log(f"GPS bridge started with PID {pid}", "INFO")

        self.logger.log("Waiting for virtual GPS device...", "VERBOSE")
        for i in range(15):
            if os.path.exists(self.gps_device):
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

        self.logger.log(f"No GPS data detected; inspect {FILE_PATHS['bridge_log']}", "ERROR")
        return False

    def dbus_owner_pid(self):
        try:
            result = subprocess.run(
                ['dbus-send', '--system', '--print-reply',
                 '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus',
                 'org.freedesktop.DBus.GetConnectionUnixProcessID',
                 'string:' + self.dbus_name],
                capture_output=True, text=True, timeout=3)
            match = re.search(r'uint32\s+(\d+)', result.stdout)
            if result.returncode == 0 and match:
                return int(match.group(1))
        except (OSError, subprocess.TimeoutExpired) as e:
            self.logger.log(f"Could not query D-Bus owner: {e}", "DEBUG")
        return None

    def start_gps_service(self):
        self.logger.log("Starting GPS service...", "INFO")
        if self.gps_readers():
            self.logger.log("Another gps_dbus already reads this device; inspect serial-starter before starting a second reader", "ERROR")
            return False
        cmd = [self.gps_dbus_path, '-v', '--banner', '--log-before', '10',
               '--dbus', 'system', '--timeout', '60', '-s', self.gps_device, '-b', '4800']
        if self.logger.debug:
            cmd.append('-v')
        try:
            with open(FILE_PATHS['service_log'], 'ab', buffering=0) as log:
                log.write(f"\n=== GPS driver launch {datetime.now().isoformat()} ===\n".encode())
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            Path(self.service_pid_file).write_text(str(proc.pid))
        except OSError as e:
            self.logger.log(f"Could not start GPS service: {e}", "ERROR")
            return False
        self.logger.log(f"GPS service started with PID {proc.pid}; log: {FILE_PATHS['service_log']}", "INFO")
        owner = None
        for i in range(15):
            time.sleep(1)
            rc = proc.poll()
            if rc is not None:
                if os.path.exists(self.service_pid_file):
                    os.unlink(self.service_pid_file)
                self.logger.log(f"GPS service exited during startup (return code {rc}); see {FILE_PATHS['service_log']}", "ERROR")
                return False
            owner = self.dbus_owner_pid()
            if i >= 4 and owner == proc.pid:
                self.logger.log(f"GPS service owns {self.dbus_name}; registration is not proof of a valid fix", "INFO")
                return True
        self.logger.log(f"D-Bus registration not confirmed for PID {proc.pid} (owner: {owner}); stopping failed startup", "ERROR")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if os.path.exists(self.service_pid_file):
            os.unlink(self.service_pid_file)
        return False

    def status(self):
        print("=== GPS System Status ===")
        for name, path in [('GPS Bridge', self.bridge_pid_file), ('GPS Service', self.service_pid_file)]:
            pid = self.get_pid(path)
            print(f"{name}: " + (f"RUNNING (PID {pid})" if pid else "NOT RUNNING"))
        for name, path in [('Virtual GPS device', self.gps_device),
                           ('Internal virtual device', FILE_PATHS['virtual_device'])]:
            print(f"{name}: " + (f"PRESENT ({os.path.realpath(path)})" if os.path.exists(path) else "MISSING"))
        print(f"GPS driver readers for {self.gps_device}: {self.gps_readers()}")
        print(f"D-Bus owner of {self.dbus_name}: {self.dbus_owner_pid()}")
        print("GPS data: NOT PROBED (status never consumes the driver's serial input)")
        print(f"Bridge log: {FILE_PATHS['bridge_log']}")
        print(f"Driver log: {FILE_PATHS['service_log']}")
        print("To inspect a fix, use the GPS values in the UI or the D-Bus GetValue method.")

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
        return self.start()

    def test_data(self):
        self.logger.log("Testing GPS data flow for 10 seconds...", "INFO")
        data = self.read_gps_data(timeout=10)
        if data:
            print(data.decode('ascii', errors='replace'))
            return True
        return False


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
            sys.exit(0 if manager.restart() else 1)
        elif args.command == 'status':
            manager.status()
        elif args.command == 'test-data':
            sys.exit(0 if manager.test_data() else 1)


if __name__ == "__main__":
    main()
