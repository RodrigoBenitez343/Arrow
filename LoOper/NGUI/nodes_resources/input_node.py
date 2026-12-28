from NodeGraphQt import BaseNode
from .base_node import (
    _add_multi_input,
    _delete_output_port,
    _move_port_wires,
)
from ..constants import (
    INPUT_NODE_COLOR,
    INPUT_PORT_COLOR,
    OUTPUT_PORT_COLOR,
    UNIVERSAL_PORT_TYPE
)


class InputNode(BaseNode):
    """Node representing an input request point.

    When executed in agent mode, the original user query is stored as this
    node's output so the chain can react to what was asked.
    When executed manually, a dialog pops up asking the user to type text.

    Modes (dialog tabs) own the ports and the colour:
      - Value (default): passes a value through; base ``input``/``output``
        drive execution, ``data`` in/out carry the value.
      - Question (``user_prompt`` set): asks the user; amber colour.
      - Decision (``decision_mode`` / ``route_on_answer``): adds ``true``/
        ``false`` beside the base ``output``; deep-teal colour.
      - Passthrough (``passthrough``): forwards the value without typing;
        teal colour.  Data flows to connected LLM/Code/Conditional nodes.
    """

    __identifier__ = 'input'
    NODE_NAME = 'Input'

    # Lighter accent used when passthrough is enabled so users can tell at a glance
    _PASSTHROUGH_COLOR = (40, 120, 160)  # muted teal
    _DECISION_COLOR = (46, 110, 92)  # muted deep teal for routing gates
    _QUESTION_COLOR = (110, 88, 38)  # muted amber: asks the user for a value

    def __init__(self):
        super(InputNode, self).__init__()

        # Darken the color for text readability
        base_color = INPUT_NODE_COLOR
        r, g, b = int(base_color.strip('#')[0:2], 16), int(base_color.strip('#')[2:4], 16), int(base_color.strip('#')[4:6], 16)
        dark_r, dark_g, dark_b = int(r * 0.25), int(g * 0.25), int(b * 0.25)
        self._default_color = (dark_r, dark_g, dark_b)
        self.set_color(dark_r, dark_g, dark_b)

        try:
            self.set_text_color(255, 255, 255)
        except Exception:
            pass
        try:
            self.set_font_size(14)
        except Exception:
            pass

        in_rgb = tuple(int(INPUT_PORT_COLOR.strip('#')[i:i+2], 16) for i in (0, 2, 4))
        out_rgb = tuple(int(OUTPUT_PORT_COLOR.strip('#')[i:i+2], 16) for i in (0, 2, 4))

        # Ports — same shape as every other node: base 'input'/'output' drive
        # execution only, 'data' (in/out) is the DATA channel.
        # - input : execution-driver input
        # - data  : data input — upstream values arrive here (falls back to the
        #   legacy 'input' edge at runtime)
        # - output : execution-driver output — runs the next node like every
        #   other node, in EVERY mode (Decision only ADDS true/false beside it)
        # - data : data output — the resolved value flows to consumers wired here
        input_port = _add_multi_input(self, 'input', in_rgb, True, data_type=UNIVERSAL_PORT_TYPE)
        data_in_port = _add_multi_input(self, 'data', in_rgb, True, data_type=UNIVERSAL_PORT_TYPE)
        output_port = self.add_output('output', color=out_rgb, display_name=True, multi_output=True)
        data_port = self.add_output('data', color=out_rgb, display_name=True, multi_output=True)

        for p in [input_port, data_in_port, output_port, data_port]:
            try:
                if hasattr(p, 'set_multi_connection'):
                    p.set_multi_connection(True)
                else:
                    setattr(p, '_multi_connection', True)
            except Exception:
                pass

        # Properties
        self.create_property('label', '')           # Instruction/description text for what to input
        self.create_property('default_value', '')   # Optional default text for the input dialog
        self.create_property('passthrough', False)  # True = data-only mode (no screen typing)
        # Web mode: type the resolved value into the chain's focused browser
        # editable instead of the desktop (mirrors LLMNode.web_mode).  Ignored
        # in passthrough mode (nothing is typed).
        self.create_property('web_mode', False)
        self.create_property('user_prompt', '')     # Custom question shown when agent requests user input
        self.create_property('agent_modifiable', False)  # When True, parent LLM fills value
        # Decision routing: the node itself judges its resolved value against a
        # natural-language criterion and routes true/false (no regex).
        self.create_property('decision_mode', False)
        self.create_property('decision_criterion', '')
        self.create_property('decision_evaluator', 'llm')   # llm | laya
        self.create_property('decision_model', '')          # blank = borrow chain LLM node
        self.create_property('decision_kv_type', '')        # KV cache quant level (local engine)
        self.create_property('decision_default', False)     # fail-closed default branch
        # Question modes: what the user is asked when user_prompt fires.
        self.create_property('question_mode', 'text')       # text | yes_no | choice
        self.create_property('choices', '[]')               # JSON [{"label", "value"}]
        self.create_property('route_on_answer', False)      # yes/no answer drives true/false
        # Accepted media: which input kinds this node accepts from the user.
        self.create_property('accept_text', True)
        self.create_property('accept_images', False)
        self.create_property('accept_documents', False)
        # TTS (speak the user_prompt question when shown in the overlay)
        self.create_property('tts_enabled', False)
        self.create_property('tts_text', '')        # Static text fallback for speech (else user_prompt)
        self.create_property('tts_language', 'en')
        self.create_property('tts_voice_model', '')
        self.create_property('tts_speed', 1.0)
        self.create_property('tts_speaker_id', None)
        # What this node does, in full — the Builder fills it, the dialog
        # edits it.
        self.create_property('description', '')

    # ------------------------------------------------------------------
    # Passthrough / decision helpers
    # ------------------------------------------------------------------

    def set_passthrough(self, enabled: bool):
        """Toggle passthrough mode and update the node colour accordingly."""
        self.set_property('passthrough', enabled)
        self.refresh_visual_state()

    def is_passthrough(self) -> bool:
        return bool(self.get_property('passthrough'))

    def is_decision_routing(self) -> bool:
        """True when the node routes execution through true/false branches."""
        return bool(self.get_property('decision_mode')) or bool(self.get_property('route_on_answer'))

    def set_decision_mode(self, enabled: bool, route_on_answer: bool = None):
        """Toggle decision routing and add/remove the true/false ports."""
        self.set_property('decision_mode', bool(enabled))
        if route_on_answer is not None:
            self.set_property('route_on_answer', bool(route_on_answer))
        self.rebuild_decision_ports()
        self.refresh_visual_state()

    def rebuild_decision_ports(self):
        """Morph the branch ports to the ACTIVE mode — add AND remove.

        ``true``/``false`` exist only while routing (``decision_mode`` or
        ``route_on_answer``) and are removed when it stops.  The base
        ``output`` is NEVER removed: like every other node it drives the
        next node, and the executor only follows the branch ports when they
        are actually wired (an unwired decision keeps the normal output
        path).

        Wires are MOVED, never dropped: ``true``/``false`` edges merge onto
        ``output`` when routing stops.
        """
        routing = self.is_decision_routing()
        try:
            ports = {p.name(): p for p in self.output_ports()}
        except Exception:
            return

        if routing:
            for name in ('true', 'false'):
                if name not in ports:
                    self._add_gate_output(name)
        else:
            out_port = ports.get('output')
            if out_port is None:
                # Older chains may have been saved while a decision mode
                # removed 'output'; the base port always comes back.
                out_port = self._add_gate_output('output')
            for name in ('true', 'false'):
                port = ports.get(name)
                if port is not None:
                    _move_port_wires(port, out_port)
                    _delete_output_port(self, port)

    def _add_gate_output(self, name):
        """Add one of the mode-owned execution output ports."""
        try:
            out_rgb = tuple(
                int(OUTPUT_PORT_COLOR.strip('#')[i:i + 2], 16) for i in (0, 2, 4)
            )
            p = self.add_output(name, color=out_rgb, display_name=True, multi_output=True)
            try:
                if hasattr(p, 'set_multi_connection'):
                    p.set_multi_connection(True)
                else:
                    setattr(p, '_multi_connection', True)
            except Exception:
                pass
            return p
        except Exception:
            return None

    def refresh_visual_state(self):
        """Colour by mode: passthrough > decision > question > default."""
        try:
            if bool(self.get_property('passthrough')):
                self.set_color(*self._PASSTHROUGH_COLOR)
            elif self.is_decision_routing():
                self.set_color(*self._DECISION_COLOR)
            elif str(self.get_property('user_prompt') or '').strip():
                self.set_color(*self._QUESTION_COLOR)
            else:
                self.set_color(*self._default_color)
        except Exception:
            pass

    def get_input_config(self):
        """Return the minimal configuration for this node."""
        return {
            'label': self.get_property('label') or '',
            'default_value': self.get_property('default_value') or '',
            'passthrough': bool(self.get_property('passthrough')),
            'web_mode': bool(self.get_property('web_mode')),
            'user_prompt': self.get_property('user_prompt') or '',
            'agent_modifiable': bool(self.get_property('agent_modifiable')),
            'decision_mode': bool(self.get_property('decision_mode')),
            'decision_criterion': self.get_property('decision_criterion') or '',
            'decision_evaluator': str(self.get_property('decision_evaluator') or 'llm'),
            'decision_model': self.get_property('decision_model') or '',
            'decision_kv_type': self.get_property('decision_kv_type') or '',
            'decision_default': bool(self.get_property('decision_default')),
            'question_mode': str(self.get_property('question_mode') or 'text'),
            'choices': self.get_property('choices') or '[]',
            'route_on_answer': bool(self.get_property('route_on_answer')),
            'accept_text': bool(self.get_property('accept_text')),
            'accept_images': bool(self.get_property('accept_images')),
            'accept_documents': bool(self.get_property('accept_documents')),
            'tts_enabled': bool(self.get_property('tts_enabled')),
            'tts_text': self.get_property('tts_text') or '',
            'tts_language': self.get_property('tts_language') or 'en',
            'tts_voice_model': self.get_property('tts_voice_model') or '',
            'tts_speed': self.get_property('tts_speed') if self.get_property('tts_speed') is not None else 1.0,
            'tts_speaker_id': self.get_property('tts_speaker_id'),
        }
