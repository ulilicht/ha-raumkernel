/**
 * RaumkernelHelper - Manages Raumfeld devices for Home Assistant integration
 * 
 * ARCHITECTURE OVERVIEW:
 * ---------------------
 * The Raumfeld system uses several types of identifiers that are easy to confuse:
 * 
 * 1. RENDERER UDN (rendererUdn)
 *    - Physical device hardware identifier
 *    - Example: uuid:11111111-1111-1111-1111-111111111111
 *    - Used to: Look up physical MediaRenderer objects in deviceManager.mediaRenderers
 * 
 * 2. ROOM UDN (roomUdn)  
 *    - Logical room identifier
 *    - Example: uuid:22222222-2222-2222-2222-222222222222
 *    - Used to: Identify entities in Home Assistant, zone management operations
 * 
 * 3. ZONE UDN (zoneUdn)
 *    - Virtual renderer identifier (dynamic, changes with zone composition)
 *    - Example: uuid:33333333-3333-3333-3333-333333333333
 *    - Used to: Control grouped playback via MediaRendererVirtual
 * 
 * CRITICAL: These are NOT interchangeable!
 * - zoneManager.connectRoomToZone() expects a ROOM UDN
 * - zoneManager.zoneMap maps ROOM UDNs to their authoritative ZONE UDN ("" if unassigned)
 * - deviceManager.mediaRenderers is keyed by RENDERER UDN
 * - deviceManager.mediaRenderersVirtual is keyed by ZONE UDN
 */

import { JSDOM } from 'jsdom';
import * as RaumkernelLib from 'node-raumkernel';
import { EventEmitter } from 'events';
import { createRequire } from 'module';

// Patch node-raumkernel MediaDataConverter to handle items with missing upnp:class (e.g. bare <item restricted="1" />)
const require = createRequire(import.meta.url);
try {
    const MediaDataConverter = require('node-raumkernel/lib/lib.mediaDataConverter');
    if (MediaDataConverter?.prototype?.convertContainer) {
        const origConvertContainer = MediaDataConverter.prototype.convertContainer;
        MediaDataConverter.prototype.convertContainer = function(_mediaContainer) {
            if (_mediaContainer && !_mediaContainer['upnp:class']) {
                _mediaContainer['upnp:class'] = ['object.item'];
            }
            return origConvertContainer.call(this, _mediaContainer);
        };
    }
} catch (e) {
    console.warn('Could not patch MediaDataConverter:', e.message);
}

// ============================================================================
// TYPE DEFINITIONS (JSDoc for IDE support)
// ============================================================================

/**
 * @typedef {Object} RoomInfo
 * @property {string} name - Display name of the room
 * @property {string} roomUdn - Logical room identifier for zone operations
 * @property {string} rendererUdn - Physical device identifier
 * @property {string|null} zoneUdn - Current zone this room belongs to
 * @property {string[]} zoneMembers - UDNs of other rooms in the same zone
 * @property {string|null} zoneName - Display name of the current zone
 */

/**
 * @typedef {Object} NowPlayingState
 * @property {string} artist - Current artist name
 * @property {string} track - Current track title
 * @property {string} image - Album art URL (https)
 * @property {boolean} isPlaying - Whether playback is active
 * @property {boolean} isLoading - Whether transitioning between tracks
 * @property {boolean} isMuted - Whether audio is muted
 * @property {number} volume - Volume level (0-100)
 * @property {boolean} canPlayPause - Whether play/pause is available
 * @property {boolean} canPlayNext - Whether next track is available
 * @property {boolean} canPlayPrev - Whether previous track is available
 * @property {string} duration - Track duration
 * @property {string} position - Current playback position
 * @property {boolean} shuffle - Whether shuffle is active
 * @property {'off'|'one'|'all'} repeat - Current repeat mode
 */

/**
 * @typedef {Object} RoomState
 * @property {string} name - Room display name
 * @property {string} udn - Room UDN (stable identifier)
 * @property {string} roomUdn - Same as udn (for compatibility)
 * @property {string} rendererUdn - Physical renderer UDN
 * @property {boolean} isZone - Always false (we expose rooms, not zones)
 * @property {string|null} zoneUdn - Current zone UDN if grouped
 * @property {string|null} zoneName - Zone display name if grouped
 * @property {string[]} zoneMembers - Room UDNs of zone members
 * @property {boolean} isPlaying - Whether room is playing
 * @property {NowPlayingState} nowPlaying - Current playback state
 */

/**
 * @typedef {Object} MediaMetadata
 * @property {string} track - Track title
 * @property {string} artist - Artist name
 * @property {string} album - Album name
 * @property {string} image - Album art URL
 * @property {string} classString - UPnP object class
 */

// ============================================================================
// LOGGING CONFIGURATION
// ============================================================================

const LOG_PREFIX = {
    REGISTRY: '[Registry]',
    RENDERER: '[Renderer]',
    COMMAND: '[Command]',
    MEDIA: '[Media]',
    BROWSE: '[Browse]'
};

// UPnP AVTransport play modes mapped to shuffle/repeat (Home Assistant semantics).
// There is no "shuffle + repeat one" mode, so that combination falls back to REPEAT_ONE.
const PLAY_MODES = {
    NORMAL: { shuffle: false, repeat: 'off' },
    SHUFFLE: { shuffle: true, repeat: 'off' },
    REPEAT_ONE: { shuffle: false, repeat: 'one' },
    REPEAT_ALL: { shuffle: false, repeat: 'all' },
    RANDOM: { shuffle: true, repeat: 'all' }
};

// ============================================================================
// MAIN CLASS
// ============================================================================

class RaumkernelHelper extends EventEmitter {
    constructor({ raumkernel = null, autoInit = true } = {}) {
        super();
        /** @type {RaumkernelLib.Raumkernel} */
        this.raumkernel = raumkernel ?? new RaumkernelLib.Raumkernel();

        // Configure manual host if set
        if (process.env.RAUMFELD_HOST && process.env.RAUMFELD_HOST.trim() !== '') {
            this.raumkernel.settings.raumfeldHost = process.env.RAUMFELD_HOST.trim();
            console.log(`[RK] [INFO] Using configured Raumfeld Host: ${this.raumkernel.settings.raumfeldHost}`);
        }

        /** @type {Map<string, RoomInfo>} Room registry keyed by RENDERER UDN */
        this._rooms = new Map();

        /** @type {Map<string, boolean>} Source Select capability cache keyed by RENDERER UDN */
        this._roomCapabilities = new Map();

        /** @type {Map<string, boolean>} Line-in capability cache keyed by RENDERER UDN */
        this._roomLineInCapabilities = new Map();

        /** @type {Map<string, string>} Current "Source Select" value cache keyed by RENDERER UDN */
        this._roomCurrentSourceCache = new Map();

        /** @type {Map<string, number>} Timestamp until which a cached "LineIn" source should not be
         *  overridden by stale URI-based detection (renderer reconnect after Line-in switch) */
        this._roomLineInGraceUntil = new Map();

        /** @type {Map<string, { promise: Promise<void>, timestamp: number }>} Rooms currently waking from standby */
        this._wakingRooms = new Map();

        /** @type {Map<string, Promise<*>>} In-flight standalone zone creations keyed by ROOM UDN */
        this._creatingZones = new Map();

        /** @type {Promise<boolean>|null} In-flight device/zone list refresh for stale endpoint recovery */
        this._refreshInFlight = null;

        /** @type {number} Timestamp of last host device/zone list refresh (cooldown guard) */
        this._lastRefreshAt = 0;

        /** @type {{isReady: boolean, availableRooms: RoomState[], favourites: []}} */
        this._state = {
            isReady: false,
            availableRooms: [],
            favourites: [],
            spotifyMode: null,
            spotifyPrimaryRoom: null,
            spotifyPrimaryRoomUdn: null
        };
        this._systemHost = null;

        this._setupLogging();
        this._setupEventHandlers();
        if (autoInit) {
            this.raumkernel.init();
        }
    }

    // ========================================================================
    // INITIALIZATION
    // ========================================================================

    _setupLogging() {
        const logLevel = process.env.LOG_LEVEL ? parseInt(process.env.LOG_LEVEL) : 2;
        this.raumkernel.createLogger(logLevel);

        const formatLogPayload = (payload) => {
            if (typeof payload === 'string') {
                return payload;
            }
            if (payload instanceof Error) {
                return payload.stack || `${payload.name}: ${payload.message}`;
            }
            if (typeof payload === 'object' && payload !== null) {
                try {
                    return JSON.stringify(payload);
                } catch {
                    return String(payload);
                }
            }
            return String(payload ?? '');
        };

        const logPrefixes = ['ERROR', 'WARN ', 'INFO ', 'VERB ', 'DEBUG', 'SILLY'];
        this.raumkernel.logger.on('log', (data) => {
            const logStr = formatLogPayload(data.log);

            // Suppress or downgrade expected errors
            if (data.logType === 0) {
                if (logStr.includes('Source Select') && logStr.includes('GetDeviceSetting')) {
                    return;
                }
                if (logStr.includes('Stop on') && logStr.includes('failed')) {
                    // Raumfeld renderers return UPnP error 701 when Stop is called in Spotify mode.
                    // Downgrade to DEBUG log as this error is expected and handled gracefully.
                    console.log(`[RK] [DEBUG] ${logStr}`);
                    return;
                }
            }

            let fullMsg = logStr;
            if (data.metadata) {
                fullMsg += ` | Meta: ${formatLogPayload(data.metadata)}`;
            }

            const prefix = logPrefixes[data.logType] || `LVL${data.logType}`;
            console.log(`[RK] [${prefix}] ${fullMsg}`);
        });
    }

    _setupEventHandlers() {
        this.raumkernel.on('systemHostFound', (host) => {
            this._systemHost = host;
        });

        this.raumkernel.on('systemReady', (ready) => {
            console.log(`${LOG_PREFIX.REGISTRY} System ready: ${ready}`);
            this._state.isReady = ready;
            if (ready) {
                // If we have a fixed host, we might want to log it
                if (this.raumkernel.getSettings().raumfeldHost !== "0.0.0.0") {
                    console.log(`${LOG_PREFIX.REGISTRY} Connected to fixed host: ${this.raumkernel.getSettings().raumfeldHost}`);
                }
                this._refreshRoomRegistry();

                // Process initial zone state
                const zoneManager = this._getZoneManager();
                this._updateSpotifyState(zoneManager?.zoneConfiguration);
                if (zoneManager && zoneManager.zoneState) {
                    console.log(`${LOG_PREFIX.REGISTRY} Processing initial zone state`);
                    this._handleZoneStateChange(zoneManager.zoneState);
                }

                // Periodically refresh the "Source Select" value for soundbars/sounddecks
                // to pick up changes made outside of HA (e.g. TV auto-switching to ARC).
                if (!this._sourcePollInterval) {
                    this._sourcePollInterval = setInterval(() => {
                        this._pollCurrentSources().catch((err) => {
                            console.error(`${LOG_PREFIX.REGISTRY} Error in source poll:`, err?.message || err);
                        });
                    }, 30000);
                }
            }
        });

        this.raumkernel.on('systemHostLost', () => {
            console.log(`${LOG_PREFIX.REGISTRY} System host lost`);
            this._systemHost = null;
            this._resetState();
        });

        this.raumkernel.on('combinedZoneStateChanged', (data) => {
            this._handleZoneStateChange(data);
        });

        this.raumkernel.on('zoneConfigurationChanged', (config) => {
            this._updateSpotifyState(config);
            this._broadcastRoomStates();
        });

        this.raumkernel.on('deviceListChanged', (deviceList) => {
            this._reconcileVirtualRendererLocations(deviceList);
        });

        this.raumkernel.on('rendererStateChanged', () => {
            this._broadcastRoomStates();
        });

        this.raumkernel.on('rendererStateKeyValueChanged', (mediaRenderer, key, oldValue, newValue) => {
            // Trigger position poll on track/state changes for immediate HA updates
            // Recognised keys: 'TransportState' (playing), 'CurrentTrackMetaData' (new track)
            if ((key === 'TransportState' && newValue === 'PLAYING') ||
                (key === 'CurrentTrackMetaData')) {
                setTimeout(() => {
                    this._pollPositionForRenderer(mediaRenderer).catch(() => {});
                }, 500);
            }
        });
    }

