/*
 * APOGEE -- MCU side (Arduino UNO Q, STM32U585 / Zephyr).
 *
 * Owns the built-in 8x13 LED matrix and the RGB pass indicators. Python does
 * every piece of geometry -- where the satellite is, which way the arrow
 * points, how bright it should be -- and pushes finished frames over the
 * Router Bridge at about 5 Hz. This side does nothing but display them.
 *
 * That split is deliberate. Orbital mechanics on a microcontroller would mean
 * duplicating SGP4, the coordinate transforms and the shadow model in C, and
 * then having two implementations that can silently disagree. Pushing 104
 * bytes of frame five times a second costs 520 B/s and keeps one source of
 * truth.
 *
 * RPC contract (String -> String, registered with Bridge.provide_safe, the
 * same shape as the LED Matrix Studio sketch already on this board):
 *
 *   matrix_frame("<104 chars of 0/1>")  row-major, 13 wide by 8 tall
 *   matrix_brightness("<0-255>")        software PWM, see below
 *   rgb_set("<i>,<r>,<g>,<b>")          one indicator, i in 0..3
 *   rgb_all("<r>,<g>,<b>")              all four, saving three round trips
 *   get_status("")                      "<mode>|<brightness>|<frames>"
 *
 * Wiring: none. Everything used here is on the board.
 */

#include "Arduino_LED_Matrix.h"
#include "Arduino_RouterBridge.h"

// ---------------------------------------------------------------------------
// Geometry
// ---------------------------------------------------------------------------

#define MATRIX_ROWS 8
#define MATRIX_COLS 13
#define FRAME_LEN   (MATRIX_ROWS * MATRIX_COLS)   // 104

ArduinoLEDMatrix matrix;

// The live frame: flat, row-major, 1 = LED on. Exactly what matrix.draw()
// expects, and the single source of truth for what the panel is showing.
uint8_t frame[FRAME_LEN];
uint8_t blank[FRAME_LEN];

// ---------------------------------------------------------------------------
// Brightness
//
// ArduinoLEDMatrix has no brightness control -- an LED is on or it is off. The
// tracker needs brightness because it encodes elevation, so it is done here as
// temporal PWM: each 60 Hz frame period is divided into 8 slots, and the frame
// is drawn for the first `level` of them. 60 Hz is above flicker fusion, and
// 480 draw calls a second is comfortable for this MCU.
//
// 8 levels is deliberately coarse. The eye's response is roughly logarithmic,
// so more levels would not read as smoother, and each extra level costs
// another 60 draw calls a second for nothing.
// ---------------------------------------------------------------------------

#define PWM_SLOTS      8
#define PWM_PERIOD_US  16667UL                      // 60 Hz
#define PWM_SLOT_US    (PWM_PERIOD_US / PWM_SLOTS)  // ~2083 us

uint8_t  brightness   = 255;   // 0-255 as sent from Python
uint8_t  pwmSlot      = 0;
uint32_t lastSlotUs   = 0;
bool     lastDrawWasOn = false;

uint32_t framesReceived = 0;

// ---------------------------------------------------------------------------
// RGB indicators
//
// Four logical channels. How they map to real hardware depends on what is
// attached, so the mapping lives in one place:
//
//   * A Modulino Pixels node (8 addressable LEDs) if one is present -- the
//     four channels are mirrored onto pairs so the whole strip is used.
//   * Otherwise the board's built-in RGB LED, which shows channel 0.
//
// Only the matrix path is exercised by the host-side tests; the RGB path
// needs the board. It is written to fail quietly rather than to block.
// ---------------------------------------------------------------------------

#define RGB_CHANNELS 4

struct Rgb { uint8_t r, g, b; };
Rgb rgb[RGB_CHANNELS];

#if defined(ARDUINO_MODULINO_PIXELS)
  #include "Modulino.h"
  ModulinoPixels pixels;
  #define HAVE_PIXELS 1
#else
  #define HAVE_PIXELS 0
#endif

static void applyRgb() {
#if HAVE_PIXELS
  for (uint8_t i = 0; i < RGB_CHANNELS; i++) {
    // Two physical pixels per logical channel, so a 4-state indicator fills
    // the 8-LED strip instead of leaving half of it dark.
    pixels.set(i * 2,     ModulinoColor(rgb[i].r, rgb[i].g, rgb[i].b), 100);
    pixels.set(i * 2 + 1, ModulinoColor(rgb[i].r, rgb[i].g, rgb[i].b), 100);
  }
  pixels.show();
#elif defined(LEDR) && defined(LEDG) && defined(LEDB)
  // Built-in RGB LED. These pins are active-low on every Arduino board that
  // exposes them, which is why the values are inverted here.
  analogWrite(LEDR, 255 - rgb[0].r);
  analogWrite(LEDG, 255 - rgb[0].g);
  analogWrite(LEDB, 255 - rgb[0].b);
#else
  // No RGB hardware on this board. The matrix still carries the pass state,
  // so this is a degraded mode rather than a failure.
  (void)rgb;
#endif
}

// ---------------------------------------------------------------------------
// Bridge handlers
// ---------------------------------------------------------------------------

/*
 * matrix_frame("<104 chars>") -- replace the displayed frame.
 *
 * Rejects anything that is not exactly 104 characters. A short write would
 * otherwise leave the tail of the previous frame on screen, which reads as a
 * corrupt arrow rather than as an error.
 */
