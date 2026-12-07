/*
  AI AquaGuard - ESP32 lab rig firmware
  -------------------------------------
  Two YF-S201 flow meters bound a pipe segment (inlet / outlet). A leak tap between
  them makes water disappear: flow_in - flow_out > 0. A pressure transducer reads
  line pressure. A relay drives a normally-closed 12 V solenoid valve.

  Every 2 s : POST readings to  http://<server>:8101/ingest
  Every 6 s : GET  commands from http://<server>:8101/device/lab-01/commands
  Commands only arrive after a logged-in operator approved a work order in the dashboard.
  Every command is checked before it runs:
     - HMAC-SHA256 tag (key = DEVICE_TOKEN) over "id|lab-01|command|expires"  -> forged/altered = refused
     - id must be larger than the last executed id (kept in flash)            -> replay = refused
     - expiry time, when the clock is synced by NTP                           -> stale = refused
  and the result is reported back to /device/lab-01/ack (done / rejected).
     dispatch_indicator -> LED blinks + buzzer beeps (crew dispatched)
     close_valve        -> relay off, valve closes (operator chose to isolate the segment)
     open_valve / clear
  The device never changes the valve on its own.

  Board: ESP32 Dev Module (Arduino core 2.x or 3.x). No extra libraries needed.
  Copy config.example.h to config.h and fill in Wi-Fi and server IP.
*/
#include <WiFi.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <time.h>
#include "mbedtls/md.h"
#include "config.h"

// ---------------- pins (see docs/HARDWARE.md for wiring)
const int PIN_FLOW_IN   = 26;   // YF-S201 #1 signal (through 10k/20k divider)
const int PIN_FLOW_OUT  = 27;   // YF-S201 #2 signal (through 10k/20k divider)
const int PIN_PRESSURE  = 34;   // transducer 0.5-4.5 V through divider -> ADC (input only pin)
const int PIN_VALVE     = 25;   // relay IN (HIGH = energised = valve open for a NC solenoid)
const int PIN_LED       = 2;    // on-board LED = work-order indicator
const int PIN_BUZZER    = 4;    // active buzzer

// ---------------- calibration
const float PULSES_PER_LITRE_PER_MIN = 7.5f;   // YF-S201: f(Hz) = 7.5 * Q(L/min)
const float ADC_DIVIDER = 1.5f;                 // 10k / 20k divider: Vadc = Vsensor / 1.5
const float P_MAX_BAR = 12.0f;                  // 1.2 MPa transducer
const unsigned long SEND_MS = 2000, POLL_MS = 6000;

volatile unsigned long pulsesIn = 0, pulsesOut = 0;
void IRAM_ATTR isrIn()  { pulsesIn++; }
void IRAM_ATTR isrOut() { pulsesOut++; }

bool valveOpen = true;
bool indicatorOn = false;
String activeWO = "";
long lastCmdId = 0;          // highest executed command id (persisted, blocks replays after reboot)
Preferences prefs;
unsigned long lastSend = 0, lastPoll = 0, lastBlink = 0;

float readPressureBar() {
  long acc = 0;
  for (int i = 0; i < 16; i++) acc += analogReadMilliVolts(PIN_PRESSURE);
  float v = (acc / 16.0f) / 1000.0f * ADC_DIVIDER;       // sensor volts
  float bar = (v - 0.5f) / 4.0f * P_MAX_BAR;              // 0.5 V = 0 bar, 4.5 V = full scale
  return bar < 0 ? 0 : bar;
}

void setValve(bool open) {
  valveOpen = open;
  digitalWrite(PIN_VALVE, open ? HIGH : LOW);
}

void beep(int n) {
  for (int i = 0; i < n; i++) { digitalWrite(PIN_BUZZER, HIGH); delay(120); digitalWrite(PIN_BUZZER, LOW); delay(120); }
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("WiFi");
  for (int i = 0; i < 40 && WiFi.status() != WL_CONNECTED; i++) { delay(250); Serial.print("."); }
  Serial.println(WiFi.status() == WL_CONNECTED ? " connected " + WiFi.localIP().toString() : " FAILED (will retry)");
}

void sendReading(float qIn, float qOut, float pBar, unsigned long pIn, unsigned long pOut) {
  HTTPClient http;
  http.begin(String("http://") + SERVER_HOST + ":8101/ingest");
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Token", DEVICE_TOKEN);
  char body[256];
  snprintf(body, sizeof(body),
           "{\"device_id\":\"lab-01\",\"flow_in\":%.3f,\"flow_out\":%.3f,\"pressure\":%.3f,"
           "\"valve_open\":%d,\"pulses_in\":%lu,\"pulses_out\":%lu,\"rssi\":%d,\"source\":\"esp32\"}",
           qIn, qOut, pBar, valveOpen ? 1 : 0, pIn, pOut, WiFi.RSSI());
  int code = http.POST(body);
  if (code != 200) { Serial.printf("ingest HTTP %d\n", code); }
  http.end();
}

// ---------------- command authentication
String hmacHex(const String& msg) {
  unsigned char out[32];
  mbedtls_md_context_t ctx;
  mbedtls_md_init(&ctx);
  mbedtls_md_setup(&ctx, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 1);
  mbedtls_md_hmac_starts(&ctx, (const unsigned char*)DEVICE_TOKEN, strlen(DEVICE_TOKEN));
  mbedtls_md_hmac_update(&ctx, (const unsigned char*)msg.c_str(), msg.length());
  mbedtls_md_hmac_finish(&ctx, out);
  mbedtls_md_free(&ctx);
  char hex[65];
  for (int i = 0; i < 32; i++) sprintf(hex + 2 * i, "%02x", out[i]);
  return String(hex);
}

