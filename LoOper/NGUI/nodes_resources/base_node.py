import os
from NodeGraphQt import BaseNode

# Fallback: ensure a property registration method exists even if inline widget API differs
if not hasattr(BaseNode, 'create_property'):
    def _create_property_fallback(self, name, value):
        try:
            # Many NodeGraphQt versions allow creating properties via set_property
            self.set_property(name, value)
        except Exception:
            # Silently ignore to avoid breaking node creation
            pass
    BaseNode.create_property = _create_property_fallback

def get_default_api_url():
    """Get default API URL using same logic as consult.py"""
    port = os.getenv("API_PORT", "8000")
    if not port or not str(port).strip():
        port = "8000"
    return f"http://localhost:{port}"

def _delete_output_port(node, port):
    """Remove one output port, with the deletion permission NodeGraphQt
    requires (otherwise delete_output silently refuses and the port of a
    disabled mode would stay on the node)."""
    try:
        allowed = node.port_deletion_allowed()
    except Exception:
        allowed = True
    try:
        if not allowed:
            node.set_port_deletion_allowed(True)
        node.delete_output(port)
    except Exception:
        pass
    finally:
        if not allowed:
            try:
                node.set_port_deletion_allowed(False)
            except Exception:
                pass


def _move_port_wires(src_port, dst_port):
    """Move every pipe on ``src_port`` onto ``dst_port`` (never drop wires)."""
    if src_port is None or dst_port is None:
        return
    try:
        targets = list(src_port.connected_ports())
    except Exception:
        targets = []
    for dst in targets:
        try:
            src_port.disconnect_from(dst, push_undo=False)
            dst_port.connect_to(dst, push_undo=False)
        except Exception:
            pass


# Orchestrator ports that HOLD a node instead of composing it: whatever is
# wired here is called by the orchestrator (a tool chain / a sub-brain), so it
# is never part of the canvas's deterministic flow.
_TOOL_ROLE_PORT_NAMES = ("tools", "brains")


def _tool_role_links(node):
    """Output ports of ``node`` that feed an orchestrator's tools/brains port."""
    links = []
    try:
        out_ports = list(node.output_ports())
    except Exception:
        return links
    for port in out_ports:
        try:
            targets = list(port.connected_ports())
        except Exception:
            continue
        for target in targets:
            try:
                if target.name() not in _TOOL_ROLE_PORT_NAMES:
                    continue
                if not bool(target.node().get_property("orchestrator_mode")):
                    continue
            except Exception:
                continue
            links.append(port)
            break
    return links


def sync_tool_role_ports(node):
    """Morph a node held by an orchestrator's tools/brains port.

    HELD: only the wire into that port stays usable - every other port (input
    and output) hides, because the orchestrator supplies the input and owns the
    result.  SEPARATED (pipe removed, port dropped, orchestrator switched off):
    the ports it had before come back, so the node composes in a chain again
    with all its standard ports.
    """
    if node is None:
        return
    held = _tool_role_links(node)
    hidden = list(getattr(node, "_tool_role_hidden", None) or [])

    if held:
        keep = {id(p) for p in held}
        try:
            ports = list(node.input_ports()) + list(node.output_ports())
        except Exception:
            ports = []
        for port in ports:
            if id(port) in keep:
                continue
            try:
                # Only record ports WE hid: a port hidden by its own mode
                # stays hidden after the node is separated again.
                if port.visible():
                    port.set_visible(False, push_undo=False)
                    hidden.append(port)
            except Exception:
                pass
        node._tool_role_hidden = hidden
        return

    for port in hidden:
        try:
            port.set_visible(True, push_undo=False)
        except Exception:
            pass
    node._tool_role_hidden = []


def sync_all_tool_role_ports(graph):
    """Re-derive the tool/brain morph for every node of ``graph``."""
    try:
        nodes = list(graph.all_nodes())
    except Exception:
        return
    for node in nodes:
        sync_tool_role_ports(node)


def _add_multi_input(node, name, color, display_name, data_type=None, **kwargs):
    p = None
    try:
        p = node.add_input(name, color=color, display_name=True, multi_connection=True, **kwargs)
    except Exception:
        pass
    if not p:
        try:
            p = node.add_input(name, color=color, display_name=display_name, multi_input=True, **kwargs)
        except Exception:
            pass
    if not p:
        p = node.add_input(name, color=color, display_name=display_name, **kwargs)
        try:
            if hasattr(p, 'set_multi_connection'):
                p.set_multi_connection(True)
            else:
                port_item = getattr(p, '_port', None) or getattr(p, 'port', None)
                if port_item and hasattr(port_item, 'set_multi_connection'):
                    port_item.set_multi_connection(True)
                else:
                    setattr(p, '_multi_connection', True)
        except Exception:
            pass
            
    if p and data_type:
        try:
            # Do NOT overwrite model.type_ as it is used by NodeGraphQt for 'in'/'out' distinction
            # and overwriting it causes KeyError in PortConnectedCmd.redo
            # p.model.type_ = data_type
            pass
        except Exception:
            pass
            
    return p