String matrix_frame(String bits) {
  if (bits.length() != FRAME_LEN) {
    return String("ERR:len");
  }
  for (uint16_t i = 0; i < FRAME_LEN; i++) {
    char c = bits[i];
    if (c != '0' && c != '1') {
      return String("ERR:char");
    }
    frame[i] = (c == '1') ? 1 : 0;
  }
  framesReceived++;
  // Force the next PWM slot to redraw rather than waiting for the slot
  // boundary, so an armed target's arrow tracks without visible lag.
  lastDrawWasOn = !lastDrawWasOn;
  return String("OK");
}

String matrix_brightness(String arg) {
  long v = arg.toInt();
  if (v < 0) v = 0;
  if (v > 255) v = 255;
  brightness = (uint8_t)v;
  return String("OK");
}

/* rgb_set("<i>,<r>,<g>,<b>") */
String rgb_set(String arg) {
  int c1 = arg.indexOf(',');
  int c2 = arg.indexOf(',', c1 + 1);
  int c3 = arg.indexOf(',', c2 + 1);
  if (c1 < 0 || c2 < 0 || c3 < 0) {
    return String("ERR:args");
  }
  long i = arg.substring(0, c1).toInt();
  if (i < 0 || i >= RGB_CHANNELS) {
    return String("ERR:index");
  }
  rgb[i].r = (uint8_t)constrain(arg.substring(c1 + 1, c2).toInt(), 0, 255);
  rgb[i].g = (uint8_t)constrain(arg.substring(c2 + 1, c3).toInt(), 0, 255);
  rgb[i].b = (uint8_t)constrain(arg.substring(c3 + 1).toInt(), 0, 255);
  applyRgb();
  return String("OK");
}

/* rgb_all("<r>,<g>,<b>") */
String rgb_all(String arg) {
  int c1 = arg.indexOf(',');
  int c2 = arg.indexOf(',', c1 + 1);
  if (c1 < 0 || c2 < 0) {
    return String("ERR:args");
  }
  uint8_t r = (uint8_t)constrain(arg.substring(0, c1).toInt(), 0, 255);
  uint8_t g = (uint8_t)constrain(arg.substring(c1 + 1, c2).toInt(), 0, 255);
  uint8_t b = (uint8_t)constrain(arg.substring(c2 + 1).toInt(), 0, 255);
  for (uint8_t i = 0; i < RGB_CHANNELS; i++) {
    rgb[i].r = r; rgb[i].g = g; rgb[i].b = b;
  }
  applyRgb();
  return String("OK");
}

/* get_status("") -- "<mode>|<brightness>|<frames received>" */
String get_status(String unused) {
  (void)unused;
  String s = (brightness == 0) ? String("DARK|") : String("LIVE|");
  s += String(brightness);
  s += "|";
  s += String(framesReceived);
  return s;
}

/* matrix_clear("") -- blank the panel without changing brightness. */
String matrix_clear(String unused) {
  (void)unused;
  for (uint16_t i = 0; i < FRAME_LEN; i++) {
    frame[i] = 0;
  }
  matrix.draw(frame);
  lastDrawWasOn = false;
  return String("OK");
}

// ---------------------------------------------------------------------------
// setup / loop
// ---------------------------------------------------------------------------

void setup() {
  matrix.begin();
  for (uint16_t i = 0; i < FRAME_LEN; i++) {
    frame[i] = 0;
    blank[i] = 0;
  }
  matrix.draw(frame);

#if HAVE_PIXELS
  Modulino.begin();
  pixels.begin();
#elif defined(LEDR) && defined(LEDG) && defined(LEDB)
  pinMode(LEDR, OUTPUT);
  pinMode(LEDG, OUTPUT);
  pinMode(LEDB, OUTPUT);
#endif
  for (uint8_t i = 0; i < RGB_CHANNELS; i++) {
    rgb[i].r = rgb[i].g = rgb[i].b = 0;
  }
  applyRgb();

  Bridge.begin();
  Bridge.provide_safe("matrix_frame",      matrix_frame);
  Bridge.provide_safe("matrix_brightness", matrix_brightness);
  Bridge.provide_safe("matrix_clear",      matrix_clear);
  Bridge.provide_safe("rgb_set",           rgb_set);
  Bridge.provide_safe("rgb_all",           rgb_all);
  Bridge.provide_safe("get_status",        get_status);

  lastSlotUs = micros();
  Monitor.println("APOGEE: MCU ready, 8x13 matrix + " +
                  String(RGB_CHANNELS) + " RGB channels");
}

void loop() {
  // Temporal PWM. No delay() anywhere -- loop() returns immediately so Bridge
  // calls are serviced while the panel is being dimmed.
  uint32_t now = micros();
  // Unsigned subtraction, so this stays correct across the micros() rollover
  // that happens every ~71 minutes.
  if (now - lastSlotUs >= PWM_SLOT_US) {
    lastSlotUs = now;
    pwmSlot = (pwmSlot + 1) % PWM_SLOTS;

    // Map 0-255 onto the slot count. Any non-zero brightness lights at least
    // one slot, so a satellite low on the horizon never vanishes entirely.
    uint8_t onSlots = (uint8_t)((brightness * PWM_SLOTS + 127) / 255);
    if (brightness > 0 && onSlots == 0) {
      onSlots = 1;
    }

    bool shouldBeOn = (pwmSlot < onSlots);
    if (shouldBeOn != lastDrawWasOn) {
      matrix.draw(shouldBeOn ? frame : blank);
      lastDrawWasOn = shouldBeOn;
    }
  }
}
