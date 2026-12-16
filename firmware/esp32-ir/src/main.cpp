/*
 * Skippy IR blaster: an ESP32 that sends (and learns) infrared remote codes over HTTP.
 *
 *   GET  /info             who am I, can I learn codes
 *   POST /send             {"protocol":"NEC","code":"0x20DF10EF","bits":32,"repeat":0}
 *                          {"protocol":"RAW","raw":[9000,4500,...],"khz":38}
 *   GET  /learn?timeout=N  wait up to N ms for a remote button press, report the code
 *
 * Every request needs the header  Authorization: Bearer <API_TOKEN>.
 * Copy include/config.example.h to include/config.h and edit it before building.
 */
#include <Arduino.h>
#include <ESPmDNS.h>
#include <WebServer.h>
#include <WiFi.h>

#include <ArduinoJson.h>
#include <IRrecv.h>
#include <IRremoteESP8266.h>
#include <IRsend.h>
#include <IRutils.h>
#include <vector>

#include "config.h"

static_assert(sizeof(API_TOKEN) > 8, "Set a long random API_TOKEN in include/config.h");

static const uint16_t kMaxRawLength = 600;      // timings accepted or reported for RAW codes
static const uint16_t kCaptureBuffer = 1024;    // receiver buffer
static const uint8_t kCaptureTimeoutMs = 50;    // silence that ends a captured signal

WebServer server(80);
IRsend irsend(IR_SEND_PIN);
#if HAS_IR_RECEIVER
IRrecv irrecv(IR_RECV_PIN, kCaptureBuffer, kCaptureTimeoutMs, true);
#endif

static void reply(int code, const String &body) {
  server.send(code, "application/json", body);
}

// Compare without bailing out at the first wrong character.
static bool tokenMatches(const String &sent) {
  const String expected = String("Bearer ") + API_TOKEN;
  if (sent.length() != expected.length()) return false;
  uint8_t diff = 0;
  for (size_t i = 0; i < expected.length(); i++) diff |= (uint8_t)(sent[i] ^ expected[i]);
  return diff == 0;
}

static bool authorized() {
  if (tokenMatches(server.header("Authorization"))) return true;
  reply(401, "{\"error\":\"unauthorized\"}");
  return false;
}

static void handleInfo() {
  if (!authorized()) return;
  JsonDocument doc;
  doc["name"] = HOSTNAME;
  doc["ip"] = WiFi.localIP().toString();
  doc["firmware"] = "skippy-ir 1.0";
  doc["receiver"] = (HAS_IR_RECEIVER != 0);
  doc["rssi"] = WiFi.RSSI();
  String out;
  serializeJson(doc, out);
  reply(200, out);
}

static void handleSend() {
  if (!authorized()) return;
  JsonDocument doc;
  if (deserializeJson(doc, server.arg("plain"))) {
    return reply(400, "{\"error\":\"body must be JSON\"}");
  }
  const String proto = doc["protocol"] | "";
  const uint16_t repeat = doc["repeat"] | 0;

  if (proto.equalsIgnoreCase("RAW")) {
    JsonArray raw = doc["raw"].as<JsonArray>();
    if (raw.isNull() || raw.size() < 2 || raw.size() > kMaxRawLength) {
      return reply(400, "{\"error\":\"raw must be a list of 2 to 600 timings\"}");
    }
    std::vector<uint16_t> timings;
    timings.reserve(raw.size());
    for (JsonVariant v : raw) timings.push_back(v.as<uint16_t>());
    const uint16_t khz = doc["khz"] | 38;
    for (uint16_t i = 0; i <= repeat; i++) {
      irsend.sendRaw(timings.data(), timings.size(), khz);
      if (i < repeat) delay(40);
    }
    return reply(200, "{\"ok\":true}");
  }

  const decode_type_t type = strToDecodeType(proto.c_str());
  if (type == UNKNOWN) {
    return reply(400, "{\"error\":\"unknown protocol; use a name like NEC, SAMSUNG or SONY, or RAW\"}");
  }
  uint16_t bits = doc["bits"] | 0;
  if (bits == 0) bits = IRsend::defaultBits(type);
  if (bits == 0 || bits > 64) {
    return reply(400, "{\"error\":\"this protocol is too long for a single code; learn it as RAW\"}");
  }
  const String codeText = doc["code"] | "";
  const uint64_t code = strtoull(codeText.c_str(), nullptr, 16);
  if (!irsend.send(type, code, bits, repeat)) {
    return reply(400, "{\"error\":\"can't send that protocol from a single code; learn it as RAW\"}");
  }
  reply(200, "{\"ok\":true}");
}

