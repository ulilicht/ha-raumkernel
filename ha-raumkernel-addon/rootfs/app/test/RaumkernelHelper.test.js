import { describe, it, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import RaumkernelHelper from '../RaumkernelHelper.js';

function createSpy(impl = async () => undefined) {
    const calls = [];
    const fn = async (...args) => {
        calls.push(args);
        return impl(...args);
    };
    fn.calls = calls;
    return fn;
}

function createPhysicalRenderer({
    udn,
    roomUdn,
    roomName,
    powerState = 'ACTIVE',
    transportState = 'STOPPED',
    avTransportUri = '',
    onLeaveStandby = null
}) {
    const renderer = {
        udn: () => udn,
        roomUdn: () => roomUdn,
        roomName: () => roomName,
        rendererState: {
            PowerState: powerState,
            TransportState: transportState,
            AVTransportURI: avTransportUri,
            CurrentTrackMetaData: '',
            AVTransportURIMetaData: '',
            Volume: 20,
            Mute: 0
        },
        play: createSpy(async () => {
            renderer.rendererState.TransportState = 'PLAYING';
        }),
        pause: createSpy(async () => {
            renderer.rendererState.TransportState = 'PAUSED_PLAYBACK';
        }),
        stop: createSpy(async () => {
            renderer.rendererState.TransportState = 'STOPPED';
        }),
        setVolume: createSpy(async (v) => {
            renderer.rendererState.Volume = v;
        }),
        setMute: createSpy(async (m) => {
            renderer.rendererState.Mute = m ? 1 : 0;
        }),
        getPositionInfo: createSpy(async () => null),
        leaveStandby: createSpy(async (...args) => {
            if (onLeaveStandby) {
                await onLeaveStandby(renderer, ...args);
            } else {
                renderer.rendererState.PowerState = 'ACTIVE';
            }
        })
    };
    return renderer;
}

function createVirtualRenderer({
    udn,
    staleRoomRendererUdns = [],
    transportState = 'STOPPED',
    roomsState = {},
    onLeaveStandby = null
}) {
    const renderer = {
        udn: () => udn,
        getRoomRendererUDNs: () => [...staleRoomRendererUdns],
        rendererState: {
            TransportState: transportState,
            AVTransportURI: '',
            CurrentTrackMetaData: '',
            AVTransportURIMetaData: '',
            rooms: roomsState
        },
        play: createSpy(async () => {
            renderer.rendererState.TransportState = 'PLAYING';
        }),
        pause: createSpy(async () => {
            renderer.rendererState.TransportState = 'PAUSED_PLAYBACK';
        }),
        stop: createSpy(async () => {
            renderer.rendererState.TransportState = 'STOPPED';
        }),
        loadUri: createSpy(),
        loadContainer: createSpy(),
        loadSingle: createSpy(),
        loadLineIn: createSpy(),
        setRoomVolume: createSpy(),
        setRoomMute: createSpy(),
        getPositionInfo: createSpy(async () => null),
        leaveStandby: createSpy(async (...args) => {
            if (onLeaveStandby) {
                await onLeaveStandby(renderer, ...args);
            }
        })
    };
    return renderer;
}

function createMockContext({ zones = new Map(), unassigned = [] } = {}) {
    const mediaRenderers = new Map();
    const mediaRenderersVirtual = new Map();
    const zoneMap = new Map();

    const rebuildZoneMap = (nextZones, nextUnassigned) => {
        zoneMap.clear();
        for (const [zoneUdn, roomUdns] of nextZones.entries()) {
            const rooms = new Map();
            for (const roomUdn of roomUdns) {
                rooms.set(roomUdn, { UDN: roomUdn });
            }
            zoneMap.set(zoneUdn, { UDN: zoneUdn, rooms });
        }
        if (nextUnassigned.length > 0) {
            const rooms = new Map();
            for (const roomUdn of nextUnassigned) {
                rooms.set(roomUdn, { UDN: roomUdn });
            }
            zoneMap.set('', { UDN: '', rooms });
        }
    };

    rebuildZoneMap(zones, unassigned);

    const zoneManager = {
        zoneMap,
        getZoneUDNFromRoomUDN(roomUdn) {
            if (!roomUdn || !this.zoneMap) return '';
            for (const entry of this.zoneMap.values()) {
                if (entry.rooms?.has(roomUdn)) {
                    return entry.UDN;
                }
            }
            return '';
        },
        connectRoomToZone: createSpy()
    };

    const deviceManager = {
        mediaRenderers,
        mediaRenderersVirtual
    };

    const raumkernel = new EventEmitter();
    raumkernel.settings = {
        raumfeldHost: '0.0.0.0',
        raumfeldHostRequestPort: 47365
    };
    raumkernel.getSettings = () => raumkernel.settings;
    raumkernel.createLogger = () => {
        raumkernel.logger = new EventEmitter();
    };
    raumkernel.init = () => {};
    raumkernel.managerDisposer = { deviceManager, zoneManager };

    const helper = new RaumkernelHelper({ raumkernel, autoInit: false });
    helper._delay = async () => {};
    helper._state.isReady = true;

    return { helper, deviceManager, zoneManager, raumkernel, rebuildZoneMap };
}

function registerRoom(helper, deviceManager, physicalRenderer, { zoneUdn = null, zoneMembers = null } = {}) {
    const rendererUdn = physicalRenderer.udn();
    const roomUdn = physicalRenderer.roomUdn();
    const name = physicalRenderer.roomName();

    deviceManager.mediaRenderers.set(rendererUdn, physicalRenderer);

    const roomInfo = {
        name,
        roomUdn,
        rendererUdn,
        zoneUdn,
        zoneMembers: zoneMembers || [roomUdn],
        zoneName: zoneUdn ? 'Zone' : null,
        sourceSwitchingSupported: false,
        lineInSupported: false
    };
    helper._rooms.set(rendererUdn, roomInfo);
    helper._broadcastRoomStates();
    return helper.findRoom(roomUdn);
}

describe('RaumkernelHelper zone & renderer resolution (#84)', () => {
    const activeHelpers = [];

    afterEach(() => {
        while (activeHelpers.length > 0) {
            const h = activeHelpers.pop();
            h._stopPositionPolling();
            if (h._sourcePollInterval) {
                clearInterval(h._sourcePollInterval);
                h._sourcePollInterval = null;
            }
        }
    });

    function track(helper) {
        activeHelpers.push(helper);
        return helper;
    }

    it('1. Unassigned room ignores stale getRoomRendererUDNs() and stale cached room.zoneUdn', () => {
        const { helper, deviceManager } = createMockContext({
            zones: new Map([['uuid:zone-former', ['uuid:room-b']]]),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen'
        });
        const physB = createPhysicalRenderer({
            udn: 'uuid:phys-b',
            roomUdn: 'uuid:room-b',
            roomName: 'Living Room'
        });
        const formerZone = createVirtualRenderer({
            udn: 'uuid:zone-former',
            // node-raumkernel keeps former room renderer UDN marked online in rendererState.rooms
            staleRoomRendererUdns: ['uuid:phys-a', 'uuid:phys-b'],
            transportState: 'PLAYING'
        });

        deviceManager.mediaRenderersVirtual.set('uuid:zone-former', formerZone);
        registerRoom(helper, deviceManager, physB, { zoneUdn: 'uuid:zone-former', zoneMembers: ['uuid:room-b'] });

        // Register Room A with a stale cached zoneUdn simulating pre-refresh state
        const roomA = registerRoom(helper, deviceManager, physA, { zoneUdn: 'uuid:zone-former' });

        assert.equal(helper._getZoneUdnForRoom(roomA), null);
        assert.equal(helper._getZoneRendererForRoom(roomA), null);
        assert.equal(helper._getRendererForRoom(roomA), physA);
        assert.notEqual(helper._getRendererForRoom(roomA), formerZone);
        // Broadcasted room state is normalized to unassigned when zoneMap is authoritative
        assert.equal(roomA.zoneUdn, null);
        assert.equal(roomA.currentZoneUdn, null);
        assert.equal(roomA.zoneName, null);
        assert.deepEqual(roomA.zoneMembers, ['uuid:room-a']);

        // When zoneMap is not yet populated (size === 0), fallback to room.zoneUdn applies
        helper._getZoneManager().zoneMap.clear();
        const rawRoomA = helper._rooms.get('uuid:phys-a');
        assert.equal(helper._getZoneUdnForRoom(rawRoomA), 'uuid:zone-former');
        assert.equal(helper._getZoneRendererForRoom(rawRoomA), formerZone);
    });

    it('2. _ensureVirtualRenderer ignores stale former zone during polling and waits for newly assigned zone', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
            zones: new Map([['uuid:zone-former', ['uuid:room-b']]]),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen'
        });
        const formerZone = createVirtualRenderer({
            udn: 'uuid:zone-former',
            staleRoomRendererUdns: ['uuid:phys-a', 'uuid:phys-b'],
            transportState: 'PLAYING'
        });
        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new-a',
            staleRoomRendererUdns: ['uuid:phys-a']
        });

        deviceManager.mediaRenderersVirtual.set('uuid:zone-former', formerZone);
        const roomA = registerRoom(helper, deviceManager, physA);

        let pollCount = 0;
        const origGetZone = zoneManager.getZoneUDNFromRoomUDN.bind(zoneManager);
        zoneManager.getZoneUDNFromRoomUDN = (roomUdn) => {
            if (roomUdn === 'uuid:room-a') {
                pollCount += 1;
                if (pollCount === 3) {
                    rebuildZoneMap(
                        new Map([
                            ['uuid:zone-former', ['uuid:room-b']],
                            ['uuid:zone-new-a', ['uuid:room-a']]
                        ]),
                        []
                    );
                    deviceManager.mediaRenderersVirtual.set('uuid:zone-new-a', newZone);
                }
            }
            return origGetZone(roomUdn);
        };

        const result = await helper._ensureVirtualRenderer(roomA);

        assert.equal(result, newZone);
        assert.notEqual(result, formerZone);
        assert.equal(zoneManager.connectRoomToZone.calls.length, 1);
        assert.deepEqual(zoneManager.connectRoomToZone.calls[0], ['uuid:room-a', '', false]);
        assert.equal(pollCount, 3);
    });

    it('3. loadSingle, loadUri, loadContainer, play on unassigned MANUAL_STANDBY room wake only that room and use new standalone zone', async () => {
        for (const scenario of [
            { name: 'loadSingle', invoke: (h, id) => h.loadSingle(id, '0/Favorites/item1'), method: 'loadSingle', expectedArgs: ['0/Favorites/item1'] },
            { name: 'loadUri', invoke: (h, id) => h.loadUri(id, 'http://example.com/stream.mp3'), method: 'loadUri', expectedArgs: ['http://example.com/stream.mp3'] },
            { name: 'loadContainer', invoke: (h, id) => h.loadContainer(id, '0/Playlists/pl1'), method: 'loadContainer', expectedArgs: ['0/Playlists/pl1'] },
            { name: 'play', invoke: (h, id) => h.play(id), method: 'play', expectedArgs: [] }
        ]) {
            const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
                zones: new Map([['uuid:zone-former', ['uuid:room-b']]]),
                unassigned: ['uuid:room-a']
            });
            track(helper);

            const physA = createPhysicalRenderer({
                udn: 'uuid:phys-a',
                roomUdn: 'uuid:room-a',
                roomName: 'Kitchen',
                powerState: 'MANUAL_STANDBY'
            });
            const physB = createPhysicalRenderer({
                udn: 'uuid:phys-b',
                roomUdn: 'uuid:room-b',
                roomName: 'Living Room',
                powerState: 'MANUAL_STANDBY'
            });
            const formerZone = createVirtualRenderer({
                udn: 'uuid:zone-former',
                staleRoomRendererUdns: ['uuid:phys-a', 'uuid:phys-b'],
                transportState: 'PLAYING'
            });
            const newZone = createVirtualRenderer({
                udn: 'uuid:zone-new-a',
                staleRoomRendererUdns: ['uuid:phys-a']
            });

            deviceManager.mediaRenderersVirtual.set('uuid:zone-former', formerZone);
            registerRoom(helper, deviceManager, physB, { zoneUdn: 'uuid:zone-former', zoneMembers: ['uuid:room-b'] });
            const roomA = registerRoom(helper, deviceManager, physA);

            zoneManager.connectRoomToZone = createSpy(async () => {
                rebuildZoneMap(
                    new Map([
                        ['uuid:zone-former', ['uuid:room-b']],
                        ['uuid:zone-new-a', ['uuid:room-a']]
                    ]),
                    []
                );
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new-a', newZone);
            });

            await scenario.invoke(helper, roomA.roomUdn);

            assert.equal(physA.leaveStandby.calls.length, 1, `${scenario.name}: physA should wake`);
            assert.equal(physB.leaveStandby.calls.length, 0, `${scenario.name}: physB must not wake`);
            assert.equal(formerZone.leaveStandby.calls.length, 0, `${scenario.name}: formerZone must not wake`);
            assert.equal(formerZone[scenario.method].calls.length, 0, `${scenario.name}: formerZone must not receive ${scenario.method}`);
            assert.equal(formerZone.play.calls.length, 0, `${scenario.name}: formerZone must not receive play`);
            assert.equal(zoneManager.connectRoomToZone.calls.length, 1, `${scenario.name}: must create standalone zone`);
            assert.equal(newZone[scenario.method].calls.length, 1, `${scenario.name}: newZone must receive ${scenario.method}`);
            assert.deepEqual(newZone[scenario.method].calls[0], scenario.expectedArgs);
        }
    });

    it('4. _wakeRoom on unassigned room skips virtual renderer wake (no 1s timeout) and wakes physical renderer directly', async () => {
        const { helper, deviceManager } = createMockContext({
            zones: new Map([['uuid:zone-former', ['uuid:room-b']]]),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'MANUAL_STANDBY'
        });
        const formerZone = createVirtualRenderer({
            udn: 'uuid:zone-former',
            staleRoomRendererUdns: ['uuid:phys-a'],
            transportState: 'PLAYING'
        });
        deviceManager.mediaRenderersVirtual.set('uuid:zone-former', formerZone);

        const roomA = registerRoom(helper, deviceManager, physA, { zoneUdn: 'uuid:zone-former' });

        const waitCalls = [];
        const origWait = helper._waitForRendererAwake.bind(helper);
        helper._waitForRendererAwake = async (renderer, timeoutMs) => {
            waitCalls.push(timeoutMs);
            return origWait(renderer, timeoutMs);
        };

        await helper._wakeRoom(roomA, { skipEcoStandby: true });

        assert.equal(formerZone.leaveStandby.calls.length, 0);
        assert.equal(physA.leaveStandby.calls.length, 1);
        assert.deepEqual(physA.leaveStandby.calls[0], [false]);
        // Only the 3000ms post-physical-wake wait should run, never the 1000ms virtual-wake wait
        assert.deepEqual(waitCalls, [3000]);
    });

    it('5. setVolume, setMute, and _stopZoneIfLastActiveRoom on unassigned room never touch playing former zone', async () => {
        const { helper, deviceManager } = createMockContext({
            zones: new Map([['uuid:zone-former', ['uuid:room-b']]]),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            transportState: 'STOPPED'
        });
        const physB = createPhysicalRenderer({
            udn: 'uuid:phys-b',
            roomUdn: 'uuid:room-b',
            roomName: 'Living Room'
        });
        const formerZone = createVirtualRenderer({
            udn: 'uuid:zone-former',
            staleRoomRendererUdns: ['uuid:phys-a', 'uuid:phys-b'],
            transportState: 'PLAYING'
        });

        deviceManager.mediaRenderersVirtual.set('uuid:zone-former', formerZone);
        registerRoom(helper, deviceManager, physB, { zoneUdn: 'uuid:zone-former', zoneMembers: ['uuid:room-b'] });
        const roomA = registerRoom(helper, deviceManager, physA, { zoneUdn: 'uuid:zone-former' });

        await helper.setVolume(roomA.roomUdn, 55);
        await helper.setMute(roomA.roomUdn, true);
        await helper._stopZoneIfLastActiveRoom(roomA);

        assert.equal(formerZone.setRoomVolume.calls.length, 0);
        assert.equal(formerZone.setRoomMute.calls.length, 0);
        assert.equal(formerZone.pause.calls.length, 0);
        assert.equal(formerZone.stop.calls.length, 0);

        assert.deepEqual(physA.setVolume.calls, [[55]]);
        assert.deepEqual(physA.setMute.calls, [[true]]);
        assert.equal(physA.pause.calls.length, 0);
        assert.equal(physA.stop.calls.length, 0);

        // If physical renderer itself is playing directly, _stopZoneIfLastActiveRoom pauses only physical
        physA.rendererState.TransportState = 'PLAYING';
        await helper._stopZoneIfLastActiveRoom(roomA);
        assert.equal(physA.pause.calls.length, 1);
        assert.equal(formerZone.pause.calls.length, 0);
        assert.equal(formerZone.stop.calls.length, 0);
    });

    it('6. Regression #78: room in AUTOMATIC_STANDBY skips leaveStandby on play, loadSingle, and joinGroup', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
            zones: new Map([
                ['uuid:zone-a', ['uuid:room-a']],
                ['uuid:zone-b', ['uuid:room-b']]
            ])
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'AUTOMATIC_STANDBY'
        });
        const physB = createPhysicalRenderer({
            udn: 'uuid:phys-b',
            roomUdn: 'uuid:room-b',
            roomName: 'Living Room',
            powerState: 'ACTIVE'
        });
        const zoneA = createVirtualRenderer({
            udn: 'uuid:zone-a',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        const zoneB = createVirtualRenderer({
            udn: 'uuid:zone-b',
            staleRoomRendererUdns: ['uuid:phys-b'],
            transportState: 'PLAYING'
        });

        deviceManager.mediaRenderersVirtual.set('uuid:zone-a', zoneA);
        deviceManager.mediaRenderersVirtual.set('uuid:zone-b', zoneB);

        const roomA = registerRoom(helper, deviceManager, physA, { zoneUdn: 'uuid:zone-a' });
        registerRoom(helper, deviceManager, physB, { zoneUdn: 'uuid:zone-b' });

        await helper.play(roomA.roomUdn);
        await helper.loadSingle(roomA.roomUdn, '0/Favorites/item1');

        zoneManager.connectRoomToZone = createSpy(async (_r, targetZone) => {
            if (targetZone === 'uuid:zone-b') {
                rebuildZoneMap(new Map([['uuid:zone-b', ['uuid:room-b', 'uuid:room-a']]]), []);
            }
        });
        await helper.joinGroup(roomA.roomUdn, 'uuid:zone-b');

        assert.equal(physA.leaveStandby.calls.length, 0);
        assert.equal(zoneA.leaveStandby.calls.length, 0);
        assert.equal(zoneA.play.calls.length, 1);
        assert.equal(zoneA.loadSingle.calls.length, 1);
        assert.equal(zoneManager.connectRoomToZone.calls.length, 1);

        // Also verify unassigned room in AUTOMATIC_STANDBY skips leaveStandby during zone creation
        const physC = createPhysicalRenderer({
            udn: 'uuid:phys-c',
            roomUdn: 'uuid:room-c',
            roomName: 'Bedroom',
            powerState: 'AUTOMATIC_STANDBY'
        });
        const zoneC = createVirtualRenderer({
            udn: 'uuid:zone-c',
            staleRoomRendererUdns: ['uuid:phys-c']
        });
        const roomC = registerRoom(helper, deviceManager, physC);
        rebuildZoneMap(new Map([['uuid:zone-b', ['uuid:room-b', 'uuid:room-a']]]), ['uuid:room-c']);
        zoneManager.connectRoomToZone = createSpy(async () => {
            rebuildZoneMap(
                new Map([
                    ['uuid:zone-b', ['uuid:room-b', 'uuid:room-a']],
                    ['uuid:zone-c', ['uuid:room-c']]
                ]),
                []
            );
            deviceManager.mediaRenderersVirtual.set('uuid:zone-c', zoneC);
        });

        await helper.play(roomC.roomUdn);
        assert.equal(physC.leaveStandby.calls.length, 0);
        assert.equal(zoneC.leaveStandby.calls.length, 0);
        assert.equal(zoneC.play.calls.length, 1);
    });

    it('7. Regression #82: two rooms in same zone both in MANUAL_STANDBY; waking/playing room A never wakes room B', async () => {
        const { helper, deviceManager } = createMockContext({
            zones: new Map([['uuid:zone-shared', ['uuid:room-a', 'uuid:room-b']]])
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'MANUAL_STANDBY'
        });
        const physB = createPhysicalRenderer({
            udn: 'uuid:phys-b',
            roomUdn: 'uuid:room-b',
            roomName: 'Living Room',
            powerState: 'MANUAL_STANDBY'
        });
        const sharedZone = createVirtualRenderer({
            udn: 'uuid:zone-shared',
            staleRoomRendererUdns: ['uuid:phys-a', 'uuid:phys-b'],
            roomsState: {
                'uuid:room-a': { PowerState: 'MANUAL_STANDBY' },
                'uuid:room-b': { PowerState: 'MANUAL_STANDBY' }
            },
            onLeaveStandby: async (_zr, targetRoomUdn) => {
                if (targetRoomUdn === 'uuid:room-a') {
                    physA.rendererState.PowerState = 'ACTIVE';
                }
            }
        });

        deviceManager.mediaRenderersVirtual.set('uuid:zone-shared', sharedZone);
        const roomA = registerRoom(helper, deviceManager, physA, {
            zoneUdn: 'uuid:zone-shared',
            zoneMembers: ['uuid:room-a', 'uuid:room-b']
        });
        registerRoom(helper, deviceManager, physB, {
            zoneUdn: 'uuid:zone-shared',
            zoneMembers: ['uuid:room-a', 'uuid:room-b']
        });

        await helper.play(roomA.roomUdn);

        assert.deepEqual(sharedZone.leaveStandby.calls, [['uuid:room-a', false]]);
        assert.equal(physB.leaveStandby.calls.length, 0);
        assert.equal(physB.rendererState.PowerState, 'MANUAL_STANDBY');
        assert.equal(sharedZone.play.calls.length, 1);
    });

    it('8. Google Cast / Spotify Connect / PAUSED_PLAYBACK physical session: play() preserves physical session; loadSingle() transitions to UPnP zone', async () => {
        for (const testCase of [
            { avTransportUri: 'google-cast://cast-session', transportState: 'STOPPED' },
            { avTransportUri: 'spotify://playback', transportState: 'STOPPED' },
            { avTransportUri: '', transportState: 'PAUSED_PLAYBACK' }
        ]) {
            const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
                zones: new Map(),
                unassigned: ['uuid:room-a']
            });
            track(helper);

            const physA = createPhysicalRenderer({
                udn: 'uuid:phys-a',
                roomUdn: 'uuid:room-a',
                roomName: 'Kitchen',
                powerState: 'ACTIVE',
                transportState: testCase.transportState,
                avTransportUri: testCase.avTransportUri
            });
            const newZone = createVirtualRenderer({
                udn: 'uuid:zone-new-a',
                staleRoomRendererUdns: ['uuid:phys-a']
            });

            const roomA = registerRoom(helper, deviceManager, physA);

            await helper.play(roomA.roomUdn);
            assert.equal(physA.play.calls.length, 1, `${testCase.avTransportUri || testCase.transportState}: play() should use physical renderer`);
            assert.equal(physA.stop.calls.length, 0, 'play() must not stop direct session');
            assert.equal(zoneManager.connectRoomToZone.calls.length, 0, 'play() must not recreate zone');

            zoneManager.connectRoomToZone = createSpy(async () => {
                rebuildZoneMap(new Map([['uuid:zone-new-a', ['uuid:room-a']]]), []);
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new-a', newZone);
            });

            await helper.loadSingle(roomA.roomUdn, '0/Favorites/item1');
            assert.equal(zoneManager.connectRoomToZone.calls.length, 1, 'loadSingle() should create UPnP zone');
            assert.deepEqual(newZone.loadSingle.calls, [['0/Favorites/item1']]);
            if (testCase.avTransportUri.startsWith('spotify:')) {
                assert.equal(physA.stop.calls.length, 1, 'Spotify Connect should be stopped before UPnP zone creation');
            }
        }
    });

    it('9. Throws an error when _ensureVirtualRenderer fails (returns null) on loadSingle/loadUri/loadContainer/play', async () => {
        const { helper, deviceManager } = createMockContext({
            zones: new Map(),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'ACTIVE',
            transportState: 'STOPPED'
        });
        const roomA = registerRoom(helper, deviceManager, physA);

        await assert.rejects(() => helper.loadSingle(roomA.roomUdn, '0/Favorites/item1'), /No renderer available/);
        await assert.rejects(() => helper.loadUri(roomA.roomUdn, 'http://example.com/stream.mp3'), /No renderer available/);
        await assert.rejects(() => helper.loadContainer(roomA.roomUdn, '0/Playlists/pl1'), /No renderer available/);
        await assert.rejects(() => helper.play(roomA.roomUdn), /No playback renderer available/);
        await assert.rejects(() => helper.setRoomLineIn(roomA.roomUdn), /No virtual renderer with loadLineIn/);
        await assert.rejects(() => helper.play('uuid:nonexistent'), /Room not found/);
    });

    it('10. loadUri retries via zone renderer after transient error', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
            zones: new Map(),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'MANUAL_STANDBY'
        });
        let uriAttempts = 0;
        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new-a',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.loadUri = createSpy(async () => {
            uriAttempts += 1;
            if (uriAttempts === 1) {
                throw new Error('Transient UPnP error');
            }
            return 'ok';
        });

        const roomA = registerRoom(helper, deviceManager, physA);
        zoneManager.connectRoomToZone = createSpy(async () => {
            rebuildZoneMap(new Map([['uuid:zone-new-a', ['uuid:room-a']]]), []);
            deviceManager.mediaRenderersVirtual.set('uuid:zone-new-a', newZone);
        });

        await helper.loadUri(roomA.roomUdn, 'http://radio.example/stream');
        assert.equal(newZone.loadUri.calls.length, 2);
        assert.equal(newZone.play.calls.length, 1);
    });

    it('11. setRoomLineIn on standalone unassigned room creates zone and preserves LineIn grace window', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
            zones: new Map(),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'MANUAL_STANDBY'
        });
        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new-a',
            staleRoomRendererUdns: ['uuid:phys-a']
        });

        const roomA = registerRoom(helper, deviceManager, physA);
        zoneManager.connectRoomToZone = createSpy(async () => {
            rebuildZoneMap(new Map([['uuid:zone-new-a', ['uuid:room-a']]]), []);
            deviceManager.mediaRenderersVirtual.set('uuid:zone-new-a', newZone);
        });

        await helper.setRoomLineIn(roomA.roomUdn);
        assert.equal(zoneManager.connectRoomToZone.calls.length, 1);
        assert.deepEqual(newZone.loadLineIn.calls, [['uuid:room-a']]);
        assert.equal(helper._roomCurrentSourceCache.get('uuid:phys-a'), 'LineIn');
        assert.ok((helper._roomLineInGraceUntil.get('uuid:phys-a') || 0) > Date.now());
    });

    it('12. Mid-rebuild zoneMap guard resolves later zones from zoneConfiguration and unassigned rooms as null', () => {
        // Simulate mid-loop state in ZoneManager.updateZoneInformationMap():
        // zone-1 is already in zoneMap (size > 0), while zone-2 and unassigned room-c are not yet inserted.
        const { helper, deviceManager, zoneManager } = createMockContext({
            zones: new Map([['uuid:zone-1', ['uuid:room-a']]])
        });
        track(helper);

        zoneManager.zoneConfiguration = {
            zoneConfig: {
                // Single-object xml2js shape to verify both array and object normalization
                zones: {
                    zone: [
                        { $: { udn: 'uuid:zone-1' }, room: { $: { udn: 'uuid:room-a' } } },
                        { $: { udn: 'uuid:zone-2' }, room: [{ $: { udn: 'uuid:room-b' } }] }
                    ]
                }
            }
        };

        const physB = createPhysicalRenderer({
            udn: 'uuid:phys-b',
            roomUdn: 'uuid:room-b',
            roomName: 'Living Room'
        });
        const physC = createPhysicalRenderer({
            udn: 'uuid:phys-c',
            roomUdn: 'uuid:room-c',
            roomName: 'Bedroom'
        });

        const roomB = registerRoom(helper, deviceManager, physB);
        const roomC = registerRoom(helper, deviceManager, physC, { zoneUdn: 'uuid:stale-zone' });

        assert.equal(helper._getZoneUdnForRoom(roomB), 'uuid:zone-2');
        assert.equal(helper._getZoneUdnForRoom(roomC), null);
    });

    it('13. joinGroup and leaveGroup throw clear errors on missing rooms, failed target transition, and timeouts', async () => {
        const { helper, deviceManager, zoneManager } = createMockContext({
            zones: new Map([['uuid:zone-b', ['uuid:room-b']]]),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen'
        });
        const physB = createPhysicalRenderer({
            udn: 'uuid:phys-b',
            roomUdn: 'uuid:room-b',
            roomName: 'Living Room'
        });
        const physC = createPhysicalRenderer({
            udn: 'uuid:phys-c',
            roomUdn: 'uuid:room-c',
            roomName: 'Bedroom'
        });

        const roomA = registerRoom(helper, deviceManager, physA);
        registerRoom(helper, deviceManager, physB, { zoneUdn: 'uuid:zone-b' });
        const roomC = registerRoom(helper, deviceManager, physC);

        await assert.rejects(() => helper.joinGroup('uuid:unknown', 'uuid:zone-b'), /Room not found/);
        await assert.rejects(() => helper.leaveGroup('uuid:unknown'), /Room not found/);

        // Target room exists without a zone and standalone zone creation fails
        await assert.rejects(() => helper.joinGroup(roomA.roomUdn, roomC.roomUdn), /Could not create zone for target room Bedroom/);

        // Direct join + fallback never place roomA into zone-b -> throws timeout error quickly (bounded loop)
        await assert.rejects(() => helper.joinGroup(roomA.roomUdn, 'uuid:zone-b'), /did not join zone uuid:zone-b within timeout/);

        // leaveGroup throws if zoneManager is missing
        zoneManager.dropRoomFromZone = createSpy();
        helper.raumkernel.managerDisposer.zoneManager = null;
        await assert.rejects(() => helper.leaveGroup(roomA.roomUdn), /ZoneManager not available/);
    });

    it('14. _ensureVirtualRenderer fails fast when connectRoomToZone rejects and deduplicates concurrent calls', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
            zones: new Map(),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen'
        });
        const roomA = registerRoom(helper, deviceManager, physA);

        const delayCalls = [];
        helper._delay = async (ms) => {
            delayCalls.push(ms);
        };

        // Fail fast on connectRoomToZone rejection without polling 15s
        zoneManager.connectRoomToZone = createSpy(async () => {
            throw new Error('SOAP error 500');
        });
        const failed = await helper._ensureVirtualRenderer(roomA);
        assert.equal(failed, null);
        assert.deepEqual(delayCalls, []);

        // Concurrent non-forced calls share a single zone creation
        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new-a',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        let releaseConnect;
        const connectGate = new Promise((resolve) => {
            releaseConnect = resolve;
        });
        zoneManager.connectRoomToZone = createSpy(async () => {
            await connectGate;
            rebuildZoneMap(new Map([['uuid:zone-new-a', ['uuid:room-a']]]), []);
            deviceManager.mediaRenderersVirtual.set('uuid:zone-new-a', newZone);
        });

        const p1 = helper._ensureVirtualRenderer(roomA);
        const p2 = helper._ensureVirtualRenderer(roomA);
        releaseConnect();
        const [r1, r2] = await Promise.all([p1, p2]);

        assert.equal(r1, newZone);
        assert.equal(r2, newZone);
        assert.equal(zoneManager.connectRoomToZone.calls.length, 1);
        assert.equal(helper._creatingZones.size, 0);
    });

    it('15. Retries once on transient socket hang up for physical standby and wake calls, not on UPnP errors', async () => {
        const { helper, deviceManager } = createMockContext({
            zones: new Map(),
            unassigned: ['uuid:room-a']
        });
        track(helper);

        let enterAttempts = 0;
        let wakeAttempts = 0;
        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Kitchen',
            powerState: 'ACTIVE'
        });
        physA.enterManualStandby = createSpy(async () => {
            enterAttempts++;
            if (enterAttempts === 1) {
                throw new Error('socket hang up');
            }
            physA.rendererState.PowerState = 'MANUAL_STANDBY';
        });
        physA.leaveStandby = createSpy(async () => {
            wakeAttempts++;
            if (wakeAttempts === 1) {
                const err = new Error('read ECONNRESET');
                err.code = 'ECONNRESET';
                throw err;
            }
            physA.rendererState.PowerState = 'ACTIVE';
        });

        const roomA = registerRoom(helper, deviceManager, physA);

        await helper.enterStandby(roomA.roomUdn);
        assert.equal(enterAttempts, 2);
        assert.equal(physA.rendererState.PowerState, 'MANUAL_STANDBY');

        await helper._wakeRoom(roomA, { skipEcoStandby: true });
        assert.equal(wakeAttempts, 2);
        assert.equal(physA.rendererState.PowerState, 'ACTIVE');

        // Non-transient UPnP error must not be retried
        let permAttempts = 0;
        physA.enterManualStandby = createSpy(async () => {
            permAttempts++;
            throw new Error('UPnP Error 501 Action Failed');
        });
        await assert.rejects(() => helper.enterStandby(roomA.roomUdn), /501/);
        assert.equal(permAttempts, 1);
    });
});