    _resetState() {
        this._stopPositionPolling();
        this._refreshInFlight = null;
        this._lastRefreshAt = 0;
        this._state = {
            isReady: false,
            availableRooms: [],
            favourites: [],
            spotifyMode: null,
            spotifyPrimaryRoom: null,
            spotifyPrimaryRoomUdn: null
        };
        this._rooms.clear();
    }

    // ========================================================================
    // PUBLIC API - State Access
    // ========================================================================

    /**
     * Returns the current state for broadcasting to clients
     */
    getState() {
        return this._state;
    }

    _updateSpotifyState(config) {
        const mode = config?.zoneConfig?.$?.spotifyMode;
        if (mode === 'multiRoom' || mode === 'singleRoom') {
            this._state.spotifyMode = mode;
        }

        let primaryRoomName = null;
        let primaryRoomUdn = null;
        let primaryZoneUdn = null;

        const zonesRoot = config?.zoneConfig?.zones;
        if (zonesRoot) {
            const rootArray = Array.isArray(zonesRoot) ? zonesRoot : [zonesRoot];
            for (const root of rootArray) {
                if (!root?.zone) continue;
                const zoneArray = Array.isArray(root.zone) ? root.zone : [root.zone];
                for (const zone of zoneArray) {
                    if (zone?.$?.spotifyConnect) {
                        primaryZoneUdn = zone.$.udn;
                        const rooms = zone.room;
                        if (rooms) {
                            const roomArray = Array.isArray(rooms) ? rooms : [rooms];
                            if (roomArray.length > 0 && roomArray[0]?.$) {
                                primaryRoomName = roomArray[0].$.name ?? null;
                                primaryRoomUdn = roomArray[0].$.udn ?? null;
                            }
                        }
                        break;
                    }
                }
                if (primaryZoneUdn) break;
            }
        }

        this._state.spotifyPrimaryRoom = primaryRoomName;
        this._state.spotifyPrimaryRoomUdn = primaryRoomUdn;
        this._state.spotifyPrimaryZoneUdn = primaryZoneUdn;
    }

    async setSpotifyMode(multiroom) {
        const host = this._systemHost || this.raumkernel.getSettings().raumfeldHost;
        if (!host || host === '0.0.0.0') {
            throw new Error('Raumfeld system host not available');
        }

        const mode = multiroom ? 'multiRoom' : 'singleRoom';
        const port = this.raumkernel?.getSettings()?.raumfeldHostRequestPort || 47365;
        const response = await fetch(
            `http://${host}:${port}/setSpotifyMode?mode=${mode}`,
            { redirect: 'follow', signal: AbortSignal.timeout(5000) }
        );

        if (!response.ok) {
            throw new Error(`setSpotifyMode failed: HTTP ${response.status}`);
        }
    }

    async setSpotifyPrimaryRoom(roomNameOrUdn) {
        const host = this._systemHost || this.raumkernel.getSettings().raumfeldHost;
        if (!host || host === '0.0.0.0') {
            throw new Error('Raumfeld system host not available');
        }

        if (!roomNameOrUdn) {
            throw new Error('Room name or UDN must be provided');
        }

        // Find room in registered rooms map
        let targetRoom = null;
        for (const room of this._rooms.values()) {
            if (room.roomUdn === roomNameOrUdn || room.name === roomNameOrUdn) {
                targetRoom = room;
                break;
            }
        }

        // Fallback: search mediaRenderers in deviceManager
        if (!targetRoom) {
            const deviceManager = this._getDeviceManager();
            if (deviceManager) {
                for (const renderer of deviceManager.mediaRenderers.values()) {
                    const roomUdn = renderer.roomUdn ? renderer.roomUdn() : null;
                    const name = renderer.roomName ? renderer.roomName() : null;
                    if (roomUdn === roomNameOrUdn || name === roomNameOrUdn) {
                        targetRoom = { roomUdn, name };
                        break;
                    }
                }
            }
        }

        if (!targetRoom) {
            throw new Error(`Room not found: ${roomNameOrUdn}`);
        }

        const zoneManager = this._getZoneManager();
        if (!zoneManager) {
            throw new Error('ZoneManager not available');
        }

        let zoneUdn = zoneManager.getZoneUDNFromRoomUDN(targetRoom.roomUdn);

        // If room is unassigned (not currently in a zone), create a zone for it
        if (!zoneUdn) {
            console.log(`${LOG_PREFIX.REGISTRY} Room ${targetRoom.name} (${targetRoom.roomUdn}) has no zone. Creating zone...`);
            await zoneManager.connectRoomToZone(targetRoom.roomUdn, '', false);
            // Wait up to 3s for zone to be assigned
            const startTime = Date.now();
            while (!zoneUdn && (Date.now() - startTime < 3000)) {
                await new Promise(resolve => setTimeout(resolve, 150));
                zoneUdn = zoneManager.getZoneUDNFromRoomUDN(targetRoom.roomUdn);
            }
        }

        if (!zoneUdn) {
            throw new Error(`Could not determine zone for room: ${targetRoom.name}`);
        }

        console.log(`${LOG_PREFIX.REGISTRY} Setting Spotify primary zone to ${zoneUdn} for room ${targetRoom.name}`);
        const port = this.raumkernel?.getSettings()?.raumfeldHostRequestPort || 47365;
        const response = await fetch(
            `http://${host}:${port}/setSpotifyZone?udn=${encodeURIComponent(zoneUdn)}`,
            { redirect: 'follow', signal: AbortSignal.timeout(5000) }
        );

        if (!response.ok) {
            throw new Error(`setSpotifyZone failed: HTTP ${response.status}`);
        }

        // Optimistically update state
        this._state.spotifyPrimaryRoom = targetRoom.name;
        this._state.spotifyPrimaryRoomUdn = targetRoom.roomUdn;
        this._state.spotifyPrimaryZoneUdn = zoneUdn;
        this.emit('roomStatesUpdated', this._state);
    }

    // ========================================================================
    // ROOM REGISTRY MANAGEMENT
    // ========================================================================

    /**
     * Refreshes the room registry from current device state.
     * Called on system ready and when devices change.
     */
    _refreshRoomRegistry() {
        const deviceManager = this._getDeviceManager();
        if (!deviceManager) return;

        for (const [rendererUdn, renderer] of deviceManager.mediaRenderers) {
            if (this._rooms.has(rendererUdn)) continue;

            const roomInfo = this._createRoomInfo(rendererUdn, renderer);

            // Skip rooms with empty name or roomUdn - this happens when the device
            // is discovered before the zone configuration is available from the host.
            // The room will be added on subsequent updates when metadata is populated.
            if (!roomInfo.name || !roomInfo.roomUdn) {
                console.log(`${LOG_PREFIX.REGISTRY} Skipping renderer ${rendererUdn}: ` +
                    `incomplete metadata (name: "${roomInfo.name}", roomUdn: "${roomInfo.roomUdn}")`);
                continue;
            }

            this._rooms.set(rendererUdn, roomInfo);

            console.log(`${LOG_PREFIX.REGISTRY} Added: ${roomInfo.name} ` +
                `(room: ${roomInfo.roomUdn}, renderer: ${roomInfo.rendererUdn})`);

            // Detect capabilities if getting a new room
            this._detectCapabilities(rendererUdn, renderer);
        }

        this._broadcastRoomStates();
    }

    /**
     * Creates a RoomInfo object from a renderer
     * @param {string} rendererUdn 
     * @param {*} renderer 
     * @returns {RoomInfo}
     */
    _createRoomInfo(rendererUdn, renderer) {
        const name = renderer.roomName?.() ?? renderer.name?.() ?? 'Unknown Room';
        const roomUdn = renderer.roomUdn?.() ?? rendererUdn;

        return {
            name,
            roomUdn,
            rendererUdn,
            zoneUdn: null,
            zoneMembers: [roomUdn],
            zoneName: null,
            sourceSwitchingSupported: this._roomCapabilities.get(rendererUdn) || false,
            lineInSupported: this._roomLineInCapabilities.get(rendererUdn) || false
        };
    }

    /**
     * Updates zone mappings when zone state changes
     * @param {*} combinedStateData 
     */
    _handleZoneStateChange(combinedStateData) {
        const state = JSON.parse(JSON.stringify(combinedStateData));

        this._refreshRoomRegistry();
        this._updateZoneMappings(state);
        this._broadcastRoomStates();
    }

    /**
     * Maps rooms to their current zones based on combined zone state
     * @param {{zones: Array}} combinedState 
     */
    _updateZoneMappings(combinedState) {
        if (!combinedState?.zones) return;

        // Reset all zone mappings
        for (const room of this._rooms.values()) {
            room.zoneUdn = null;
            room.zoneMembers = [room.roomUdn];
            room.zoneName = null;
        }

        // Apply zone mappings from state
        for (const zone of combinedState.zones) {
            // Log zone details for debugging
            // console.log(`${LOG_PREFIX.REGISTRY} Processing zone: ${zone.udn} (isZone: ${zone.isZone}, name: ${zone.name})`);

            if (!zone.isZone) continue;

            const memberUdns = zone.rooms?.map(r => r.udn) ?? [];
            // console.log(`${LOG_PREFIX.REGISTRY} Zone ${zone.name} (${zone.udn}) has members: ${memberUdns.join(', ')}`);

            for (const memberUdn of memberUdns) {
                const room = this._findRoomByAnyUdn(memberUdn);
                if (room) {
                    room.zoneUdn = zone.udn;
                    room.zoneMembers = memberUdns;
                    room.zoneName = zone.name;
                    // console.log(`${LOG_PREFIX.REGISTRY} Mapped room ${room.name} to zone ${zone.name}`);
                } else {
                    console.warn(`${LOG_PREFIX.REGISTRY} Could not find room for member UDN: ${memberUdn}`);
                }
            }
        }
    }

    /**
     * Builds and publishes the room state array
     */
    _broadcastRoomStates() {
        const rooms = [];

        for (const room of this._rooms.values()) {
            const nowPlaying = this._getNowPlayingForRoom(room);
            const zoneUdn = this._getZoneUdnForRoom(room);

            rooms.push({
                name: room.name,
                udn: room.roomUdn,
                roomUdn: room.roomUdn,
                rendererUdn: room.rendererUdn,
                isZone: false,
                zoneUdn,
                currentZoneUdn: zoneUdn, // Alias for compatibility
                zoneName: zoneUdn ? room.zoneName : null,
                zoneMembers: zoneUdn ? room.zoneMembers : [room.roomUdn],
                sourceSwitchingSupported: room.sourceSwitchingSupported || false,
                lineInSupported: room.lineInSupported || false,
                isPlaying: nowPlaying.isPlaying,
                nowPlaying
            });
        }

        rooms.sort((a, b) => a.name.localeCompare(b.name));
        this._state.availableRooms = rooms;

        this.emit('roomStatesUpdated', this._state);

        // Start or stop position polling based on active playback
        const anyPlaying = rooms.some(r => r.isPlaying);
        if (anyPlaying) {
            this._startPositionPolling();
        } else {
            this._stopPositionPolling();
        }
    }

    _startPositionPolling() {
        if (this._positionPollInterval) return;
        console.log(`${LOG_PREFIX.REGISTRY} Starting playback position polling loop`);
        this._positionPollInterval = setInterval(() => this._pollPlaybackPositions(), 5000);
        this._pollPlaybackPositions();
    }

    _stopPositionPolling() {
        if (!this._positionPollInterval) return;
        console.log(`${LOG_PREFIX.REGISTRY} Stopping playback position polling loop`);
        clearInterval(this._positionPollInterval);
        this._positionPollInterval = null;
    }

    _pollPlaybackPositions() {
        const deviceManager = this._getDeviceManager();
        if (!deviceManager) return;

        const playingRenderers = new Map();

        for (const room of this._rooms.values()) {
            const renderer = this._getRendererForRoom(room);
            if (renderer && renderer.rendererState?.TransportState === 'PLAYING') {
                playingRenderers.set(renderer.udn(), renderer);
            }
        }

        if (playingRenderers.size === 0) {
            this._stopPositionPolling();
            return;
        }

        for (const renderer of playingRenderers.values()) {
            // Re-check TransportState before UPnP call to prevent node-raumkernel
            // from logging errors if the renderer stopped playing in the meantime.
            if (renderer.rendererState?.TransportState !== 'PLAYING') continue;

            // Skip position polling for live broadcast streams (radio)
            if (this._isBroadcastRenderer(renderer)) continue;

            renderer.getPositionInfo().then((posInfo) => {
                this._applyPositionInfo(renderer, posInfo);
            }).catch(() => {
                // Ignore errors (e.g. renderer stopped mid-call)
            });
        }
    }

