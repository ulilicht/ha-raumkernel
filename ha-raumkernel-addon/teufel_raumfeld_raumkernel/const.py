"""Constants for the Raumfeld integration."""

DOMAIN = "teufel_raumfeld_raumkernel"

ISSUE_RESTART_REQUIRED = "restart_required"

# Sonos bridge: Sonos media_player entities (from HA's Sonos integration) that
# are exposed as Raumfeld-groupable proxy players.
CONF_SONOS_ENTITIES = "sonos_entities"
# Network line-ins (e.g. a Bluetooth receiver) offered as sources, each entered
# as "Name = address".
CONF_LINE_INS = "line_ins"
ATTR_BRIDGE_TARGET = "bridge_target_entity"
