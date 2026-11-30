"""MeshCoreNet: a MeshCore roll-call net station.

The net logic (engine, checkin, announce, schedule, auth, paths) is pure: it knows nothing
about radios or websites, takes the time as an argument, and returns what to do. The radio
and website adapters carry those actions out.
"""

import logging

__version__ = "0.3.0.dev0"

# Commands that do not set up logging (doctor, status) must not print the station's log
# lines through Python's last-resort handler. `meshcorenet run` sets up logging itself.
logging.getLogger("meshcorenet").addHandler(logging.NullHandler())
