# GPS Bridge for Victron Cerbo GX

Automatically update your Victron VRM portal location using GPS coordinates from an MQTT broker, enabling accurate solar production forecasts based on your current position.

For a driver that disappears after startup, see [the diagnostic deployment guide](TROUBLESHOOTING.md).
The manager writes child logs to `/var/log/gps-manager-driver.log` and
`/var/log/gps-manager-bridge.log`. `status` no longer reads the serial endpoint:
competing reads can starve the GPS driver and cause it to exit.

## 📋 Table of Contents

- [Motivation](#motivation)
- [How It Works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [Automatic Startup on Boot](#automatic-startup-on-boot)
- [Verification](#verification)
- [Troubleshooting](#troubleshooting)
- [My Setup](#my-setup)
- [Contributing](#contributing)
- [License](#license)

## 🎯 Motivation

When traveling in an RV or mobile installation with Victron Energy equipment, the VRM portal provides solar production forecasts based on your location. However, this location must be updated manually each time you move, which becomes tedious when traveling frequently.

This script solves that problem by automatically updating your Cerbo GX location using GPS coordinates published to an MQTT broker, allowing the VRM portal to provide accurate solar forecasts wherever you are.

## 🔧 How It Works

The GPS Bridge operates as follows:

1. **Subscribes to MQTT**: Listens for GPS coordinates published to your MQTT broker
2. **Creates Virtual Serial Devices**: Uses `socat` to create virtual serial devices that emulate a physical GPS dongle
3. **Converts to NMEA Format**: Translates JSON GPS data into standard NMEA 0183 sentences (GPGGA)
4. **Continuous Transmission**: Writes NMEA data to the virtual device every 2 seconds
5. **Victron Integration**: Starts the native `gps-dbus` service to read from the virtual device
6. **VRM Update**: The Cerbo GX automatically publishes GPS data to the VRM portal

```
MQTT Broker → GPS Bridge → Virtual Serial Device → gps-dbus → VRM Portal
  (JSON)                      (NMEA Sentences)
```

## 📦 Requirements

### Hardware
- **Victron Cerbo GX** (or similar GX device)
- **GPS Source** publishing to MQTT (e.g., Teltonika router, smartphone app, GPS tracker)
- **MQTT Broker** accessible from the Cerbo GX (e.g., Home Assistant, Mosquitto)

### Software
All required software is pre-installed on the Cerbo GX:
- Python 3
- `socat` (for virtual serial devices)
- `mosquitto-clients` (for MQTT communication)

### Access
- SSH/root access to your Cerbo GX ([Victron documentation](https://www.victronenergy.com/live/ccgx:root_access))

## 🚀 Installation

### Step 1: Enable Root Access

Follow [Victron's official guide](https://www.victronenergy.com/live/ccgx:root_access) to enable root access on your Cerbo GX.

### Step 2: Copy the Script

SSH into your Cerbo GX and create the script:

```bash
ssh root@<cerbo-ip-address>
cd /data
vi gps_manager.py  # Or use nano, or copy via SCP
```

Paste the contents of `gps_manager.py` and save.

### Step 3: Make It Executable

```bash
chmod +x /data/gps_manager.py
```

### Step 4: Stop Conflicting Services

If you previously had GPS services running, stop them:

```bash
killall gps_dbus
```

## ⚙️ Configuration

Edit the `CONFIGURATION` section at the top of `/data/gps_manager.py`:

```python
# MQTT Broker Configuration
MQTT_CONFIG = {
    'host': '192.168.1.100',        # Your MQTT broker IP
    'port': 1883,                    # MQTT port (usually 1883)
    'username': 'your_username',     # MQTT username
    'password': 'your_password',     # MQTT password
    'topic': 'gps/location'          # MQTT topic for GPS data
}
```

### Expected MQTT Payload Format

The script expects GPS data in the following JSON format:

```json
{
  "GPS": {
    "latitude": 43.150752,
    "longitude": -4.920648,
    "altitude": 923.7
  }
}
```

**Note**: If your MQTT payload has a different structure, you'll need to modify the `fetch_mqtt_position()` method in the `GPSBridge` class to parse your specific format.

### Optional: Advanced Configuration

You can also customize update intervals and timeouts:

```python
GPS_UPDATE_CONFIG = {
    'mqtt_timeout': 30,              # Timeout for MQTT messages (seconds)
    'mqtt_update_interval': 60,      # Check for new GPS data every 60s
    'nmea_write_interval': 2,        # Write NMEA data every 2s
    'initial_position_attempts': 10  # Max attempts to get initial position
}
```

## 📖 Usage

### Basic Commands

```bash
# Start the GPS bridge and service
/data/gps_manager.py start

# Start with verbose output (recommended for first run)
/data/gps_manager.py -v start

# Start with debug output (maximum detail)
/data/gps_manager.py -d start

# Check current status
/data/gps_manager.py status

# Stop all GPS services
/data/gps_manager.py stop

# Restart services
/data/gps_manager.py restart

# Test GPS data flow
/data/gps_manager.py test-data
```

### Example Output

The following is historical output from the older manager. The current status
reports `GPS data: NOT PROBED`, lists the driver readers and exact D-Bus owner,
and does not consume serial data. Use the UI or D-Bus to verify an actual fix.

Starting the service with verbose output:

```
root@cerbo:/data# ./gps_manager.py -v start
[2025-10-16 09:47:09] [INFO] Starting GPS system...
[2025-10-16 09:47:09] [INFO] Stopping GPS service...
[2025-10-16 09:47:09] [VERBOSE] GPS service not running
[2025-10-16 09:47:09] [INFO] Stopping GPS bridge...
[2025-10-16 09:47:09] [VERBOSE] GPS bridge not running
[2025-10-16 09:47:11] [INFO] Starting GPS bridge...
[2025-10-16 09:47:13] [INFO] GPS bridge started with PID 14968
[2025-10-16 09:47:13] [VERBOSE] Waiting for virtual GPS device...
[2025-10-16 09:47:13] [INFO] Virtual GPS device created
[2025-10-16 09:47:13] [VERBOSE] Waiting for GPS data to start flowing...
[2025-10-16 09:47:38] [INFO] GPS data confirmed flowing

[2025-10-16 09:47:38] [INFO] Starting GPS service...
[2025-10-16 09:47:38] [INFO] GPS service started with PID 15064
[2025-10-16 09:47:39] [VERBOSE] Service health check 1/15: OK
[2025-10-16 09:47:40] [VERBOSE] Service health check 2/15: OK
...
[2025-10-16 09:47:53] [VERBOSE] Service health check 15/15: OK
[2025-10-16 09:47:53] [INFO] GPS service is running

[2025-10-16 09:47:53] [INFO] GPS system started successfully!

=== GPS System Status ===
GPS Bridge: RUNNING (PID 14968)
GPS Service: RUNNING (PID 15064)
Virtual GPS device: PRESENT
lrwxrwxrwx    1 root     root            10 Oct 16 09:46 /dev/ttyACM0 -> /dev/pts/3
GPS data: FLOWING
Internal virtual device: PRESENT

Active socat processes:
14969 socat

Active gps_dbus processes:
15064 /opt/victronenergy/gps-dbus/gps_dbus

To check GPS values in UI: Settings > Debug & Develop > Values > gps
```

## 🔄 Automatic Startup on Boot

To make the GPS bridge start automatically when the Cerbo GX boots, create a startup script using Victron's supported method.

### Create `/data/rc.local`

```bash
cat > /data/rc.local << 'EOF'
#!/bin/sh

# GPS Bridge Auto-start
# Starts the GPS bridge and service on boot

LOG_FILE="/var/log/gps_startup.log"

# Wait for system services to be ready
sleep 10

# Start the GPS system
echo "$(date): Starting GPS system..." >> "$LOG_FILE"
/data/gps_manager.py start >> "$LOG_FILE" 2>&1

if [ $? -eq 0 ]; then
    echo "$(date): GPS system started successfully" >> "$LOG_FILE"
else
    echo "$(date): GPS system failed to start" >> "$LOG_FILE"
fi
EOF
```

### Make it executable

```bash
chmod +x /data/rc.local
```

### Test the startup script

You can test it without rebooting:

```bash
# Stop current GPS system
/data/gps_manager.py stop

# Run the startup script
/data/rc.local

# Check if it started successfully
/data/gps_manager.py status

# View startup logs
cat /var/log/gps_startup.log
```

### Verify After Reboot

After your next reboot, verify the GPS bridge started automatically:

```bash
# Check status
/data/gps_manager.py status

# Check startup log
cat /var/log/gps_startup.log

# Verify in the UI (see below)
```

## ✅ Verification

### Command Line Verification

Check the status:

```bash
/data/gps_manager.py status
```

You should see:
- **GPS Bridge: RUNNING**
- **GPS Service: RUNNING**
- **Virtual GPS device: PRESENT**
- **GPS data: NOT PROBED** (deliberate: status must not steal driver input)

A running process and D-Bus registration do not prove that a valid fix exists.
Check `/Fix` and the coordinates using the UI or the commands in
[TROUBLESHOOTING.md](TROUBLESHOOTING.md).

### UI Verification

1. On your Cerbo GX display, navigate to: **Settings → Debug & Develop → Values**
2. Scroll down to find the **gps** section
3. You should see your current coordinates displayed like in these screenshots:

![GPS Values in Cerbo GX UI](screenshot_1.png)

--- 

![GPS Values in Cerbo GX UI](screenshot_2.png)

### VRM Portal Verification

1. Log in to [VRM Portal](https://vrm.victronenergy.com)
2. Select your installation
3. Check that the location on the map matches your current position
4. Solar forecast should now reflect your actual location

## 🔍 Troubleshooting

### GPS Service Not Running

If the GPS service shows as "NOT RUNNING":

```bash
# Check for conflicting GPS services
ps | grep gps_dbus

# Kill any conflicting services
killall gps_dbus

# Restart the GPS bridge
/data/gps_manager.py restart
```

### No GPS Data in UI

1. **Check MQTT connection**:
   ```bash
   mosquitto_sub -h <mqtt_host> -u <user> -P <password> -t <topic> -C 1
   ```
   
2. **Verify GPS data format**: Ensure your MQTT payload matches the expected format

3. **Check logs**:
   ```bash
   cat /var/log/gps_startup.log
   cat /var/log/gps-dbus.ttyACM0/current
   ```

4. **Test with debug mode**:
   ```bash
   /data/gps_manager.py stop
   /data/gps_manager.py -d start
   ```

### MQTT Connection Issues

- Verify network connectivity: `ping <mqtt_host>`
- Check MQTT credentials
- Ensure MQTT broker is accessible from the Cerbo GX
- Check firewall rules

### GPS Data Not Flowing

Do not read `/dev/ttyACM0` while the GPS driver is running. A PTY is not a
broadcast stream: `cat` competes with the driver for bytes. `test-data` now refuses
to read while a GPS driver uses that endpoint. Stop the driver before raw-data
inspection; prefer the non-invasive checks in [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

```bash
# Test GPS data output
/data/gps_manager.py test-data

# View raw NMEA data
cat /dev/ttyACM0
```

### Service Crashes on Startup

Check the gps-dbus logs for errors:

```bash
cat /var/log/gps-dbus.ttyACM0/current
```

Common issues:
- Conflicting GPS services already running (use `killall gps_dbus`)
- Invalid NMEA data format
- D-Bus registration conflicts

## 🚐 My Setup

This solution was developed and tested with the following configuration:

### Hardware
- **RV Truck** with solar panels
- **Victron Energy equipment**:
  - Multiplus II inverter/charger
  - MPPT Solar Charger
  - Orion DC-DC charger
  - Cerbo GX (running firmware v3.x)
- **Teltonika RUTX50** 5G router with GPS antenna
- **Home Assistant Green** server (running MQTT broker)

### GPS Source Configuration

My Teltonika RUTX50 router publishes GPS coordinates to my Home Assistant MQTT broker using this exact JSON format:

```json
{
  "GPS": {
    "latitude": 43.150752,
    "longitude": -4.920648,
    "altitude": 923.7
  }
}
```

The router is configured to:
- Update GPS location every 60 seconds
- Publish to MQTT topic: `location`
- Connect to Home Assistant MQTT broker at `192.168.2.3:1883`

### Network Setup
- Home Assistant server: Static IP `192.168.2.3`
- Cerbo GX connects via WiFi/Ethernet
- All devices on the same local network
- MQTT broker (Mosquitto) running on Home Assistant

### Why This Setup Works

When traveling, the Teltonika router continuously updates GPS coordinates as I move. The Cerbo GX picks up these coordinates via MQTT and updates the VRM portal automatically. This ensures:
- ✅ Accurate solar production forecasts based on current location
- ✅ No manual location updates needed
- ✅ Historical location tracking in VRM
- ✅ Works even when stationary (uses last known position)

**Note**: While I use a Teltonika RUTX50 router, any device that can publish GPS coordinates to MQTT in a JSON format will work. This includes:
- Other GPS-enabled routers
- Smartphone apps (e.g., OwnTracks, GPSLogger)
- Dedicated GPS trackers
- Raspberry Pi with GPS module
- Node-RED flows with GPS input

Simply adjust the MQTT configuration and, if necessary, modify the `fetch_mqtt_position()` method to parse your specific JSON payload format.

### Possible improvements

- Support for additional MQTT payload formats
- Configuration file instead of editing the script
- Web interface for configuration
- Support for multiple GPS sources
- Automatic fallback between GPS sources
- Integration with other location services

## 📄 License

This project is licensed under the MIT License - feel free to use, modify, and distribute as needed.

## Troubleshooting

If you encounter issues:

1. Check the [Troubleshooting](#troubleshooting) section
2. Review the logs: `/var/log/gps_startup.log` and `/var/log/gps-dbus.ttyACM0/current`
3. Run with debug mode: `/data/gps_manager.py -d start`
4. Open an issue on GitHub with logs and your configuration (without credentials!)