    async _pollPositionForRenderer(mediaRenderer) {
        if (!mediaRenderer) return;
        try {
            if (mediaRenderer.rendererState?.TransportState !== 'PLAYING') return;
            // Skip broadcast renderers
            if (this._isBroadcastRenderer(mediaRenderer)) return;
            const posInfo = await mediaRenderer.getPositionInfo();
            this._applyPositionInfo(mediaRenderer, posInfo);
        } catch {
            // Ignore errors (e.g. renderer stopped mid-call)
        }
    }

    _applyPositionInfo(renderer, posInfo) {
        if (!posInfo || !posInfo.RelTime) return;
        renderer.rendererState.RelativeTimePosition = posInfo.RelTime;
        if (posInfo.TrackDuration && posInfo.TrackDuration !== '00:00:00') {
            renderer.rendererState.CurrentTrackDuration = posInfo.TrackDuration;
        }
        // GetPositionInfo also returns the current track's metadata; keep it
        // in sync so title/artist/album/cover update when the track changes
        // (not just the progress bar).
        if (posInfo.TrackMetaData && posInfo.TrackMetaData !== 'NOT_IMPLEMENTED') {
            renderer.rendererState.CurrentTrackMetaData = posInfo.TrackMetaData;
        }
        this._broadcastRoomStates();
    }

    /**
     * Checks if renderer is playing a live broadcast stream (e.g., radio).
     * Such streams lack seekable duration, so position polling is skipped.
     *
     * @param {*} renderer - A node-raumkernel media renderer instance
     * @returns {boolean}
     */
    _isBroadcastRenderer(renderer) {
        const uri = (renderer?.rendererState?.AVTransportURI || '').toLowerCase();
        if (uri.includes('tunein')) return true;

        const meta = renderer?.rendererState?.CurrentTrackMetaData ||
            renderer?.rendererState?.AVTransportURIMetaData || '';
        if (!meta) return false;
        // Use regex to avoid expensive JSDOM parsing in the polling loop
        const match = meta.match(/<upnp:class[^>]*>([^<]+)<\/upnp:class>/i);
        const classStr = match ? match[1].toLowerCase() : '';
        return classStr.includes('audiobroadcast') || classStr.includes('radio');
    }

    // ========================================================================
    // ROOM LOOKUP
    // ========================================================================

    /**
     * Finds a room by UDN or name
     * @param {string} identifier - Room UDN, zone UDN, or partial name
     * @returns {RoomState|undefined}
     */
    findRoom(identifier) {
        if (!identifier || typeof identifier !== 'string') return undefined;

        const rooms = this._state.availableRooms;

        // Try exact room UDN match
        let room = rooms.find(r => r.roomUdn === identifier);
        if (room) return room;

        // Try zone UDN match
        room = rooms.find(r => r.zoneUdn === identifier);
        if (room) return room;

        // Try partial name match (only if unambiguous)
        if (identifier.length > 2) {
            const matches = rooms.filter(r =>
                r.name.toLowerCase().includes(identifier.toLowerCase())
            );
            if (matches.length === 1) return matches[0];
        }

        return undefined;
    }

    /**
     * Finds a room in the registry by any UDN type
     * @param {string} udn 
     * @returns {RoomInfo|undefined}
     */
    _findRoomByAnyUdn(udn) {
        // Try renderer UDN (registry key)
        if (this._rooms.has(udn)) {
            return this._rooms.get(udn);
        }

        // Try room UDN
        for (const room of this._rooms.values()) {
            if (room.roomUdn === udn) return room;
        }

        return undefined;
    }

    // ========================================================================
    // RENDERER RESOLUTION
    // ========================================================================

    /**
     * Searches the atomic xml2js zoneConfig snapshot for a room's zone UDN.
     * Used as a mid-rebuild fallback when ZoneManager.zoneMap has cleared and is
     * halfway through re-populating zones/unassignedRooms.
     * @param {Object} zoneConfig
     * @param {string} roomUdn
     * @returns {string|null}
     */
    _findZoneUdnInZoneConfig(zoneConfig, roomUdn) {
        const zonesRoot = zoneConfig?.zones;
        if (!zonesRoot || !roomUdn) return null;

        const asArray = (val) => (Array.isArray(val) ? val : val ? [val] : []);
        for (const root of asArray(zonesRoot)) {
            for (const zone of asArray(root?.zone)) {
                const zoneUdn = zone?.$?.udn;
                if (!zoneUdn) continue;
                for (const member of asArray(zone.room)) {
                    if (member?.$?.udn === roomUdn) {
                        return zoneUdn;
                    }
                }
            }
        }
        return null;
    }

    /**
     * Resolves the authoritative zone UDN for a room.
     * When zoneManager.zoneMap is populated, it is authoritative (never falling back
     * to a stale cached room.zoneUdn), while guarding against ZoneManager's mid-rebuild
     * window via zoneConfiguration.zoneConfig.
     * @param {RoomState|RoomInfo} room
     * @returns {string|null}
     */
    _getZoneUdnForRoom(room) {
        if (!room) return null;

        const zoneManager = this._getZoneManager();
        if (zoneManager?.zoneMap?.size > 0) {
            const mapped = room.roomUdn && zoneManager.getZoneUDNFromRoomUDN(room.roomUdn);
            if (mapped) return mapped;

            if (zoneManager.zoneMap.get('')?.rooms?.has(room.roomUdn)) {
                return null;
            }

            const zoneConfig = zoneManager.zoneConfiguration?.zoneConfig;
            if (zoneConfig) {
                return this._findZoneUdnInZoneConfig(zoneConfig, room.roomUdn);
            }

            return null;
        }

        return room.zoneUdn || null;
    }

    /**
     * Gets the virtual zone renderer for a room, or null if the room is not in a zone.
     * Never scans getRoomRendererUDNs(), which retains stale rooms after leaving a zone.
     * @param {RoomState|RoomInfo} room
     * @returns {*} MediaRendererVirtual or null
     */
    _getZoneRendererForRoom(room) {
        const zoneUdn = this._getZoneUdnForRoom(room);
        if (!zoneUdn) return null;
        return this._getDeviceManager()?.mediaRenderersVirtual?.get(zoneUdn) || null;
    }

    /**
     * Gets the physical renderer for a room.
     * @param {RoomState|RoomInfo} room
     * @returns {*} MediaRenderer or null
     */
    _getPhysicalRendererForRoom(room) {
        if (!room?.rendererUdn) return null;
        return this._getDeviceManager()?.mediaRenderers?.get(room.rendererUdn) || null;
    }

    /**
     * Gets the best renderer for controlling a room.
     * Priority: Authoritative zone renderer > Physical renderer
     * @param {RoomState|RoomInfo} room
     * @returns {*} MediaRendererVirtual, MediaRenderer, or null
     */
    _getRendererForRoom(room) {
        return this._getZoneRendererForRoom(room) || this._getPhysicalRendererForRoom(room);
    }

    /**
     * Gets or creates a virtual zone renderer for a room.
     * Used when starting playback on an unassigned room or switching from Spotify Connect.
     * Deduplicates concurrent non-forced zone creations per room UDN.
     * @param {RoomState|RoomInfo} room
     * @param {{ stabilizeMs?: number, forceNewZone?: boolean, maxAttempts?: number }} [options]
     * @returns {Promise<*>}
     */
    async _ensureVirtualRenderer(room, { stabilizeMs = 0, forceNewZone = false, maxAttempts = 30 } = {}) {
        if (!room) return null;

        const deviceManager = this._getDeviceManager();
        const zoneManager = this._getZoneManager();
        if (!deviceManager || !zoneManager) return null;

        if (!forceNewZone) {
            const existing = this._getZoneRendererForRoom(room);
            if (existing) return existing;

            if (room.roomUdn && this._creatingZones.has(room.roomUdn)) {
                return this._creatingZones.get(room.roomUdn);
            }

            const creationPromise = this._createVirtualRendererForRoom(
                room,
                deviceManager,
                zoneManager,
                { stabilizeMs, maxAttempts }
            ).finally(() => {
                if (this._creatingZones.get(room.roomUdn) === creationPromise) {
                    this._creatingZones.delete(room.roomUdn);
                }
            });
            if (room.roomUdn) {
                this._creatingZones.set(room.roomUdn, creationPromise);
            }
            return creationPromise;
        }

        return this._createVirtualRendererForRoom(
            room,
            deviceManager,
            zoneManager,
            { stabilizeMs, maxAttempts }
        );
    }

    async _createVirtualRendererForRoom(room, deviceManager, zoneManager, { stabilizeMs = 0, maxAttempts = 30 } = {}) {
        // If any physical renderer in the room is in Spotify mode, release Spotify session first
        let stoppedAny = false;
        for (const [, renderer] of deviceManager.mediaRenderers) {
            const rendererRoomUdn = renderer.roomUdn?.();
            const rendererUdn = renderer.udn?.();
            const isRoomMember = (rendererRoomUdn && rendererRoomUdn === room.roomUdn) || (rendererUdn && rendererUdn === room.rendererUdn);

            if (isRoomMember) {
                const currentUri = renderer.rendererState?.AVTransportURI;
                if (currentUri && (currentUri.toLowerCase().includes('spotify') || currentUri === 'spotify://playback')) {
                    console.log(`${LOG_PREFIX.RENDERER} Physical renderer for ${room.name} is in Spotify mode. Stopping Spotify session to allow UPnP zone creation.`);
                    try {
                        if (renderer.stop) {
                            await renderer.stop();
                            stoppedAny = true;
                        }
                    } catch (err) {
                        if (err?.message?.includes('701') || err?.message?.includes('Action Stop is currently not allowed')) {
                            console.log(`${LOG_PREFIX.RENDERER} Spotify session stop ignored for ${room.name} (Action Stop not allowed in current state)`);
                        } else {
                            console.warn(`${LOG_PREFIX.RENDERER} Failed to stop Spotify session for ${room.name}: ${err.message}`);
                        }
                    }
                }
            }
        }
        if (stoppedAny) {
            await this._delay(100);
        }

        // Force the room into UPnP mode by connecting to a standalone zone
        try {
            await zoneManager.connectRoomToZone(room.roomUdn, '', false);
        } catch (err) {
            console.warn(`${LOG_PREFIX.RENDERER} Zone connect failed for ${room.name}: ${err.message}`);
            return null;
        }

        // Poll ONLY authoritative zoneMap + mediaRenderersVirtual (never scan getRoomRendererUDNs)
        for (let i = 0; i < maxAttempts; i++) {
            const zoneUdn = zoneManager.getZoneUDNFromRoomUDN(room.roomUdn);
            if (zoneUdn && deviceManager.mediaRenderersVirtual.has(zoneUdn)) {
                const virtualRenderer = deviceManager.mediaRenderersVirtual.get(zoneUdn);
                if (stabilizeMs > 0) {
                    await this._delay(stabilizeMs);
                }
                return deviceManager.mediaRenderersVirtual.get(zoneUdn) || virtualRenderer;
            }

            if (i < maxAttempts - 1) {
                await this._delay(500);
            }
        }

        console.warn(`${LOG_PREFIX.RENDERER} Could not create virtual renderer for ${room.name}`);
        return null;
    }

    /**
     * Checks whether a physical renderer has an active direct non-zone session
     * (e.g., Spotify Connect, Google Cast, Bluetooth, AirPlay) or is directly playing/paused.
     * @param {*} physicalRenderer
     * @returns {boolean}
     */
    _isDirectPhysicalSession(physicalRenderer) {
        if (!physicalRenderer) return false;

        const state = physicalRenderer.rendererState;
        const uri = (state?.AVTransportURI || '').toLowerCase();
        if (
            uri.startsWith('spotify:') ||
            uri.startsWith('google-cast:') ||
            uri.startsWith('bluetooth:') ||
            uri.startsWith('airplay:') ||
            uri.includes('spotifyconnect')
        ) {
            return true;
        }

        const transportState = state?.TransportState;
        return transportState === 'PLAYING' || transportState === 'PAUSED_PLAYBACK';
    }