bool sameText(const String& a, const String& b) {   // constant-time compare
  if (a.length() != b.length()) return false;
  uint8_t d = 0;
  for (unsigned int i = 0; i < a.length(); i++) d |= a[i] ^ b[i];
  return d == 0;
}

// Find "key": outside string escapes, starting at `from`; returns index just after the colon, or -1.
int findKey(const String& r, const char* key, int from, int limit) {
  String pat = String("\"") + key + "\":";
  int i = r.indexOf(pat, from);
  while (i > 0 && i < limit && r[i - 1] == '\\') i = r.indexOf(pat, i + 1);
  return (i < 0 || i >= limit) ? -1 : i + pat.length();
}

String strAt(const String& r, int i) {              // i points at the opening quote of a JSON string
  if (i < 0 || r[i] != '"') return "";
  int j = r.indexOf('"', i + 1);
  return j < 0 ? "" : r.substring(i + 1, j);
}

void ack(long id, const char* result) {
  HTTPClient http;
  http.begin(String("http://") + SERVER_HOST + ":8101/device/lab-01/ack");
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Token", DEVICE_TOKEN);
  char body[64];
  snprintf(body, sizeof(body), "{\"id\":%ld,\"result\":\"%s\"}", id, result);
  http.POST(body);
  http.end();
}

void execute(const String& cmd, const String& wo) {
  if (cmd == "close_valve")        { setValve(false); beep(3); Serial.println("CMD close_valve (approved by operator)"); }
  else if (cmd == "open_valve")    { setValve(true);  beep(1); Serial.println("CMD open_valve"); }
  else if (cmd == "dispatch_indicator") { indicatorOn = true; activeWO = wo; beep(2); Serial.println("CMD dispatch_indicator " + wo); }
  else if (cmd == "clear")         { indicatorOn = false; activeWO = ""; digitalWrite(PIN_LED, LOW); }
}

void pollCommands() {
  HTTPClient http;
  http.begin(String("http://") + SERVER_HOST + ":8101/device/lab-01/commands");
  http.addHeader("X-Device-Token", DEVICE_TOKEN);
  int code = http.GET();
  String r = code == 200 ? http.getString() : "";
  http.end();
  if (code != 200) { if (code > 0) Serial.printf("poll HTTP %d\n", code); return; }

  // response: {"commands":[{"id":7,"command":"close_valve","payload":{...},"expires":1765000000,"sig":"<hex>"}, ...]}
  int pos = r.indexOf("{\"id\":");
  while (pos >= 0) {
    int next = r.indexOf("{\"id\":", pos + 6);
    int lim = next < 0 ? r.length() : next;
    long id = r.substring(pos + 6).toInt();
    String cmd = strAt(r, findKey(r, "command", pos, lim));
    int ei = findKey(r, "expires", pos, lim);
    long expires = ei < 0 ? 0 : r.substring(ei).toInt();
    String sig = strAt(r, findKey(r, "sig", pos, lim));
    int wi = findKey(r, "wo", pos, lim);
    String wo = strAt(r, wi);

    String why = "";
    String expect = hmacHex(String(id) + "|lab-01|" + cmd + "|" + String(expires));
    if (!sameText(expect, sig)) why = "bad signature";
    else if (id <= lastCmdId) why = "replayed id";
    else if (expires > 0 && time(nullptr) > 1700000000 && time(nullptr) > expires) why = "expired";

    if (why.length()) {
      Serial.printf("CMD %ld refused: %s\n", id, why.c_str());
      ack(id, "rejected");
    } else {
      lastCmdId = id;
      prefs.putLong("last_id", lastCmdId);
      execute(cmd, wo);
      ack(id, "done");
    }
    pos = next;
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_FLOW_IN, INPUT_PULLUP);
  pinMode(PIN_FLOW_OUT, INPUT_PULLUP);
  pinMode(PIN_VALVE, OUTPUT);
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  analogSetPinAttenuation(PIN_PRESSURE, ADC_11db);
  setValve(true);
  prefs.begin("aquaguard", false);
  lastCmdId = prefs.getLong("last_id", 0);
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW_IN), isrIn, FALLING);
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW_OUT), isrOut, FALLING);
  connectWiFi();
  configTime(0, 0, "pool.ntp.org", "time.google.com");   // for command expiry; works without it too
  lastSend = millis();
}

void loop() {
  unsigned long now = millis();
  // Type R in the serial monitor after rebuilding the server database (command ids restart from 1).
  if (Serial.available() && Serial.read() == 'R') { lastCmdId = 0; prefs.putLong("last_id", 0); Serial.println("command id counter reset"); }
  if (WiFi.status() != WL_CONNECTED) { connectWiFi(); }

  if (now - lastSend >= SEND_MS) {
    noInterrupts();
    unsigned long pIn = pulsesIn, pOut = pulsesOut;
    pulsesIn = pulsesOut = 0;
    interrupts();
    float secs = (now - lastSend) / 1000.0f;
    lastSend = now;
    float qIn = (pIn / secs) / PULSES_PER_LITRE_PER_MIN;    // L/min
    float qOut = (pOut / secs) / PULSES_PER_LITRE_PER_MIN;
    float p = readPressureBar();
    Serial.printf("in=%.2f out=%.2f diff=%.2f L/min  p=%.2f bar  valve=%d\n", qIn, qOut, qIn - qOut, p, valveOpen);
    if (WiFi.status() == WL_CONNECTED) sendReading(qIn, qOut, p, pIn, pOut);
  }
  if (now - lastPoll >= POLL_MS && WiFi.status() == WL_CONNECTED) { lastPoll = now; pollCommands(); }
  if (indicatorOn && now - lastBlink >= 400) { lastBlink = now; digitalWrite(PIN_LED, !digitalRead(PIN_LED)); }
}
