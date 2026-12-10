# APOGEE

A self-hosted satellite tracking station. Runs headless on the Arduino UNO Q,
serves a mission-control web GUI to any browser on the LAN, tracks the full
public catalogue, and drives the board's LED matrix as a physical pass indicator.

**Target:** `http://apogee.local:8090`

- 13,130 catalogued objects, SGP4 propagation, 48-hour pass prediction
- three.js globe, flat-map ground tracks and a sky-chart view from one shared
  selection mask
- 185 tests against reference values

The engineering record — verification, accuracy honesty, upstream discipline and
the debris tracker — is in **[NOTES.md](NOTES.md)**.

Sibling builds: [apogee-android](../apogee-android) (phone as station and
display) and [apogee-windows](../apogee-windows) (desktop service). All three
pass the same suite.
