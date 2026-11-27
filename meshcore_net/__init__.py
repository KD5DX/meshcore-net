"""MeshCoreNet: a MeshCore roll-call net station.

The net logic (engine, checkin, announce, schedule, auth, paths) is pure: it knows nothing
about radios or websites, takes the time as an argument, and returns what to do. The radio
and website adapters carry those actions out.
"""

__version__ = "0.2.0.dev0"
