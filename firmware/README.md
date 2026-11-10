# Stage firmware

`maldi/maldi.ino` runs on the stage's Arduino UNO R4 WiFi (Protoneer V3 CNC
shield, AccelStepper). It was copied from `MALDI/Arduino/maldi.ino`, which no
longer compiled. The protocol is described at the top of the sketch; the host
side is `app/stage.py`.

## Telemetry rate

The firmware sends a `P:` line every 20 ms while any axis moves (50 Hz) and
every 100 ms at rest (10 Hz). It also sends one at once when a move ends or a
command changes a setpoint. The original sent at ~30 Hz and ~4 Hz only, so
the host could learn a move had finished up to 250 ms late.

50 Hz is about half of what 115200 baud carries. A full serial buffer stalls
`loop()`, and with it the steppers. Going faster means raising the baud in
the sketch and in `app/stage.py` together.

The Recording tab's **HW poll (Hz)** sets how often the app logs the pumps
and the stage to `data_hardware.csv`. The stage values in those rows only
change as often as the firmware reports.

## Upload

Stop the server first: it holds the COM port. Uploading resets the board, so
the stage's step count restarts at 0 and any grid origin set before is no
longer valid.

```bash
"$LOCALAPPDATA/Programs/Arduino IDE/resources/app/lib/backend/resources/arduino-cli.exe" compile --upload --fqbn arduino:renesas_uno:unor4wifi -p COM4 firmware/maldi
```

Or open `firmware/maldi/maldi.ino` in the Arduino IDE and upload it to the
UNO R4 WiFi.