    /**
     * Resolves a virtual zone renderer ready for playback on a room, waking it from
     * manual standby (never ECO standby) and creating a standalone zone if unassigned.
     * @param {RoomState|RoomInfo} room
     * @returns {Promise<*>}
     */
    async _getPlaybackRenderer(room) {
        if (!room) return null;

        let renderer = this._getZoneRendererForRoom(room);
        if (!renderer) {
            await this._wakeRoom(room, { skipEcoStandby: true });
            renderer = await this._ensureVirtualRenderer(room, { stabilizeMs: 500 });
            if (!renderer) return null;
            if (!this._isRendererAwake(this._getPhysicalRendererForRoom(room))) {
                await this._wakeRoom(room, { skipEcoStandby: true });
            }
            return renderer;
        }

        await this._wakeRoom(room, { skipEcoStandby: true });
        return this._getZoneRendererForRoom(room) || await this._ensureVirtualRenderer(room, { stabilizeMs: 500 });
    }

    // ========================================================================
    // PLAYBACK STATE
    // ========================================================================

    /**
     * Gets the current playback state for a room
     * @param {RoomInfo} room 
     * @returns {NowPlayingState}
     */
    _getNowPlayingForRoom(room) {
        if (!this._state.isReady) return this._createEmptyNowPlaying();

        const renderer = this._getRendererForRoom(room);
        return renderer
            ? this._extractNowPlaying(renderer, room)
            : this._createEmptyNowPlaying();
    }

    /**
     * @returns {NowPlayingState}
     */
    _createEmptyNowPlaying() {
        return {
            artist: '',
            track: '',
            uri: '',
            image: '',
            isPlaying: false,
            isLoading: false,
            isMuted: false,
            volume: 0,
            canPlayPause: false,
            canPlayNext: false,
            canPlayPrev: false,
            duration: 0,
            position: 0,
            powerState: 'STANDBY'
        };
    }

    /**
     * Extracts playback state from a renderer
     * @param {*} renderer 
     * @param {RoomInfo} room - Room info to get physical renderer for power state
     * @returns {NowPlayingState}
     */
    _extractNowPlaying(renderer, room = null) {
        const state = renderer.rendererState || {};
        const metadata = this._parseMetadata(
            state.CurrentTrackMetaData || state.AVTransportURIMetaData
        );
        const physicalRenderer = room ? this._getPhysicalRendererForRoom(room) : null;

        // PowerState must come from the PHYSICAL renderer, falling back to zone room state
        // Zone renderers don't have accurate top-level PowerState for individual devices
        let powerState = 'ACTIVE';
        if (room) {
            const zoneRoomState = state.rooms?.[room.roomUdn];
            powerState = physicalRenderer?.rendererState?.PowerState || zoneRoomState?.PowerState || 'ACTIVE';
        } else {
            // Fallback if no room info provided
            powerState = state.PowerState || 'ACTIVE';
        }

        const isInStandby = Boolean(powerState && powerState.includes('STANDBY'));
        const isLoading = !isInStandby && state.TransportState === 'TRANSITIONING';
        const isPlaying = !isInStandby && state.TransportState === 'PLAYING';

        // Parse transport actions
        let canPlayPause = false;
        let canPlayNext = false;
        let canPlayPrev = false;

        const actions = state.CurrentTransportActions ?? '';
        if (actions) {
            canPlayPause = /Play|Pause|Stop/i.test(actions);
            canPlayNext = actions.includes('Next');
            canPlayPrev = actions.includes('Previous');
        }

        // Fallback: Enable next/prev for container-based content (e.g. playlists)
        // only if not already explicitly enabled by transport actions.
        if (!canPlayNext || !canPlayPrev) {
            const isContainer = this._isContainerMedia(metadata.classString);
            const hasMultipleTracks = (parseInt(state.NumberOfTracks) || 0) > 1;
            const lowerClass = (metadata.classString || '').toLowerCase();
            const isRadio = lowerClass.includes('audiobroadcast') ||
                lowerClass.includes('radio');

            // Radio stations never fallback to enabling next/prev buttons unless explicitly 
            // reported by the device's current transport actions.
            if (!isRadio && ((isContainer && metadata.track) || hasMultipleTracks)) {
                canPlayNext = true;
                canPlayPrev = true;
            }
        }

        // Parse time strings to seconds (helper)
        const parseToSeconds = (timeVal) => {
            if (typeof timeVal === 'number') return timeVal;
            if (!timeVal) return 0;
            try {
                const parts = timeVal.split(':').map(Number);
                if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
                if (parts.length === 2) return parts[0] * 60 + parts[1];
                return 0;
            } catch {
                return 0;
            }
        };

        const durationSeconds = parseToSeconds(state.CurrentTrackDuration);
        const positionSeconds = typeof state.RelativeTimePosition === 'number'
            ? state.RelativeTimePosition
            : parseToSeconds(state.RelativeTimePosition);

        // The "Line-in" source is set on the PHYSICAL renderer (via loadLineIn),
        // but nowPlaying may be derived from the ZONE renderer, which doesn't
        // reflect it. Check both URIs when detecting the current source.
        const physicalUri = physicalRenderer?.rendererState?.AVTransportURI || '';

        const currentSource = this._getCurrentSourceForRoom(
            room,
            state.AVTransportURI || metadata.uri || '',
            metadata,
            physicalUri
        );

        let volume = parseInt(state.Volume) || 0;
        let isMuted = state.Mute === 1 || state.Mute === '1' || state.Mute === true;
        if (room?.roomUdn && state.rooms) {
            const roomState = state.rooms[room.roomUdn];
            if (roomState) {
                if (roomState.Volume !== undefined) {
                    volume = parseInt(roomState.Volume) || 0;
                }
                if (roomState.Mute !== undefined) {
                    isMuted = roomState.Mute === 1 || roomState.Mute === '1' || roomState.Mute === true;
                }
            }
        }

        return {
            artist: metadata.artist,
            track: metadata.track,
            album: metadata.album,
            uri: metadata.uri || state.AVTransportURI || '',
            image: this._sanitizeImageUrl(metadata.image),
            classString: metadata.classString,
            isPlaying,
            isLoading,
            isMuted,
            volume,
            canPlayPause,
            canPlayNext,
            canPlayPrev,
            duration: state.CurrentTrackDuration || 0,
            durationSeconds,
            position: this._getPositionForRoom(room, state.RelativeTimePosition || 0),
            positionSeconds: this._getPositionForRoom(room, positionSeconds),
            powerState,
            currentSource,
            ...this._parsePlayMode(state.CurrentPlayMode)
        };
    }

    /**
     * @param {string} playMode - UPnP CurrentPlayMode
     * @returns {{shuffle: boolean, repeat: 'off'|'one'|'all'}}
     */
    _parsePlayMode(playMode) {
        return PLAY_MODES[String(playMode || '').toUpperCase()] || PLAY_MODES.NORMAL;
    }

    /**
     * Determines the current input source for a room.
     * - Devices with "Source Select" (soundbars/sounddecks): cached raw value
     *   ("Raumfeld", "LineIn", "OpticalIn", "TV_ARC"), defaulting to "Raumfeld".
     * - Other devices: derived from the current AVTransportURI.
     * @param {RoomInfo|null} room
     * @param {string} uri
     * @returns {string}
     */
    _getCurrentSourceForRoom(room, uri, metadata = {}, physicalUri = '') {
        if (room?.sourceSwitchingSupported) {
            const sourceSelect = this._roomCurrentSourceCache.get(room.rendererUdn) || 'Raumfeld';

            // "Source Select" only distinguishes physical inputs (LineIn, OpticalIn,
            // TV_ARC) vs. "Raumfeld" (streaming). When streaming, inspect the URI to
            // tell Spotify Connect/Radio apart from regular Raumfeld playback.
            if (sourceSelect === 'Raumfeld') {
                const lowerUri = uri.toLowerCase();
                if (lowerUri.includes('spotifyconnect') || lowerUri.startsWith('spotify:')) {
                    return 'Spotify';
                }
                if (lowerUri.includes('tunein')) {
                    return 'Radio';
                }
            }

            return sourceSelect;
        }

        const lowerUri = uri.toLowerCase();
        const lowerPhysicalUri = physicalUri.toLowerCase();
        const title = (metadata.track || '').toLowerCase();

        const matchesLineIn = (u) => u.startsWith('raumfeld:linein')
            || u.startsWith('raumfeld-line-in')
            || u.includes('linein')
            || u.includes('line-in')
            || u.includes('line%20in')
            || u.includes('/line in/');

        let detected = null;

        const isLineIn = matchesLineIn(lowerUri)
            || matchesLineIn(lowerPhysicalUri)
            || title.includes('line in')
            || title.includes('line-in');

        if (isLineIn) {
            detected = 'LineIn';
        } else if (lowerUri.includes('spotifyconnect') || lowerUri.startsWith('spotify:')) {
            detected = 'Spotify';
        } else if (lowerUri.includes('tunein')) {
            detected = 'Radio';
        } else if (uri) {
            detected = 'Raumfeld';
        }

        // Just after switching to Line-in, the renderer disconnects/reconnects and may
        // briefly report a stale "Raumfeld" URI. Don't let that override "LineIn"
        // during the grace window.
        if (detected === 'Raumfeld' && room?.rendererUdn) {
            const graceUntil = this._roomLineInGraceUntil.get(room.rendererUdn) || 0;
            if (Date.now() < graceUntil && this._roomCurrentSourceCache.get(room.rendererUdn) === 'LineIn') {
                return 'LineIn';
            }
        }

        // While transitioning, AVTransportURI can briefly become empty.
        // Keep the previously detected source instead of falling back to 'Raumfeld'.
        if (detected && room?.rendererUdn) {
            this._roomCurrentSourceCache.set(room.rendererUdn, detected);
            return detected;
        }

        return (room?.rendererUdn && this._roomCurrentSourceCache.get(room.rendererUdn)) || 'Raumfeld';
    }

    /**
     * Gets the position for a room, using seek position if recently seeked
     * @param {RoomInfo} room 
     * @param {number} defaultPosition - Position in seconds
     * @returns {number} Position in seconds
     */
    _getPositionForRoom(room, defaultPosition) {
        if (!room) return defaultPosition;

        // If we seeked recently (within 5 seconds), use the seek position
        const seekTime = room._lastSeekTime;
        const seekPos = room._lastSeekPosition;

        if (seekTime && typeof seekPos === 'number' && (Date.now() - seekTime) < 5000) {
            return seekPos;
        }

        return defaultPosition;
    }

    _isContainerMedia(classString) {
        if (!classString) return false;
        // UPnP container classes start with object.container
        // We also include podcast to handle podcast containers, but exclude items like musicTrack
        return classString.startsWith('object.container') ||
            /playlist|album|podcastContainer/i.test(classString);
    }

    /**
     * Sanitizes an image URL, upgrading to HTTPS where supported.
     * Local Raumfeld device URLs (e.g., /raumfeldImage on private IPs) are kept as HTTP
     * because the device doesn't support TLS on these endpoints.
     * @param {string} url 
     * @returns {string}
     */
    _sanitizeImageUrl(url) {
        if (!url) return '';
        // Don't convert local Raumfeld image proxy URLs to HTTPS - device doesn't support TLS
        // These URLs point to the Raumfeld host and redirect to external services
        if (url.includes('/raumfeldImage') ||
            /^http:\/\/(192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.|localhost|127\.)/.test(url)) {
            return url;
        }
        // Upgrade external URLs to HTTPS
        return url.replace('http://', 'https://');
    }

    // ========================================================================
    // METADATA PARSING
    // ========================================================================

