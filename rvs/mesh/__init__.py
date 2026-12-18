"""`rvs mesh`: join this device to Ravenstash Mesh networks and manage them.

Command modules stay thin. Shared behavior lives in this package:

- :mod:`.errors` - error codes and the error envelope (`rvs code`'s, with
  Mesh's own refusals);
- :mod:`.context` - the API client, paths, the acting account, and which
  network, device, or registration key a command acts on;
- :mod:`.client_program` - finding and running ``rvs-mesh``, the Mesh client.

The commands that manage networks, devices, registration keys, access policies,
DNS settings, and routes call the Ravenstash API. ``rvs mesh up`` mints a one-use
registration key there and runs ``rvs-mesh up`` with it; ``status``, ``down``,
``logout``, ``ping``, ``netcheck``, ``ip``, and ``dns status`` run ``rvs-mesh``
unchanged.
"""

# Private beta switch: `rvs mesh` is left out of `rvs --help` while Mesh is
# invitation-only; the commands work either way.
MESH_COMMANDS_HIDDEN = True
