"""`rvs net` (hidden alias `rvs network`): join this device to private networks, manage them.

Command modules stay thin. Shared behavior lives in this package:

- :mod:`.errors` - error codes and the error envelope (`rvs code`'s, with
  Private Networks' own refusals);
- :mod:`.context` - the API client, paths, the acting account, and which
  network, device, or registration key a command acts on;
- :mod:`.client_program` - finding and running ``rvs-net``, the client program.

The commands that manage networks, devices, registration keys, access policies,
DNS settings, and routes call the Ravenstash API. ``rvs net up`` mints a one-use
registration key there and runs ``rvs-net up`` with it; ``status``, ``down``,
``logout``, ``ping``, ``netcheck``, ``ip``, ``serve``, ``cert``, and ``dns status``
run ``rvs-net`` unchanged.
"""

# Private beta switch: `rvs net` is left out of `rvs --help` while Private Networks
# is invitation-only; the commands work either way. The alias `rvs network` is
# never listed.
NET_COMMANDS_HIDDEN = True
