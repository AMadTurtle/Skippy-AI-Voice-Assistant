// Copy this file to config.h and fill it in. config.h is git-ignored, so your Wi-Fi
// password and token never get committed.
#pragma once

#define WIFI_SSID "your-wifi-name"
#define WIFI_PASSWORD "your-wifi-password"

// Name of this blaster on the network (also used for mDNS: http://ir-living-room.local).
#define HOSTNAME "ir-living-room"

// Shared secret. Skippy sends it as "Authorization: Bearer <token>". Use a long random
// value, for example: openssl rand -hex 24
#define API_TOKEN "paste-a-long-random-token-here"

// GPIO pins. 4 and 14 are common choices; avoid pins your board uses for flash or boot.
#define IR_SEND_PIN 4      // drives the IR LED (through a transistor, see README)
#define IR_RECV_PIN 14     // output pin of the IR receiver module (for learning codes)

// Set to 0 if you did not wire up a receiver. Sending works either way; learning needs it.
#define HAS_IR_RECEIVER 1
