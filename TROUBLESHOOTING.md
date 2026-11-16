# Diagnosing a GPS driver that exits after startup

A running bridge and serial bytes do not prove that `gps_dbus` has a valid fix.
The manager now logs its detached children to:

- `/var/log/gps-manager-driver.log`: the manually launched `gps_dbus` process
- `/var/log/gps-manager-bridge.log`: Python bridge and socat output

The native `/var/log/gps-dbus.ttyACM0/current` log belongs to Venus's supervised
service, if one exists; it does not capture this manager's manually launched driver.

## Why serial diagnostics must not run alongside the driver

A PTY is not a broadcast stream. `cat /dev/ttyACM0`, `test-data`, and a GPS driver
reading the same endpoint compete for bytes. The old status routine launched `cat`
and its nominal timeout did not bound the blocking read. The upstream Victron
GPS driver exits with `connection timeout` after five seconds without activity
after connecting. It also has a separate initial connection timeout.

`status` is now non-invasive: it checks processes, links, and the exact D-Bus
service owner's PID, without opening the serial device. `test-data` refuses to
read while a `gps_dbus` command uses that endpoint. This guard is best-effort;
do not run other serial readers concurrently or during startup.

This is a candidate fix for the observed Venus OS v3.85 failure, not a confirmed
hardware diagnosis. Capture the driver's actual error before changing baud rates,
NMEA sentence types, or disabling Venus services. Upstream supports GGA; there is
no evidence yet that RMC is needed for coordinates.

## Deploy without losing MQTT configuration

From this repository on your workstation:

```sh
scp -O gps_manager.py root@cerbo:/data/gps_manager.candidate.py
```

Replace `cerbo` with its reachable hostname or address if needed. `-O` uses legacy
SCP for embedded SSH servers without SFTP; omit it if your client does not support it.

On the Cerbo:

```sh
backup=/data/gps_manager.py.backup.$(date +%Y%m%d-%H%M%S)
cp -p /data/gps_manager.py "$backup"
chmod 600 "$backup"
vi /data/gps_manager.candidate.py
```

Copy your MQTT configuration from the existing script into the candidate using
an editor on the Cerbo. Do not paste credentials into chat. The repository defaults
have an empty broker host and placeholder credentials. Preserve any custom MQTT
payload parsing you added to the deployed copy as well.

Then compile the candidate before replacing the working copy:

```sh
python3 -m py_compile /data/gps_manager.candidate.py &&
/data/gps_manager.py stop &&
mv /data/gps_manager.candidate.py /data/gps_manager.py &&
chmod 700 /data/gps_manager.py &&
/data/gps_manager.py -d start
```

Stop with the OLD script first so it can find its existing bridge process. Do not
run the candidate's `start` while the old bridge is still running. No change to
`rc.local` is required. The new script refuses to unlink real device nodes or
regular files when creating its virtual serial links.

## Capture results

On the Cerbo, after startup:

```sh
sleep 15
/data/gps_manager.py status
sleep 60
/data/gps_manager.py status
tail -n 100 /var/log/gps-manager-driver.log
tail -n 60 /var/log/gps-manager-bridge.log
ps | grep -E 'gps_dbus|socat|serial-starter|ttyACM0'
```

If present, also inspect:

```sh
tail -n 80 /var/log/serial-starter/current
tail -n 80 /var/log/gps-dbus.ttyACM0/current
```

Query the real GPS values without consuming serial data:

```sh
dbus-send --system --print-reply \
  --dest=com.victronenergy.gps.ve_ttyACM0 \
  / com.victronenergy.BusItem.GetValue
```

Look for `/Connected`, `/Fix`, and `/Position/Latitude` and `/Position/Longitude`
(the root reply may show the keys without leading slashes). Registration alone
is not a valid fix. Check the same values in the UI.

Redact exact coordinates and any sensitive payload fields before sharing logs.
Debug logging can include coordinates. Logs append across starts and are not
rotated by this script; use debug mode only for a bounded diagnostic run. After
collecting results, restart without `-d` for normal operation and arrange log
rotation if retaining the manager long-term. These logs are in volatile `/var/log`;
copy them before rebooting if needed.

## Interpret the driver error

- `connection timeout`: activity stopped after connection. Inspect competing
  readers and bridge/socat failures. This differs from MQTT freshness: the bridge
  continues repeating its last coordinates while waiting for new MQTT data.
- `timeout connecting device`: no GPS connection was recognised before the initial
  `--timeout 60` deadline. Inspect the emitted sentences and serial setup, with
  the driver stopped before reading raw serial data.
- `dbus name changed failed`: inspect a second driver claiming the same service.
- Serial open/read errors: inspect both symlink targets and socat's log.
- An unsupported option: capture the installed driver's `--help` output; do not
  assume that upstream source exactly matches the installed firmware binary.

Do not use blanket `killall gps_dbus` as a diagnosis: it affects other GPS devices
and a supervised service may restart. Identify the competing service first. The
manager's existing stop operation still targets driver/socat command lines using
its configured GPS endpoint.

## Roll back

In the same Cerbo shell where `$backup` was set:

```sh
/data/gps_manager.py stop
cp -p "$backup" /data/gps_manager.py
chmod 700 /data/gps_manager.py
/data/gps_manager.py start
```

If using another shell, substitute the actual backup path for `$backup`.

## Local verification scope

Python compilation and CLI execution were checked locally. Temporary real PTYs
verified a bounded empty read and that status leaves queued NMEA bytes untouched.
An actual exiting child verified early-exit handling. These checks do not run the
Victron binary or prove that the v3.85 Cerbo stays connected.

Primary source: https://github.com/victronenergy/dbus_gps
(`software/src/gps.c` and `software/src/values_dbus_service.c`).