    /**
     * Parses DIDL-Lite XML metadata
     * @param {string} xml 
     * @returns {MediaMetadata}
     */
    _parseMetadata(xml) {
        const result = { track: '', artist: '', album: '', image: '', uri: '', classString: '' };
        if (!xml) return result;

        try {
            const parser = new (new JSDOM('')).window.DOMParser();
            const doc = parser.parseFromString(xml, 'text/xml');

            const getText = (tag) => doc.getElementsByTagName(tag)[0]?.textContent ?? '';

            result.classString = getText('upnp:class');
            result.track = getText('dc:title');
            result.artist = getText('upnp:artist');
            result.album = getText('upnp:album');
            result.image = getText('upnp:albumArtURI');
            result.uri = getText('res');
        } catch (err) {
            console.warn(`${LOG_PREFIX.MEDIA} Metadata parse error: ${err.message}`);
        }

        return result;
    }

    // ========================================================================
    // PLAYBACK COMMANDS
    // ========================================================================

    async seek(roomIdentifier, value) {
        const room = this.findRoom(roomIdentifier);
        const renderer = this._getRendererForRoom(room);
        if (!renderer) return;

        // Format value to HH:MM:SS if it's a number (seconds)
        let targetValue = value;
        if (typeof value === 'number') {
            const h = Math.floor(value / 3600);
            const m = Math.floor((value % 3600) / 60);
            const s = Math.floor(value % 60);
            targetValue = `${h}:${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`;
        }

        // Perform the seek
        console.log(`${LOG_PREFIX.COMMAND} Seeking ${room.name} to ${targetValue} (raw: ${value})`);
        const activeRenderer = await this._withVirtualRendererRecovery(
            room,
            () => this._getRendererForRoom(room),
            async (r) => {
                await r.seek('ABS_TIME', targetValue);
                return r;
            },
            { label: 'seek' }
        );

        // Wait briefly for the seek to take effect
        await this._delay(300);

        // Poll the new position and update state for all rooms in the zone
        try {
            const positionInfo = await activeRenderer.getPositionInfo();
            if (positionInfo) {
                // Update position for all rooms in this zone
                const zoneUdn = this._getZoneUdnForRoom(room);
                for (const r of this._rooms.values()) {
                    if ((zoneUdn && this._getZoneUdnForRoom(r) === zoneUdn) || r.roomUdn === room.roomUdn) {
                        // Force position update in next broadcast
                        // Store as seconds for consistency with positionSeconds
                        r._lastSeekPosition = typeof value === 'number' ? value : 0;
                        r._lastSeekTime = Date.now();
                    }
                }

                // Broadcast updated state immediately
                this._broadcastRoomStates();
            }
        } catch (err) {
            console.warn(`${LOG_PREFIX.COMMAND} Failed to get position after seek: ${err.message}`);
            // Still broadcast to update clients
            this._broadcastRoomStates();
        }
    }

    async play(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        if (!room) {
            throw new Error(`Room not found: ${roomIdentifier}`);
        }

        if (!this._getZoneRendererForRoom(room)) {
            const physical = this._getPhysicalRendererForRoom(room);
            if (this._isDirectPhysicalSession(physical)) {
                await this._wakeRoom(room, { skipEcoStandby: true });
                if (typeof physical.play !== 'function') {
                    throw new Error(`No playback renderer available for ${room.name}`);
                }
                return physical.play();
            }
        }

        return this._withVirtualRendererRecovery(
            room,
            ({ isRetry } = {}) => isRetry
                ? (this._getZoneRendererForRoom(room) || this._ensureVirtualRenderer(room, { stabilizeMs: 500 }))
                : this._getPlaybackRenderer(room),
            async (renderer) => {
                if (!renderer?.play) {
                    throw new Error(`No playback renderer available for ${room.name}`);
                }
                return renderer.play();
            },
            { label: 'play' }
        );
    }

    async pause(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        const renderer = this._getRendererForRoom(room);
        if (!renderer) return;
        return this._withVirtualRendererRecovery(
            room,
            () => this._getRendererForRoom(room),
            (r) => this._pauseRenderer(r, room?.name),
            { label: 'pause' }
        );
    }

    async _pauseRenderer(renderer, roomName = 'unknown') {
        if (!renderer) return;

        const actions = renderer.rendererState?.CurrentTransportActions ?? '';
        const pauseUnsupported =
            this._isBroadcastRenderer(renderer) ||
            (actions && !/Pause/i.test(actions) && /Stop/i.test(actions));

        if (pauseUnsupported) {
            try {
                return await renderer.stop();
            } catch (err) {
                if (this._isStaleEndpointError(err)) {
                    throw err;
                }
                if (err?.errorCode === '701' || err?.message?.includes('701')) {
                    return;
                }
                console.warn(`${LOG_PREFIX.COMMAND} Stop fallback for pause failed on ${roomName}: ${err.message}`);
                return;
            }
        }

        try {
            return await renderer.pause();
        } catch (err) {
            if (this._isStaleEndpointError(err)) {
                throw err;
            }
            // 701 = Transition not available (e.g. live stream that only supports Stop, or already paused/stopped)
            if (err?.errorCode === '701' || err?.message?.includes('701')) {
                const transportState = renderer.rendererState?.TransportState;
                if (transportState === 'PLAYING' || transportState === 'TRANSITIONING') {
                    try {
                        return await renderer.stop();
                    } catch (stopErr) {
                        if (this._isStaleEndpointError(stopErr)) {
                            throw stopErr;
                        }
                    }
                }
                return;
            }
            try {
                return await renderer.stop();
            } catch (stopErr) {
                if (this._isStaleEndpointError(stopErr)) {
                    throw stopErr;
                }
                console.warn(`${LOG_PREFIX.COMMAND} Pause/stop failed for ${roomName}`);
            }
        }
    }

    async _stopRenderer(renderer, roomName = 'unknown') {
        if (!renderer) return;

        try {
            return await renderer.stop();
        } catch (err) {
            if (this._isStaleEndpointError(err)) {
                throw err;
            }
            // 701 = Transition not available (already stopped)
            if (err?.errorCode === '701' || err?.message?.includes('701')) {
                return;
            }
            // Try pause as fallback
            try {
                return await renderer.pause();
            } catch (pauseErr) {
                if (this._isStaleEndpointError(pauseErr)) {
                    throw pauseErr;
                }
                console.warn(`${LOG_PREFIX.COMMAND} Stop/pause failed for ${roomName}`);
            }
        }
    }

    async stop(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        const renderer = this._getRendererForRoom(room);
        if (!renderer) return;

        return this._withVirtualRendererRecovery(
            room,
            () => this._getRendererForRoom(room),
            (r) => this._stopRenderer(r, room?.name),
            { label: 'stop' }
        );
    }

    /**
     * Changes shuffle and/or repeat while keeping the other setting as is.
     * @param {string} roomIdentifier
     * @param {{shuffle?: boolean, repeat?: 'off'|'one'|'all'}} changes
     */
    async _updatePlayMode(roomIdentifier, changes) {
        const room = this.findRoom(roomIdentifier);
        const renderer = this._getRendererForRoom(room);
        if (!renderer) return;

        // Compute target play mode upfront so a freshly recreated virtual renderer
        // with still-empty rendererState does not lose the unchanged flag.
        const { shuffle, repeat } = {
            ...this._parsePlayMode(renderer.rendererState?.CurrentPlayMode),
            ...changes
        };
        let mode;
        if (repeat === 'one') mode = 'REPEAT_ONE';
        else if (repeat === 'all') mode = shuffle ? 'RANDOM' : 'REPEAT_ALL';
        else mode = shuffle ? 'SHUFFLE' : 'NORMAL';

        console.log(`${LOG_PREFIX.COMMAND} SetPlayMode ${room?.name}: ${mode}`);
        return this._withVirtualRendererRecovery(
            room,
            () => this._getRendererForRoom(room),
            (r) => r.setPlayMode(mode),
            { label: 'setPlayMode' }
        );
    }

    async setShuffle(roomIdentifier, shuffle) {
        return this._updatePlayMode(roomIdentifier, { shuffle: !!shuffle });
    }

    async setRepeat(roomIdentifier, repeat) {
        return this._updatePlayMode(roomIdentifier, { repeat });
    }

    async next(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        const renderer = this._getRendererForRoom(room);
        if (!renderer) return;
        return this._withVirtualRendererRecovery(
            room,
            () => this._getRendererForRoom(room),
            (r) => r.next(),
            { label: 'next' }
        );
    }

    async playSystemSound(roomIdentifier, soundId) {
        const room = this.findRoom(roomIdentifier);
        if (!room) return;

        // System sounds must be played on the physical renderer, not the virtual zone renderer
        const renderer = this._getPhysicalRendererForRoom(room);

        if (renderer) {
            // Wake the device from standby if needed
            await this._wakeRoom(room, { skipEcoStandby: true });
            return renderer.playSystemSound(soundId);
        } else {
            console.warn(`${LOG_PREFIX.COMMAND} System sound failed: No physical renderer found for room ${room.name} (${room.roomUdn})`);
        }
    }

    async prev(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        const renderer = this._getRendererForRoom(room);
        if (!renderer) return;

        let firstSucceeded = false;
        try {
            await this._withVirtualRendererRecovery(
                room,
                () => this._getRendererForRoom(room),
                async (r) => {
                    // Call prev twice for proper track rewind behavior; if the first
                    // call already succeeded before a stale endpoint error, send only one more.
                    if (!firstSucceeded) {
                        await r.prev();
                        firstSucceeded = true;
                    }
                    await r.prev();
                },
                { label: 'prev' }
            );
        } catch (err) {
            // 701 = Transition not available
            if (err?.errorCode === '701' || err?.message?.includes('701')) {
                console.warn(`${LOG_PREFIX.COMMAND} Prev (701) ignored for ${room?.name}`);
                return;
            }
            throw err;
        }
    }

    async setVolume(roomIdentifier, volume) {
        const room = this.findRoom(roomIdentifier);
        if (!room) return;

        const zoneRenderer = this._getZoneRendererForRoom(room);
        if (zoneRenderer && room.roomUdn) {
            return this._withVirtualRendererRecovery(
                room,
                () => this._getZoneRendererForRoom(room),
                (r) => r
                    ? r.setRoomVolume(room.roomUdn, volume)
                    : this._getPhysicalRendererForRoom(room)?.setVolume(volume),
                { label: 'setVolume', allowNullRetry: true }
            );
        }

        const physical = this._getPhysicalRendererForRoom(room);
        return physical?.setVolume(volume);
    }

    async setMute(roomIdentifier, mute) {
        const room = this.findRoom(roomIdentifier);
        if (!room) return;

        const zoneRenderer = this._getZoneRendererForRoom(room);
        if (zoneRenderer && room.roomUdn) {
            return this._withVirtualRendererRecovery(
                room,
                () => this._getZoneRendererForRoom(room),
                (r) => r
                    ? r.setRoomMute(room.roomUdn, mute)
                    : this._getPhysicalRendererForRoom(room)?.setMute(mute),
                { label: 'setMute', allowNullRetry: true }
            );
        }

        const physical = this._getPhysicalRendererForRoom(room);
        return physical?.setMute(mute);
    }

    async _stopZoneIfLastActiveRoom(room) {
        if (!room) return;

        const zoneUdn = this._getZoneUdnForRoom(room);
        let targetRenderer = null;

        if (zoneUdn) {
            const otherActiveRoomsInZone = this._state.availableRooms.filter(
                (r) =>
                    r.roomUdn !== room.roomUdn &&
                    this._getZoneUdnForRoom(r) === zoneUdn &&
                    !r.nowPlaying?.powerState?.includes('STANDBY')
            );
            if (otherActiveRoomsInZone.length === 0) {
                targetRenderer = this._getZoneRendererForRoom(room);
            }
        } else {
            targetRenderer = this._getPhysicalRendererForRoom(room);
        }

        const transportState = targetRenderer?.rendererState?.TransportState;
        if (transportState === 'PLAYING' || transportState === 'TRANSITIONING') {
            try {
                await this._withVirtualRendererRecovery(
                    room,
                    () => this._getZoneRendererForRoom(room) || this._getPhysicalRendererForRoom(room),
                    (r) => this._pauseRenderer(r, room.name),
                    { label: 'stopZoneBeforeStandby' }
                );
            } catch (err) {
                console.warn(`${LOG_PREFIX.COMMAND} Failed to pause/stop ${room.name} before standby: ${err.message}`);
            }
        }
    }

    async enterStandby(roomIdentifier) {
        return this._enterStandbyMode(roomIdentifier, 'enterManualStandby', 'standby');
    }

