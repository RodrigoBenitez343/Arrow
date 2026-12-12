import json
import os
from NodeGraphQt import BaseNode
from .base_node import _add_multi_input
from ..constants import (
    DARK_GREY,
    FALLBACK_COLOR,
    INPUT_PORT_COLOR,
    OUTPUT_PORT_COLOR,
    PORT_TRUE_COLOR,
    UNIVERSAL_PORT_TYPE
)

class SequenceNode(BaseNode):
    """Node representing a sequence in the chain"""
    
    __identifier__ = 'sequence'
    NODE_NAME = 'Sequence'

    #: Dialog toggles that put an EXECUTION branch port on the node - the
    #: desktop twin of the web sequence's 'entity_exhausted' toggle.  Both
    #: ports are evaluated in this priority order per run: 'fallback' (a step
    #: could not be performed: no match, error, or its fallback sequence ran),
    #: then 'entity_exhausted' (the repeating sibling set has nothing left to
    #: click), else the base 'output'.
    BRANCH_PORT_ITEMS = ('fallback', 'entity_exhausted')
    
    def __init__(self):
        super(SequenceNode, self).__init__()
        self.sequence_idx = 0
        self.sequence_config = {}
        self.action_fallbacks = {}
        
        self.set_color(*[int(DARK_GREY.strip('#')[i:i+2], 16) for i in (0, 2, 4)])
        # Title styling: bigger font, white text for dark background
        try:
            self.set_text_color(255, 255, 255)
        except Exception:
            pass
        try:
            self.set_font_size(14)
        except Exception:
            pass
        
        # Port color mapping
        in_rgb = tuple(int(INPUT_PORT_COLOR.strip('#')[i:i+2], 16) for i in (0, 2, 4))
        out_rgb = tuple(int(OUTPUT_PORT_COLOR.strip('#')[i:i+2], 16) for i in (0, 2, 4))

        in_port = _add_multi_input(self, 'input', in_rgb, True, data_type=UNIVERSAL_PORT_TYPE)
        out_port = self.add_output('output', color=out_rgb, display_name=True, multi_output=True)
        self._out_rgb = out_rgb
        self._branch_rgb = tuple(
            int(PORT_TRUE_COLOR.strip('#')[i:i+2], 16) for i in (0, 2, 4))
        self._toggle_ports = []
        # out_port.model.type_ = UNIVERSAL_PORT_TYPE
        try:
            in_port.set_multi_connection(True)
        except Exception:
            try:
                setattr(in_port, '_multi_connection', True)
            except Exception:
                pass
        try:
            out_port.set_multi_connection(True)
        except Exception:
            try:
                setattr(out_port, '_multi_connection', True)
            except Exception:
                pass
        
        # Register properties without rendering inline input widgets
        self.create_property('sequence_file', '')
        self.create_property('loop_count', '1')
        self.create_property('extra_delay', '1.0')
        self.create_property('use_app_opened', 'true')
        # Human-readable: what this sequence DOES (orchestrator routing context).
        self.create_property('description', '')
        # Click drift: each click lands a random min-max px off the match centre
        # (0-0 disables the nudge).  Editable from the sequence properties dialog.
        self.create_property('click_drift_min', '5.0')
        self.create_property('click_drift_max', '10.0')
        # JSON list of the BRANCH ports that are ON (e.g. ["entity_exhausted"]);
        # each item names an output port it puts on the node. empty = none.
        self.create_property('branch_items', '[]')
        # JSON map of {step index: match mode} from Sequence Properties ->
        # Steps... ('exact' | 'high' | 'medium' | 'loose').  An absent step
        # uses the default 'high' - the replay ladder must never silently
        # crawl to a 0.65 lookalike.
        self.create_property('step_match', '{}')
        # Auto-scroll a repeating set: when every unclicked row is scrolled out
        # of the list's viewport, wheel the list so the next row comes into
        # view instead of leaving the set "exhausted".
        self.create_property('auto_scroll_repeat', 'true')
        self.update_output_ports()

        # Visual indicator for editable nodes (border accent)
        try:
            from ..constants import BLOCK_HOVER
            border_rgb = [int(BLOCK_HOVER.strip('#')[i:i+2], 16) for i in (0, 2, 4)]
            self.set_border_color(*border_rgb)
        except Exception:
            pass
        
    def set_sequence_data(self, sequence_idx, sequence_config, action_fallbacks=None):
        """Set the sequence data for this node"""
        self.sequence_idx = sequence_idx
        self.sequence_config = sequence_config
        self.action_fallbacks = action_fallbacks or {}
        
        # Handle both string and dict sequence_config formats
        if isinstance(sequence_config, str):
            # Legacy format - sequence_config is just the file path
            seq_name = os.path.basename(sequence_config)
            sequence_file = os.path.basename(sequence_config)  # Store filename only
            loop_count = 1
            extra_delay = 1.0
        else:
            # New format - sequence_config is a dictionary
            sequence_file = sequence_config.get('sequence_file', '')
            # Ensure we store only the filename, not full path
            if sequence_file and (os.path.sep in sequence_file or '/' in sequence_file):
                sequence_file = os.path.basename(sequence_file)
            seq_name = sequence_file or 'unknown'
            loop_count = sequence_config.get('loop_count', 1)
            extra_delay = sequence_config.get('extra_delay', 1.0)
            use_app_opened = sequence_config.get('use_app_opened', None)
        
        # CRITICAL FIX: Use only the sequence filename to prevent automatic numbering
        # that breaks sequence file references during playback
        # The node name should be just the filename (e.g., "test.json") not "test.json 2"
        self.set_name(seq_name)
        
        # CRITICAL: Always store only the filename in sequence_file property
        # This ensures the player looks for the correct file regardless of GUI numbering
        self.set_property('sequence_file', sequence_file)
        self.set_property('loop_count', str(loop_count))
        self.set_property('extra_delay', str(extra_delay))
        try:
            if use_app_opened is not None:
                if isinstance(use_app_opened, str):
                    use_app_opened = use_app_opened.strip().lower() in ("true", "1", "yes", "y", "on")
                self.set_property('use_app_opened', 'true' if bool(use_app_opened) else 'false')
        except Exception:
            pass

        # Drift bounds are optional: absent keys keep the current/default values
        if isinstance(sequence_config, dict):
            for prop, default in (('click_drift_min', 5.0), ('click_drift_max', 10.0)):
                if prop in sequence_config:
                    try:
                        self.set_property(prop, str(float(sequence_config.get(prop))))
                    except (TypeError, ValueError):
                        self.set_property(prop, str(default))
            # Same rule for the description: an absent key never wipes it.
            if 'description' in sequence_config:
                self.set_property(
                    'description', str(sequence_config.get('description') or ''))
            # The toggles decide which branch ports exist; restore them BEFORE
            # any edge is wired back onto the node.
            if 'branch_items' in sequence_config:
                self.set_property(
                    'branch_items',
                    json.dumps(sequence_config.get('branch_items') or []))
            if 'step_match' in sequence_config:
                self.set_property(
                    'step_match',
                    json.dumps(sequence_config.get('step_match') or {}))
            auto_scroll = sequence_config.get('auto_scroll_repeat')
            if auto_scroll is not None:
                if isinstance(auto_scroll, str):
                    auto_scroll = auto_scroll.strip().lower() in ("true", "1", "yes", "y", "on")
                self.set_property(
                    'auto_scroll_repeat', 'true' if bool(auto_scroll) else 'false')
        self.update_output_ports()
        
        has_fallbacks = any(key.startswith(f"{sequence_idx}_") for key in self.action_fallbacks.keys())
        if has_fallbacks:
            self.set_color(*[int(FALLBACK_COLOR.strip('#')[i:i+2], 16) for i in (0, 2, 4)])
        else:
            self.set_color(*[int(DARK_GREY.strip('#')[i:i+2], 16) for i in (0, 2, 4)])


    def update_output_ports(self):
        """Morph the dynamic BRANCH ports to match the dialog toggles.

        Same contract as the web sequence node: a toggled item has its own
        execution port ('entity_exhausted' / 'fallback'), an untoggled one has
        no port at all and the node continues on its base 'output'.  Turning a
        branch toggle OFF moves its wires to 'output' first, so the
        continuation an untoggled node takes survives.
        """
        try:
            wanted = [key for key in self._parse_branch_items(
                self.get_property('branch_items'))
                if key in self.BRANCH_PORT_ITEMS]
            ports = {p.name(): p for p in self.output_ports()}
            base_out = ports.get('output')

            for name in [n for n in self._toggle_ports if n not in wanted]:
                port = ports.get(name)
                if port is not None and base_out is not None:
                    for dst in list(port.connected_ports()):
                        try:
                            port.disconnect_from(dst, push_undo=False)
                            base_out.connect_to(dst, push_undo=False)
                        except Exception:
                            pass
                if port is not None:
                    self._delete_output_port(port)
                self._toggle_ports = [n for n in self._toggle_ports if n != name]

            for name in wanted:
                if name in ports or name in self._toggle_ports:
                    continue
                try:
                    port = self.add_output(
                        name, color=self._branch_rgb, display_name=True,
                        multi_output=True)
                except Exception:
                    continue
                try:
                    port.set_multi_connection(True)
                except Exception:
                    try:
                        setattr(port, '_multi_connection', True)
                    except Exception:
                        pass
                self._toggle_ports.append(name)
        except Exception:
            pass

    def _delete_output_port(self, port):
        """Remove one output port, with the deletion permission NodeGraphQt
        requires (otherwise delete_output silently refuses and the port of an
        OFF toggle would stay on the node)."""
        try:
            allowed = self.port_deletion_allowed()
        except Exception:
            allowed = True
        try:
            if not allowed:
                self.set_port_deletion_allowed(True)
            self.delete_output(port)
        except Exception:
            pass
        finally:
            if not allowed:
                try:
                    self.set_port_deletion_allowed(False)
                except Exception:
                    pass

    @staticmethod
    def _parse_branch_items(value):
        """Parse the branch_items property (JSON list string) into a list."""
        if isinstance(value, list):
            return value
        try:
            parsed = json.loads(value or '[]')
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []

    @staticmethod
    def _parse_step_match(value):
        """Parse the step_match property (JSON map string) into a dict."""
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(value or '{}')
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    
    def get_sequence_config(self):
        """Get the current sequence configuration from the node"""
        return {
            'sequence_file': self.get_property('sequence_file'),
            'loop_count': int(self.get_property('loop_count') or 1),
            'extra_delay': float(self.get_property('extra_delay') or 1.0),
            'use_app_opened': str(self.get_property('use_app_opened') or 'true').strip().lower() in ("true", "1", "yes", "y", "on"),
            'click_drift_min': float(self.get_property('click_drift_min') or 5.0),
            'click_drift_max': float(self.get_property('click_drift_max') or 10.0),
            'branch_items': self._parse_branch_items(self.get_property('branch_items')),
            'step_match': self._parse_step_match(self.get_property('step_match')),
            'auto_scroll_repeat': (
                str(self.get_property('auto_scroll_repeat') or 'true')
                .strip().lower() in ("true", "1", "yes", "y", "on")),
            'description': str(self.get_property('description') or ''),
        }
