"""
tools/discovery.py — LAN discovery tools for Bambu Lab printers.
"""

from __future__ import annotations

import logging

import lan_discovery
import studio_config

log = logging.getLogger("bambu_mcp." + __name__)

_SCAN_MODES = ("auto", "always", "never")


def discover_printers(timeout_seconds: int = 15, scan: str = "auto", subnet: str = "") -> dict:
    """Discover Bambu Lab printers on the local network, by listening and, if needed, by scanning.

    WHEN to use: to find printers on the LAN and get the IP address and serial number that
    add_printer needs, before any printer has been configured, or to find a printer whose
    address changed.

    Sibling disambiguation: ``discover_printers`` finds printers on the network, whether or not
    they are configured here. ``get_configured_printers`` lists only the printers already added
    to this server, and ``add_printer`` configures a discovered printer (this tool never adds
    one).

    Args:
        timeout_seconds: How long to listen for the printers' SSDP announcements, in seconds
            (default 15). The call blocks for that long unless no listening port could be
            opened, in which case it moves on at once.
        scan: When to also scan the network. "auto" (default) scans only when listening heard
            no printer; "always" scans as well as listening; "never" only listens. A scan adds
            a few seconds per network.
        subnet: Network or single address to scan instead of this computer's own networks,
            for example "192.168.20.0/24" or "192.168.20.57" (use it when the printer is on a
            different VLAN or the user knows its address). Private IPv4 only, at most a /22.
            Giving a subnet turns the scan on regardless of ``scan``, unless ``scan`` is "never",
            which is an error.

    Returns:
        On success, ``{"discovered": [...], "count": int, "listen": {port: status}, "scan":
        dict | None, "note": str}``. ``discovered`` has one entry per printer (de-duplicated by
        serial): ``{name, ip, serial, model, model_decoded, bind_state, connect_state,
        firmware_version, found_by, access_code_on_this_computer}``. ``found_by`` is "ssdp"
        (the printer announced itself) or "scan" (found by address; ``name``, ``model``,
        ``bind_state``, ``connect_state`` and ``firmware_version`` are then "" because only an
        announcement carries them). ``name`` is the printer's announced device name, not a
        friendly name; choose your own for ``add_printer``. ``model`` is the raw SSDP model
        code; ``model_decoded`` is the PrinterModel enum name inferred from the serial and reads
        "UNKNOWN" for an unrecognised prefix. ``access_code_on_this_computer`` is true when
        Bambu Studio or OrcaSlicer on this computer has that printer's access code saved, so
        ``add_printer`` can be called without one; the code itself is never returned.
        ``listen`` maps each UDP port (2021, 1990) to "listening" or "bind failed: <reason>".
        ``scan`` is None when no scan ran, otherwise ``{networks, addresses_tried, seconds,
        other_hosts}``; ``other_hosts`` lists up to ten non-printer hosts that answered on TCP
        8883 with the certificate names they presented. On failure, ``{"error": "Discovery
        failed: <reason>"}``.

    Notes:
        Listening binds UDP 2021 and 1990 on this host for the duration and sends nothing. It
        asks to share the ports (SO_REUSEADDR), so Bambu Studio can normally stay open; a port
        it still cannot open is reported under ``listen``. It hears nothing when the host
        firewall drops inbound UDP for this program or the printer is on another network. The
        scan covers all three cases. It opens a TCP connection to port 8883 on each address of
        this computer's private networks (each narrowed to the /24 around this computer, four
        networks at most, VPN and virtual adapters left out) or of ``subnet``, reads the TLS
        certificate offered, and closes; a Bambu printer's certificate carries its serial. It
        sends no command and needs no access code. ``count`` 0 after a scan means no printer
        answered on the networks listed under ``scan``: the printer is off or asleep, or on a network this computer is
        not on (pass its address, shown on the printer under Settings > Network, as ``subnet``).
        To add a discovered printer call ``add_printer(name, ip, serial, user_permission=True)``
        once the user has approved it. Leave ``access_code`` out: the server takes it from the
        slicer's saved settings when ``access_code_on_this_computer`` is true, and otherwise
        asks for it in a window on this computer. Do not ask the user to send the access code
        in the conversation.
    """
    log.debug("discover_printers: called timeout=%s scan=%s subnet=%s", timeout_seconds, scan, subnet)
    mode = str(scan or "auto").strip().lower()
    if mode not in _SCAN_MODES:
        return {"error": f"Discovery failed: scan must be one of {', '.join(_SCAN_MODES)}; got {scan!r}"}
    networks = None
    if str(subnet or "").strip():
        if mode == "never":
            return {"error": "Discovery failed: a subnet was given but scan is 'never'"}
        try:
            networks = [lan_discovery.parse_subnet(subnet)]
        except ValueError as e:
            return {"error": f"Discovery failed: {e}"}
        mode = "always"
    try:
        printers, listen_status = lan_discovery.listen(timeout_seconds)
        log.info("discover_printers: listening heard %d printers (%s)", len(printers), listen_status)
        scan_info = None
        if mode == "always" or (mode == "auto" and not printers):
            scanned, scan_info = lan_discovery.scan(networks)
            for serial, item in scanned.items():
                printers.setdefault(serial, item)
        try:
            with_code = studio_config.saved_serials()
        except Exception as e:  # never let a settings-file problem hide a discovered printer
            log.warning("discover_printers: saved access codes unreadable: %s", e)
            with_code = set()
        results = []
        for serial, item in printers.items():
            results.append({
                "name": item["name"],
                "ip": item["ip"],
                "serial": serial,
                "model": item["model"],
                "model_decoded": lan_discovery.decode_model(serial),
                "bind_state": item["bind_state"],
                "connect_state": item["connect_state"],
                "firmware_version": item["firmware_version"],
                "found_by": item["found_by"],
                "access_code_on_this_computer": serial.upper() in with_code,
            })
        if results:
            note = (
                "To add one, get the user's approval and call add_printer(name, ip, serial, "
                "user_permission=True) without access_code: the server reads the code from the "
                "slicer's saved settings on this computer when access_code_on_this_computer is "
                "true, otherwise it opens a window on this computer for the user to type it. "
                "Do not ask for the access code in the conversation."
            )
        elif scan_info is None:
            note = "No printer announced itself. Run again with scan='auto' or 'always' to scan the network."
        else:
            note = (
                f"No printer answered on {', '.join(scan_info['networks']) or 'any local network'}. "
                "It may be off or asleep, or on a network this computer is not on: pass its "
                "address (printer screen, Settings > Network) or its network as subnet."
            )
        log.info("discover_printers: → %d printers", len(results))
        return {
            "discovered": results,
            "count": len(results),
            "listen": listen_status,
            "scan": scan_info,
            "note": note,
        }
    except Exception as e:
        log.error("discover_printers: error: %s", e, exc_info=True)
        return {"error": f"Discovery failed: {e}"}