    async enterEcoStandby(roomIdentifier) {
        return this._enterStandbyMode(roomIdentifier, 'enterAutomaticStandby', 'eco/automatic standby');
    }

    /**
     * Transitions a room into manual or automatic standby, stopping zone playback
     * first if no other active room remains in the zone.
     */
    async _enterStandbyMode(roomIdentifier, methodName, label) {
        const room = this.findRoom(roomIdentifier);
        if (!room) return;

        console.log(`${LOG_PREFIX.COMMAND} Entering ${label} for ${room.name} (Room UDN: ${room.roomUdn}, Renderer UDN: ${room.rendererUdn})`);

        try {
            // Stop/pause zone playback if this is the only/last active room in the zone
            await this._stopZoneIfLastActiveRoom(room);

            // We must target the physical renderer for standby
            const renderer = this._getPhysicalRendererForRoom(room);

            if (!renderer) {
                const available = Array.from(this._getDeviceManager()?.mediaRenderers?.keys() ?? []).join(', ');
                console.warn(`${LOG_PREFIX.COMMAND} Renderer not found for ${room.name}. Available renderers: ${available}`);
                return;
            }
            if (typeof renderer[methodName] !== 'function') {
                console.warn(`${LOG_PREFIX.COMMAND} Renderer ${room.name} does not support ${methodName}`);
                return;
            }

            await this._retryOnSocketHangUp(() => renderer[methodName]());
            console.log(`${LOG_PREFIX.COMMAND} Successfully entered ${label} for ${room.name}`);

            await this._delay(500);
            this._broadcastRoomStates();
        } catch (err) {
            console.error(`${LOG_PREFIX.COMMAND} Failed to enter ${label} for ${room.name}: ${err.message}`);
            throw err;
        }
    }

    _getWakingEntry(roomUdn) {
        if (!roomUdn || !this._wakingRooms) return null;
        const entry = this._wakingRooms.get(roomUdn);
        if (!entry) return null;
        // Expire after 10 seconds in case callback or state change didn't arrive
        if (Date.now() - entry.timestamp > 10000) {
            this._wakingRooms.delete(roomUdn);
            return null;
        }
        return entry;
    }

    _isRendererAwake(renderer) {
        const current = renderer?.rendererState?.PowerState;
        return current === 'ACTIVE' || current === 'IDLE';
    }

    async _waitForRendererAwake(renderer, timeoutMs = 3000) {
        const stepMs = 200;
        const maxIterations = Math.ceil(timeoutMs / stepMs) + 1;
        const deadline = Date.now() + timeoutMs;
        for (let i = 0; i < maxIterations && !this._isRendererAwake(renderer) && Date.now() < deadline; i++) {
            await this._delay(stepMs);
        }
        return this._isRendererAwake(renderer);
    }

    _markRoomWaking(roomUdn, promise = null) {
        if (!roomUdn) return;
        if (!this._wakingRooms) this._wakingRooms = new Map();
        this._wakingRooms.set(roomUdn, { promise, timestamp: Date.now() });
    }

    _unmarkRoomWaking(roomUdn) {
        if (!roomUdn || !this._wakingRooms) return;
        this._wakingRooms.delete(roomUdn);
    }

    /**
     * If a wake is currently in progress for roomUdn, awaits its completion
     * without sending a duplicate LeaveStandby command.
     * @param {string} roomUdn
     * @returns {Promise<boolean>} true if an in-flight wake was awaited
     */
    async _awaitInFlightWake(roomUdn) {
        const entry = this._getWakingEntry(roomUdn);
        if (!entry) return false;
        console.log(`${LOG_PREFIX.COMMAND} Room ${roomUdn} wake already in progress; waiting for completion without sending redundant wake`);
        if (entry.promise) {
            try {
                await entry.promise;
            } catch { /* ignore */ }
        }
        return true;
    }

    /**
     * Wakes a single room from standby.
     * Sends LeaveStandby via the Virtual Renderer (without the 8s room-state trigger wait
     * that fails when rooms are pruned in manual standby) and falls back to the Physical
     * Renderer if the room has not transitioned to ACTIVE/IDLE within 1s (e.g. when the
     * zone host itself is in manual standby).
     *
     * @param {RoomState|RoomInfo} room
     * @param {{ skipEcoStandby?: boolean }} [options]
     */
    async _wakeRoom(room, options = {}) {
        if (!room) return;

        // If a wake is already in flight for this room, await it so callers like
        // loadSingle/play don't fire before the device finishes waking, while never
        // sending a duplicate LeaveStandby command (#78).
        if (await this._awaitInFlightWake(room.roomUdn)) {
            return;
        }

        const physicalRenderer = this._getPhysicalRendererForRoom(room);
        const zoneRenderer = this._getZoneRendererForRoom(room);
        const zoneRoomState = zoneRenderer?.rendererState?.rooms?.[room.roomUdn] ?? null;
        const powerState = physicalRenderer?.rendererState?.PowerState || zoneRoomState?.PowerState || 'ACTIVE';

        // If already active or idle, nothing to do
        if (powerState === 'ACTIVE' || powerState === 'IDLE') {
            console.log(`${LOG_PREFIX.COMMAND} Room ${room.name} is already awake (${powerState})`);
            return;
        }

        // When starting playback, devices in AUTOMATIC_STANDBY (ECO mode) wake automatically
        // via the incoming audio stream; sending LeaveStandby causes firmware crashes (#78).
        if (powerState === 'AUTOMATIC_STANDBY' && options.skipEcoStandby) {
            return;
        }

        // If in ECO mode (AUTOMATIC_STANDBY) and part of a currently playing/transitioning zone:
        // it wakes up automatically via audio stream, no manual leaveStandby needed
        const transportState = zoneRenderer?.rendererState?.TransportState;
        const isZonePlaying = transportState === 'PLAYING' || transportState === 'TRANSITIONING';
        if (powerState === 'AUTOMATIC_STANDBY' && isZonePlaying) {
            console.log(`${LOG_PREFIX.COMMAND} Room ${room.name} is in ECO mode and zone is already playing; will wake automatically`);
            return;
        }

        const wakePromise = (async () => {
            try {
                if (zoneRenderer && typeof zoneRenderer.leaveStandby === 'function') {
                    console.log(`${LOG_PREFIX.COMMAND} Waking ${room.name} via Virtual Renderer`);
                    let staleVirtual = false;
                    try {
                        await zoneRenderer.leaveStandby(room.roomUdn, false);
                    } catch (err) {
                        console.warn(`${LOG_PREFIX.COMMAND} Virtual Renderer leaveStandby failed for ${room.name}: ${err.message}`);
                        if (this._isStaleEndpointError(err)) {
                            staleVirtual = true;
                            await this._refreshDevicesAndZones({
                                room,
                                initialRenderer: zoneRenderer,
                                initialUdn: zoneRenderer.udn?.() ?? null
                            });
                        }
                    }

                    // Skip waiting on a dead virtual renderer so the physical fallback runs immediately.
                    if (!staleVirtual) {
                        await this._waitForRendererAwake(physicalRenderer, 1000);
                    }
                }

                if (!this._isRendererAwake(physicalRenderer) && physicalRenderer && typeof physicalRenderer.leaveStandby === 'function') {
                    console.log(`${LOG_PREFIX.COMMAND} Waking ${room.name} via Physical Renderer`);
                    try {
                        await this._retryOnSocketHangUp(() => physicalRenderer.leaveStandby(false));
                    } catch (err) {
                        console.warn(`${LOG_PREFIX.COMMAND} Physical Renderer leaveStandby failed for ${room.name}: ${err.message}`);
                    }
                }

                // Wait up to 3s for the physical renderer's PowerState to transition to ACTIVE or IDLE
                await this._waitForRendererAwake(physicalRenderer, 3000);

                // Allow hardware DSP and network interface time to boot up
                await this._delay(1000);
                this._broadcastRoomStates();
            } catch (err) {
                console.warn(`${LOG_PREFIX.COMMAND} Failed to leave standby for ${room.name}: ${err.message}`);
            } finally {
                this._unmarkRoomWaking(room.roomUdn);
            }
        })();

        this._markRoomWaking(room.roomUdn, wakePromise);
        await wakePromise;
    }

    async leaveStandby(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        if (!room) return;

        console.log(`${LOG_PREFIX.COMMAND} Leaving standby for ${room.name} (Room UDN: ${room.roomUdn}, Renderer UDN: ${room.rendererUdn})`);
        await this._wakeRoom(room, { skipEcoStandby: false });
    }

    // ========================================================================
    // GROUPING COMMANDS
    // ========================================================================

    async joinGroup(roomIdentifier, zoneIdentifier) {
        const room = this.findRoom(roomIdentifier);
        if (!room) {
            throw new Error(`Room not found: ${roomIdentifier}`);
        }

        const zoneManager = this._getZoneManager();
        const deviceManager = this._getDeviceManager();
        if (!zoneManager || !deviceManager) {
            throw new Error('ZoneManager or DeviceManager not available');
        }

        // Resolve target zone UDN
        let targetZoneUdn = zoneIdentifier;
        const targetRoom = this.findRoom(zoneIdentifier);

        // Check if target has a valid zone
        if (targetRoom) {
            const targetRoomZoneUdn = this._getZoneUdnForRoom(targetRoom);
            if (targetRoomZoneUdn) {
                targetZoneUdn = targetRoomZoneUdn;
            } else {
                // Target room exists but has no zone (likely Spotify mode) — create one
                // and allow 4s stabilization so immediate join attempts don't silently fail.
                const createdZoneUdn = await this._transitionRoomToUpnpZone(
                    targetRoom,
                    zoneManager,
                    4000
                );
                if (!createdZoneUdn) {
                    throw new Error(`Could not create zone for target room ${targetRoom.name}`);
                }
                targetZoneUdn = createdZoneUdn;
            }
        }

        console.log(`${LOG_PREFIX.COMMAND} Joining ${room.name} (${room.roomUdn}) to zone ${targetZoneUdn}`);

        // Wait for any in-flight wake or wake from manual standby so the speaker's DSP
        // is ready before the host moves it into a playing zone. Skip ECO standby (#78).
        await this._wakeRoom(room, { skipEcoStandby: true });

        // Attempt direct join first: works for already-UPnP rooms and unassigned standby rooms
        // without creating a temporary standalone zone that races with the actual zone join.
        try {
            await zoneManager.connectRoomToZone(room.roomUdn, targetZoneUdn);
        } catch (err) {
            console.warn(`${LOG_PREFIX.COMMAND} Initial connectRoomToZone failed for ${room.name}: ${err.message}`);
        }

        if (await this._waitForRoomInZone(zoneManager, room.roomUdn, targetZoneUdn, 3000)) {
            console.log(`${LOG_PREFIX.COMMAND} Successfully joined ${room.name} to zone ${targetZoneUdn}`);
            return;
        }

        // If direct join did not place the room into targetZoneUdn, check if it lacks a
        // virtual renderer (e.g., Spotify Connect mode) and transition it to UPnP first.
        const currentZoneUdn = zoneManager.getZoneUDNFromRoomUDN(room.roomUdn);
        if (!currentZoneUdn || !deviceManager.mediaRenderersVirtual.has(currentZoneUdn)) {
            await this._transitionRoomToUpnpZone(room, zoneManager);
        } else {
            await this._delay(1500);
        }

        try {
            await zoneManager.connectRoomToZone(room.roomUdn, targetZoneUdn);
        } catch (err) {
            console.error(`${LOG_PREFIX.COMMAND} joinGroup failed: ${err.message}`);
            throw err;
        }

        if (await this._waitForRoomInZone(zoneManager, room.roomUdn, targetZoneUdn, 4000)) {
            console.log(`${LOG_PREFIX.COMMAND} Successfully joined ${room.name} to zone ${targetZoneUdn}`);
        } else {
            throw new Error(`Room ${room.name} did not join zone ${targetZoneUdn} within timeout`);
        }
    }

