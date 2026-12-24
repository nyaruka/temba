from .builtin import (
    ChannelDisconnectedIncidentType,
    ChannelNotReceivingIncidentType,
    ChannelOutdatedAppIncidentType,
    WebhooksUnhealthyIncidentType,
)

TYPES = {}  # thread-safe: populated once at import


def register_incident_type(typ):
    """
    Registers an incident type
    """
    assert typ.slug not in TYPES, f"type {typ.slug} is already registered"

    TYPES[typ.slug] = typ


register_incident_type(ChannelDisconnectedIncidentType())
register_incident_type(ChannelNotReceivingIncidentType())
register_incident_type(ChannelOutdatedAppIncidentType())
register_incident_type(WebhooksUnhealthyIncidentType())
