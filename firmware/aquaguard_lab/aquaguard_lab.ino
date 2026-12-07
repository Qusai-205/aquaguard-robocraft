/*
  AI AquaGuard - ESP32 lab rig firmware
  -------------------------------------
  Two YF-S201 flow meters bound a pipe segment (inlet / outlet). A leak tap between
  them makes water disappear: flow_in - flow_out > 0. A pressure transducer reads
  line pressure. A relay drives a normally-closed 12 V solenoid valve.

  Every 2 s : POST readings to  http://<server>:8101/ingest
  Every 6 s : GET  commands from http://<server>:8101/device/lab-01/commands
  Commands only arrive after a human approved a work order in the dashboard:
     dispatch_indicator -> LED blinks + buzzer beeps (crew dispatched)
     close_valve        -> relay off, valve closes (operator chose to isolate the segment)
     open_valve / clear
  The device never changes the valve on its own.

  Board: ESP32 Dev Module (Arduino core 2.x or 3.x). No extra libraries needed.
  Copy config.example.h to config.h and fill in Wi-Fi and server IP.
*/
#include <WiFi.h>
#include <HTTPClient.h>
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

void pollCommands() {
  HTTPClient http;
  http.begin(String("http://") + SERVER_HOST + ":8101/device/lab-01/commands");
  http.addHeader("X-Device-Token", DEVICE_TOKEN);
  int code = http.GET();
  if (code == 200) {
    String r = http.getString();
    if (r.indexOf("\"close_valve\"") >= 0) { setValve(false); beep(3); Serial.println("CMD close_valve (approved by operator)"); }
    if (r.indexOf("\"open_valve\"") >= 0)  { setValve(true);  beep(1); Serial.println("CMD open_valve"); }
    if (r.indexOf("\"dispatch_indicator\"") >= 0) {
      indicatorOn = true;
      int i = r.indexOf("\"wo\":\"");
      activeWO = i >= 0 ? r.substring(i + 6, r.indexOf("\"", i + 6)) : "";
      beep(2);
      Serial.println("CMD dispatch_indicator " + activeWO);
    }
    if (r.indexOf("\"clear\"") >= 0) { indicatorOn = false; activeWO = ""; digitalWrite(PIN_LED, LOW); }
  }
  http.end();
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
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW_IN), isrIn, FALLING);
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW_OUT), isrOut, FALLING);
  connectWiFi();
  lastSend = millis();
}

void loop() {
  unsigned long now = millis();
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