    /**
     * Polls until a room is mapped to the expected zone UDN.
     */
    async _waitForRoomInZone(zoneManager, roomUdn, targetZoneUdn, timeoutMs = 3000) {
        const stepMs = 250;
        const maxIterations = Math.ceil(timeoutMs / stepMs) + 1;
        const deadline = Date.now() + timeoutMs;
        for (let i = 0; i < maxIterations && Date.now() < deadline; i++) {
            if (zoneManager.getZoneUDNFromRoomUDN(roomUdn) === targetZoneUdn) {
                return true;
            }
            await this._delay(stepMs);
        }
        return zoneManager.getZoneUDNFromRoomUDN(roomUdn) === targetZoneUdn;
    }

    /**
     * Creates a standalone UPnP zone for a room (e.g., to exit Spotify Connect mode)
     * and waits for the Raumfeld host to stabilize before subsequent zone commands.
     * @returns {Promise<string|null>} Created zone UDN, or null if not confirmed
     */
    async _transitionRoomToUpnpZone(room, zoneManager, stabilizeMs = 3000) {
        if (!room) return null;
        console.log(`${LOG_PREFIX.COMMAND} Room ${room.name} has no virtual renderer (likely Spotify mode), transitioning to UPnP mode first`);
        const renderer = await this._ensureVirtualRenderer(room, {
            stabilizeMs,
            forceNewZone: true,
            maxAttempts: 15
        });
        const zm = zoneManager || this._getZoneManager();
        return renderer ? (zm?.getZoneUDNFromRoomUDN(room.roomUdn) || null) : null;
    }

    async leaveGroup(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        if (!room) {
            throw new Error(`Room not found: ${roomIdentifier}`);
        }

        const zoneManager = this._getZoneManager();
        if (!zoneManager) {
            throw new Error('ZoneManager not available');
        }

        console.log(`${LOG_PREFIX.COMMAND} Removing ${room.name} (${room.roomUdn}) from zone`);

        try {
            // dropRoomFromZone takes the room UDN
            await zoneManager.dropRoomFromZone(room.roomUdn);
        } catch (err) {
            console.error(`${LOG_PREFIX.COMMAND} leaveGroup failed: ${err.message}`);
            throw err;
        }
    }

    async setRoomSource(roomIdentifier, source) {
        const room = this.findRoom(roomIdentifier);
        if (!room) return;

        // "Source Select" (LineIn/OpticalIn/TV_ARC/...) is implemented by the
        // physical room renderer's RenderingControl service, not by the virtual
        // zone renderer. Always target the physical renderer directly.
        const renderer = this._getPhysicalRendererForRoom(room);

        if (renderer?.upnpClient) {
            console.log(`${LOG_PREFIX.COMMAND} Setting source for ${room.name} to ${source}`);
            try {
                await new Promise((resolve, reject) => {
                    renderer.upnpClient.callAction(
                        "urn:upnp-org:serviceId:RenderingControl",
                        "SetDeviceSetting",
                        { InstanceID: 0, Name: "Source Select", Value: source },
                        (err, res) => err ? reject(err) : resolve(res)
                    );
                });
                this._roomCurrentSourceCache.set(room.rendererUdn, source);
                this._broadcastRoomStates();
            } catch (err) {
                console.error(`${LOG_PREFIX.COMMAND} Failed to set source for ${room.name}: ${err.message}`);
                // We don't throw here to avoid crashing the add-on, but we log it.
                // This is expected for devices that don't support "Source Select" (e.g. Speakers)
            }
        } else {
            console.warn(`${LOG_PREFIX.COMMAND} Renderer for ${room.name} has no upnpClient`);
        }
    }

    /**
     * Switches a room's playback to its physical Line-in input.
     * Used for devices that don't support "Source Select" but do have a
     * Line-in port (lineInSupported).
     * @param {string} roomIdentifier
     */
    async setRoomLineIn(roomIdentifier) {
        const room = this.findRoom(roomIdentifier);
        if (!room) {
            throw new Error(`Room not found: ${roomIdentifier}`);
        }

        console.log(`${LOG_PREFIX.COMMAND} Switching ${room.name} to Line-in`);
        try {
            await this._withVirtualRendererRecovery(
                room,
                ({ isRetry } = {}) => isRetry
                    ? (this._getZoneRendererForRoom(room) || this._ensureVirtualRenderer(room, { stabilizeMs: 500 }))
                    : this._getPlaybackRenderer(room),
                async (renderer) => {
                    if (!renderer?.loadLineIn) {
                        throw new Error(`No virtual renderer with loadLineIn for ${room.name}`);
                    }
                    await renderer.loadLineIn(room.roomUdn);
                },
                { label: 'setRoomLineIn' }
            );
            if (room.rendererUdn) {
                this._roomCurrentSourceCache.set(room.rendererUdn, 'LineIn');
                // The renderer disconnects/reconnects after switching to Line-in,
                // and may briefly report stale (non-Line-in) URIs. Protect the
                // "LineIn" source from being overridden during that window.
                this._roomLineInGraceUntil.set(room.rendererUdn, Date.now() + 10000);
            }
            this._broadcastRoomStates();
        } catch (err) {
            console.error(`${LOG_PREFIX.COMMAND} Failed to switch ${room.name} to Line-in: ${err.message}`);
            throw err;
        }
    }

    // ========================================================================
    // MEDIA LOADING
    // ========================================================================

    async loadUri(roomIdentifier, url) {
        const room = this.findRoom(roomIdentifier);
        if (!room) {
            throw new Error(`Room not found: ${roomIdentifier}`);
        }

        const { res, renderer } = await this._withVirtualRendererRecovery(
            room,
            ({ isRetry } = {}) => isRetry
                ? (this._getZoneRendererForRoom(room) || this._ensureVirtualRenderer(room, { stabilizeMs: 500 }))
                : this._getPlaybackRenderer(room),
            async (currentRenderer) => {
                if (!currentRenderer?.loadUri) {
                    throw new Error(`No renderer available for URI load on ${room.name}`);
                }

                try {
                    const loadResult = await currentRenderer.loadUri(url);
                    return { res: loadResult, renderer: currentRenderer };
                } catch (err) {
                    // Let stale endpoint errors bubble straight to _withVirtualRendererRecovery
                    // instead of wasting 1500ms retrying against the same dead port.
                    if (this._isStaleEndpointError(err)) {
                        throw err;
                    }
                    console.warn(`${LOG_PREFIX.MEDIA} Initial loadUri for ${room.name} failed (${err.message}). Retrying after device wake delay...`);
                    await this._delay(1500);
                    const retryRenderer = this._getZoneRendererForRoom(room) || currentRenderer;
                    if (!retryRenderer?.loadUri) {
                        throw new Error(`No renderer available for URI load retry on ${room.name}`);
                    }
                    const loadResult = await retryRenderer.loadUri(url);
                    return { res: loadResult, renderer: retryRenderer };
                }
            },
            { label: 'loadUri' }
        );

        try {
            if (renderer?.play) {
                await this._delay(500);
                await renderer.play();
            }
        } catch {
            try {
                await this._delay(1000);
                if (renderer?.play) await renderer.play();
            } catch { /* ignore */ }
        }
        return res;
    }

    async _loadItem(roomIdentifier, methodName, kind, itemId) {
        const room = this.findRoom(roomIdentifier);
        if (!room) {
            throw new Error(`Room not found: ${roomIdentifier}`);
        }

        return this._withVirtualRendererRecovery(
            room,
            ({ isRetry } = {}) => isRetry
                ? (this._getZoneRendererForRoom(room) || this._ensureVirtualRenderer(room, { stabilizeMs: 500 }))
                : this._getPlaybackRenderer(room),
            async (renderer) => {
                if (!renderer?.[methodName]) {
                    throw new Error(`No renderer available for ${kind} load on ${room.name}`);
                }
                console.log(`${LOG_PREFIX.MEDIA} Loading ${kind} ${itemId} on ${room.name}`);
                return renderer[methodName](itemId);
            },
            { label: methodName }
        );
    }

    async loadContainer(roomIdentifier, containerId) {
        return this._loadItem(roomIdentifier, 'loadContainer', 'container', containerId);
    }

    async loadSingle(roomIdentifier, itemId) {
        return this._loadItem(roomIdentifier, 'loadSingle', 'single', itemId);
    }

    // ========================================================================
    // MEDIA BROWSING
    // ========================================================================

    async browse(objectId = '0') {
        const mediaServer = this._getDeviceManager()?.getRaumfeldMediaServer();
        if (!mediaServer) {
            console.warn(`${LOG_PREFIX.BROWSE} No media server available`);
            return [];
        }

        try {
            const response = await mediaServer.browse(objectId);
            return this._parseBrowseResponse(response);
        } catch (err) {
            console.error(`${LOG_PREFIX.BROWSE} Error browsing ${objectId}: ${err.message}`);
            return [];
        }
    }

    /**
     * @param {string|Array} response 
     * @returns {Array}
     */
    _parseBrowseResponse(response) {
        if (!response) return [];

        if (typeof response === 'string') {
            return this._parseBrowseXml(response);
        }

        if (Array.isArray(response)) {
            return response.map(item => ({
                id: item.id,
                title: item.title || item.name || 'Unknown',
                artist: item.artist,
                album: item.album,
                image: this._sanitizeImageUrl(item.albumArtURI),
                class: item.class,
                playable: item.class?.startsWith('object.item') || item.class?.startsWith('object.container'),
                isContainer: item.class?.startsWith('object.container') ?? false
            }));
        }

        return [];
    }

    /**
     * Parses DIDL-Lite browse result XML
     * @param {string} xml 
     * @returns {Array}
     */
    _parseBrowseXml(xml) {
        const items = [];

        try {
            const parser = new (new JSDOM('')).window.DOMParser();
            const doc = parser.parseFromString(xml, 'text/xml');

            const getText = (node, tag) => node.getElementsByTagName(tag)[0]?.textContent ?? null;

            // Parse containers
            for (const node of doc.getElementsByTagName('container')) {
                items.push({
                    id: node.getAttribute('id'),
                    title: getText(node, 'dc:title') || 'Unknown',
                    artist: getText(node, 'upnp:artist'),
                    album: getText(node, 'upnp:album'),
                    image: this._sanitizeImageUrl(getText(node, 'upnp:albumArtURI')),
                    class: getText(node, 'upnp:class'),
                    playable: true,
                    isContainer: true
                });
            }

            // Parse items
            for (const node of doc.getElementsByTagName('item')) {
                items.push({
                    id: node.getAttribute('id'),
                    title: getText(node, 'dc:title') || 'Unknown',
                    artist: getText(node, 'upnp:artist'),
                    album: getText(node, 'upnp:album'),
                    image: this._sanitizeImageUrl(getText(node, 'upnp:albumArtURI')),
                    class: getText(node, 'upnp:class'),
                    playable: true,
                    isContainer: false
                });
            }
        } catch (err) {
            console.error(`${LOG_PREFIX.BROWSE} XML parse error: ${err.message}`);
        }

        return items;
    }

    // ========================================================================
    // CAPABILITY DETECTION
    // ========================================================================

    /**
     * Refreshes the cached "Source Select" value for all rooms that support it,
     * and broadcasts an update if any value changed.
     */
    async _pollCurrentSources() {
        if (!this._getDeviceManager()) return;

        let changed = false;
        for (const room of this._rooms.values()) {
            if (!room.sourceSwitchingSupported) continue;

            const renderer = this._getPhysicalRendererForRoom(room);
            if (!renderer?.upnpClient) continue;

            try {
                const res = await new Promise((resolve, reject) => {
                    renderer.upnpClient.callAction(
                        "urn:upnp-org:serviceId:RenderingControl",
                        "GetDeviceSetting",
                        { InstanceID: 0, Name: "Source Select" },
                        (err, res) => err ? reject(err) : resolve(res)
                    );
                });
                if (res?.Value && this._roomCurrentSourceCache.get(room.rendererUdn) !== res.Value) {
                    this._roomCurrentSourceCache.set(room.rendererUdn, res.Value);
                    changed = true;
                }
            } catch {
                // Ignore transient errors; will retry on next poll.
            }
        }

        if (changed) this._broadcastRoomStates();
    }

