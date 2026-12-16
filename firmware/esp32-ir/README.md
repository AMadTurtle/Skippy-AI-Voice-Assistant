# Skippy IR blaster (ESP32)

An ESP32 that sends infrared codes to your TV and other remote-controlled gear, and can *learn* codes from your existing remotes. Skippy talks to it over your local network.

> **Status:** first draft, written against IRremoteESP8266 2.8.x and ArduinoJson 7. It has not been built on real hardware yet, so expect to fix small things. Issues and pull requests welcome.

## Parts (per blaster)

- ESP32 dev board
- 940 nm IR LED (one is fine; two in series or parallel give more range)
- NPN transistor such as 2N2222 / PN2222 (a GPIO pin alone is too weak for a bright LED)
- Resistors: about 1 kΩ (transistor base) and about 100 Ω (LED current limit from 5 V)
- Optional, for learning codes: a 38 kHz IR receiver module such as VS1838B or TSOP38238

## Wiring

Sending (the pin numbers are the defaults in `config.h`):

```
GPIO 4 ──[ 1 kΩ ]── base of NPN
                    emitter ── GND
5 V ──[ 100 Ω ]── IR LED anode (+)
                  IR LED cathode (−) ── collector of NPN
```

Receiver (only needed to learn codes). **Check your module's datasheet for pin order; they differ.** Typical: `OUT` to GPIO 14, `VCC` to 3.3 V, `GND` to GND.

Point the LED at the device you want to control. Many TVs have a receiver window in the lower bezel; a quick test is to watch the LED through a phone camera, which shows IR as a purple flash.

## Build and flash

1. Install [PlatformIO](https://platformio.org/) (VS Code extension or `pip install platformio`).
2. `cp include/config.example.h include/config.h` and fill in your Wi-Fi details, a hostname, and a long random token (`openssl rand -hex 24`).
3. Plug in the ESP32 and run `pio run -t upload`, then `pio device monitor` to see its IP address.

## Try it with curl

```bash
TOKEN=your-token
curl -H "Authorization: Bearer $TOKEN" http://192.168.1.60/info

# learn: press a button on a real remote within 8 seconds, pointed at the receiver
curl -H "Authorization: Bearer $TOKEN" http://192.168.1.60/learn

# send it back
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"protocol":"NEC","code":"0x20DF10EF","bits":32}' http://192.168.1.60/send
```

## Connect it to Skippy

On Skippy's settings page (`http://localhost:8765/`), open **IR remotes**:

1. **Add transmitter**: a name like `living_room`, the blaster's URL (use its IP address; `.local` names only work if your system resolves mDNS), and the token.
2. **Add device**, e.g. `living room tv`, and pick the transmitter.
3. **Add command** for each button: press **Learn from remote**, press the button on your remote, name it (`power`, `volume_up`, `hdmi_2` …), and use **Send now** to check it works.
4. Turn on **Enabled** and **Allow control**, then say *"Hey Skippy, turn on the living room TV"* or *"turn the volume up five times"*.

## API

| Request | Purpose |
|---|---|
| `GET /info` | name, IP, signal strength, whether a receiver is fitted |
| `POST /send` | `{"protocol","code","bits","repeat"}` for known protocols, or `{"protocol":"RAW","raw":[...],"khz":38}` |
| `GET /learn?timeout=8000` | wait for a button press; returns `protocol`/`code`/`bits`, or `RAW` timings for unknown and air-conditioner signals |

All requests need `Authorization: Bearer <token>`. Errors come back as `{"error":"..."}`.

## Notes

- **Security:** this is plain HTTP with a shared token, meant for your home network only. Don't expose it to the internet.
- **Air conditioners** send long state-based signals. They are learned and sent as `RAW`, which works but produces long codes.
- **Range and reliability:** a transistor-driven LED reaches across a room; a bare GPIO pin barely does. If a TV ignores commands, try `Repeat frames` under *Advanced* on the command, or learn the code again closer to the receiver.
- The default build includes every IRremoteESP8266 protocol, which is fine for an ESP32.