function connRefusedError(port = 51083) {
    const err = new Error(`connect ECONNREFUSED 192.0.2.10:${port}`);
    err.code = 'ECONNREFUSED';
    return err;
}

describe('RaumkernelHelper stale virtual renderer recovery (#86)', () => {
    const helpers = [];

    function track(helper) {
        helpers.push(helper);
        return helper;
    }

    afterEach(() => {
        while (helpers.length > 0) {
            const h = helpers.pop();
            h._stopPositionPolling();
            if (h._sourcePollInterval) {
                clearInterval(h._sourcePollInterval);
                h._sourcePollInterval = null;
            }
        }
    });

    function setupRoomWithVirtual({
        zoneUdn = 'uuid:zone-old',
        url = 'http://192.0.2.10:51083/desc.xml',
        transportState = 'PLAYING',
        powerState = 'ACTIVE'
    } = {}) {
        const { helper, deviceManager, zoneManager, rebuildZoneMap } = createMockContext({
            zones: new Map([[zoneUdn, ['uuid:room-a']]]),
            unassigned: []
        });
        track(helper);
        helper._delay = async () => {};
        deviceManager.systemHost = '192.0.2.10';
        zoneManager.systemHost = '192.0.2.10';
        deviceManager.removeDevice = createSpy(async (udn) => {
            deviceManager.mediaRenderersVirtual.delete(udn);
        });
        deviceManager.createDevice = createSpy();
        deviceManager.deviceListRequest = createSpy();
        zoneManager.zoneConfigurationRequest = createSpy();

        const physA = createPhysicalRenderer({
            udn: 'uuid:phys-a',
            roomUdn: 'uuid:room-a',
            roomName: 'Lounge',
            powerState
        });
        const oldZone = createVirtualRenderer({
            udn: zoneUdn,
            staleRoomRendererUdns: ['uuid:phys-a'],
            transportState
        });
        oldZone.upnpClient = { url };
        oldZone.seek = createSpy();
        oldZone.next = createSpy();
        oldZone.prev = createSpy();
        oldZone.setPlayMode = createSpy();
        deviceManager.mediaRenderersVirtual.set(zoneUdn, oldZone);

        const roomA = registerRoom(helper, deviceManager, physA);
        roomA.zoneUdn = zoneUdn;

        return { helper, deviceManager, zoneManager, rebuildZoneMap, physA, oldZone, roomA };
    }

    it('1. Recovers loadSingle when virtual renderer is recreated with a new UUID and port', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, oldZone, roomA } = setupRoomWithVirtual();

        oldZone.loadSingle = createSpy(async () => {
            throw connRefusedError(51083);
        });

        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.upnpClient = { url: 'http://192.0.2.10:52000/desc.xml' };
        newZone.loadSingle = createSpy(async () => 'ok-new');

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new', newZone);
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map([['uuid:zone-new', ['uuid:room-a']]]), []);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        const result = await helper.loadSingle(roomA.roomUdn, '0/Favorites/56');
        assert.equal(result, 'ok-new');
        assert.equal(oldZone.loadSingle.calls.length, 1);
        assert.equal(newZone.loadSingle.calls.length, 1);
        assert.equal(deviceManager.deviceListRequest.calls.length, 1);
        assert.equal(zoneManager.zoneConfigurationRequest.calls.length, 1);
    });

    it('2. Reconciles and recovers virtual renderer when UDN stays the same but port changes', async () => {
        const { helper, deviceManager, zoneManager, oldZone, roomA } = setupRoomWithVirtual({
            zoneUdn: 'uuid:zone-same',
            url: 'http://192.0.2.10:51083/desc.xml'
        });
        const newUrl = 'http://192.0.2.10:54321/desc.xml';

        oldZone.loadSingle = createSpy(async () => {
            throw connRefusedError(51083);
        });

        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-same',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.upnpClient = { url: newUrl };
        newZone.loadSingle = createSpy(async () => 'ok-reconciled');

        deviceManager.createDevice = createSpy((location) => {
            assert.equal(location, newUrl);
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.set('uuid:zone-same', newZone);
                helper.raumkernel.emit('mediaRendererRaumfeldVirtualAdded', 'uuid:zone-same', newZone);
            });
        });
        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                helper.raumkernel.emit('deviceListChanged', {
                    devices: {
                        device: [{ $: { udn: 'uuid:zone-same', location: newUrl } }]
                    }
                });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        const result = await helper.loadSingle(roomA.roomUdn, '0/Favorites/56');
        assert.equal(result, 'ok-reconciled');
        assert.deepEqual(deviceManager.removeDevice.calls, [['uuid:zone-same']]);
        assert.deepEqual(deviceManager.createDevice.calls, [[newUrl]]);
        assert.equal(newZone.loadSingle.calls.length, 1);
    });

    it('3. Deduplicates concurrent refreshes and enforces cooldown suppression', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, oldZone, roomA } = setupRoomWithVirtual();

        oldZone.next = createSpy(async () => {
            throw connRefusedError(51083);
        });

        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.upnpClient = { url: 'http://192.0.2.10:52001/desc.xml' };
        newZone.next = createSpy(async () => 'next-ok');

        let releaseRefresh;
        const gate = new Promise((resolve) => {
            releaseRefresh = resolve;
        });

        deviceManager.deviceListRequest = createSpy(() => {
            gate.then(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new', newZone);
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            gate.then(() => {
                rebuildZoneMap(new Map([['uuid:zone-new', ['uuid:room-a']]]), []);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        const p1 = helper.next(roomA.roomUdn);
        const p2 = helper.next(roomA.roomUdn);
        releaseRefresh();
        const [r1, r2] = await Promise.all([p1, p2]);

        assert.equal(r1, 'next-ok');
        assert.equal(r2, 'next-ok');
        assert.equal(deviceManager.deviceListRequest.calls.length, 1);
        assert.equal(zoneManager.zoneConfigurationRequest.calls.length, 1);

        // Inside cooldown window, another ECONNREFUSED on the already-active endpoint
        // must not trigger a new host refresh or blind retry.
        newZone.next = createSpy(async () => {
            throw connRefusedError(52001);
        });
        await assert.rejects(() => helper.next(roomA.roomUdn), /ECONNREFUSED/);
        assert.equal(deviceManager.deviceListRequest.calls.length, 1);

        // Inside cooldown window, if a caller still held a stale renderer reference while
        // a fresh renderer is already registered, re-resolve and retry without refreshing.
        const freshZone = createVirtualRenderer({
            udn: 'uuid:zone-fresh',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        freshZone.upnpClient = { url: 'http://192.0.2.10:52099/desc.xml' };
        freshZone.next = createSpy(async () => 'fresh-ok');
        const staleLateRenderer = createVirtualRenderer({
            udn: 'uuid:zone-old-late',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        staleLateRenderer.upnpClient = { url: 'http://192.0.2.10:51099/desc.xml' };
        deviceManager.mediaRenderersVirtual.set('uuid:zone-old-late', staleLateRenderer);
        deviceManager.mediaRenderersVirtual.set('uuid:zone-fresh', freshZone);
        staleLateRenderer.next = createSpy(async () => {
            rebuildZoneMap(new Map([['uuid:zone-fresh', ['uuid:room-a']]]), []);
            throw connRefusedError(51099);
        });
        rebuildZoneMap(new Map([['uuid:zone-old-late', ['uuid:room-a']]]), []);
        const lateRes = await helper.next(roomA.roomUdn);
        assert.equal(lateRes, 'fresh-ok');
        assert.equal(deviceManager.deviceListRequest.calls.length, 1);
    });

    it('4. Does not refresh on non-ECONNREFUSED errors and detects AggregateError ECONNREFUSED', async () => {
        const { helper, deviceManager, zoneManager, oldZone, roomA } = setupRoomWithVirtual();

        oldZone.next = createSpy(async () => {
            const err = new Error('Action Next failed (501)');
            err.errorCode = '501';
            throw err;
        });
        await assert.rejects(() => helper.next(roomA.roomUdn), /501/);
        assert.equal(deviceManager.deviceListRequest.calls.length, 0);
        assert.equal(zoneManager.zoneConfigurationRequest.calls.length, 0);

        const agg = new AggregateError([Object.assign(new Error(''), { code: 'ECONNREFUSED' })], '');
        assert.equal(helper._isStaleEndpointError(agg), true);
        assert.equal(helper._isStaleEndpointError(Object.assign(new Error(''), { cause: { code: 'ECONNREFUSED' } })), true);
    });

    it('5. Returns quickly without retrying when refresh finds the exact same dead endpoint', async () => {
        const { helper, deviceManager, zoneManager, oldZone, roomA } = setupRoomWithVirtual();

        oldZone.next = createSpy(async () => {
            throw connRefusedError(51083);
        });

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                helper.raumkernel.emit('deviceListChanged', {
                    devices: {
                        device: [{ $: { udn: 'uuid:zone-old', location: 'http://192.0.2.10:51083/desc.xml' } }]
                    }
                });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        const start = Date.now();
        await assert.rejects(() => helper.next(roomA.roomUdn), /ECONNREFUSED/);
        const elapsed = Date.now() - start;

        assert.ok(elapsed < 500, `Expected fast return, got ${elapsed}ms`);
        assert.equal(oldZone.next.calls.length, 1);
    });

    it('6. pause and stop recover on stale virtual renderer without fallback to dead port', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, oldZone, roomA } = setupRoomWithVirtual({
            transportState: 'PLAYING'
        });

        oldZone.pause = createSpy(async () => {
            throw connRefusedError(51083);
        });
        oldZone.stop = createSpy(async () => {
            throw connRefusedError(51083);
        });

        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new',
            staleRoomRendererUdns: ['uuid:phys-a'],
            transportState: 'PLAYING'
        });
        newZone.upnpClient = { url: 'http://192.0.2.10:52002/desc.xml' };
        newZone.pause = createSpy(async () => 'paused-new');
        newZone.stop = createSpy(async () => 'stopped-new');

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new', newZone);
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map([['uuid:zone-new', ['uuid:room-a']]]), []);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        const pauseRes = await helper.pause(roomA.roomUdn);
        assert.equal(pauseRes, 'paused-new');
        assert.equal(oldZone.pause.calls.length, 1);
        assert.equal(oldZone.stop.calls.length, 0);

        // Reset to stale old zone for stop test
        rebuildZoneMap(new Map([['uuid:zone-old', ['uuid:room-a']]]), []);
        deviceManager.mediaRenderersVirtual.set('uuid:zone-old', oldZone);
        helper._lastRefreshAt = 0;

        const stopRes = await helper.stop(roomA.roomUdn);
        assert.equal(stopRes, 'stopped-new');
        assert.equal(oldZone.stop.calls.length, 1);
        assert.equal(oldZone.pause.calls.length, 1);
    });

    it('7. setVolume, setMute, and seek recover (with physical fallback when room becomes unassigned)', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, physA, oldZone, roomA } = setupRoomWithVirtual();

        oldZone.seek = createSpy(async () => {
            throw connRefusedError(51083);
        });
        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.upnpClient = { url: 'http://192.0.2.10:52003/desc.xml' };
        newZone.seek = createSpy(async () => {});
        newZone.getPositionInfo = createSpy(async () => ({ RelTime: '00:01:00' }));

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new', newZone);
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map([['uuid:zone-new', ['uuid:room-a']]]), []);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        await helper.seek(roomA.roomUdn, 60);
        assert.equal(newZone.seek.calls.length, 1);
        assert.equal(newZone.getPositionInfo.calls.length, 1);

        // Now simulate refresh revealing the room is unassigned -> setVolume / setMute fall back to physical
        rebuildZoneMap(new Map([['uuid:zone-old', ['uuid:room-a']]]), []);
        deviceManager.mediaRenderersVirtual.set('uuid:zone-old', oldZone);
        oldZone.setRoomVolume = createSpy(async () => {
            throw connRefusedError(51083);
        });
        oldZone.setRoomMute = createSpy(async () => {
            throw connRefusedError(51083);
        });
        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map(), ['uuid:room-a']);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        helper._lastRefreshAt = 0;
        await helper.setVolume(roomA.roomUdn, 35);
        assert.deepEqual(physA.setVolume.calls, [[35]]);

        rebuildZoneMap(new Map([['uuid:zone-old', ['uuid:room-a']]]), []);
        deviceManager.mediaRenderersVirtual.set('uuid:zone-old', oldZone);
        helper._lastRefreshAt = 0;
        await helper.setMute(roomA.roomUdn, true);
        assert.deepEqual(physA.setMute.calls, [[true]]);
    });

    it('8. loadUri skips 1500ms wake-delay retry on ECONNREFUSED and calls play() on the new renderer', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, oldZone, roomA } = setupRoomWithVirtual();
        const delays = [];
        helper._delay = async (ms) => {
            delays.push(ms);
        };

        oldZone.loadUri = createSpy(async () => {
            throw connRefusedError(51083);
        });
        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.upnpClient = { url: 'http://192.0.2.10:52004/desc.xml' };
        newZone.loadUri = createSpy(async () => 'uri-loaded');

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new', newZone);
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map([['uuid:zone-new', ['uuid:room-a']]]), []);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        const res = await helper.loadUri(roomA.roomUdn, 'http://example.com/stream.mp3');
        assert.equal(res, 'uri-loaded');
        assert.equal(delays.includes(1500), false);
        assert.equal(oldZone.play.calls.length, 0);
        assert.equal(newZone.play.calls.length, 1);
    });

    it('9. _wakeRoom + _getPlaybackRenderer do not return deleted stale renderer when room becomes unassigned', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, physA, oldZone, roomA } = setupRoomWithVirtual({
            powerState: 'MANUAL_STANDBY'
        });

        oldZone.leaveStandby = createSpy(async () => {
            throw connRefusedError(51083);
        });
        const standaloneZone = createVirtualRenderer({
            udn: 'uuid:zone-standalone',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        standaloneZone.upnpClient = { url: 'http://192.0.2.10:52005/desc.xml' };

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map(), ['uuid:room-a']);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });
        zoneManager.connectRoomToZone = createSpy(async () => {
            rebuildZoneMap(new Map([['uuid:zone-standalone', ['uuid:room-a']]]), []);
            deviceManager.mediaRenderersVirtual.set('uuid:zone-standalone', standaloneZone);
        });

        const resolved = await helper._getPlaybackRenderer(roomA);
        assert.equal(resolved, standaloneZone);
        assert.equal(physA.leaveStandby.calls.length, 1);
        assert.equal(zoneManager.connectRoomToZone.calls.length, 1);
    });

    it('10. prev sends only remaining call on retry, _updatePlayMode preserves flags, and refresh cleans up listeners on timeout', async () => {
        const { helper, deviceManager, zoneManager, rebuildZoneMap, oldZone, roomA } = setupRoomWithVirtual();

        let prevAttempts = 0;
        oldZone.prev = createSpy(async () => {
            prevAttempts++;
            if (prevAttempts === 2) {
                throw connRefusedError(51083);
            }
        });
        oldZone.rendererState.CurrentPlayMode = 'SHUFFLE';
        oldZone.setPlayMode = createSpy(async () => {
            throw connRefusedError(51083);
        });

        const newZone = createVirtualRenderer({
            udn: 'uuid:zone-new',
            staleRoomRendererUdns: ['uuid:phys-a']
        });
        newZone.upnpClient = { url: 'http://192.0.2.10:52006/desc.xml' };
        newZone.prev = createSpy(async () => {});
        newZone.setPlayMode = createSpy(async () => {});

        deviceManager.deviceListRequest = createSpy(() => {
            setImmediate(() => {
                deviceManager.mediaRenderersVirtual.delete('uuid:zone-old');
                deviceManager.mediaRenderersVirtual.set('uuid:zone-new', newZone);
                helper.raumkernel.emit('deviceListChanged', { devices: { device: [] } });
            });
        });
        zoneManager.zoneConfigurationRequest = createSpy(() => {
            setImmediate(() => {
                rebuildZoneMap(new Map([['uuid:zone-new', ['uuid:room-a']]]), []);
                helper.raumkernel.emit('zoneConfigurationChanged', {});
            });
        });

        await helper.prev(roomA.roomUdn);
        assert.equal(oldZone.prev.calls.length, 2);
        assert.equal(newZone.prev.calls.length, 1);

        // _updatePlayMode keeps SHUFFLE when toggling repeat=all on a fresh renderer with empty rendererState
        rebuildZoneMap(new Map([['uuid:zone-old', ['uuid:room-a']]]), []);
        deviceManager.mediaRenderersVirtual.set('uuid:zone-old', oldZone);
        helper._lastRefreshAt = 0;
        await helper.setRepeat(roomA.roomUdn, 'all');
        assert.deepEqual(newZone.setPlayMode.calls, [['RANDOM']]);

        // Listener cleanup on timeout
        const beforeDevices = helper.raumkernel.listenerCount('deviceListChanged');
        const beforeZones = helper.raumkernel.listenerCount('zoneConfigurationChanged');
        deviceManager.deviceListRequest = createSpy();
        zoneManager.zoneConfigurationRequest = createSpy();
        helper._lastRefreshAt = 0;
        const ok = await helper._refreshDevicesAndZones({ timeoutMs: 30, cooldownMs: 0 });
        assert.equal(ok, false);
        assert.equal(helper.raumkernel.listenerCount('deviceListChanged'), beforeDevices);
        assert.equal(helper.raumkernel.listenerCount('zoneConfigurationChanged'), beforeZones);
    });
});