static void handleLearn() {
  if (!authorized()) return;
#if HAS_IR_RECEIVER
  uint32_t timeoutMs = server.hasArg("timeout") ? (uint32_t)server.arg("timeout").toInt() : 8000;
  timeoutMs = max<uint32_t>(1000, min<uint32_t>(timeoutMs, 20000));

  decode_results results;
  irrecv.enableIRIn();
  while (irrecv.decode(&results)) irrecv.resume();  // drop anything captured earlier

  const uint32_t start = millis();
  while (millis() - start < timeoutMs) {
    if (irrecv.decode(&results)) {
      if (results.value == kRepeat) {  // "button held" frame; wait for the real one
        irrecv.resume();
        continue;
      }
      JsonDocument doc;
      if (results.decode_type != UNKNOWN && results.bits > 0 && results.bits <= 64) {
        char hex[24];
        snprintf(hex, sizeof(hex), "0x%llX", (unsigned long long)results.value);
        doc["protocol"] = typeToString(results.decode_type);
        doc["code"] = hex;
        doc["bits"] = results.bits;
      } else {  // unknown or very long (air conditioner) signal: keep the raw timings
        uint16_t *raw = resultToRawArray(&results);
        const uint16_t len = getCorrectedRawLength(&results);
        doc["protocol"] = "RAW";
        doc["khz"] = 38;
        JsonArray arr = doc["raw"].to<JsonArray>();
        for (uint16_t i = 0; i < len && i < kMaxRawLength; i++) arr.add(raw[i]);
        delete[] raw;
      }
      irrecv.disableIRIn();
      String out;
      serializeJson(doc, out);
      return reply(200, out);
    }
    delay(10);
  }
  irrecv.disableIRIn();
  reply(408, "{\"error\":\"no IR signal received; hold the remote close to the receiver and try again\"}");
#else
  reply(501, "{\"error\":\"this blaster has no IR receiver\"}");
#endif
}

void setup() {
  Serial.begin(115200);
  irsend.begin();

  WiFi.mode(WIFI_STA);
  WiFi.setHostname(HOSTNAME);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.printf("Connecting to %s", WIFI_SSID);
  const uint32_t started = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
    if (millis() - started > 30000) {
      Serial.println("\nWi-Fi failed, restarting");
      ESP.restart();
    }
  }
  Serial.printf("\nIP address: %s\n", WiFi.localIP().toString().c_str());

  if (MDNS.begin(HOSTNAME)) MDNS.addService("http", "tcp", 80);

  static const char *headerKeys[] = {"Authorization"};
  server.collectHeaders(headerKeys, 1);
  server.on("/info", HTTP_GET, handleInfo);
  server.on("/send", HTTP_POST, handleSend);
  server.on("/learn", HTTP_GET, handleLearn);
  server.onNotFound([]() { reply(404, "{\"error\":\"not found\"}"); });
  server.begin();
  Serial.println("Skippy IR blaster ready");
}

void loop() {
  server.handleClient();
  static uint32_t lastCheck = 0;
  if (millis() - lastCheck > 10000) {  // belt and braces on top of setAutoReconnect
    lastCheck = millis();
    if (WiFi.status() != WL_CONNECTED) WiFi.reconnect();
  }
}
