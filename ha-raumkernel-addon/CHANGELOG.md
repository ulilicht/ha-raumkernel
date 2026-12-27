## 1.2.23

- **Fix**: Starting playback or loading a station, URL, or favorite on a speaker that previously left a group (or has no zone) now properly creates a standalone zone and wakes the speaker itself instead of targeting the former group (#84).
- **Fix**: Volume, mute, and standby commands for an ungrouped speaker no longer affect a former group (#84).
- **Fix**: Commands hitting a stale virtual renderer port (`ECONNREFUSED`) now refresh the host device list and zone configuration, reconcile virtual renderers whose port changed while keeping the same UDN, and retry once automatically (#86).
- **Fix**: `play_media` now resolves `media-source://` IDs (including `tts.speak`) to playable URLs before loading them on the speaker (#85).
- **Fix**: Updated `node-raumkernel` to `1.2.26` (`daa403c`), fixing an unhandled `TypeError` crash on empty/invalid UPnP XML responses in `callAction`, removing deprecated `request`/`node-fetch` dependencies, fixing the `/ping` timeout with a 5 s timeout and 3-failure threshold (avoiding spurious host resets during renderer creation), and keeping `/listDevices` and `/getZones` long-polling alive after transient network errors.
- **Improvement**: Playback, media loading, and grouping failures are now reported back to Home Assistant instead of failing silently.

## 1.2.22

- **Fix**: Turning on or starting playback on a single speaker that was previously switched off while grouped now wakes only that speaker, without waking other turned-off speakers in the same group (#82).
- **Fix**: Adding a switched-off speaker to an already playing group now wakes the speaker and starts playing along on the first try.
- **Fix**: Pausing or turning off live radio streams (such as TuneIn) now stops playback cleanly (#81).
- **Fix**: Speakers that are turned off or sleeping in ECO mode no longer briefly appear as "Playing" in Home Assistant before they wake up (#81).

## 1.2.21

- **Feature**: Added `power_state` and `power_status` attributes to media player entities, allowing automations to distinguish between On, ECO mode, and Off (#78).
- **Improvement**: Speakers in automatic ECO mode now keep their cover art, station/track info, and play button visible. Manually turning off a speaker still shows it as "Off".
- **Fix**: Prevent network drop-outs and speaker crashes when starting playback while devices are in ECO mode (#78).
- **Fix**: Turning on a speaker in Home Assistant now wakes it from standby without unintentionally starting playback.
- **Fix**: Reloading the integration from Home Assistant Settings (Devices & Services) now succeeds without errors (#76).

## 1.2.20

- Feature: When the add-on updates the integration, a "Restart required" repair now appears under Settings → Repairs, with a submit button that restarts Home Assistant (like HACS does). It replaces the plain "restart required" notification (#74).
- Feature: Add shuffle and repeat controls to media player entities (#62, #75).
- Thanks to contributors @Simanias and @holli73

## 1.2.19

- Feature: Add Spotify multiroom switch to toggle between multi-room and single-room mode. Add Spotify primary room select entity to choose the active Spotify Connect speaker in multiroom mode (#73).

- Fix: Media info (title, artist, album, cover art) did not update when the track changed during playback, while the progress bar did. The position poll now also applies the track metadata returned by the same `GetPositionInfo` call, so the now-playing details stay in sync with the progress (#72).
- Thanks to contributors @Simanias and @CVossy

## 1.2.18

- Fix: Raumfeld devices sometimes do not switch to a different source if previously in Spotify Connect mode (#68).
- Fix: Prevent add-on crashes in some situations (#69).
- Fix: Add additional type and power state guards when devices are in standby or power save mode.
- Improvement: Devices create virtual zones faster when coming out of standby. 

## 1.2.17

- Maintenance release: upgrade dependencies 
- Fix: Addon crashes when sleep time is active (previous fix was not applied due to dependency issue). 

## 1.2.16

- Change: Changing the volume of a Raumfeld Device in a group now affects only the selected device and not the whole group.

## 1.2.15

- Fix track position and seek behavior 
- Fix Mute pressing won't unmute in some cases. 
- Added source icons for media player Input sensor
- Show an icon and the source name in the media player when there's no album art (e.g. Line-in, Optical, TV)

## 1.2.14

- Add `selectSource` support for Soundbars and Sounddecks (TV_ARC, OpticalIn).
- Add Line-in switching for devices that don't support `Source Select` but have a physical Line-in input (e.g. Stereo M/L/R speakers).
- Add a separate "Eco mode" button per room, which puts the device into automatic standby (`EnterAutomaticStandby`) without affecting the existing "Off" button (`EnterManualStandby`).
- Add two new sensor entities per room: "Power status" (`Off` / `On` / `ECO mode`) and "Input" (current source: Streaming, Line-in, Optical, TV, Spotify, Radio).
- Track and broadcast the current "Source Select" value for soundbars/sounddecks, with periodic refresh to detect external changes (e.g. TV auto-switching to ARC).

Credits to contributor Simanias

## 1.2.13

- Fix track images which are hosted on Raumfeld devices (e.g. Local music, Tidal) not showing up.
- Add information/debug page to the addon (reachable at the default port).

## 1.2.12

- Added a setting to manually set the Raumfeld host address if auto discovery fails.

## 1.2.11

- Add support for media_content_id. It is now possible to see which media is currently playing.

## 1.2.10

- Fixes a crash if homeassistant sends a "prev" command even if prev is not allowed
- Fix issues with seek.

## 1.2.9

- Automatic install of integration

## 1.2.7

- Add Seek
- Improved Zone Handling
- Reboot Devices

## 1.2.2

- Add reboot feature to restart Raumfeld devices via SSH

## 1.0.0

- Initial release