    async _detectCapabilities(rendererUdn, renderer) {
        if (!renderer?.upnpClient) return;
        if (this._roomCapabilities.has(rendererUdn)) return;

        console.log(`${LOG_PREFIX.REGISTRY} detectCapabilities for ${rendererUdn}...`);
        try {
            // Probe for Source Select capability
            const res = await new Promise((resolve, reject) => {
                renderer.upnpClient.callAction(
                    "urn:upnp-org:serviceId:RenderingControl",
                    "GetDeviceSetting",
                    { InstanceID: 0, Name: "Source Select" },
                    (err, res) => err ? reject(err) : resolve(res)
                );
            });
            // If it doesn't throw, it's supported
            this._roomCapabilities.set(rendererUdn, true);
            if (res?.Value) this._roomCurrentSourceCache.set(rendererUdn, res.Value);
            console.log(`${LOG_PREFIX.REGISTRY} ${rendererUdn} supports Source Select`);
        } catch {
            // 404/500 means not supported
            this._roomCapabilities.set(rendererUdn, false);
            console.log(`${LOG_PREFIX.REGISTRY} ${rendererUdn} does NOT support Source Select`);
        }

        // Probe for a physical Line-in input. Devices that support "Source Select"
        // already cover Line-in via that mechanism, so only check standalone
        // Line-in for devices without it.
        if (!this._roomCapabilities.get(rendererUdn)) {
            this._roomLineInCapabilities.set(rendererUdn, await this._probeLineIn(renderer));
            console.log(`${LOG_PREFIX.REGISTRY} ${rendererUdn} ` +
                `${this._roomLineInCapabilities.get(rendererUdn) ? "supports" : "does NOT support"} Line-in`);
        } else {
            this._roomLineInCapabilities.set(rendererUdn, false);
        }

        // Trigger a state update to reflect the new capability
        const room = this._rooms.get(rendererUdn);
        if (room) {
            room.sourceSwitchingSupported = this._roomCapabilities.get(rendererUdn);
            room.lineInSupported = this._roomLineInCapabilities.get(rendererUdn);
            this._broadcastRoomStates();
        }
    }

    /**
     * Probes a renderer for a physical Line-in input via GetLineInStreamURL.
     * The device's UPnP server can drop the connection ("socket hang up") if
     * hit again too soon after a previous call, so retry once after a delay.
     * @param {*} renderer
     * @returns {Promise<boolean>}
     */
    async _probeLineIn(renderer) {
        try {
            await this._retryOnSocketHangUp(() => new Promise((resolve, reject) => {
                renderer.upnpClient.callAction(
                    "urn:upnp-org:serviceId:RenderingControl",
                    "GetLineInStreamURL",
                    {},
                    (err, res) => err ? reject(err) : resolve(res)
                );
            }), 500);
            return true;
        } catch {
            // Line-in stream is not available (e.g. 404) or transient failure persisted
            return false;
        }
    }

    // ========================================================================
    // UTILITY METHODS
    // ========================================================================

    /**
     * Checks whether an error indicates a connection refused against a stale
     * renderer endpoint (including Node 20+ AggregateError and wrapped causes).
     */
    _isStaleEndpointError(err) {
        if (!err) return false;
        if (err.code === 'ECONNREFUSED' || err.cause?.code === 'ECONNREFUSED') {
            return true;
        }
        if (Array.isArray(err.errors) && err.errors.some((e) => e?.code === 'ECONNREFUSED')) {
            return true;
        }
        return /\bECONNREFUSED\b/i.test(err.message || '');
    }

    /**
     * Replaces cached virtual renderers whose UDN stayed the same while their
     * location (port) changed. node-raumkernel only checks UDN existence in
     * cleanupDevices() and createMediaRendererRaumfeldVirtual().
     */
    _reconcileVirtualRendererLocations(deviceList) {
        const deviceManager = this._getDeviceManager();
        if (!deviceManager?.mediaRenderersVirtual ||
            typeof deviceManager.removeDevice !== 'function' ||
            typeof deviceManager.createDevice !== 'function') {
            return;
        }

        const rawDevices = deviceList?.devices?.device;
        const devices = Array.isArray(rawDevices) ? rawDevices : (rawDevices ? [rawDevices] : []);

        for (const entry of devices) {
            const udn = entry?.$?.udn;
            const location = entry?.$?.location;
            if (!udn || !location) continue;

            const cached = deviceManager.mediaRenderersVirtual.get(udn);
            const cachedUrl = cached?.upnpClient?.url;
            if (cached && cachedUrl && cachedUrl !== location) {
                console.warn(`${LOG_PREFIX.RENDERER} Virtual renderer ${udn} location changed (${cachedUrl} -> ${location}); recreating device`);
                deviceManager.removeDevice(udn);
                deviceManager.createDevice(location);
            }
        }
    }

    /**
     * Forces a deduplicated, cooldown-guarded refresh of the Raumfeld host's
     * device list and zone configuration, then waits briefly for a replaced
     * virtual renderer if this caller's room is expected to have one.
     */
    async _refreshDevicesAndZones({ room = null, initialRenderer = null, initialUdn = null, timeoutMs = 4000, cooldownMs = 2000 } = {}) {
        const deviceManager = this._getDeviceManager();
        const zoneManager = this._getZoneManager();
        if (!deviceManager && !zoneManager) return false;

        const deadline = Date.now() + timeoutMs;

        // Step A: shared, deduplicated host refresh
        let refreshed = false;
        if (this._refreshInFlight) {
            refreshed = await this._refreshInFlight;
        } else if (Date.now() - this._lastRefreshAt >= cooldownMs) {
            this._lastRefreshAt = Date.now();
            const needDevices = typeof deviceManager?.deviceListRequest === 'function' && Boolean(deviceManager.systemHost);
            const needZones = typeof zoneManager?.zoneConfigurationRequest === 'function' && Boolean(zoneManager.systemHost);

            if (needDevices || needZones) {
                this._refreshInFlight = new Promise((resolve) => {
                    let devicesDone = !needDevices;
                    let zonesDone = !needZones;
                    let settled = false;
                    let timer = null;

                    const cleanup = () => {
                        if (timer) {
                            clearTimeout(timer);
                            timer = null;
                        }
                        this.raumkernel.off?.('deviceListChanged', onDevices);
                        this.raumkernel.off?.('zoneConfigurationChanged', onZones);
                    };

                    const finish = (ok) => {
                        if (settled) return;
                        settled = true;
                        cleanup();
                        resolve(ok);
                    };

                    const checkDone = () => {
                        if (devicesDone && zonesDone) {
                            finish(true);
                        }
                    };

                    const onDevices = () => {
                        devicesDone = true;
                        checkDone();
                    };

                    const onZones = () => {
                        zonesDone = true;
                        checkDone();
                    };

                    if (needDevices) this.raumkernel.on('deviceListChanged', onDevices);
                    if (needZones) this.raumkernel.on('zoneConfigurationChanged', onZones);

                    timer = setTimeout(() => finish(devicesDone || zonesDone), timeoutMs);

                    try {
                        if (needDevices) deviceManager.deviceListRequest('');
                        if (needZones) zoneManager.zoneConfigurationRequest('');
                    } catch (err) {
                        console.warn(`${LOG_PREFIX.RENDERER} Failed to trigger device/zone refresh: ${err.message}`);
                        finish(false);
                    }
                }).finally(() => {
                    this._refreshInFlight = null;
                });

                refreshed = await this._refreshInFlight;
            }
        }

        if (!refreshed || !room) {
            return refreshed;
        }

        // Step B: wait only if the refreshed zone map expects a virtual renderer
        // that is still being fetched asynchronously.
        const expectedZoneUdn = typeof zoneManager?.getZoneUDNFromRoomUDN === 'function'
            ? zoneManager.getZoneUDNFromRoomUDN(room.roomUdn)
            : null;
        if (!expectedZoneUdn) {
            return true;
        }

        const currentRenderer = deviceManager?.mediaRenderersVirtual?.get(expectedZoneUdn);
        if (currentRenderer) {
            // Already replaced or unchanged (no point waiting for timeoutMs).
            return true;
        }

        const remainingMs = deadline - Date.now();
        if (remainingMs <= 0) {
            return true;
        }

        await new Promise((resolve) => {
            let settled = false;
            let timer = null;

            const cleanup = () => {
                if (timer) {
                    clearTimeout(timer);
                    timer = null;
                }
                this.raumkernel.off?.('mediaRendererRaumfeldVirtualAdded', onAdded);
            };

            const finish = () => {
                if (settled) return;
                settled = true;
                cleanup();
                resolve();
            };

            const onAdded = (udn) => {
                if (udn === expectedZoneUdn) {
                    finish();
                }
            };

            this.raumkernel.on('mediaRendererRaumfeldVirtualAdded', onAdded);
            timer = setTimeout(finish, remainingMs);

            // Re-check in case it was added right before attaching the listener.
            const latest = deviceManager?.mediaRenderersVirtual?.get(expectedZoneUdn);
            if (latest && (expectedZoneUdn !== initialUdn || latest !== initialRenderer)) {
                finish();
            }
        });

        return true;
    }

    /**
     * Executes a command against a renderer and, if a virtual renderer fails with
     * ECONNREFUSED (stale port), refreshes device/zone state and retries once.
     */
    async _withVirtualRendererRecovery(room, resolveRenderer, action, { label = 'command', allowNullRetry = false } = {}) {
        const deviceManager = this._getDeviceManager();
        const initialRenderer = await resolveRenderer({ isRetry: false });
        const initialUdn = initialRenderer?.udn?.() ?? null;
        const initialUrl = initialRenderer?.upnpClient?.url ?? null;
        const isVirtual = Boolean(initialUdn && deviceManager?.mediaRenderersVirtual?.get(initialUdn) === initialRenderer);

        try {
            return await action(initialRenderer);
        } catch (err) {
            if (!isVirtual || !this._isStaleEndpointError(err)) {
                throw err;
            }

            console.warn(`${LOG_PREFIX.COMMAND} ${label} hit stale virtual renderer endpoint for ${room?.name ?? 'unknown'} (${err.message}); refreshing device/zone list and retrying once...`);
            const refreshed = await this._refreshDevicesAndZones({ room, initialRenderer, initialUdn });

            // Even when refresh is skipped due to cooldown, check whether a prior
            // concurrent refresh already installed a replacement virtual renderer.
            const retryRenderer = await resolveRenderer({ isRetry: true });
            if (!retryRenderer) {
                if (refreshed && allowNullRetry) {
                    return await action(null);
                }
                throw err;
            }

            const retryUdn = retryRenderer.udn?.() ?? null;
            const retryUrl = retryRenderer.upnpClient?.url ?? null;
            const unchangedEndpoint =
                (retryRenderer === initialRenderer && retryUrl === initialUrl) ||
                (retryUdn && retryUdn === initialUdn && initialUrl && retryUrl === initialUrl);
            if (unchangedEndpoint) {
                throw err;
            }

            return await action(retryRenderer);
        }
    }

    /**
     * Retries a single idempotent UPnP call once after a short delay when the
     * speaker closes a reused HTTP keep-alive connection ("socket hang up" / ECONNRESET).
     */
    async _retryOnSocketHangUp(fn, delayMs = 300) {
        try {
            return await fn();
        } catch (err) {
            const msg = `${err?.message || ''} ${err?.code || ''}`;
            if (/socket hang up|ECONNRESET/i.test(msg)) {
                await this._delay(delayMs);
                return fn();
            }
            throw err;
        }
    }

    _getDeviceManager() {
        return this.raumkernel.managerDisposer?.deviceManager ?? null;
    }

    _getZoneManager() {
        return this.raumkernel.managerDisposer?.zoneManager ?? null;
    }

    _delay(ms) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    // ========================================================================
    // LEGACY API COMPATIBILITY
    // ========================================================================

    // These methods match the old API signatures for backward compatibility

    getRoomForUdnOrName(identifier) {
        return this.findRoom(identifier);
    }

    getRendererForRoom(room) {
        return this._getRendererForRoom(room);
    }

    async setPause(roomIdentifier, shouldPause) {
        return shouldPause ? this.pause(roomIdentifier) : this.play(roomIdentifier);
    }

    async setStop(roomIdentifier) {
        return this.stop(roomIdentifier);
    }

    async setNext(roomIdentifier) {
        return this.next(roomIdentifier);
    }

    async setPrev(roomIdentifier) {
        return this.prev(roomIdentifier);
    }

    async load(roomIdentifier, url) {
        return this.loadUri(roomIdentifier, url);
    }
}

export default RaumkernelHelper;
