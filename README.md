# Home Assistant Add-on & Integration for Teufel Raumfeld devices

This project provides a Home Assistant integration for Teufel Raumfeld devices, based on `node-raumkernel`.

- ⚠️ **Pre-release:** _This project is currently in a pre-release state. Use at your own risk._
- 🤖 **AI Assisted:** _This project is created using AI assistants, with some manual adjustments._

It consists of:

- A **Home Assistant Add-on** wrapping node-raumkernel and exposing a WebSocket API.
- A **Home Assistant Integration** (Custom Component) that communicates with the Add-on.

## 🎵 Key Features

- **All key features of Raumfeld integrated:** Playback information, Play, Pause, Prev/Back, Volume, Turn on/off
- **Spotify Support:** Stable support if Raumfeld devices are in Spotify single room mode.
- **Room and Zone Handling:** Supports multi-room. Allows grouping/ungrouping of Raumfeld devices.
- **Music Assistant:** Integrates well with Music Assistant.
- **Fast reaction times and efficient device usage:** Works well, for example, if you send multiple volume increase commands in quick succession (e.g., through a Zigbee remote).
- **Reboot Raumfeld Devices:** Dedicated button to reboot Raumfeld devices if necessary. The addon itself has a minimal footprint on the speakers.

## Installation

### Option A: Bundled Installation of Add-on and Integration

1. In Home Assistant, go to **Settings > Add-ons > Add-on Store**.
2. Add [this repository](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fulilicht%2Fha-raumkernel) to Homeassistant and install the **Raumkernel: Addon for Raumfeld devices**:

[![add Repository to Home Assistant and Install Add-on](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=4161e1f2_ha-raumkernel-addon&repository_url=https%3A%2F%2Fgithub.com%2Fulilicht%2Fha-raumkernel)

4. Start the Add-on. It will automatically install the integration on first startup.
5. Restart Home Assistant.
6. Go to **Settings > Devices & Services > Add Integration** and search for **Raumkernel: Addon for Raumfeld devices**.

### Option B: Separate Installation of Add-on and Integration

#### 1. Install the Add-on

1. In Home Assistant, go to **Settings > Add-ons > Add-on Store**.
2. Add [this repository](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fulilicht%2Fha-raumkernel) to Homeassistant and install the **Raumkernel: Addon for Raumfeld devices**:

[![add Repository to Home Assistant and Install Add-on](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=4161e1f2_ha-raumkernel-addon&repository_url=https%3A%2F%2Fgithub.com%2Fulilicht%2Fha-raumkernel)

3. Check the configuration: Disable automatic installation of the integration.
4. **Start** the Add-on. It will be available unter your homeassistant IP on the configured port, e.g. http://homeassistant.local:3000

#### 2. Install the Integration through HACS

1. Ensure the Add-on is running.
2. In HACS, add this repository [https://github.com/ulilicht/ha-raumkernel](https://github.com/ulilicht/ha-raumkernel) as a **Custom Repository** (Type: Integration).
3. Restart Home Assistant.
4. Go to **Settings > Devices & Services > Add Integration** and search for **Raumkernel: Integration for Teufel Raumfeld devices**.
5. Install the integration. On first start, you will be asked for the adress of your Addon - default is localhost:3000.

⚠️ If you want to switch from HACS to Option A (automatic install), you need to completely remove the `custom_components/teufel_raumfeld_raumkernel` folder previously created by HACS.

### Option C: Docker (without Supervisor)

If you run Home Assistant in Docker (without add-on/Supervisor support), you can run the Raumkernel server as a standalone container.

#### 1. Start the Raumkernel container

```bash
docker-compose -f docker-compose.standalone.yml up -d
```

The server will be available at `http://<your-docker-host>:3000`.

**Configuration** is done via environment variables in `docker-compose.standalone.yml`:

| Variable        | Default   | Description                                       |
| --------------- | --------- | ------------------------------------------------- |
| `PORT`          | `3000`    | Server port                                       |
| `RAUMFELD_HOST` | _(empty)_ | Raumfeld host IP. Leave empty for auto-discovery. |
| `LOG_LEVEL`     | `2`       | Log verbosity                                     |

#### 2. Install the Integration

1. In HACS, add this repository [https://github.com/ulilicht/ha-raumkernel](https://github.com/ulilicht/ha-raumkernel) as a **Custom Repository** (Type: Integration).
2. Install the `Raumkernel` extension
3. Restart Home Assistant.
4. Go to **Settings > Devices & Services > Add Integration** and search for **Raumkernel**.
5. Enter the IP/hostname of your Docker host and port `3000`.

## Key Concepts: Rooms vs Zones

Understanding how Raumfeld organizes devices is key to using this integration:

- **Room**: A logical group of one or more physical speakers (e.g., a stereo pair).
- **Zone**: A dynamic grouping of one or more Rooms playing the same music synchronously. Zones have **dynamic identifiers** (`zoneUdn`) that change whenever the group composition changes.

### How this integration handles them:

1. **Stable Room Entities**: Home Assistant entities are created for **Rooms**, not Zones. This ensures your entities are stable and don't disappear when you group or ungroup speakers.
2. **Transparent Control**: When you send a command (Play, Pause, Volume) to a Room entity:
   - If the room is **standalone**, the command is sent to the room's own renderer.
   - If the room is **grouped**, the command is routed to the **Zone's Virtual Renderer**, affecting the entire group synchronously.
3. **Mode Abstraction**: The integration automatically handles transitions between playback modes (e.g., switching from Spotify Connect to a Raumfeld Favorite).

## Grouping Sonos speakers with Raumfeld rooms (Sonos bridge)

Raumfeld and Sonos cannot form a native group, and Home Assistant's join dialog
only offers players of the same integration. The Sonos bridge works around this:

1. Set up HA's Sonos integration as usual.
2. Open **Settings → Devices & services → Raumkernel → Configure** and select the
   Sonos players to bridge.
3. Each selected speaker gets a proxy player `<name> (Raumfeld)`. Join it to a
   Raumfeld room like any other Raumfeld room (more-info → join, or
   `media_player.join`).

While joined, the Sonos plays the zone's current stream (re-sent on station /
track changes), follows play / pause / stop, and is seeked to the zone's position
for tracks. Transport controls on the proxy control the Raumfeld zone; volume
controls the Sonos. Playing other content on the proxy (or on the Sonos itself)
leaves the zone. Multiple Sonos in one zone are grouped natively by Sonos.

**Sync offset:** each bridged Sonos gets a `Sync offset` number entity (seconds).
Raumfeld and Sonos buffer streams differently, so they drift apart by a constant
amount (typically 1–2 s, Sonos behind). With a non-zero offset the Sonos fetches
radio streams through a small relay in Home Assistant: a negative value drops the
start of the server's connect burst (Sonos plays earlier), a positive value holds
the stream back (Sonos plays later). Adjust it by ear while playing; −1.5 s is a
good starting point. For tracks the offset is applied to the seek position. With
the relay active the Sonos app shows Home Assistant as the source; the proxy player
in HA still shows the station and title.

**Line-in:** a Raumfeld device's line-in (e.g. with a Bluetooth receiver) can be
mirrored too. A Sonos always plays a live input a few seconds late, so while one
is joined, Home Assistant buffers the line-in and both the Raumfeld zone and the
Sonos play it from there, about 5 s behind the source (as MP3, 320 kbit/s). The
offset between the two is measured (from the position counters of the players) and
corrected while playing; `Line-in sync offset` adds to that, 0 is usually right. When the last Sonos
leaves, the zone returns to its direct line-in.

**Network line-ins:** in the same *Configure* dialog, add receivers as
`Name = IP address`. They appear as a source of all Raumfeld rooms and of the proxy
players, which can play them without any Raumfeld room.
Raumfeld rooms grouped from the proxy player then join in. Any receiver that
offers a live FLAC stream at such an address works, not only Raumfeld devices.

**Sonos as master (shared music folder):** if the Sonos plays a track from a
network share that the Raumfeld library indexes too, and you group Raumfeld rooms
from the proxy player (or join the proxy from an *idle* Raumfeld room), the
Raumfeld zone takes the track over: it starts the share's folder at that track
and at the Sonos' position, and the Sonos then follows the zone as usual. The
file path below the share folder is matched with the Raumfeld folder
"`<folder> on <host>`" in *My Music → By Folder*. Other Sonos sources (Spotify,
Sonos radio, AirPlay) cannot be handed over; then the Sonos follows the zone.

Limitations: the two systems use independent streams, so sync is close but not
sample-accurate.
Only sources with an HTTP stream can be mirrored (TuneIn/radio, Raumfeld library,
URLs, line-in); Spotify Connect cannot. The proxy attribute `bridge_status`
shows `mirroring`, `idle`, `unsupported_source` or `error`.

## Development

See [DEVELOPMENT.md](DEVELOPMENT.md) in the repository folder for information on how to develop and deploy this addon.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Legal Disclaimer

This is an unofficial project and is not affiliated with Lautsprecher Teufel GmbH.
"Teufel" and "Raumfeld" are registered trademarks of Lautsprecher Teufel GmbH.
The use of this software is at your own risk.

**Rechtlicher Hinweis:**
Dies ist ein inoffizielles Projekt und steht in keinerlei Verbindung zur Lautsprecher Teufel GmbH.
"Teufel" und "Raumfeld" sind eingetragene Marken der Lautsprecher Teufel GmbH.
Die Nutzung der Software erfolgt auf eigene Gefahr.
